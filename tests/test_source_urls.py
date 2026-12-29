import json
import unicodedata
from dataclasses import asdict, replace

import pytest
from conftest import git

from lisa.common.neo4j_client import CypherResult
from lisa.common.redis_client import CHUNK_PREFIX
from lisa.ingestion import __main__, changes, manifest, pipeline
from lisa.ingestion.graph_step import GraphStep
from lisa.ingestion.index_step import STATE_DOCS, doc_hash, index_documents
from lisa.ingestion.ontology import Ontology

KEY = "archives/Été.pdf"
PATH = "archives/Été.md"
URL = "https://drive.google.com/file/d/drive-id/view"
ENTRY = manifest.ManifestEntry("fingerprint", 1, 0, "gdrive", PATH, 1, source_url=URL)
EMPTY_REPORT = {
    "manifest_normalized": False,
    "neo4j_updated": 0,
    "redis_docs_updated": 0,
    "redis_chunks_updated": 0,
}


def _nfd(path):
    return unicodedata.normalize("NFD", path)


def _seed(repo, entries):
    file = repo / manifest.MANIFEST_NAME
    file.write_text(
        json.dumps({"version": 2, "files": {key: asdict(entry) for key, entry in entries.items()}})
    )
    return file


def test_manifest_and_source_urls_normalize_legacy_paths(tmp_path):
    decomposed = replace(ENTRY, output=_nfd(PATH))
    file = _seed(tmp_path, {_nfd(KEY): decomposed})
    assert manifest.load(tmp_path) == {KEY: ENTRY}
    assert changes.source_urls(tmp_path) == {PATH: URL}
    assert _nfd(KEY) in json.loads(file.read_text())["files"]

    manifest.save(tmp_path, {_nfd(KEY): decomposed})
    assert json.loads(file.read_text())["files"] == {KEY: asdict(ENTRY)}
    assert manifest.load(tmp_path) == {KEY: ENTRY}


@pytest.mark.parametrize("reverse", [False, True])
def test_manifest_collision_keeps_newer_entry(tmp_path, caplog, reverse):
    newer = replace(ENTRY, generated_at=2, output=_nfd(PATH))
    entries = [(KEY, replace(ENTRY, source_url=None)), (_nfd(KEY), newer)]
    entries = dict(reversed(entries) if reverse else entries)
    file = _seed(tmp_path, entries)

    assert manifest.load(tmp_path) == {KEY: replace(newer, output=PATH)}
    assert "Manifest key collision after NFC normalization" in caplog.text
    caplog.clear()
    manifest.save(tmp_path, entries)
    assert json.loads(file.read_text())["files"] == {KEY: asdict(replace(newer, output=PATH))}
    assert "Manifest key collision after NFC normalization" in caplog.text


@pytest.mark.parametrize("path", [PATH, _nfd(PATH)])
def test_graph_and_index_keep_links_for_accented_documents(world, path):
    repo = world.markdown
    file = repo / path
    file.parent.mkdir()
    file.write_text("# Scan\n\nJane signed.")
    _seed(repo, {_nfd(KEY): replace(ENTRY, output=_nfd(PATH))})
    git(repo, "add", "--", path)
    git(repo, "commit", "-qm", "Add accented document")
    head = git(repo, "rev-parse", "HEAD").strip()

    ontology = Ontology(repo.parent / "ontology" / "ontology.yaml")
    counts, failed = GraphStep(repo, world.neo4j, world.gemini, ontology, print).run(head)
    assert failed == {}
    assert counts["extracted"] == 1
    properties = next(
        params["props"]
        for query, params in world.neo4j.statements
        if query.startswith("MERGE (d:Document")
    )
    assert properties["source_url"] == URL
    assert properties["source_id"] == "drive-id"

    counts, failed = index_documents(repo, head, world.redis, world.gemini, world.config, print)
    assert failed == {}
    assert counts["indexed"] == 1
    assert world.redis.hget(f"{CHUNK_PREFIX}{doc_hash(path)}:0", "source_url") == URL


def test_repair_source_urls_is_idempotent(world, monkeypatch):
    repo = world.markdown
    file = _seed(repo, {_nfd(KEY): replace(ENTRY, output=_nfd(PATH))})
    document = repo / PATH
    document.parent.mkdir()
    document.write_text("Keep this file")
    documents = {
        _nfd(PATH): {"source_url": None, "source_id": PATH},
        PATH: {"source_url": "", "source_id": PATH},
        "already-linked.md": {"source_url": URL, "source_id": "drive-id"},
        "no-original.md": {"source_url": None, "source_id": "no-original.md"},
    }

    def execute(query, params=None):
        assert "(d.source_url IS NULL OR d.source_url = '')" in query or "UNWIND" in query
        if params is None:
            assert "d.path" in query
            return CypherResult(
                [{"path": path} for path, doc in documents.items() if not doc["source_url"]], {}
            )
        assert "SET d.source_url" in query and "d.source_id" in query
        for update in params["updates"]:
            documents[update["path"]].update(
                source_url=update["source_url"], source_id=update["source_id"]
            )
        return CypherResult([{"updated": len(params["updates"])}], {})

    monkeypatch.setattr(world.neo4j, "execute", execute)
    chunk = f"{CHUNK_PREFIX}{doc_hash(PATH)}"
    world.redis.hset(f"{chunk}:0", mapping={"doc_path": PATH, "source_url": "", "snippet": "Keep"})
    world.redis.hset(f"{chunk}:1", "doc_path", PATH)
    world.redis.hset(f"{chunk}:2", mapping={"doc_path": PATH, "source_url": URL})
    world.redis.hset(f"{CHUNK_PREFIX}no-original:0", "doc_path", "no-original.md")
    signature = ["sha", "", 100, 20, "model"]
    world.redis.hset(STATE_DOCS, PATH, json.dumps(signature))

    assert pipeline.repair_source_urls(world.services) == {
        "manifest_normalized": True,
        "neo4j_updated": 2,
        "redis_docs_updated": 1,
        "redis_chunks_updated": 2,
    }
    assert json.loads(file.read_text())["files"] == {KEY: asdict(ENTRY)}
    assert list(document.parent.iterdir()) == [document]
    assert document.read_text() == "Keep this file"
    for path in (PATH, _nfd(PATH), "already-linked.md"):
        assert documents[path] == {"source_url": URL, "source_id": "drive-id"}
    assert documents["no-original.md"] == {"source_url": None, "source_id": "no-original.md"}
    for index in range(3):
        assert world.redis.hget(f"{chunk}:{index}", "source_url") == URL
    assert world.redis.hget(f"{chunk}:0", "snippet") == "Keep"
    assert world.redis.hget(f"{CHUNK_PREFIX}no-original:0", "source_url") is None
    assert json.loads(world.redis.hget(STATE_DOCS, PATH)) == ["sha", URL, *signature[2:]]
    assert world.gemini.embed_calls == world.gemini.extract_calls == []

    def fail_on_write(*args, **kwargs):
        pytest.fail("The second repair should not write anything")

    def read_only_execute(query, params=None):
        if params is not None:
            fail_on_write()
        return execute(query)

    monkeypatch.setattr(world.neo4j, "execute", read_only_execute)
    monkeypatch.setattr(manifest, "save", fail_on_write)
    with world.redis.pipeline() as pipe:
        monkeypatch.setattr(pipe, "execute", fail_on_write)
        monkeypatch.setattr(world.redis, "pipeline", lambda: pipe)
        assert pipeline.repair_source_urls(world.services) == EMPTY_REPORT


def test_repair_empty_manifest_does_not_connect(world):
    def unexpected_connection(_):
        pytest.fail("No source URLs to repair")

    world.services.neo4j = world.services.redis = unexpected_connection
    assert pipeline.repair_source_urls(world.services) == EMPTY_REPORT
    assert not (world.markdown / manifest.MANIFEST_NAME).exists()


def test_repair_cli_reports_success_and_manifest_errors(world, monkeypatch, capsys):
    repair = pipeline.repair_source_urls
    monkeypatch.setattr(pipeline, "repair_source_urls", lambda: repair(world.services))
    assert __main__.main(["repair-source-urls"]) == 0
    assert json.loads(capsys.readouterr().out) == EMPTY_REPORT

    file = world.markdown / manifest.MANIFEST_NAME
    file.write_text('{"version": 999, "files": {}}')
    assert __main__.main(["repair-source-urls"]) == 1
    assert "repair-source-urls failed: Unsupported manifest version 999" in capsys.readouterr().err
