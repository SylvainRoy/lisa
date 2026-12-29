"""Step 1: mirror the Drive folder into the markdown repository."""

import hashlib
import os
import time
import unicodedata
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from lisa.common.gemini import Gemini
from lisa.ingestion import manifest
from lisa.ingestion.drive import DriveClient, DriveFile, parse_time
from lisa.ingestion.export import convert, supported
from lisa.ingestion.manifest import MANUAL_ENGINE, ManifestEntry

WORKERS = 4
TOLERANCE_SECONDS = 2.0


@dataclass
class Item:
    file: DriveFile
    reason: str | None = None  # "new", "changed" or "output-missing"; None when up to date
    old_path: str | None = None  # manifest key of the matched entry


@dataclass
class Plan:
    entries: dict[str, ManifestEntry]
    items: list[Item] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    unsupported: list[str] = field(default_factory=list)
    edited: list[str] = field(default_factory=list)

    @property
    def to_convert(self) -> list[Item]:
        return [i for i in self.items if i.reason]

    @property
    def moved(self) -> list[Item]:
        return [i for i in self.items if i.old_path and _nfc(i.old_path) != _nfc(i.file.rel_path)]

    def summary(self) -> dict[str, Any]:
        converting = {i.file.rel_path for i in self.to_convert}
        return {
            "to_convert": [{"path": i.file.rel_path, "reason": i.reason} for i in self.to_convert],
            "moved": [{"from": i.old_path, "to": i.file.rel_path} for i in self.moved],
            "deleted": self.deleted,
            "edited": self.edited,
            "unsupported": len(self.unsupported),
            "up_to_date": sum(
                1 for i in self.items if i.old_path and i.file.rel_path not in converting
            )
            - len(self.edited),
        }


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _nfc(path: str) -> str:
    return unicodedata.normalize("NFC", path)


def _match(files: list[DriveFile], entries: dict[str, ManifestEntry]) -> dict[str, str]:
    """Pair Drive files with manifest entries: {Drive path: entry key}.

    Keyed by path, as a shortcut and its target share the same Drive id.
    """
    free = {rel: e for rel, e in entries.items() if e.engine != MANUAL_ENGINE}
    matches: dict[str, str] = {}

    def claim(file: DriveFile, rel: str | None) -> None:
        if rel is not None and rel in free and file.rel_path not in matches:
            matches[file.rel_path] = rel
            del free[rel]

    def by_path() -> dict[str, str]:
        return {_nfc(rel): rel for rel in free}

    paths = by_path()
    for file in files:
        rel = paths.get(file.rel_path)
        if rel in free and free[rel].drive_id == file.id:
            claim(file, rel)
    by_id = {e.drive_id: rel for rel, e in free.items() if e.drive_id}
    for file in files:
        claim(file, by_id.get(file.id))
    paths = by_path()
    for file in files:
        rel = paths.get(file.rel_path)
        if rel in free and file.sha256 and free[rel].fingerprint == file.sha256:
            claim(file, rel)
    by_content: dict[str, list[str]] = {}
    for rel, entry in free.items():
        by_content.setdefault(entry.fingerprint, []).append(rel)
    for file in files:
        if file.rel_path not in matches and file.sha256 and by_content.get(file.sha256):
            claim(file, by_content[file.sha256].pop())
    paths = by_path()
    for file in files:
        claim(file, paths.get(file.rel_path))
    return matches


def _unchanged(file: DriveFile, entry: ManifestEntry) -> bool:
    if file.native:
        # pdftomd fingerprints native documents as "v<version>@<modifiedTime>"; their
        # mtime is that of the local stub file.
        _, separator, stamp = entry.fingerprint.partition("@")
        try:
            recorded = parse_time(stamp) if separator else entry.mtime
        except ValueError:
            recorded = entry.mtime
        return abs(file.mtime - recorded) <= TOLERANCE_SECONDS
    if file.sha256:
        return file.sha256 == entry.fingerprint
    return file.size == entry.size and abs(file.mtime - entry.mtime) <= TOLERANCE_SECONDS


def make_plan(repo: Path, files: list[DriveFile]) -> Plan:
    """Decide what to do for each Drive file. Writes nothing."""
    entries = manifest.load(repo)
    if not files and any(e.engine != MANUAL_ENGINE for e in entries.values()):
        raise RuntimeError("The Drive folder is empty: refusing to delete every converted file")
    matches = _match(files, entries)
    plan = Plan(entries)
    for file in files:
        rel = matches.get(file.rel_path)
        item = Item(file, old_path=rel)
        if rel is None:
            if not supported(file):
                plan.unsupported.append(file.rel_path)
                continue
            item.reason = "new"
        else:
            entry = entries[rel]
            output = repo / entry.output
            if not output.is_file():
                item.reason = "output-missing"
            elif not _unchanged(file, entry):
                item.reason = "changed"
            if item.reason and not supported(file):
                plan.unsupported.append(file.rel_path)
                item.reason = None
            elif (
                item.reason == "changed" and entry.md_sha256 and _sha256(output) != entry.md_sha256
            ):
                plan.edited.append(file.rel_path)
                item.reason = None
        plan.items.append(item)
    matched = set(matches.values())
    plan.deleted = sorted(
        rel for rel, e in entries.items() if e.engine != MANUAL_ENGINE and rel not in matched
    )
    return plan


def _source_url(file: DriveFile) -> str:
    return f"https://drive.google.com/file/d/{file.id}/view"


def _free_output(repo: Path, rel: str, taken: set[str]) -> str:
    """`dir/report.pdf` -> `dir/report.md`, never reusing another document's file."""
    path = PurePosixPath(rel)
    candidate = path.with_suffix(".md")
    number = 1
    while str(candidate) in taken or (repo / candidate).exists():
        extra = f" {number}" if number > 1 else ""
        candidate = path.with_name(f"{path.stem} ({path.suffix.lstrip('.')}{extra}).md")
        number += 1
    taken.add(str(candidate))
    return str(candidate)


def _remove_empty_parents(repo: Path, path: Path) -> None:
    for parent in path.parents:
        if parent == repo or any(parent.iterdir()):
            return
        parent.rmdir()


def _relocate(repo: Path, plan: Plan, progress: Callable[[str], None]) -> None:
    """Apply deletions and renames to the outputs and the manifest."""
    entries = plan.entries
    removed = {rel: entries.pop(rel) for rel in plan.deleted}
    moving = [(item, entries.pop(item.old_path)) for item in plan.moved]
    taken = {e.output for e in entries.values()}
    for rel_path, entry in removed.items():
        progress(f"removing Markdown for {rel_path}")
        output = repo / entry.output
        if entry.output not in taken and output.is_file():
            output.unlink()
            _remove_empty_parents(repo, output)

    # Two passes, so that files swapping names do not overwrite each other.
    staged = []
    for index, (item, entry) in enumerate(moving):
        progress(f"moving Markdown for {item.old_path} to match {item.file.rel_path}")
        source = repo / entry.output
        temp = None
        if source.is_file():
            temp = repo / f".lisa-move-{index}.tmp"
            os.replace(source, temp)
            _remove_empty_parents(repo, source)
        staged.append((item, entry, temp))
    for item, entry, temp in staged:
        entry.output = _free_output(repo, item.file.rel_path, taken)
        if temp is not None:
            (repo / entry.output).parent.mkdir(parents=True, exist_ok=True)
            os.replace(temp, repo / entry.output)
        entries[item.file.rel_path] = entry

    for item in plan.items:
        if item.old_path:
            entry = entries.get(item.file.rel_path) or entries[item.old_path]
            if entry.drive_id != item.file.id:
                entry.source_url = _source_url(item.file)


def execute(
    repo: Path,
    plan: Plan,
    drive: DriveClient,
    gemini: Gemini,
    progress: Callable[[str], None],
    on_start: Callable[[str], None] = lambda _: None,
    on_finish: Callable[[str], None] = lambda _: None,
) -> tuple[int, dict[str, str]]:
    """Apply the plan, saving the manifest after each file. Return (converted, failures)."""
    _relocate(repo, plan, progress)
    entries = plan.entries
    manifest.save(repo, entries)
    pending = plan.to_convert
    failed: dict[str, str] = {}
    converted = 0
    taken = {e.output for e in entries.values()}

    def convert_file(file: DriveFile) -> tuple[str, str]:
        on_start(file.rel_path)
        try:
            progress(f"converting {file.rel_path}")
            return convert(file, drive, gemini)
        finally:
            on_finish(file.rel_path)

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {pool.submit(convert_file, item.file): item for item in pending}
        for number, future in enumerate(as_completed(futures), 1):
            item = futures[future]
            file = item.file
            try:
                markdown, engine = future.result()
            except Exception as exc:
                failed[file.rel_path] = str(exc)
                progress(f"[{number}/{len(pending)}] FAILED {file.rel_path}: {exc}")
                continue
            previous = entries.get(file.rel_path)
            output = previous.output if previous else _free_output(repo, file.rel_path, taken)
            destination = repo / output
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(markdown, "utf-8")
            entries[file.rel_path] = ManifestEntry(
                fingerprint=(
                    f"v{file.version}@{file.modified_time}"
                    if file.native or not file.sha256
                    else file.sha256
                ),
                size=file.size,
                mtime=file.mtime,
                engine=engine,
                output=output,
                generated_at=time.time(),
                md_sha256=hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
                source_url=_source_url(file),
            )
            manifest.save(repo, entries)
            converted += 1
            progress(f"[{number}/{len(pending)}] converted {file.rel_path}")
    return converted, failed
