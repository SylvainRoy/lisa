"""Gmail, Contacts and Calendar tools over the Google REST APIs."""

import base64
import re
from email.message import EmailMessage
from html.parser import HTMLParser
from typing import Annotated, Any
from urllib.parse import quote

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from google.auth.exceptions import RefreshError
from pydantic import Field

from lisa.common.google_auth import GoogleLoginRequired, login_url
from lisa.mcp_server.services import Services

GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
PEOPLE = "https://people.googleapis.com/v1/people:searchContacts"
EVENTS = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
CONTACT_FIELDS = "names,emailAddresses,phoneNumbers,organizations,addresses,birthdays"
MAX_EVENTS = 1000

_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


class Google:
    """One tool call's authorized access to the APIs."""

    def __init__(self, services: Services) -> None:
        self.config = services.load_config()
        self.session = services.google(self.config)

    def request(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        try:
            # The session refreshes the token itself when Google answers 401.
            response = self.session.request(method, url, timeout=60, **kwargs)
        except RefreshError as exc:
            raise GoogleLoginRequired(
                f"Google refused to refresh the token ({exc}).", login_url(self.config)
            ) from exc
        if response.status_code == 401 or (
            response.status_code == 403 and "insufficient" in response.text.lower()
        ):
            raise GoogleLoginRequired("Google rejected the credentials.", login_url(self.config))
        if response.status_code >= 300:
            raise ToolError(f"Google API {response.status_code}: {response.text[:500]}")
        return response.json()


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
    content_type = _headers({"payload": part}).get("content-type", "")
    charset = re.search(r'charset="?([\w.:-]+)', content_type)
    try:
        return raw.decode(charset[1] if charset else "utf-8", errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def _content(payload: dict[str, Any]) -> tuple[str, list[str]]:
    """(text body, attachment names); HTML is only used without a plain text part."""
    plain: list[str] = []
    html: list[str] = []
    attachments: list[str] = []
    stack = [payload]
    while stack:
        part = stack.pop(0)
        stack[:0] = part.get("parts", [])
        if part.get("filename"):
            attachments.append(part["filename"])
        elif part.get("body", {}).get("data"):
            if part.get("mimeType") == "text/plain":
                plain.append(_decode(part))
            elif part.get("mimeType") == "text/html":
                html.append(_decode(part))
    if not plain and html:
        parser = _Text()
        parser.feed("\n".join(html))
        parser.close()
        plain = [re.sub(r"\n\s*\n+", "\n\n", "".join(parser.parts)).strip()]
    return "\n".join(plain), attachments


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
        """Headers, text body and attachment names of an email."""
        message = Google(services).request(
            "GET", f"{GMAIL}/messages/{quote(message_id, safe='')}", params={"format": "full"}
        )
        body, attachments = _content(message.get("payload", {}))
        return {**_summary(message), "body": body, "attachments": attachments}

    @mcp.tool
    def gmail_create_draft(
        to: str,
        subject: str,
        body: str,
        cc: str | None = None,
        reply_to_message_id: str | None = None,
    ) -> dict[str, Any]:
        """Save a draft in Gmail. It is never sent. Separate several addresses with commas."""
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
