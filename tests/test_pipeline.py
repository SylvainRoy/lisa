import json
import time

import pytest
from conftest import git, init_repo
from fastapi.testclient import TestClient

from lisa.common import git_utils, redis_client
from lisa.common.retry import TransientError, with_retry
from lisa.ingestion import pipeline, runs, worker
from lisa.ingestion.chunker import chunk_markdown
from lisa.ingestion.index_step import STATE_PENDING, doc_hash


def chunks_of(world, path):
    return sorted(world.redis.keys(f"lisa:chunk:{doc_hash(path)}:*"))


def commits(repo):
    return git(repo, "log", "--oneline").splitlines()


def ingest(world):
    return pipeline.run_ingestion("test", world.services)


def test_full_run_then_incremental_runs(world):
    world.drive.add("a", "a.pdf", "alpha")
    world.drive.add("b", "dir/b.gdoc", "# Bravo\n\nbeta")

    report = ingest(world)

    assert report["status"] == "success", report["errors"]
    assert report["counts"]["converted"] == 2
    assert report["counts"]["indexed"] == 2
    assert report["counts"]["extracted"] == 2
    assert len(commits(world.markdown)) == 1
    head = git(world.markdown, "rev-parse", "HEAD").strip()
    assert report["git_commit"] == head
    assert world.redis.get(redis_client.STATE_REDIS_LAST_COMMIT) == head
    assert world.neo4j.last_commit == head
    assert chunks_of(world, "a.md")
    key = chunks_of(world, "dir/b.md")[0]
    assert world.redis.hget(key, "title") == "Bravo"
    assert world.redis.hget(key, "doc_path") == "dir/b.md"
    assert world.redis.hget(key, "snippet") == "# Bravo \n beta"
    assert world.redis.hget(key, "source_url") == "https://drive.google.com/file/d/b/view"
    assert world.redis.hstrlen(key, "embedding") == redis_client.EMBEDDING_DIM * 4

    calls = (len(world.gemini.embed_calls), len(world.gemini.extract_calls))
    again = ingest(world)
    assert again["status"] == "success"
    assert again["counts"]["converted"] == 0
    assert (len(world.gemini.embed_calls), len(world.gemini.extract_calls)) == calls
    assert len(commits(world.markdown)) == 1

    del world.drive.files["a"]
    world.drive.add("b", "renamed.gdoc", "# Bravo\n\nbeta")
    world.neo4j.statements.clear()
    third = ingest(world)

    assert third["status"] == "success", third["errors"]
    assert third["counts"]["deindexed"] == 2
    assert third["counts"]["removed"] == 2
    assert not chunks_of(world, "a.md") and not chunks_of(world, "dir/b.md")
    assert chunks_of(world, "renamed.md")
    assert list(world.neo4j.documents) == ["renamed.md"]
    deletions = [c for c, _ in world.neo4j.statements if "DETACH DELETE" in c]
    assert len(deletions) == 2
    assert len(commits(world.markdown)) == 2


def test_failures_are_retried_on_the_next_run(world):
    world.drive.add("a", "a.pdf", "alpha")
    world.gemini.fail |= {"embed", "extract"}

    report = ingest(world)

    assert report["status"] == "partial"
    assert world.redis.smembers(STATE_PENDING) == {"a.md"}
    assert world.neo4j.pending == ["a.md"]
    world.gemini.fail.clear()
    retried = ingest(world)
    assert retried["status"] == "success", retried["errors"]
    assert chunks_of(world, "a.md")
    assert world.neo4j.pending == [] and "a.md" in world.neo4j.documents


def test_drive_failure_still_indexes_the_repository(world):
    (world.markdown / "manual.md").write_text("# Hand written")
    world.config.google.drive_root_folder_id = ""

    report = ingest(world)

    assert report["status"] == "partial"
    assert "drive_root_folder_id" in report["errors"][0]
    assert chunks_of(world, "manual.md")


def test_push_failure_is_reported_and_does_not_stop_the_run(world):
    world.config.ingestion.git_auto_push = True
    world.drive.add("a", "a.pdf", "alpha")

    report = ingest(world)

    assert report["push_ok"] is False
    assert report["status"] == "partial"
    assert chunks_of(world, "a.md")


def test_push_to_remote(world, tmp_path):
    remote = tmp_path / "remote.git"
    init_repo(remote)
    git(remote, "config", "receive.denyCurrentBranch", "ignore")
    git(world.markdown, "remote", "add", "origin", str(remote))
    git(world.markdown, "config", "push.default", "current")
    world.config.ingestion.git_auto_push = True
    world.drive.add("a", "a.pdf", "alpha")

    assert ingest(world)["push_ok"] is True
    assert len(commits(remote)) == 1


def test_git_auth_keeps_the_token_out_of_arguments(world, monkeypatch):
    seen = []
    real = git_utils.subprocess.run

    def spy(command, **kwargs):
        seen.append((command, kwargs["env"]))
        return real(command, **kwargs)

    monkeypatch.setattr(git_utils.subprocess, "run", spy)
    world.config.security.github_token = "not-a-real-token"
    config_dir = world.markdown.parent / "config"
    config_dir.mkdir()
    (config_dir / "id_ed25519").write_text("key")

    git_utils.push(world.markdown, git_utils.auth_from_config(world.config))

    command, env = seen[-1]
    assert "not-a-real-token" not in " ".join(command)
    assert env["LISA_GIT_TOKEN"] == "not-a-real-token"
    assert str(config_dir / "id_ed25519") in env["GIT_SSH_COMMAND"]
    filled = real(
        [*command[: command.index("push")], "credential", "fill"],
        input="protocol=https\nhost=github.com\n\n",
        capture_output=True,
        text=True,
        env=env,
    ).stdout
    assert "password=not-a-real-token" in filled


def test_logs_are_capped_at_ten(world):
    for _ in range(12):
        ingest(world)
    logs = redis_client.read_logs(world.redis, redis_client.INGESTION_LOGS_KEY, 100)
    assert len(logs) == redis_client.INGESTION_LOGS_LIMIT
    assert logs[0]["trigger"] == "test" and logs[0]["log_lines"]
    assert logs[0]["finished_at"] >= logs[-1]["finished_at"]


def test_only_one_run_at_a_time(world):
    first = runs.Run(world.redis, "a")
    with pytest.raises(runs.AlreadyRunning):
        runs.Run(world.redis, "b")
    assert runs.current_status(world.redis)["state"] == "running"
    first.finish("success")
    assert runs.current_status(world.redis)["state"] == "idle"
    runs.Run(world.redis, "c").finish("success")


def test_check_changes_nothing(world):
    world.drive.add("a", "a.pdf", "alpha")
    (world.markdown / "old.md").write_text("old")
    git(world.markdown, "add", "old.md")
    git(world.markdown, "commit", "-qm", "init")

    result = pipeline.check(world.services)

    assert result["errors"] == []
    assert result["drive"]["to_convert"] == [{"path": "a.pdf", "reason": "new"}]
    assert result["index"] == {"updated": ["old.md"], "removed": []}
    assert result["graph"] == {"updated": ["old.md"], "removed": []}
    assert world.gemini.ocr_calls == [] and world.redis.keys() == []
    assert len(commits(world.markdown)) == 1
    assert git(world.markdown, "status", "--porcelain") == ""


def test_worker_api(world):
    world.drive.add("a", "a.pdf", "alpha")
    client = TestClient(worker.create_app(world.services))
    assert client.get("/status").json() == {"state": "idle", "run": None}
    assert client.get("/check").json()["drive"]["to_convert"]

    holder = runs.Run(world.redis, "other")
    assert client.post("/run").status_code == 409
    holder.finish("success")

    response = client.post("/run?trigger=mcp")
    assert response.status_code == 202
    for _ in range(200):
        status = client.get("/status").json()
        if status["state"] == "idle":
            break
        time.sleep(0.05)
    assert status["run"]["run_id"] == response.json()["run_id"]
    assert status["run"]["status"] == "success"
    assert status["run"]["trigger"] == "mcp"


def test_chunking():
    text = "# A\n\n```\n# not a heading\n```\n\n## B\n\n" + "word " * 100
    chunks = chunk_markdown(text, size=100, overlap=20)
    assert chunks[0] == "# A\n\n```\n# not a heading\n```"
    assert all(len(c) <= 100 for c in chunks)
    assert " ".join(chunks).count("word") >= 100
    assert chunk_markdown("", 100, 20) == []
    with pytest.raises(ValueError):
        chunk_markdown("x", 10, 10)


def test_retry(monkeypatch):
    monkeypatch.setattr("lisa.common.retry.time.sleep", lambda _: None)
    attempts = []

    def flaky():
        attempts.append(1)
        if len(attempts) < 3:
            raise TransientError("429")
        return json.dumps("ok")

    assert with_retry(flaky) == '"ok"' and len(attempts) == 3
    with pytest.raises(KeyError):
        with_retry(lambda: {}["x"])
