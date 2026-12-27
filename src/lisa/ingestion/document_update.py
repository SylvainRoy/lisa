"""Validation shared by the read-only MCP server and the ingestion worker."""

import hashlib
import os
import re
import stat
from pathlib import Path
from tempfile import NamedTemporaryFile

from pydantic import BaseModel

from lisa.common import git_utils


class DocumentUpdate(BaseModel):
    doc_path: str
    expected_sha: str
    content: str | None = None
    old_text: str | None = None
    new_text: str | None = None
    reason: str | None = None

    def prepare(self, repo: Path) -> tuple[Path, bytes, bytes]:
        """Validate the request and return the path, current bytes and replacement."""
        if self.content is not None:
            if self.old_text is not None or self.new_text is not None:
                raise ValueError("Provide content or old_text and new_text, not both")
        elif not self.old_text or self.new_text is None:
            raise ValueError("Provide content or non-empty old_text and new_text")
        if not re.fullmatch(r"[0-9a-fA-F]{64}", self.expected_sha):
            raise ValueError("expected_sha must be a 64-character hexadecimal SHA-256")

        parts = self.doc_path.split("/")
        if (
            any(not part or part.startswith(".") for part in parts)
            or any(c in self.doc_path for c in ("\0", "\r", "\n", "\\"))
            or not self.doc_path.endswith(".md")
        ):
            raise ValueError("Invalid Markdown document path")
        path = repo.resolve()
        for part in parts:
            path /= part
            if path.is_symlink():
                raise ValueError("Document path must not contain symlinks")
        if not path.is_file():
            raise ValueError("No such Markdown document")
        if not git_utils.tracks_document(repo, self.doc_path):
            raise ValueError("The document is not tracked in HEAD")
        original = path.read_bytes()
        if hashlib.sha256(original).hexdigest() != self.expected_sha.lower():
            raise ValueError("Stale expected_sha; read the document again")
        if self.content is not None:
            return path, original, self.content.encode("utf-8")
        assert self.old_text is not None and self.new_text is not None
        old = self.old_text.encode("utf-8")
        start = original.find(old)
        if start < 0:
            raise ValueError("old_text was not found")
        if original.find(old, start + 1) >= 0:
            raise ValueError("old_text is ambiguous; it must match exactly once")
        replacement = original[:start] + self.new_text.encode() + original[start + len(old):]
        return path, original, replacement


def write_document(path: Path, data: bytes) -> None:
    mode = stat.S_IMODE(path.stat().st_mode)
    with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(data)
            handle.close()
            temporary.chmod(mode)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
