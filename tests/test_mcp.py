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
from requests import Response
from starlette.testclient import TestClient

from lisa.common import redis_client
from lisa.common.config import Config, MCPClientConfig
from lisa.common.gemini import Gemini, GeminiError
from lisa.common.google_auth import GoogleLoginRequired
from lisa.ingestion import pipeline, runs, worker
from lisa.ingestion.drive import API as DRIVE_API
from lisa.ingestion.drive import MIME_DOC, MIME_FOLDER, MIME_SHEET, MIME_SLIDES
from lisa.ingestion.export import MIME_XLSX
from lisa.mcp_server import drive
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
    "drive_list_files",
    "drive_get_file",
    "drive_read_file",
    "drive_create_folder",
    "drive_create_file",
    "drive_update_file",
    "drive_delete_file",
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
        self.responses: dict[tuple[str, ...], dict | bytes] = {}
        self.status = 200

    def request(self, method, url, timeout=None, **kwargs):
        self.calls.append((method, url, kwargs))
        key = (method, url.split("/")[-1])
        params = kwargs.get("params", {})
        selector = params.get("pageToken") or params.get("alt")
        body = self.responses.get((*key, selector), self.responses.get(key, {}))
        response = Response()
        response.status_code = self.status
        response._content = body if isinstance(body, bytes) else json.dumps(body).encode()
        response._content_consumed = True
        return response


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
    assert "a.md" not in json.dumps(
        next(item for item in logs(world) if item["tool"] == "update_document")
    )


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


def drive_item(mime_type="text/plain", **fields):
    return {"id": "f1", "name": "Example", "mimeType": mime_type, **fields}


@pytest.mark.parametrize(("configured", "root"), [("lisa", "lisa"), ("", "root")])
def test_drive_list_empty_default_folder(world, services, google, configured, root):
    world.config.google.drive_root_folder_id = configured
    assert call(services, "drive_list_files") == []
    method, url, kwargs = google.calls[0]
    assert (method, url) == ("GET", DRIVE_API)
    assert kwargs["params"] == {
        "q": f"trashed = false and '{root}' in parents",
        "pageSize": 50,
        "fields": f"nextPageToken,incompleteSearch,files({drive.FILE_FIELDS})",
        "supportsAllDrives": "true",
        "includeItemsFromAllDrives": "true",
    }


def test_drive_search_paginates_and_caps_results(services, google):
    google.responses = {
        ("GET", "files"): {"files": [drive_item(MIME_FOLDER)], "nextPageToken": "page2"},
        ("GET", "files", "page2"): {
            "files": [drive_item(id="f2", size="12")],
            "nextPageToken": "page3",
        },
    }
    result = call(services, "drive_list_files", max_results=2, query="name = 'A' or name = 'B'")
    assert [item["id"] for item in result] == ["f1", "f2"]
    assert result[0]["is_folder"] is True
    assert result[1]["size"] == 12
    first, second = [kwargs["params"] for _, _, kwargs in google.calls]
    assert first["q"] == "trashed = false and (name = 'A' or name = 'B')"
    assert first["pageSize"] == 2
    assert second == {**first, "pageToken": "page2", "pageSize": 1}


def test_drive_list_escapes_folder_id_and_rejects_incomplete_search(services, google):
    google.responses[("GET", "files")] = {"incompleteSearch": True}
    with pytest.raises(ToolError, match="incomplete search"):
        call(services, "drive_list_files", folder_id="folder'\\name", query="starred = true")
    assert google.calls[0][2]["params"]["q"] == (
        r"trashed = false and 'folder\'\\name' in parents and (starred = true)"
    )


@pytest.mark.parametrize("max_results", [0, 101])
def test_drive_list_validates_result_limit(services, google, max_results):
    with pytest.raises(ToolError, match="max_results"):
        call(services, "drive_list_files", max_results=max_results)
    assert not google.calls


def test_drive_get_file_metadata(services, google):
    google.responses[("GET", "a%2Fb")] = drive_item(
        "text/html",
        id="a/b",
        parents=["folder"],
        size="12",
        modifiedTime="2026-10-28T00:00:00Z",
        webViewLink="https://drive.google.com/open?id=a%2Fb",
        trashed=True,
    )
    assert call(services, "drive_get_file", file_id="a/b") == {
        "id": "a/b",
        "name": "Example",
        "mime_type": "text/html",
        "is_folder": False,
        "parents": ["folder"],
        "size": 12,
        "modified_time": "2026-10-28T00:00:00Z",
        "web_view_link": "https://drive.google.com/open?id=a%2Fb",
        "trashed": True,
    }
    assert google.calls == [("GET", f"{DRIVE_API}/a%2Fb", {"params": drive.METADATA_PARAMS})]


@pytest.mark.parametrize(
    "mime_type", ["text/csv", "text/html", "application/json", "image/svg+xml"]
)
def test_drive_reads_utf8_as_text(services, google, mime_type):
    google.responses[("GET", "f1")] = drive_item(mime_type)
    google.responses[("GET", "f1", "media")] = "café".encode()
    result = call(services, "drive_read_file", file_id="f1")
    assert result["text"] == "café" and result["truncated"] is False
    assert google.calls[-1] == (
        "GET",
        f"{DRIVE_API}/f1",
        {"params": {"alt": "media", **drive.ALL_DRIVES}, "stream": True},
    )


@pytest.mark.parametrize(("payload", "raw"), [(b"", False), (b"", True), (b"\x00\xff", True)])
def test_drive_reads_empty_or_raw_files(services, google, payload, raw):
    google.responses[("GET", "f1")] = drive_item(size=str(len(payload)))
    google.responses[("GET", "f1", "media")] = payload
    result = call(services, "drive_read_file", file_id="f1", raw=raw)
    if raw:
        assert base64.b64decode(result["content_base64"]) == payload
    else:
        assert result["text"] == "" and result["truncated"] is False


def test_drive_truncates_text(services, google, monkeypatch):
    monkeypatch.setattr(drive, "MAX_ATTACHMENT_TEXT", 4)
    google.responses[("GET", "f1")] = drive_item()
    google.responses[("GET", "f1", "media")] = b"abcdef"
    result = call(services, "drive_read_file", file_id="f1")
    assert result["text"] == "abcd" and result["truncated"] is True


@pytest.mark.parametrize("mime_type", [MIME_DOC, MIME_SHEET, MIME_SLIDES])
def test_drive_exports_native_files(services, google, mime_type):
    google.responses[("GET", "f1")] = drive_item(mime_type)
    payload = b"Native text"
    export_type = "text/plain"
    if mime_type == MIME_SHEET:
        workbook = Workbook()
        workbook.active.append(["Name", "Count"])
        workbook.active.append(["Example", 42])
        buffer = io.BytesIO()
        workbook.save(buffer)
        payload = buffer.getvalue()
        export_type = MIME_XLSX
    google.responses[("GET", "export")] = payload
    result = call(services, "drive_read_file", file_id="f1")
    assert ("| Example | 42 |" if mime_type == MIME_SHEET else "Native text") in result["text"]
    assert google.calls[-1] == (
        "GET",
        f"{DRIVE_API}/f1/export",
        {"params": {"mimeType": export_type}, "stream": True},
    )


@pytest.mark.parametrize(
    ("mime_type", "raw", "error"),
    [(MIME_FOLDER, False, "no file content"), (MIME_DOC, True, "cannot be downloaded raw")],
)
def test_drive_rejects_read_when_no_media_is_available(services, google, mime_type, raw, error):
    google.responses[("GET", "f1")] = drive_item(mime_type)
    with pytest.raises(ToolError, match=error):
        call(services, "drive_read_file", file_id="f1", raw=raw)
    assert len(google.calls) == 1


@pytest.mark.parametrize("mime_type", ["application/zip", "application/vnd.google-apps.form"])
def test_drive_skips_unsupported_media(services, google, mime_type):
    google.responses[("GET", "f1")] = drive_item(mime_type)
    result = call(services, "drive_read_file", file_id="f1")
    assert ("raw=True" if mime_type == "application/zip" else "cannot be exported") in result[
        "message"
    ]
    assert len(google.calls) == 1


@pytest.mark.parametrize("size", ["4", None])
def test_drive_limits_download_size_before_or_during_transfer(services, google, monkeypatch, size):
    monkeypatch.setattr(drive, "MAX_ATTACHMENT_BYTES", 3)
    google.responses[("GET", "f1")] = drive_item(size=size)
    google.responses[("GET", "f1", "media")] = b"abcd"
    with pytest.raises(ToolError, match="size limit"):
        call(services, "drive_read_file", file_id="f1", raw=True)
    assert len(google.calls) == (2 if size is None else 1)


@pytest.mark.parametrize(
    ("mime_type", "suffix"), [("application/pdf", ".pdf"), ("image/png", ".png")]
)
def test_drive_reads_pdf_and_image_with_gemini(services, google, mime_type, suffix):
    def ocr(raw, extension):
        assert (raw, extension) == (b"scan", suffix)
        return "Converted"

    services.gemini = lambda _: SimpleNamespace(ocr=ocr)
    google.responses[("GET", "f1")] = drive_item(mime_type)
    google.responses[("GET", "f1", "media")] = b"scan"
    assert call(services, "drive_read_file", file_id="f1")["text"] == "Converted"


def test_drive_reports_ocr_failure(services, google):
    def ocr(raw, suffix):
        raise GeminiError("Gemini unavailable")

    services.gemini = lambda _: SimpleNamespace(ocr=ocr)
    google.responses[("GET", "f1")] = drive_item("application/pdf")
    google.responses[("GET", "f1", "media")] = b"scan"
    with pytest.raises(ToolError, match="Gemini unavailable"):
        call(services, "drive_read_file", file_id="f1")


@pytest.mark.parametrize(
    ("configured", "explicit", "parents"),
    [("lisa", None, ["lisa"]), ("lisa", "other", ["other"]), ("", None, None)],
)
def test_drive_creates_folder(world, services, google, configured, explicit, parents):
    world.config.google.drive_root_folder_id = configured
    google.responses[("POST", "files")] = drive_item(MIME_FOLDER, name="New", parents=parents or [])
    result = call(services, "drive_create_folder", name="New", parent_id=explicit)
    assert result["is_folder"] and result["parents"] == (parents or [])
    method, url, kwargs = google.calls[0]
    assert (method, url) == ("POST", DRIVE_API)
    assert kwargs["params"] == drive.METADATA_PARAMS
    assert kwargs["json"] == {
        "name": "New",
        "mimeType": MIME_FOLDER,
        **({"parents": parents} if parents else {}),
    }


def multipart_payload(kwargs):
    content_type = kwargs["headers"]["Content-Type"]
    message = email.message_from_bytes(
        f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode() + kwargs["data"],
        policy=policy.default,
    )
    assert message.get_content_type() == "multipart/related"
    metadata, media = list(message.iter_parts())
    assert metadata.get_content_type() == "application/json"
    return json.loads(metadata.get_payload(decode=True)), media


@pytest.mark.parametrize(
    ("name", "inputs", "mime_type", "data", "parent_id", "configured"),
    [
        ("Example.html", {"content": "café"}, "text/html", "café".encode(), None, "lisa"),
        ("Example", {"content_base64": "AP8="}, "application/octet-stream", b"\x00\xff", "p", ""),
        ("Example", {"content": ""}, "text/plain", b"", None, ""),
        ("Example", {"content_base64": "", "mime_type": "image/png"}, "image/png", b"", None, ""),
    ],
)
def test_drive_creates_file(
    world, services, google, name, inputs, mime_type, data, parent_id, configured
):
    world.config.google.drive_root_folder_id = configured
    google.responses[("POST", "files")] = drive_item(mime_type, name=name)
    result = call(services, "drive_create_file", name=name, parent_id=parent_id, **inputs)
    assert (result["name"], result["mime_type"]) == (name, mime_type)
    method, url, kwargs = google.calls[0]
    assert (method, url) == ("POST", drive.UPLOAD)
    assert kwargs["params"] == {**drive.METADATA_PARAMS, "uploadType": "multipart"}
    metadata, media = multipart_payload(kwargs)
    parent = parent_id or configured
    assert metadata == {
        "name": name,
        "mimeType": mime_type,
        **({"parents": [parent]} if parent else {}),
    }
    assert media.get_content_type() == mime_type
    assert media.get_payload(decode=True) == data
    assert "content" not in json.dumps(logs(world)[0])
    assert name not in json.dumps(logs(world)[0])


@pytest.mark.parametrize(
    ("tool", "params", "inputs", "error"),
    [
        ("drive_create_file", {"name": "New"}, {}, "exactly one"),
        (
            "drive_create_file",
            {"name": "New"},
            {"content": "", "content_base64": ""},
            "exactly one",
        ),
        ("drive_create_file", {"name": "New"}, {"content_base64": "!!!="}, "standard base64"),
        ("drive_create_file", {"name": "New"}, {"content_base64": "YWJjZA=="}, "size limit"),
        ("drive_update_file", {"file_id": "f1"}, {}, "at least one"),
        (
            "drive_update_file",
            {"file_id": "f1"},
            {"content": "", "content_base64": ""},
            "at most one",
        ),
        ("drive_update_file", {"file_id": "f1"}, {"content": "éé"}, "size limit"),
    ],
)
def test_drive_rejects_invalid_write_input(
    world,
    services,
    google,
    monkeypatch,
    tool,
    params,
    inputs,
    error,
):
    monkeypatch.setattr(drive, "MAX_ATTACHMENT_BYTES", 3)
    with pytest.raises(ToolError, match=error):
        call(services, tool, **params, **inputs)
    assert not google.calls
    assert "content" not in json.dumps(logs(world)[0])


def test_drive_rejects_invalid_upload_mime_type(services, google):
    with pytest.raises(ToolError, match="mime_type must be a media type"):
        call(services, "drive_create_file", name="New", content="", mime_type="text/plain\r\nx: y")
    assert not google.calls


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("drive_create_file", {"name": "New", "content": ["synthetic-private-text"]}),
        ("drive_update_file", {"file_id": "f1", "content_base64": ["synthetic-private-text"]}),
    ],
)
def test_drive_upload_content_is_not_logged_on_validation_error(world, services, tool, arguments):
    with pytest.raises(ToolError):
        call(services, tool, **arguments)
    entry = logs(world)[0]
    assert entry["status"] == "error"
    assert "synthetic-private-text" not in json.dumps(entry)
    assert "synthetic-private-text" not in entry["error"]


def test_drive_updates_folder_name_and_parent(services, google):
    google.responses = {
        ("GET", "f1"): drive_item(MIME_FOLDER, parents=["old"]),
        ("PATCH", "f1"): drive_item(MIME_FOLDER, name="Renamed", parents=["new"]),
    }
    file = call(
        services, "drive_update_file", file_id="f1", name="Renamed", move_to_parent_id="new"
    )
    assert file["name"] == "Renamed" and file["parents"] == ["new"]
    assert google.calls == [
        ("GET", f"{DRIVE_API}/f1", {"params": drive.METADATA_PARAMS}),
        (
            "PATCH",
            f"{DRIVE_API}/f1",
            {
                "params": {**drive.METADATA_PARAMS, "addParents": "new", "removeParents": "old"},
                "json": {"name": "Renamed"},
            },
        ),
    ]


def test_drive_same_parent_does_not_patch(services, google):
    google.responses[("GET", "f1")] = drive_item(parents=["existing"])
    file = call(services, "drive_update_file", file_id="f1", move_to_parent_id="existing")
    assert file["parents"] == ["existing"]
    assert len(google.calls) == 1


@pytest.mark.parametrize("replace_mime", [None, "application/xml"])
def test_drive_updates_content_and_moves_file(world, services, google, replace_mime):
    google.responses = {
        ("GET", "f1"): drive_item("application/json"),
        ("PATCH", "f1"): drive_item(replace_mime or "application/json", parents=["new"]),
    }
    file = call(
        services,
        "drive_update_file",
        file_id="f1",
        content_base64="e30=",
        mime_type=replace_mime,
        move_to_parent_id="new",
    )
    assert file["parents"] == ["new"]
    method, url, kwargs = google.calls[-1]
    assert (method, url) == ("PATCH", f"{drive.UPLOAD}/f1")
    assert kwargs["params"] == {
        **drive.METADATA_PARAMS,
        "uploadType": "multipart",
        "addParents": "new",
    }
    metadata, media = multipart_payload(kwargs)
    assert metadata == ({"mimeType": replace_mime} if replace_mime else {})
    assert media.get_content_type() == (replace_mime or "application/json")
    assert media.get_payload(decode=True) == b"{}"
    assert "content" not in json.dumps(logs(world)[0])


def test_drive_rejects_replacing_folder_content(services, google):
    google.responses[("GET", "f1")] = drive_item(MIME_FOLDER)
    with pytest.raises(ToolError, match="no file content"):
        call(services, "drive_update_file", file_id="f1", content="")
    assert len(google.calls) == 1


def test_drive_deletes_to_trash_by_default(services, google):
    google.responses[("PATCH", "f1")] = drive_item(MIME_FOLDER, trashed=True)
    assert call(services, "drive_delete_file", file_id="f1")["trashed"] is True
    assert google.calls == [
        ("PATCH", f"{DRIVE_API}/f1", {"params": drive.METADATA_PARAMS, "json": {"trashed": True}})
    ]


def test_drive_permanently_deletes_without_json_response(services, google):
    google.status = 204
    google.responses[("DELETE", "f1")] = b""
    assert call(services, "drive_delete_file", file_id="f1", permanent=True) == {
        "id": "f1",
        "deleted": True,
    }
    assert google.calls == [("DELETE", f"{DRIVE_API}/f1", {"params": drive.ALL_DRIVES})]


@pytest.mark.parametrize(
    ("status", "body", "message"),
    [
        (401, {}, LOGIN_URL),
        (403, {"message": "Request had insufficient authentication scopes."}, LOGIN_URL),
        (403, {"reason": "insufficientFilePermissions"}, "Google API 403"),
        (404, {"message": "File not found"}, "Google API 404.*File not found"),
    ],
)
def test_drive_surfaces_auth_and_api_failures(services, google, status, body, message):
    google.status = status
    google.responses[("DELETE", "f1")] = body
    with pytest.raises(ToolError, match=message):
        call(services, "drive_delete_file", file_id="f1", permanent=True)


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
        ("drive_list_files", {}),
        ("drive_get_file", {"file_id": "f1"}),
        ("drive_read_file", {"file_id": "f1"}),
        ("drive_create_folder", {"name": "New"}),
        ("drive_create_file", {"name": "New", "content": ""}),
        ("drive_update_file", {"file_id": "f1", "name": "New"}),
        ("drive_delete_file", {"file_id": "f1"}),
    ],
)
def test_missing_login_gives_the_link(world, services, google, tool, arguments):
    def missing(config):
        raise GoogleLoginRequired("Not logged in to Google.", LOGIN_URL)

    services.google = missing
    with pytest.raises(ToolError, match=LOGIN_URL):
        call(services, tool, **arguments)
    assert logs(world)[0]["status"] == "error" and LOGIN_URL not in logs(world)[0]["error"]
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
        "client_id",
        "authenticated",
        "duration_ms",
        "status",
        "error",
    }
    assert entries[0]["status"] == "success"
    assert not entries[0]["authenticated"]
    assert not world.redis.exists(redis_client.MCP_ACTIVITY_KEY)


def test_log_does_not_retain_arguments_or_error_details(world, services):
    with pytest.raises(ToolError):
        call(services, "read_document", doc_path="x" * 500)
    assert "x" * 20 not in json.dumps(logs(world)[0])
    assert logs(world)[0]["error"] == "Tool execution failed"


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


def mcp_http_call(client, token, tool, **arguments):
    response = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
        headers={
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {token}",
        },
    )
    assert response.status_code == 200, response.text
    if response.headers["content-type"].startswith("text/event-stream"):
        return json.loads(next(line[6:] for line in response.text.splitlines()
                               if line.startswith("data: ")))["result"]
    return response.json()["result"]


def test_named_mcp_clients_authenticate_and_enforce_tool_policy(world, services, google):
    google.responses["POST", "files"] = {
        "id": "folder-id", "name": "private name", "mimeType": MIME_FOLDER,
    }
    world.config.security.mcp_bearer_token = "unused-legacy-token"
    world.config.mcp_clients = {
        "reader": MCPClientConfig("reader-token"),
        "editor": MCPClientConfig("editor-token", ["drive_create_folder"]),
        "paused": MCPClientConfig("paused-token", []),
    }
    with TestClient(create_app(services), base_url="http://localhost") as client:
        assert client.get("/health").json() == {"status": "ok"}
        headers = {"Accept": "application/json, text/event-stream"}
        for token in (None, "wrong-token", "unused-legacy-token"):
            credentials = {"Authorization": f"Bearer {token}"} if token else {}
            response = client.post("/mcp", json=INITIALIZE, headers=headers | credentials)
            assert response.status_code == 401

        assert not world.redis.exists(redis_client.MCP_ACTIVITY_KEY)
        assert not mcp_http_call(client, "reader-token", "ingestion_status").get("isError")
        assert world.redis.get(redis_client.MCP_ACTIVITY_KEY)
        world.redis.delete(redis_client.MCP_ACTIVITY_KEY)
        for tool in {
            "drive_create_file", "drive_create_folder", "drive_update_file", "drive_delete_file",
            "gmail_create_draft", "calendar_create_event", "calendar_update_event", "query_graph",
            "update_document", "ingestion_trigger",
        }:
            denied = mcp_http_call(client, "reader-token", tool)
            assert denied["isError"] and "not allowed" in denied["content"][0]["text"]
        assert mcp_http_call(client, "paused-token", "ingestion_status")["isError"]
        assert mcp_http_call(client, "editor-token", "ingestion_status")["isError"]
        assert not world.redis.exists(redis_client.MCP_ACTIVITY_KEY)
        assert not google.calls

        result = mcp_http_call(client, "editor-token", "drive_create_folder", name="private name")
        assert not result.get("isError")
        assert len(google.calls) == 1

    entry = logs(world)[0]
    assert entry["client_id"] == "editor" and entry["tool"] == "drive_create_folder"
    assert entry["authenticated"]
    assert "private name" not in json.dumps(entry)


def test_named_document_update_passes_authorized_identity_to_worker(world, services):
    world.config.mcp_clients = {
        "reader": MCPClientConfig("reader-token"),
        "editor": MCPClientConfig("editor-token", ["update_document"]),
    }
    path = world.markdown / "a.md"
    path.write_text("original")
    git(world.markdown, "add", "a.md")
    git(world.markdown, "commit", "-m", "Track original")
    update = {
        "doc_path": "a.md",
        "expected_sha": hashlib.sha256(b"original").hexdigest(),
        "content": "updated",
    }
    with TestClient(worker.create_app(world.services)) as api:
        response = api.post("/update-document", json=update,
                            headers={"Authorization": "Bearer reader-token"})
        assert response.status_code == 403

    with TestClient(create_app(services), base_url="http://localhost") as client:
        response = mcp_http_call(client, "editor-token", "update_document", **update)
        assert not response.get("isError"), response
    assert logs(world)[0]["client_id"] == "editor"


@pytest.mark.parametrize(
    ("bind_ip", "host"),
    [
        ("192.0.2.10", "192.0.2.10:18000"),
        ("2001:db8::2", "[2001:db8::2]:18000"),
        ("0.0.0.0", "lisa.example:18000"),
        ("::", "lisa.example:18000"),
    ],
)
def test_network_hosts_keep_mcp_host_and_origin_protection(world, services, bind_ip, host):
    world.config.network.bind_ip = bind_ip
    world.config.urls.web_ui_url = "https://lisa.example"
    headers = {"Accept": "application/json, text/event-stream", "Host": host}
    with TestClient(create_app(services)) as client:
        assert client.post("/mcp", json=INITIALIZE, headers=headers).status_code == 200
        bad_origin = {**headers, "Origin": "https://evil.example"}
        assert client.post("/mcp", json=INITIALIZE, headers=bad_origin).status_code == 403
        bad_host = {**headers, "Host": "evil.example:18000"}
        assert client.post("/mcp", json=INITIALIZE, headers=bad_host).status_code == 421


def test_environment_bind_override_is_allowed(world, services, monkeypatch):
    monkeypatch.setenv("LISA_BIND_IP", "[2001:db8::5]")
    headers = {"Accept": "application/json, text/event-stream", "Host": "[2001:db8::5]:8000"}
    with TestClient(create_app(services)) as client:
        assert client.post("/mcp", json=INITIALIZE, headers=headers).status_code == 200
