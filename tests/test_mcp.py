import asyncio
import hashlib
import time
from types import SimpleNamespace

import pytest
from conftest import git
from fastmcp import Client
from fastmcp.exceptions import ToolError
from starlette.testclient import TestClient

from lisa.common import redis_client
from lisa.common.google_auth import GoogleLoginRequired
from lisa.ingestion import pipeline, runs, worker
from lisa.mcp_server.__main__ import create_app
from lisa.mcp_server.server import create_server
from lisa.mcp_server.services import Services

LOGIN_URL = "http://127.0.0.1:8080/auth/google"
TOOLS = {
    "search_vector",
    "search_fulltext",
    "read_document",
    "update_document",
    "query_graph",
    "get_ontology",
    "get_google_auth_url",
    "ingestion_check_new",
    "ingestion_trigger",
    "ingestion_status",
    "ingestion_logs",
}


@pytest.fixture
def services(world) -> Services:
    api = TestClient(worker.create_app(world.services))
    return Services(
        load_config=lambda: world.config,
        redis=lambda _: world.redis,
        neo4j=lambda _: world.neo4j,
        gemini=lambda _: world.gemini,
        google=lambda _: None,
        http=SimpleNamespace(
            request=lambda method, url, timeout, **kw: api.request(method, url, **kw)
        ),
        ingestion_url="",
    )


def call(services, tool, **arguments):
    async def run():
        async with Client(create_server(services)) as client:
            return await client.call_tool(tool, arguments)

    result = asyncio.run(run())
    if result.structured_content is None:
        return result.content[0].text
    return result.structured_content.get("result", result.structured_content)


def logs(world):
    return redis_client.read_logs(world.redis, redis_client.MCP_LOGS_KEY, 100)


def test_every_tool_is_listed(services):
    async def names():
        async with Client(create_server(services)) as client:
            return {tool.name for tool in await client.list_tools()}

    assert asyncio.run(names()) == TOOLS


def test_read_document(world, services):
    (world.markdown / "dir").mkdir()
    data = b"# A\r\n\xff"
    (world.markdown / "dir" / "a.md").write_bytes(data)
    assert call(services, "read_document", doc_path="dir/a.md") == {
        "content": "# A\r\n\ufffd",
        "sha256": hashlib.sha256(data).hexdigest(),
    }


@pytest.mark.parametrize(
    "path",
    ["../secret.md", "/etc/hosts", "link.md", ".git/config", "missing.md", "a\0.md", "x.txt"],
)
def test_read_document_stays_inside_the_repository(world, services, path):
    secret = world.markdown.parent / "secret.md"
    secret.write_text("secret")
    (world.markdown / "link.md").symlink_to(secret)
    (world.markdown / "x.txt").write_text("x")
    with pytest.raises(ToolError, match="document"):
        call(services, "read_document", doc_path=path)


@pytest.fixture
def editable_document(world, services):
    world.config.security.mcp_bearer_token = "test-token"
    world.drive.add("a", "a.pdf", "alpha")
    assert pipeline.run_ingestion("test", world.services)["status"] == "success"
    return call(services, "read_document", doc_path="a.md")


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        ({"old_text": "alpha", "new_text": "corrected"}, "corrected"),
        ({"content": "# Corrected\n\nreplacement"}, "replacement"),
        ({"content": ""}, ""),
    ],
)
def test_update_document(world, services, editable_document, edit, message):
    manifest = world.markdown / ".pdftomd-manifest.json"
    generated = manifest.read_bytes()
    (world.markdown / "other.md").write_text("unrelated")
    git(world.markdown, "add", "--", "other.md")
    world.drive.add("b", "b.pdf", "not synced")

    result = call(
        services, "update_document", doc_path="a.md",
        expected_sha=editable_document["sha256"], reason="Fix OCR", **edit,
    )
    assert result["status"] == "accepted" and result["doc_path"] == "a.md"
    for _ in range(100):
        state = call(services, "ingestion_status")
        if state["state"] == "idle":
            break
        time.sleep(0.01)
    report = call(services, "ingestion_logs", limit=1)[0]
    assert report["run_id"] == result["run_id"]
    assert report["status"] == "success", report["errors"]
    assert report["counts"]["indexed"] == report["counts"]["extracted"] == 1
    assert "Drive sync skipped" in report["steps"][1]["summary"]
    assert not (world.markdown / "b.md").exists()
    assert manifest.read_bytes() == generated
    assert git(world.markdown, "show", "--format=", "--name-only", "HEAD").strip() == "a.md"
    assert git(world.markdown, "diff", "--cached", "--name-only").strip() == "other.md"
    expected = edit.get("content", editable_document["content"].replace("alpha", "corrected"))
    updated = call(services, "read_document", doc_path="a.md")
    assert updated["content"] == expected
    assert world.neo4j.documents["a.md"] == updated["sha256"]
    keys = world.redis.keys("lisa:chunk:*")
    if message:
        assert any(message in world.redis.hget(key, "snippet") for key in keys)
    else:
        assert not keys
    assert next(
        item["args_summary"] for item in logs(world) if item["tool"] == "update_document"
    ) == 'doc_path="a.md"'


@pytest.mark.parametrize(
    ("edit", "error"),
    [
        ({"expected_sha": "0" * 64, "content": "new"}, "Stale expected_sha"),
        ({"expected_sha": "bad", "content": "new"}, "hexadecimal"),
        ({"old_text": "absent", "new_text": "new"}, "was not found"),
        ({"old_text": "a", "new_text": "new"}, "ambiguous"),
        ({"old_text": "", "new_text": "new"}, "non-empty"),
        ({"content": "new", "old_text": "alpha", "new_text": "new"}, "not both"),
        ({"content": "new", "doc_path": "dir/../a.md"}, "Invalid Markdown"),
        ({"content": "new", "doc_path": "/a.md"}, "Invalid Markdown"),
        ({"content": "new", "doc_path": ".hidden.md"}, "Invalid Markdown"),
        ({"content": "new", "doc_path": "a.txt"}, "Invalid Markdown"),
        ({"content": "new", "doc_path": "missing.md"}, "No such"),
        ({"content": "new", "doc_path": "alias.md"}, "symlinks"),
        ({"content": "new", "doc_path": "untracked.md"}, "not tracked"),
    ],
)
def test_update_document_rejects_invalid_request(world, services, editable_document, edit, error):
    (world.markdown / "alias.md").symlink_to("a.md")
    (world.markdown / "untracked.md").write_text("not tracked")
    params = {"doc_path": "a.md", "expected_sha": editable_document["sha256"], **edit}
    services.http.request = lambda *a, **kw: pytest.fail("invalid update reached the worker")
    with pytest.raises(ToolError, match=error):
        call(services, "update_document", **params)


def test_update_document_requires_authentication(services):
    with pytest.raises(ToolError, match="bearer token"):
        call(services, "update_document", doc_path="a.md", expected_sha="0" * 64, content="new")


def test_update_document_rejects_busy_worker(world, services, editable_document):
    holder = runs.Run(world.redis, "other")
    try:
        with pytest.raises(ToolError, match="already in progress"):
            call(
                services, "update_document", doc_path="a.md",
                expected_sha=editable_document["sha256"], content="new",
            )
    finally:
        holder.finish("success")


def test_worker_rechecks_sha_before_editing(world, services, editable_document):
    path = world.markdown / "a.md"
    request = services.http.request
    head = git(world.markdown, "rev-parse", "HEAD")

    def change_before_worker(method, url, timeout, **kwargs):
        if url == "/update-document":
            path.write_text("external edit")
        return request(method, url, timeout, **kwargs)

    services.http.request = change_before_worker
    result = call(
        services, "update_document", doc_path="a.md",
        expected_sha=editable_document["sha256"], content="stale replacement",
    )
    for _ in range(100):
        state = call(services, "ingestion_status")
        if state["state"] == "idle":
            break
        time.sleep(0.01)
    report = call(services, "ingestion_logs", limit=1)[0]
    assert report["run_id"] == result["run_id"]
    assert report["status"] == "failed"
    assert any("Stale expected_sha" in error for error in report["errors"])
    assert all(step["status"] == "skipped" for step in report["steps"][2:])
    assert path.read_text() == "external edit"
    assert git(world.markdown, "rev-parse", "HEAD") == head


def test_worker_rejects_unauthenticated_update(world, editable_document):
    client = TestClient(worker.create_app(world.services))
    response = client.post("/update-document", json={
        "doc_path": "a.md", "expected_sha": editable_document["sha256"], "content": "new",
    })
    assert response.status_code == 401
    assert client.get("/status").json()["state"] == "idle"


def test_query_graph_returns_counters_and_serialisable_records(world, services):
    class Stamp:
        def iso_format(self):
            return "2024-01-01T00:00:00Z"

    world.neo4j.execute = lambda cypher, params: SimpleNamespace(
        records=[{"d": Stamp(), "p": params}], counters={"nodes_created": 1}
    )
    result = call(services, "query_graph", cypher="CREATE (n) RETURN n", params={"a": 1})
    assert result == {
        "records": [{"d": "2024-01-01T00:00:00Z", "p": {"a": 1}}],
        "counters": {"nodes_created": 1},
    }


def test_get_ontology(world, services):
    summary = call(services, "get_ontology")
    assert "SUPPORTED_BY" in summary and "Party: party*:->Agent" in summary
    assert call(services, "get_ontology", full=True).startswith("id: https://")


def test_missing_login_gives_the_link(services):
    def missing(config):
        raise GoogleLoginRequired("Not logged in to Google.", LOGIN_URL)

    services.google = missing
    status = call(services, "get_google_auth_url")
    assert status["url"] == LOGIN_URL and status["authenticated"] is False
    assert LOGIN_URL in call(services, "ingestion_trigger")["warning"]


def test_ingestion_tools(world, services):
    world.drive.add("a", "a.pdf", "alpha")
    assert call(services, "ingestion_check_new")["drive"]["to_convert"]
    run_id = call(services, "ingestion_trigger")["run_id"]
    for _ in range(100):
        if call(services, "ingestion_status")["state"] == "idle":
            break
    report = call(services, "ingestion_logs", limit=1)[0]
    assert (report["run_id"], report["trigger"]) == (run_id, "mcp")


def test_unreachable_ingestion_service(services):
    services.ingestion_url = "http://127.0.0.1:1"
    services.http = Services().http
    with pytest.raises(ToolError, match="unreachable"):
        call(services, "ingestion_status")


def test_execution_log_is_capped_at_fifty(world, services):
    for _ in range(52):
        call(services, "get_google_auth_url")
    entries = logs(world)
    assert len(entries) == redis_client.MCP_LOGS_LIMIT
    assert set(entries[0]) == {
        "timestamp",
        "tool",
        "args_summary",
        "duration_ms",
        "status",
        "error",
    }
    assert entries[0]["status"] == "success"


def test_log_arguments_are_truncated(world, services):
    with pytest.raises(ToolError):
        call(services, "read_document", doc_path="x" * 500)
    assert len(logs(world)[0]["args_summary"]) < 250


INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "t", "version": "1"},
    },
}


@pytest.mark.parametrize(
    ("token", "host", "header", "status"),
    [
        ("", "127.0.0.1:8000", None, 200),
        ("s3cret", "127.0.0.1:8000", None, 401),
        ("s3cret", "127.0.0.1:8000", "Bearer wrong", 401),
        ("s3cret", "localhost:8000", "Bearer s3cret", 200),
        ("", "evil.example:8000", None, 421),
    ],
)
def test_http_endpoint(world, services, token, host, header, status):
    world.config.security.mcp_bearer_token = token
    headers = {"Accept": "application/json, text/event-stream", "Host": host}
    if header:
        headers["Authorization"] = header
    with TestClient(create_app(services)) as client:
        assert client.post("/mcp", json=INITIALIZE, headers=headers).status_code == status
