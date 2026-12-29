"""Read-only Google Drive access: folder walk, export and download."""

import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from google.auth.transport.requests import AuthorizedSession

from lisa.common.retry import TransientError, with_retry

API = "https://www.googleapis.com/drive/v3/files"
MIME_FOLDER = "application/vnd.google-apps.folder"
MIME_SHORTCUT = "application/vnd.google-apps.shortcut"
MIME_DOC = "application/vnd.google-apps.document"
MIME_SHEET = "application/vnd.google-apps.spreadsheet"
MIME_SLIDES = "application/vnd.google-apps.presentation"
# Extensions Drive for Desktop gives native documents, hence used in manifest keys.
STUB_SUFFIXES = {MIME_DOC: ".gdoc", MIME_SHEET: ".gsheet", MIME_SLIDES: ".gslides"}

FILE_FIELDS = (
    "id,name,mimeType,parents,size,modifiedTime,sha256Checksum,version,resourceKey,shortcutDetails"
)


class DriveError(RuntimeError):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class DriveFile:
    id: str
    rel_path: str
    mime_type: str
    modified_time: str
    size: int = 0
    sha256: str | None = None
    version: str = "?"
    resource_key: str = ""

    @property
    def native(self) -> bool:
        return self.mime_type in STUB_SUFFIXES

    @property
    def mtime(self) -> float:
        return parse_time(self.modified_time)


def parse_time(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _safe_name(name: str) -> str:
    name = unicodedata.normalize("NFC", name).replace("/", "_").replace("\0", "_")
    return "_" if name in ("", ".", "..") else name


class DriveClient:
    def __init__(self, credentials: Any = None, session: Any = None) -> None:
        self._session = session or AuthorizedSession(credentials)
        self.on_retry: Callable[[str], None] | None = None

    def _get(self, url: str, *, resource: tuple[str, str] | None = None, **params: Any) -> Any:
        headers = {}
        if resource and resource[1]:
            headers["X-Goog-Drive-Resource-Keys"] = f"{resource[0]}/{resource[1]}"

        def call() -> Any:
            response = self._session.get(url, params=params, headers=headers, timeout=300)
            rate_limited = (
                response.status_code == 403 and "ratelimitexceeded" in response.text.lower()
            )
            if rate_limited or response.status_code == 429 or response.status_code >= 500:
                raise TransientError(f"Google Drive API {response.status_code}")
            if response.status_code != 200:
                raise DriveError(
                    f"Google Drive API {response.status_code}: {response.text[:300]}",
                    response.status_code,
                )
            return response

        try:
            return with_retry(call, on_retry=self.on_retry)
        except TransientError as exc:
            raise DriveError(str(exc)) from exc

    def _children(self, folder_id: str) -> list[dict[str, Any]]:
        children: list[dict[str, Any]] = []
        token = None
        while True:
            params = {
                "q": f"'{folder_id}' in parents and trashed = false",
                "fields": f"nextPageToken,incompleteSearch,files({FILE_FIELDS})",
                "pageSize": 1000,
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if token:
                params["pageToken"] = token
            page = self._get(API, **params).json()
            if page.get("incompleteSearch"):
                raise DriveError("Google Drive returned an incomplete listing")
            children.extend(page.get("files", []))
            token = page.get("nextPageToken")
            if not token:
                return children

    def _target(self, shortcut: dict[str, Any]) -> dict[str, Any] | None:
        """The file a shortcut points to, or None if it no longer exists."""
        url = f"{API}/{shortcut['shortcutDetails']['targetId']}"
        try:
            meta = self._get(url, fields=f"{FILE_FIELDS},trashed", supportsAllDrives="true").json()
        except DriveError as exc:
            if exc.status == 404:
                return None
            raise
        return None if meta.get("trashed") else {**meta, "name": shortcut["name"]}

    def list_tree(
        self, root_id: str, on_folder: Callable[[int, int, int, str], None] | None = None
    ) -> list[DriveFile]:
        """Every file below `root_id`, with unique '/'-separated paths relative to it.

        Hidden entries and shortcuts to folders are skipped. Any API error aborts the
        walk: a partial listing would look like deleted files.

        `on_folder(folders_read, folders_queued, files_found, path)` is called before
        each folder is read.
        """
        files: list[tuple[str, dict[str, Any]]] = []
        folders = [(root_id, "")]
        seen: set[str] = set()
        while folders:
            folder_id, prefix = folders.pop()
            if folder_id in seen:
                continue
            if on_folder:
                on_folder(len(seen), len(folders), len(files), prefix or "/")
            seen.add(folder_id)
            for item in self._children(folder_id):
                name = _safe_name(item["name"])
                if name.startswith("."):
                    continue
                if item["mimeType"] == MIME_FOLDER:
                    if name == "_old":
                        continue
                    folders.append((item["id"], f"{prefix}{name}/"))
                    continue
                if item["mimeType"] == MIME_SHORTCUT:
                    if item.get("shortcutDetails", {}).get("targetMimeType") == MIME_FOLDER:
                        continue
                    item = self._target(item)
                    if item is None:
                        continue
                suffix = STUB_SUFFIXES.get(item["mimeType"], "")
                files.append((f"{prefix}{name}{suffix}", item))

        result: list[DriveFile] = []
        taken: set[str] = set()
        for path, item in sorted(files, key=lambda f: (f[0], f[1]["id"])):
            unique, number = path, 1
            while unique in taken:
                stem, dot, ext = path.rpartition(".")
                unique = (
                    f"{stem} ({number}).{ext}" if dot and "/" not in ext else f"{path} ({number})"
                )
                number += 1
            taken.add(unique)
            result.append(
                DriveFile(
                    id=item["id"],
                    rel_path=unique,
                    mime_type=item["mimeType"],
                    modified_time=item["modifiedTime"],
                    size=int(item.get("size", 0)),
                    sha256=item.get("sha256Checksum"),
                    version=str(item.get("version", "?")),
                    resource_key=item.get("resourceKey", ""),
                )
            )
        return result

    def export(self, file: DriveFile, mime: str) -> bytes:
        return self._get(
            f"{API}/{file.id}/export", resource=(file.id, file.resource_key), mimeType=mime
        ).content

    def download(self, file: DriveFile) -> bytes:
        return self._get(
            f"{API}/{file.id}",
            resource=(file.id, file.resource_key),
            alt="media",
            supportsAllDrives="true",
        ).content
