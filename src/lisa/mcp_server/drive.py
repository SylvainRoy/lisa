"""Google Drive tools over the Drive REST API."""

import base64
import json
import mimetypes
import re
from pathlib import PurePosixPath
from typing import Annotated, Any
from urllib.parse import quote
from uuid import uuid4

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

from lisa.common.gemini import MIME_TYPES, GeminiError
from lisa.ingestion.drive import API, MIME_DOC, MIME_FOLDER, MIME_SHEET, MIME_SLIDES
from lisa.ingestion.export import MIME_XLSX, xlsx_to_markdown
from lisa.mcp_server.services import Services
from lisa.mcp_server.workspace import (
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENT_TEXT,
    OCR_SUFFIXES,
    TEXT_APPLICATION_TYPES,
    Google,
)

UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
FILE_FIELDS = "id,name,mimeType,parents,size,modifiedTime,webViewLink,trashed"
ALL_DRIVES = {"supportsAllDrives": "true"}
METADATA_PARAMS = {**ALL_DRIVES, "fields": FILE_FIELDS}
EXPORT_TYPES = {MIME_DOC: "text/plain", MIME_SHEET: MIME_XLSX, MIME_SLIDES: "text/plain"}
GOOGLE_NATIVE = "application/vnd.google-apps."
_MIME_TOKEN = r"[\w!#$%&'*+.^`|~-]+"
_MEDIA_TYPE = re.compile(rf"{_MIME_TOKEN}/{_MIME_TOKEN}", re.ASCII)


def _url(file_id: str, base: str = API) -> str:
    return f"{base}/{quote(file_id, safe='')}"


def _metadata(item: dict[str, Any]) -> dict[str, Any]:
    mime_type = item["mimeType"]
    return {
        "id": item["id"],
        "name": item["name"],
        "mime_type": mime_type,
        "is_folder": mime_type == MIME_FOLDER,
        "parents": item.get("parents", []),
        "size": int(item["size"]) if item.get("size") is not None else None,
        "modified_time": item.get("modifiedTime"),
        "web_view_link": item.get("webViewLink"),
        "trashed": item.get("trashed", False),
    }


def _check_size(size: int) -> None:
    if size > MAX_ATTACHMENT_BYTES:
        raise ToolError("Google Drive file exceeds the 15 MiB size limit.")


def _download(google: Google, url: str, params: dict[str, str]) -> bytes:
    data = bytearray()
    with google.response("GET", url, params=params, stream=True) as response:
        for chunk in response.iter_content(chunk_size=64 * 1024):
            _check_size(len(data) + len(chunk))
            data.extend(chunk)
    return bytes(data)


def _upload_bytes(content: str | None, content_base64: str | None) -> bytes:
    if content is not None:
        data = content.encode("utf-8")
    else:
        assert content_base64 is not None
        if len(content_base64) > 4 * ((MAX_ATTACHMENT_BYTES + 2) // 3):
            _check_size(MAX_ATTACHMENT_BYTES + 1)
        try:
            data = base64.b64decode(content_base64, validate=True)
        except ValueError as exc:
            raise ToolError("content_base64 must be valid standard base64.") from exc
    _check_size(len(data))
    return data


def _guess_mime_type(name: str | None, content: str | None) -> str:
    guessed = mimetypes.guess_type(name)[0] if name else None
    return guessed or ("text/plain" if content is not None else "application/octet-stream")


def _upload(
    google: Google,
    method: str,
    url: str,
    params: dict[str, str],
    metadata: dict[str, Any],
    data: bytes,
    mime_type: str,
) -> dict[str, Any]:
    if not _MEDIA_TYPE.fullmatch(mime_type):
        raise ToolError("mime_type must be a media type such as text/plain.")
    boundary = uuid4().hex
    multipart = b"".join(
        (
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode(),
            json.dumps(metadata).encode(),
            f"\r\n--{boundary}\r\nContent-Type: {mime_type}\r\n\r\n".encode(),
            data,
            f"\r\n--{boundary}--\r\n".encode(),
        )
    )
    return google.request(
        method,
        url,
        params={**params, "uploadType": "multipart"},
        headers={"Content-Type": f"multipart/related; boundary={boundary}"},
        data=multipart,
    )


def register(mcp: FastMCP, services: Services) -> None:
    @mcp.tool
    def drive_list_files(
        folder_id: str | None = None,
        query: str | None = None,
        max_results: Annotated[int, Field(ge=1, le=100)] = 50,
    ) -> list[dict[str, Any]]:
        """List a Google Drive folder or search with Drive query syntax, excluding trashed items.

        If both are given, search within the folder. If neither is given, list Lisa's configured
        Drive root or My Drive's root. Use only when Sylvain explicitly requests it.
        """
        google = Google(services)
        if not folder_id and not query:
            folder_id = google.config.google.drive_root_folder_id or "root"
        clauses = ["trashed = false"]
        if folder_id:
            escaped = folder_id.replace("\\", "\\\\").replace("'", "\\'")
            clauses.append(f"'{escaped}' in parents")
        if query:
            clauses.append(f"({query})")
        params: dict[str, str | int] = {
            **ALL_DRIVES,
            "includeItemsFromAllDrives": "true",
            "fields": f"nextPageToken,incompleteSearch,files({FILE_FIELDS})",
            "q": " and ".join(clauses),
        }
        files = []
        while len(files) < max_results:
            page = google.request(
                "GET", API, params={**params, "pageSize": max_results - len(files)}
            )
            if page.get("incompleteSearch"):
                raise ToolError("Google Drive returned an incomplete search. Narrow your query.")
            files.extend(_metadata(item) for item in page.get("files", []))
            if not (token := page.get("nextPageToken")):
                break
            params["pageToken"] = token
        return files[:max_results]

    @mcp.tool
    def drive_get_file(file_id: str) -> dict[str, Any]:
        """Get Drive file or folder metadata only when Sylvain explicitly requests it."""
        return _metadata(Google(services).request("GET", _url(file_id), params=METADATA_PARAMS))

    @mcp.tool
    def drive_read_file(file_id: str, raw: bool = False) -> dict[str, Any]:
        """Read a Google Drive file only when Sylvain explicitly requests it.

        Use raw=True for original uploaded bytes (base64); native Google files must be exported.
        Reading PDFs or supported images as text sends them to Gemini for OCR.
        """
        google = Google(services)
        url = _url(file_id)
        file = _metadata(google.request("GET", url, params=METADATA_PARAMS))
        if file["is_folder"]:
            raise ToolError("Use drive_list_files to list a folder; it has no file content.")
        mime = file["mime_type"].partition(";")[0].strip().lower()
        if mime.startswith(GOOGLE_NATIVE):
            if raw:
                raise ToolError(
                    "Native Google Drive files cannot be downloaded raw. Use raw=False."
                )
            if not (export_type := EXPORT_TYPES.get(mime)):
                return {**file, "message": "This native Google Drive file type cannot be exported."}
            data = _download(google, f"{url}/export", {"mimeType": export_type})
            text = (
                xlsx_to_markdown(data, file["name"])
                if export_type == MIME_XLSX
                else data.decode("utf-8", errors="replace")
            )
        else:
            suffix = PurePosixPath(file["name"]).suffix.lower()
            ocr_suffix = OCR_SUFFIXES.get(mime)
            if not ocr_suffix and mime in ("", "application/octet-stream") and suffix in MIME_TYPES:
                ocr_suffix = suffix
            is_text = (
                mime.startswith("text/")
                or mime in TEXT_APPLICATION_TYPES
                or mime.endswith(("+json", "+xml"))
            )
            if not (raw or is_text or ocr_suffix):
                return {**file, "message": "Unsupported binary file. Use raw=True for its bytes."}
            _check_size(file["size"] or 0)
            data = _download(google, url, {**ALL_DRIVES, "alt": "media"})
            if raw:
                return {**file, "content_base64": base64.b64encode(data).decode("ascii")}
            if ocr_suffix:
                try:
                    text = services.gemini(google.config).ocr(data, ocr_suffix)
                except GeminiError as exc:
                    raise ToolError(
                        f"Could not convert Google Drive file with Gemini: {exc}"
                    ) from exc
            else:
                text = data.decode("utf-8", errors="replace")
        return {
            **file,
            "text": text[:MAX_ATTACHMENT_TEXT],
            "truncated": len(text) > MAX_ATTACHMENT_TEXT,
        }

    @mcp.tool
    def drive_create_folder(name: str, parent_id: str | None = None) -> dict[str, Any]:
        """Create a Google Drive folder only when Sylvain explicitly requests it."""
        google = Google(services)
        body: dict[str, Any] = {"name": name, "mimeType": MIME_FOLDER}
        if parent := parent_id or google.config.google.drive_root_folder_id:
            body["parents"] = [parent]
        return _metadata(google.request("POST", API, params=METADATA_PARAMS, json=body))

    @mcp.tool
    def drive_create_file(
        name: str,
        content: str | None = None,
        content_base64: str | None = None,
        mime_type: str | None = None,
        parent_id: str | None = None,
    ) -> dict[str, Any]:
        """Upload a Google Drive file only when Sylvain explicitly requests it.

        Provide exactly one of UTF-8 content or standard content_base64 (up to 15 MiB).
        """
        if (content is None) == (content_base64 is None):
            raise ToolError("Provide exactly one of content or content_base64.")
        data = _upload_bytes(content, content_base64)
        google = Google(services)
        mime_type = mime_type if mime_type is not None else _guess_mime_type(name, content)
        body: dict[str, Any] = {"name": name, "mimeType": mime_type}
        if parent := parent_id or google.config.google.drive_root_folder_id:
            body["parents"] = [parent]
        return _metadata(_upload(google, "POST", UPLOAD, METADATA_PARAMS, body, data, mime_type))

    @mcp.tool
    def drive_update_file(
        file_id: str,
        name: str | None = None,
        content: str | None = None,
        content_base64: str | None = None,
        mime_type: str | None = None,
        move_to_parent_id: str | None = None,
    ) -> dict[str, Any]:
        """Rename, move, or replace Google Drive file content only on Sylvain's explicit request.

        Folders may be renamed or moved, but have no file content.
        """
        if content is not None and content_base64 is not None:
            raise ToolError("Provide at most one of content or content_base64.")
        if all(
            value is None for value in (name, content, content_base64, mime_type, move_to_parent_id)
        ):
            raise ToolError("Provide at least one field to update.")
        data = (
            _upload_bytes(content, content_base64)
            if content is not None or content_base64 is not None
            else None
        )
        google = Google(services)
        url = _url(file_id)
        body = {
            key: value
            for key, value in {"name": name, "mimeType": mime_type}.items()
            if value is not None
        }
        params = dict(METADATA_PARAMS)
        current = (
            _metadata(google.request("GET", url, params=METADATA_PARAMS))
            if move_to_parent_id is not None or data is not None
            else None
        )
        if move_to_parent_id is not None and current is not None:
            parents = current["parents"]
            if move_to_parent_id not in parents:
                params["addParents"] = move_to_parent_id
            if removed := [parent for parent in parents if parent != move_to_parent_id]:
                params["removeParents"] = ",".join(removed)
            if not body and data is None and params == METADATA_PARAMS:
                return current
        if data is not None and current is not None:
            if current["is_folder"]:
                raise ToolError("Google Drive folders have no file content to replace.")
            media_type = current["mime_type"]
            if mime_type is not None:
                media_type = mime_type
            if media_type.startswith(GOOGLE_NATIVE):
                media_type = _guess_mime_type(name or current["name"], content)
            return _metadata(
                _upload(google, "PATCH", _url(file_id, UPLOAD), params, body, data, media_type)
            )
        return _metadata(google.request("PATCH", url, params=params, json=body))

    @mcp.tool
    def drive_delete_file(file_id: str, permanent: bool = False) -> dict[str, Any]:
        """Trash a Google Drive file or folder only when Sylvain explicitly requests deletion.

        Set permanent=True only when Sylvain explicitly requests permanent deletion.
        """
        google = Google(services)
        url = _url(file_id)
        if permanent:
            with google.response("DELETE", url, params=ALL_DRIVES):
                return {"id": file_id, "deleted": True}
        return _metadata(
            google.request("PATCH", url, params=METADATA_PARAMS, json={"trashed": True})
        )
