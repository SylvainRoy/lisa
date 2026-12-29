"""The `.pdftomd-manifest.json` (version 2) at the root of the markdown repository."""

import json
import logging
import os
import re
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path

from lisa.common.paths import nfc

MANIFEST_NAME = ".pdftomd-manifest.json"
MANIFEST_VERSION = 2
MANUAL_ENGINE = "manual"
GDRIVE_ENGINE = "gdrive"

_DRIVE_ID_RE = re.compile(r"/d/([A-Za-z0-9_-]+)")
logger = logging.getLogger(__name__)


@dataclass
class ManifestEntry:
    fingerprint: str
    size: int
    mtime: float
    engine: str
    output: str
    generated_at: float
    md_sha256: str | None = None
    source_url: str | None = None

    @property
    def drive_id(self) -> str | None:
        match = _DRIVE_ID_RE.search(self.source_url or "")
        return match.group(1) if match else None


def _read(repo: Path) -> dict[str, ManifestEntry]:
    path = repo / MANIFEST_NAME
    if not path.exists():
        return {}
    data = json.loads(path.read_text("utf-8"))
    version = data.get("version")
    if version not in (1, MANIFEST_VERSION):
        raise ValueError(f"Unsupported manifest version {version!r} in {path}")
    known = {f.name for f in fields(ManifestEntry)}
    entries = {}
    for rel, raw in data.get("files", {}).items():
        if "sha256" in raw:  # version 1
            raw["fingerprint"] = raw.pop("sha256")
        entries[rel] = ManifestEntry(**{k: v for k, v in raw.items() if k in known})
    return entries


def _normalize(entries: dict[str, ManifestEntry]) -> dict[str, ManifestEntry]:
    normalized: dict[str, ManifestEntry] = {}
    for rel, entry in entries.items():
        key = nfc(rel)
        previous = normalized.get(key)
        if previous is not None:
            logger.warning("Manifest key collision after NFC normalization: %r", key)
            if previous.generated_at >= entry.generated_at:
                continue
        normalized[key] = replace(entry, output=nfc(entry.output))
    return normalized


def load(repo: Path) -> dict[str, ManifestEntry]:
    return _normalize(_read(repo))


def normalize_on_disk(repo: Path) -> tuple[dict[str, ManifestEntry], bool]:
    entries = _read(repo)
    normalized = _normalize(entries)
    changed = entries != normalized
    if changed:
        save(repo, normalized)
    return normalized, changed


def save(repo: Path, entries: dict[str, ManifestEntry]) -> None:
    payload = {
        "version": MANIFEST_VERSION,
        "files": {rel: asdict(entry) for rel, entry in sorted(_normalize(entries).items())},
    }
    path = repo / MANIFEST_NAME
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2), "utf-8")
    os.replace(tmp, path)
