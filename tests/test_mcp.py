import asyncio
import base64
import email
import json
from types import SimpleNamespace

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from google.auth.exceptions import RefreshError
from starlette.testclient import TestClient

from lisa.common import redis_client
from lisa.common.google_auth import GoogleLoginRequired
from lisa.ingestion import worker
from lisa.mcp_server.__main__ import create_app
from lisa.mcp_server.server import create_server
from lisa.mcp_server.services import Services

LOGIN_URL = "http://127.0.0.1:8080/auth/google"
TOOLS = {
    "search_vector",
    "search_fulltext",
    "read_document",
    "query_graph",
    "get_ontology",
    "gmail_search",
    "gmail_read",
    "gmail_create_draft",
    "contacts_search",
    "calendar_list_events",
    "calendar_create_event",
    "calendar_update_event",
    "get_google_auth_url",
    "ingestion_check_new",
    "ingestion_trigger",
    "ingestion_status",
    "ingestion_logs",
}


def b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


class FakeGoogle:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.responses: dict[tuple[str, str], dict] = {}
        self.status = 200

    def request(self, method, url, timeout=None, **kwargs):
        self.calls.append((method, url, kwargs))
        body = self.responses.get((method, url.split("/")[-1]), {})
        return SimpleNamespace(status_code=self.status, text=json.dumps(body), json=lambda: body)


@pytest.fixture
def google() -> FakeGoogle:
    return FakeGoogle()


@pytest.fixture
def services(world, google) -> Services:
    api = TestClient(worker.create_app(world.services))
    return Services(
        load_config=lambda: world.config,
        redis=lambda _: world.redis,
        neo4j=lambda _: world.neo4j,
        gemini=lambda _: world.gemini,
        google=lambda _: google,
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
    (world.markdown / "dir" / "a.md").write_text("# A")
    assert call(services, "read_document", doc_path="dir/a.md") == "# A"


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


def test_gmail(services, google):
    message = {
        "id": "m1",
        "threadId": "t1",
        "payload": {
            "headers": [
                {"name": "Subject", "value": "Hi"},
                {"name": "Message-ID", "value": "<1@x>"},
            ],
            "parts": [
                {"mimeType": "text/html", "body": {"data": b64("<p>Hello <b>you</b></p>")}},
                {"filename": "a.pdf", "body": {"attachmentId": "z"}},
            ],
        },
    }
    google.responses = {
        ("GET", "messages"): {"messages": [{"id": "m1"}]},
        ("GET", "m1"): message,
        ("POST", "drafts"): {"id": "d1", "message": {"id": "m2"}},
    }
    assert call(services, "gmail_search", query="hi")[0]["subject"] == "Hi"
    read = call(services, "gmail_read", message_id="m1")
    assert read["body"] == "Hello you" and read["attachments"] == ["a.pdf"]

    created = call(
        services,
        "gmail_create_draft",
        to="a@b.c",
        subject="Re: Hi",
        body="Thanks",
        reply_to_message_id="m1",
    )
    assert created["draft_id"] == "d1"
    method, url, kwargs = google.calls[-1]
    assert (method, url.split("/")[-1]) == ("POST", "drafts")
    sent = kwargs["json"]["message"]
    assert sent["threadId"] == "t1"
    parsed = email.message_from_bytes(base64.urlsafe_b64decode(sent["raw"]))
    assert parsed["In-Reply-To"] == "<1@x>" and parsed["To"] == "a@b.c"
    assert not any("send" in url for _, url, _ in google.calls)


def test_contacts_and_calendar(services, google):
    google.responses = {
        ("GET", "people:searchContacts"): {
            "results": [{"person": {"names": [{"displayName": "Jane"}]}}]
        },
        ("GET", "events"): {"items": [{"id": "e", "attendees": [{"email": "a@b.c"}]}]},
        ("POST", "events"): {"id": "e1"},
        ("PATCH", "e1"): {"id": "e1"},
    }
    assert call(services, "contacts_search", query="jane")[0]["names"] == ["Jane"]
    events = call(services, "calendar_list_events", time_min="2024-01-01", time_max="2024-02-01")
    assert events == [{"id": "e", "attendees": ["a@b.c"]}]
    assert google.calls[-1][2]["params"]["timeMin"] == "2024-01-01T00:00:00Z"

    call(services, "calendar_create_event", summary="s", start="2024-01-01", end="2024-01-02")
    assert google.calls[-1][2]["json"]["start"] == {"date": "2024-01-01", "dateTime": None}
    call(services, "calendar_update_event", event_id="e1", start="2024-01-01T10:00:00+01:00")
    assert google.calls[-1][2]["json"] == {
        "start": {"dateTime": "2024-01-01T10:00:00+01:00", "date": None}
    }
    with pytest.raises(ToolError, match="Nothing to update"):
        call(services, "calendar_update_event", event_id="e1")


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("gmail_search", {"query": "x"}),
        ("gmail_read", {"message_id": "x"}),
        ("gmail_create_draft", {"to": "a@b.c", "subject": "s", "body": "b"}),
        ("contacts_search", {"query": "x"}),
        ("calendar_list_events", {"time_min": "2024-01-01", "time_max": "2024-01-02"}),
        ("calendar_create_event", {"summary": "s", "start": "2024-01-01", "end": "2024-01-02"}),
        ("calendar_update_event", {"event_id": "e", "summary": "s"}),
    ],
)
def test_missing_login_gives_the_link(world, services, google, tool, arguments):
    def missing(config):
        raise GoogleLoginRequired("Not logged in to Google.", LOGIN_URL)

    services.google = missing
    with pytest.raises(ToolError, match=LOGIN_URL):
        call(services, tool, **arguments)
    assert logs(world)[0]["status"] == "error" and LOGIN_URL in logs(world)[0]["error"]
    status = call(services, "get_google_auth_url")
    assert status["url"] == LOGIN_URL and status["authenticated"] is False
    assert LOGIN_URL in call(services, "ingestion_trigger")["warning"]


def test_revoked_token_gives_the_link(services, google):
    google.status = 401
    with pytest.raises(ToolError, match=LOGIN_URL):
        call(services, "gmail_search", query="x")


def test_failed_refresh_during_a_request_gives_the_link(services, google):
    def revoked(*args, **kwargs):
        raise RefreshError("invalid_grant")

    google.request = revoked
    with pytest.raises(ToolError, match=LOGIN_URL):
        call(services, "gmail_search", query="x")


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
