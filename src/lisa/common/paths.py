"""Shared Unicode normalization for paths."""

import unicodedata
from pathlib import Path


def nfc(path: str) -> str:
    return unicodedata.normalize("NFC", path)


def path_on_disk(root: Path, path: str) -> Path:
    """Prefer the exact spelling, otherwise locate a canonically equivalent path."""
    exact = root / path
    if exact.exists():
        return exact
    current = root
    for part in Path(path).parts:
        candidate = current / part
        if not candidate.exists() and current.is_dir():
            name = nfc(part)
            candidate = next((p for p in current.iterdir() if nfc(p.name) == name), candidate)
        current = candidate
    return current if current.exists() else exact
