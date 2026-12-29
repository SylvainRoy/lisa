"""Gmail, Contacts and Calendar tools over the Google REST APIs."""

import base64
import mimetypes
import re
from collections.abc import Callable, Iterator
from email.message import EmailMessage
from html.parser import HTMLParser
from pathlib import PurePosixPath
from typing import Annotated, Any
from urllib.parse import quote

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from google.auth.exceptions import RefreshError
from pydantic import BaseModel, Field
from requests import Response

from lisa.common.gemini import MIME_TYPES, Gemini, GeminiError
from lisa.common.google_auth import GoogleLoginRequired, login_url
from lisa.ingestion.export import MIME_XLSX, xlsx_to_markdown
from lisa.mcp_server.services import Services

GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
PEOPLE = "https://people.googleapis.com/v1/people:searchContacts"
EVENTS = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
CONTACT_FIELDS = "names,emailAddresses,phoneNumbers,organizations,addresses,birthdays"
MAX_EVENTS = 1000
MAX_ATTACHMENT_BYTES = 15 * 1024 * 1024
MAX_ATTACHMENT_TEXT = 100_000
TEXT_APPLICATION_TYPES = {
    "application/csv",
    "application/javascript",
    "application/json",
    "application/x-ndjson",
    "application/xml",
}
OCR_SUFFIXES = {mime_type: suffix for suffix, mime_type in MIME_TYPES.items()}

_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_MIME_TOKEN_RE = re.compile(r"[\w!#$%&'*+.^\x60|~-]+", re.ASCII)


class DraftAttachment(BaseModel):
    filename: str
    content_base64: str
    mime_type: str | None = None


class Google:
    """One tool call's authorized access to the APIs."""

    def __init__(self, services: Services) -> None:
        self.config = services.load_config()
        self.session = services.google(self.config)

    def response(self, method: str, url: str, **kwargs: Any) -> Response:
        try:
            # The session refreshes the token itself when Google answers 401.
            response = self.session.request(method, url, timeout=60, **kwargs)
        except RefreshError as exc:
            raise GoogleLoginRequired(
                f"Google refused to refresh the token ({exc}).", login_url(self.config)
            ) from exc
        if response.status_code >= 300:
            with response:
                if response.status_code == 401:
                    raise GoogleLoginRequired(
                        "Google rejected the credentials.", login_url(self.config)
                    )
                text = response.text
                reason = text.lower()
                if (
                    response.status_code == 403
                    and "insufficient" in reason
                    and "insufficientfilepermissions" not in reason
                ):
                    raise GoogleLoginRequired(
                        "Google rejected the credentials.", login_url(self.config)
                    )
                raise ToolError(f"Google API {response.status_code}: {text[:500]}")
        return response

    def request(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        return self.response(method, url, **kwargs).json()


def _headers(message: dict[str, Any]) -> dict[str, str]:
    return {h["name"].lower(): h["value"] for h in message.get("payload", {}).get("headers", [])}


def _summary(message: dict[str, Any]) -> dict[str, Any]:
    headers = _headers(message)
    return {
        "id": message["id"],
        "thread_id": message.get("threadId"),
        **{name: headers.get(name, "") for name in ("from", "to", "cc", "subject", "date")},
        "snippet": message.get("snippet", ""),
    }


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in ("script", "style"):
            self.hidden += 1
        elif tag in ("br", "p", "div", "tr", "li"):
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style"):
            self.hidden -= 1

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)


def _decode(part: dict[str, Any]) -> str:
    data = part["body"]["data"]
    raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    return _decode_text(raw, part)


def _decode_text(raw: bytes, part: dict[str, Any]) -> str:
    content_type = _headers({"payload": part}).get("content-type", "")
    charset = re.search(r'charset="?([\w.:-]+)', content_type)
    try:
        return raw.decode(charset[1] if charset else "utf-8", errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def _html_to_text(html: str) -> str:
    parser = _Text()
    parser.feed(html)
    parser.close()
    return re.sub(r"\n\s*\n+", "\n\n", "".join(parser.parts)).strip()


def _parts(payload: dict[str, Any]) -> Iterator[dict[str, Any]]:
    stack = [payload]
    while stack:
        part = stack.pop()
        stack.extend(reversed(part.get("parts", [])))
        yield part


def _is_attachment(part: dict[str, Any]) -> bool:
    if part.get("filename"):
        return True
    disposition = _headers({"payload": part}).get("content-disposition", "")
    return disposition.split(";", 1)[0].strip().lower() == "attachment"


def _attachment_details(part: dict[str, Any]) -> dict[str, Any]:
    return {
        "part_id": part.get("partId", ""),
        "filename": part.get("filename", ""),
        "mime_type": part.get("mimeType", "application/octet-stream"),
        "size": part.get("body", {}).get("size", 0),
    }


def _content(payload: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """Text body and attachment metadata; prefer plain text over HTML."""
    plain: list[str] = []
    html: list[str] = []
    attachments: list[dict[str, Any]] = []
    for part in _parts(payload):
        if _is_attachment(part):
            attachments.append(_attachment_details(part))
        elif part.get("body", {}).get("data"):
            if part.get("mimeType") == "text/plain":
                plain.append(_decode(part))
            elif part.get("mimeType") == "text/html":
                html.append(_decode(part))
    if not plain and html:
        plain = [_html_to_text("\n".join(html))]
    return "\n".join(plain), attachments


def _message_url(message_id: str) -> str:
    return f"{GMAIL}/messages/{quote(message_id, safe='')}"


def _find_attachment(google: Google, url: str, part_id: str) -> dict[str, Any]:
    message = google.request("GET", url, params={"format": "full"})
    for part in _parts(message.get("payload", {})):
        if part.get("partId", "") == part_id and _is_attachment(part):
            return part
    raise ToolError(f"No Gmail attachment with part_id {part_id!r} in this message.")


def _check_attachment_size(size: int) -> None:
    if size > MAX_ATTACHMENT_BYTES:
        raise ToolError("Gmail attachment exceeds the 15 MiB size limit.")


def _attachment_bytes(google: Google, url: str, body: dict[str, Any]) -> bytes:
    _check_attachment_size(body.get("size", 0))
    if not body.get("data") and (attachment_id := body.get("attachmentId")):
        body = google.request("GET", f"{url}/attachments/{quote(attachment_id, safe='')}")
        _check_attachment_size(body.get("size", 0))
    data = body.get("data")
    if data is None:
        raise ToolError("Gmail did not return attachment data.")
    try:
        raw = base64.b64decode(data + "=" * (-len(data) % 4), altchars=b"-_", validate=True)
    except ValueError as exc:
        raise ToolError("Gmail returned invalid attachment data.") from exc
    _check_attachment_size(len(raw))
    return raw


def _attachment_text(
    raw: bytes, part: dict[str, Any], filename: str, mime_type: str, gemini: Callable[[], Gemini]
) -> str | None:
    mime = mime_type.split(";", 1)[0].strip().lower()
    path = PurePosixPath(filename)
    suffix = path.suffix.lower()
    if mime == "text/html":
        return _html_to_text(_decode_text(raw, part))
    if mime == MIME_XLSX or suffix == ".xlsx":
        return xlsx_to_markdown(raw, path.stem)
    if (
        mime.startswith("text/")
        or mime in TEXT_APPLICATION_TYPES
        or mime.endswith(("+json", "+xml"))
    ):
        return raw.decode("utf-8", errors="replace")
    ocr_suffix = OCR_SUFFIXES.get(mime)
    if ocr_suffix is None and mime in ("", "application/octet-stream") and suffix in MIME_TYPES:
        ocr_suffix = suffix
    if ocr_suffix:
        try:
            return gemini().ocr(raw, ocr_suffix)
        except GeminiError as exc:
            raise ToolError(f"Could not convert Gmail attachment with Gemini: {exc}") from exc
    return None


def _when(value: str, time_zone: str | None) -> dict[str, Any]:
    """A date makes an all-day event. The other form is nulled so that updates can switch."""
    if _DATE_RE.fullmatch(value):
        return {"date": value, "dateTime": None}
    when = {"dateTime": value, "date": None}
    return {**when, "timeZone": time_zone} if time_zone else when


def _event_body(
    summary: str | None,
    start: str | None,
    end: str | None,
    description: str | None,
    location: str | None,
    attendees: list[str] | None,
    time_zone: str | None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "summary": summary,
        "description": description,
        "location": location,
        "start": None if start is None else _when(start, time_zone),
        "end": None if end is None else _when(end, time_zone),
        "attendees": None if attendees is None else [{"email": a} for a in attendees],
    }
    return {key: value for key, value in body.items() if value is not None}


def _event(event: dict[str, Any]) -> dict[str, Any]:
    keys = ("id", "summary", "start", "end", "location", "description", "status", "htmlLink")
    result = {key: event[key] for key in keys if key in event}
    if "attendees" in event:
        result["attendees"] = [a.get("email") for a in event["attendees"]]
    return result


def register(mcp: FastMCP, services: Services) -> None:
    @mcp.tool
    def gmail_search(
        query: str, max_results: Annotated[int, Field(ge=1, le=100)] = 10
    ) -> list[dict[str, Any]]:
        """Search emails with Gmail's query syntax (e.g. `from:bank newer_than:1y`)."""
        google = Google(services)
        found = google.request(
            "GET", f"{GMAIL}/messages", params={"q": query, "maxResults": max_results}
        )
        params = {"format": "metadata", "metadataHeaders": ["From", "To", "Cc", "Subject", "Date"]}
        return [
            _summary(google.request("GET", f"{GMAIL}/messages/{m['id']}", params=params))
            for m in found.get("messages", [])
        ]

    @mcp.tool
    def gmail_read(message_id: str) -> dict[str, Any]:
        """Email headers, text body and attachment part IDs.

        Use the part IDs with gmail_read_attachment or gmail_get_attachment.
        """
        message = Google(services).request(
            "GET", _message_url(message_id), params={"format": "full"}
        )
        body, attachments = _content(message.get("payload", {}))
        return {
            **_summary(message),
            "body": body,
            "attachments": [item["filename"] for item in attachments if item["filename"]],
            "attachment_details": attachments,
        }

    @mcp.tool
    def gmail_read_attachment(message_id: str, part_id: str) -> dict[str, Any]:
        """Read one attachment by its part ID from gmail_read, up to 15 MiB.

        Text and XLSX are processed locally. PDFs and supported images are sent to Gemini
        for conversion to Markdown. Unsupported formats return metadata only.
        """
        google = Google(services)
        url = _message_url(message_id)
        part = _find_attachment(google, url, part_id)

        details = _attachment_details(part)
        raw = _attachment_bytes(google, url, part.get("body", {}))
        details["size"] = len(raw)
        text = _attachment_text(
            raw,
            part,
            details["filename"],
            details["mime_type"],
            lambda: services.gemini(google.config),
        )
        if text is None:
            return {**details, "message": "Unsupported Gmail attachment format."}
        return {
            **details,
            "text": text[:MAX_ATTACHMENT_TEXT],
            "truncated": len(text) > MAX_ATTACHMENT_TEXT,
        }

    @mcp.tool
    def gmail_get_attachment(message_id: str, part_id: str) -> dict[str, Any]:
        """Get an original attachment by its part ID from gmail_read, up to 15 MiB.

        Decode content_base64 to recover the original file bytes without conversion.
        """
        google = Google(services)
        url = _message_url(message_id)
        part = _find_attachment(google, url, part_id)
        raw = _attachment_bytes(google, url, part.get("body", {}))
        return {
            **_attachment_details(part),
            "size": len(raw),
            "content_base64": base64.b64encode(raw).decode("ascii"),
        }

    @mcp.tool
    def gmail_create_draft(
        to: str,
        subject: str,
        body: str,
        cc: str | None = None,
        reply_to_message_id: str | None = None,
        attachments: list[DraftAttachment] | None = None,
    ) -> dict[str, Any]:
        """Save a draft in Gmail without sending it. Separate addresses with commas.

        Attachments take a filename, standard base64 file bytes (content_base64), and an
        optional MIME type. The total decoded attachment size may not exceed 15 MiB.
        """
        google = Google(services)
        draft = EmailMessage()
        draft["To"] = to
        draft["Subject"] = subject
        if cc:
            draft["Cc"] = cc
        message: dict[str, Any] = {}
        if reply_to_message_id:
            original = google.request(
                "GET",
                f"{GMAIL}/messages/{quote(reply_to_message_id, safe='')}",
                params={"format": "metadata", "metadataHeaders": ["Message-ID", "References"]},
            )
            message["threadId"] = original["threadId"]
            headers = _headers(original)
            if parent := headers.get("message-id"):
                draft["In-Reply-To"] = parent
                draft["References"] = f"{headers.get('references', '')} {parent}".strip()
        draft.set_content(body)
        total_size = 0
        for item in attachments or []:
            filename = item.filename
            if not filename.strip():
                raise ToolError("Gmail draft attachment filename must not be empty.")
            try:
                raw = base64.b64decode("".join(item.content_base64.split()), validate=True)
            except ValueError as exc:
                raise ToolError(f"Invalid base64 for Gmail draft attachment {filename!r}.") from exc
            total_size += len(raw)
            if total_size > MAX_ATTACHMENT_BYTES:
                raise ToolError("Total Gmail draft attachment size exceeds the 15 MiB size limit.")
            mime_type = item.mime_type
            if mime_type is None:
                mime_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
            maintype, _, subtype = mime_type.split(";", 1)[0].strip().partition("/")
            if not (_MIME_TOKEN_RE.fullmatch(maintype) and _MIME_TOKEN_RE.fullmatch(subtype)):
                maintype, subtype = "application", "octet-stream"
            draft.add_attachment(raw, maintype=maintype, subtype=subtype, filename=filename)
        message["raw"] = base64.urlsafe_b64encode(draft.as_bytes()).decode()
        created = google.request("POST", f"{GMAIL}/drafts", json={"message": message})
        return {"draft_id": created["id"], "message_id": created.get("message", {}).get("id")}

    @mcp.tool
    def contacts_search(
        query: str, max_results: Annotated[int, Field(ge=1, le=30)] = 20
    ) -> list[dict[str, Any]]:
        """Search Google Contacts by name, email, phone or organization (30 results at most)."""
        google = Google(services)
        params = {"query": "", "readMask": CONTACT_FIELDS}
        # The People API asks for an empty search first, to refresh its cache.
        google.request("GET", PEOPLE, params=params)
        found = google.request(
            "GET", PEOPLE, params={**params, "query": query, "pageSize": max_results}
        )
        contacts = []
        for result in found.get("results", []):
            person = result["person"]
            contacts.append(
                {
                    "resource_name": person.get("resourceName"),
                    "names": [n.get("displayName") for n in person.get("names", [])],
                    "emails": [e.get("value") for e in person.get("emailAddresses", [])],
                    "phones": [p.get("value") for p in person.get("phoneNumbers", [])],
                    "organizations": [o.get("name") for o in person.get("organizations", [])],
                    "addresses": [a.get("formattedValue") for a in person.get("addresses", [])],
                    "birthdays": [b.get("date") for b in person.get("birthdays", [])],
                }
            )
        return contacts

    @mcp.tool
    def calendar_list_events(
        time_min: str, time_max: str, query: str | None = None
    ) -> list[dict[str, Any]]:
        """Events of the main calendar in a period.

        Times are RFC 3339 with an offset (2025-01-31T00:00:00+01:00); a plain date means
        midnight UTC.
        """
        google = Google(services)
        params: dict[str, Any] = {
            "timeMin": f"{time_min}T00:00:00Z" if _DATE_RE.fullmatch(time_min) else time_min,
            "timeMax": f"{time_max}T00:00:00Z" if _DATE_RE.fullmatch(time_max) else time_max,
            "singleEvents": "true",
            "orderBy": "startTime",
            "maxResults": 250,
        }
        if query:
            params["q"] = query
        events: list[dict[str, Any]] = []
        while len(events) < MAX_EVENTS:
            page = google.request("GET", EVENTS, params=params)
            events += [_event(e) for e in page.get("items", [])]
            if not page.get("nextPageToken"):
                return events
            params = {**params, "pageToken": page["nextPageToken"]}
        raise ToolError(f"More than {MAX_EVENTS} events: narrow the period or add a query")

    @mcp.tool
    def calendar_create_event(
        summary: str,
        start: str,
        end: str,
        description: str | None = None,
        location: str | None = None,
        attendees: list[str] | None = None,
        time_zone: str | None = None,
    ) -> dict[str, Any]:
        """Create an event in the main calendar. No invitation email is sent.

        `start` and `end` are dates for all-day events (the end date is excluded), otherwise
        RFC 3339 date-times carrying an offset, or completed by `time_zone` (Europe/Paris).
        """
        body = _event_body(summary, start, end, description, location, attendees, time_zone)
        return _event(Google(services).request("POST", EVENTS, json=body))

    @mcp.tool
    def calendar_update_event(
        event_id: str,
        summary: str | None = None,
        start: str | None = None,
        end: str | None = None,
        description: str | None = None,
        location: str | None = None,
        attendees: list[str] | None = None,
        time_zone: str | None = None,
    ) -> dict[str, Any]:
        """Change the given fields of an event; `attendees` replaces the whole list.

        Formats are those of calendar_create_event. No invitation email is sent.
        """
        body = _event_body(summary, start, end, description, location, attendees, time_zone)
        if not body:
            raise ToolError("Nothing to update")
        url = f"{EVENTS}/{quote(event_id, safe='')}"
        return _event(Google(services).request("PATCH", url, json=body))

    @mcp.tool
    def get_google_auth_url() -> dict[str, Any]:
        """Link to connect the Google account in the Web UI, and whether it is connected."""
        config = services.load_config()
        status = {"url": login_url(config), "authenticated": True, "detail": "Connected"}
        try:
            services.google(config)
        except Exception as exc:
            status.update(authenticated=False, detail=str(exc))
        return status
