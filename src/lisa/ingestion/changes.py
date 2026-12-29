"""Which markdown documents Steps 2 and 3 still have to process."""

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from lisa.common import git_utils
from lisa.common.paths import nfc
from lisa.ingestion import manifest


@dataclass(frozen=True)
class Work:
    removed: list[str]
    updated: list[str]


def pending_work(
    repo: Path, head: str, last_commit: str | None, known: Iterable[str], retry: Iterable[str]
) -> Work:
    """Diff `last_commit`..`head`, plus documents that failed last time.

    Without a usable `last_commit` every document is listed and the `known` ones that
    disappeared are removed.
    """
    changes = None
    if last_commit:
        try:
            changes = git_utils.diff_name_status(repo, last_commit, head)
        except git_utils.GitError:
            pass  # history was rewritten
    if changes is None:
        changes = git_utils.diff_name_status(repo, None, head)
        present = {c.path for c in changes}
        removed = {path for path in known if path not in present}
        updated = present
    else:
        removed = {c.old_path for c in changes if c.status == "R"}
        removed |= {c.path for c in changes if c.status == "D"}
        updated = {c.path for c in changes if c.status != "D"}
    updated |= {path for path in retry if path not in removed}
    missing = {path for path in updated if not (repo / path).is_file()}
    return Work(sorted(removed | missing), sorted(updated - missing))


def read_document(repo: Path, path: str) -> tuple[str, str]:
    """Return (text, sha256)."""
    data = (repo / path).read_bytes()
    return data.decode("utf-8", errors="replace"), hashlib.sha256(data).hexdigest()


def source_urls(repo: Path) -> dict[str, str]:
    """Markdown path -> link to the original document."""
    return {nfc(e.output): e.source_url for e in manifest.load(repo).values() if e.source_url}
