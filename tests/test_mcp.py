import asyncio
import base64
import email
import hashlib
import io
import json
import time
from email import policy
from types import SimpleNamespace

import pytest
from conftest import git
from fastmcp import Client
from fastmcp.exceptions import ToolError
from google.auth.exceptions import RefreshError
from openpyxl import Workbook
from starlette.testclient import TestClient

from lisa.common import redis_client
from lisa.common.config import Config
from lisa.common.gemini import Gemini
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
    "gmail_search",
    "gmail_read",
    "gmail_read_attachment",
    "gmail_get_attachment",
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


def create_draft_with_attachments(services, attachments):
    return call(
        services,
        "gmail_create_draft",
        to="a@b.c",
        subject="Hi",
        body="Hello",
        attachments=attachments,
    )


@pytest.mark.parametrize("count", [0, 1, 4])
def test_gmail_create_draft_with_attachments(services, google, count):
    google.responses[("POST", "drafts")] = {"id": "d1"}
    files = [
        ("rapport é.pdf", b"%PDF-\xff\xfb", "application/pdf; ignored=1", "application/pdf"),
        ("note.txt", b"", None, "text/plain"),
        ("data", b"\x00", None, "application/octet-stream"),
        ("invalid.txt", b"data", "text/invalid/type", "application/octet-stream"),
    ][:count]
    attachments = [
        {
            "filename": filename,
            "content_base64": "\n ".join(base64.b64encode(raw).decode()),
            **({"mime_type": mime_type} if mime_type is not None else {}),
        }
        for filename, raw, mime_type, _ in files
    ]
    assert create_draft_with_attachments(services, attachments)["draft_id"] == "d1"
    method, url, kwargs = google.calls[-1]
    assert (method, url.split("/")[-1]) == ("POST", "drafts")
    parsed = email.message_from_bytes(
        base64.urlsafe_b64decode(kwargs["json"]["message"]["raw"]), policy=policy.default
    )
    assert parsed.is_multipart() == bool(count)
    assert parsed.get_body().get_content() == "Hello\n"
    assert [
        (part.get_filename(), part.get_payload(decode=True), part.get_content_type())
        for part in parsed.iter_attachments()
    ] == [(filename, raw, expected_type) for filename, raw, _, expected_type in files]


@pytest.mark.parametrize(
    "filename, content_base64, error",
    [("  ", "", "filename must not be empty"), ("file.pdf", "not!base64", "Invalid base64")],
)
def test_gmail_create_draft_rejects_invalid_attachment(
    services, google, filename, content_base64, error
):
    with pytest.raises(ToolError, match=error):
        create_draft_with_attachments(
            services, [{"filename": filename, "content_base64": content_base64}]
        )
    assert google.calls == []


def test_gmail_create_draft_rejects_oversized_total(services, google):
    content = base64.b64encode(b"x" * (8 * 1024 * 1024)).decode()
    attachments = [
        {"filename": name, "content_base64": content} for name in ("one.bin", "two.bin")
    ]
    with pytest.raises(ToolError, match="Total Gmail draft attachment size exceeds the 15 MiB"):
        create_draft_with_attachments(services, attachments)
    assert google.calls == []


def gmail_part(part_id, filename, mime_type, **body):
    return {"partId": part_id, "filename": filename, "mimeType": mime_type, "body": body}


def gmail_message(google, *attachments):
    google.responses[("GET", "m1")] = {
        "id": "m1",
        "payload": {
            "parts": [
                gmail_part("0", "", "text/plain", data=b64("Message body")),
                {"partId": "1", "mimeType": "multipart/mixed", "parts": list(attachments)},
            ],
        },
    }


def read_attachment(services, part_id="1.0"):
    return call(services, "gmail_read_attachment", message_id="m1", part_id=part_id)


@pytest.mark.parametrize(
    "source, raw", [("inline", b"\xfb\xff"), ("inline", b""), ("remote", b"\xfb\xff")]
)
def test_gmail_get_attachment_returns_original_bytes(services, google, source, raw):
    data = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    if source == "remote":
        body = {"attachmentId": "a/b"}
        google.responses[("GET", "a%2Fb")] = {"data": data}
    else:
        body = {"data": data}
    gmail_message(google, gmail_part("1.0", "note.pdf", "application/pdf", **body))
    assert call(services, "gmail_get_attachment", message_id="m1", part_id="1.0") == {
        "part_id": "1.0",
        "filename": "note.pdf",
        "mime_type": "application/pdf",
        "size": len(raw),
        "content_base64": base64.b64encode(raw).decode(),
    }
    assert [url.split("/")[-1] for _, url, _ in google.calls] == (
        ["m1", "a%2Fb"] if source == "remote" else ["m1"]
    )


@pytest.mark.parametrize("part_id", ["missing", "0"])
def test_gmail_get_attachment_rejects_missing_part(services, google, part_id):
    gmail_message(google)
    with pytest.raises(ToolError, match="No Gmail attachment with part_id"):
        call(services, "gmail_get_attachment", message_id="m1", part_id=part_id)


def test_gmail_get_attachment_rejects_oversized_part(services, google):
    gmail_message(
        google,
        gmail_part(
            "1.0", "large.pdf", "application/pdf", size=15 * 1024 * 1024 + 1, attachmentId="a1"
        ),
    )
    with pytest.raises(ToolError, match="exceeds the 15 MiB size limit"):
        call(services, "gmail_get_attachment", message_id="m1", part_id="1.0")
    assert len(google.calls) == 1


def test_gmail_attachment_details(services, google):
    gmail_message(
        google,
        gmail_part("1.0", "duplicate.txt", "text/plain", size=5, data=b64("first")),
        gmail_part("1.1", "duplicate.txt", "text/plain", size=6, data=b64("second")),
    )
    read = call(services, "gmail_read", message_id="m1")
    assert read["body"] == "Message body"
    assert read["attachments"] == ["duplicate.txt", "duplicate.txt"]
    assert read["attachment_details"] == [
        {"part_id": "1.0", "filename": "duplicate.txt", "mime_type": "text/plain", "size": 5},
        {"part_id": "1.1", "filename": "duplicate.txt", "mime_type": "text/plain", "size": 6},
    ]
    assert read_attachment(services, "1.1")["text"] == "second"


@pytest.mark.parametrize("data, text", [(b"caf\xc3\xa9\xff", "café�"), (b"", "")])
def test_gmail_read_inline_attachment(services, google, data, text):
    part = gmail_part(
        "1.0", "note.txt", "text/plain", data=base64.urlsafe_b64encode(data).decode()
    )
    gmail_message(google, part)
    assert read_attachment(services) == {
        "part_id": "1.0",
        "filename": "note.txt",
        "mime_type": "text/plain",
        "size": len(data),
        "text": text,
        "truncated": False,
    }
    assert google.calls == [
        (
            "GET",
            "https://gmail.googleapis.com/gmail/v1/users/me/messages/m1",
            {"params": {"format": "full"}},
        )
    ]


def test_gmail_fetch_attachment(services, google):
    gmail_message(
        google, gmail_part("1.0", "file.json", "application/json", size=7, attachmentId="a/b")
    )
    google.responses[("GET", "a%2Fb")] = {"size": 7, "data": b64('{"x":1}')}
    assert read_attachment(services)["text"] == '{"x":1}'
    assert google.calls[-1] == (
        "GET",
        "https://gmail.googleapis.com/gmail/v1/users/me/messages/m1/attachments/a%2Fb",
        {},
    )


def test_gmail_read_html_attachment(services, google):
    html = "<p>Hello <b>you</b></p><script>hidden</script><style>also hidden</style>"
    gmail_message(google, gmail_part("1.0", "note.html", "text/html", data=b64(html)))
    assert read_attachment(services)["text"] == "Hello you"


@pytest.mark.parametrize(
    "filename, mime_type",
    [
        ("report.XLSX", "application/octet-stream"),
        ("report", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    ],
)
def test_gmail_read_xlsx_attachment(services, google, filename, mime_type):
    workbook = Workbook()
    workbook.active.append(["Name", "Value"])
    workbook.active.append(["Example", 42])
    buffer = io.BytesIO()
    workbook.save(buffer)
    data = base64.urlsafe_b64encode(buffer.getvalue()).decode()
    gmail_message(google, gmail_part("1.0", filename, mime_type, data=data))
    assert "| Example | 42 |" in read_attachment(services)["text"]


@pytest.mark.parametrize(
    "filename, mime_type, suffix",
    [("document", "application/pdf", ".pdf"), ("image.png", "image/png", ".png")],
)
def test_gmail_read_gemini_attachment(services, google, filename, mime_type, suffix):
    def ocr(data, extension):
        assert data == b"file bytes"
        assert extension == suffix
        return "# Converted"

    services.gemini = lambda _: SimpleNamespace(ocr=ocr)
    gmail_message(google, gmail_part("1.0", filename, mime_type, data=b64("file bytes")))
    assert read_attachment(services)["text"] == "# Converted"


def test_gmail_read_attachment_without_gemini_key(services, google):
    services.gemini = lambda _: Gemini(Config())
    gmail_message(google, gmail_part("1.0", "note.pdf", "application/pdf", data=b64("pdf")))
    with pytest.raises(ToolError, match="No Gemini API key"):
        read_attachment(services)


def test_gmail_read_unsupported_attachment(services, google):
    mime_type = "application/zip"
    gmail_message(google, gmail_part("1.0", "file.zip", mime_type, data=b64("zip")))
    assert read_attachment(services) == {
        "part_id": "1.0",
        "filename": "file.zip",
        "mime_type": mime_type,
        "size": 3,
        "message": "Unsupported Gmail attachment format.",
    }


@pytest.mark.parametrize("part_id", ["missing", "0"])
def test_gmail_read_missing_attachment(services, google, part_id):
    gmail_message(google)
    assert call(services, "gmail_read", message_id="m1")["attachment_details"] == []
    with pytest.raises(ToolError, match="No Gmail attachment with part_id"):
        read_attachment(services, part_id)


@pytest.mark.parametrize(
    "body, error",
    [
        ({}, "did not return attachment data"),
        ({"data": "!"}, "returned invalid attachment data"),
    ],
)
def test_gmail_read_invalid_attachment_data(services, google, body, error):
    gmail_message(google, gmail_part("1.0", "note.txt", "text/plain", **body))
    with pytest.raises(ToolError, match=error):
        read_attachment(services)


def test_gmail_rejects_oversized_attachment_before_download(services, google):
    gmail_message(
        google,
        gmail_part("1.0", "large.txt", "text/plain", size=15 * 1024 * 1024 + 1, attachmentId="a1"),
    )
    with pytest.raises(ToolError, match="exceeds the 15 MiB size limit"):
        read_attachment(services)
    assert len(google.calls) == 1


def test_gmail_rejects_oversized_decoded_attachment(services, google):
    gmail_message(google, gmail_part("1.0", "large.txt", "text/plain", attachmentId="a1"))
    google.responses[("GET", "a1")] = {"data": b64("x" * (15 * 1024 * 1024 + 1))}
    with pytest.raises(ToolError, match="exceeds the 15 MiB size limit"):
        read_attachment(services)
    assert google.calls[-1][1].endswith("/messages/m1/attachments/a1")


def test_gmail_truncates_attachment_text(services, google):
    text = "é" * 100_001
    gmail_message(google, gmail_part("1.0", "long.txt", "text/plain", data=b64(text)))
    result = read_attachment(services)
    assert result["text"] == text[:100_000]
    assert result["truncated"] is True
    assert result["size"] == 200_002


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
        ("gmail_read_attachment", {"message_id": "x", "part_id": "1"}),
        ("gmail_get_attachment", {"message_id": "x", "part_id": "1"}),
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
