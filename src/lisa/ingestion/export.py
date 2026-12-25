"""Turn a Drive file into Markdown."""

import base64
import io
import re
from pathlib import PurePosixPath

from openpyxl import load_workbook

from lisa.common.gemini import MIME_TYPES, Gemini
from lisa.ingestion.drive import (
    MIME_DOC,
    MIME_SHEET,
    MIME_SLIDES,
    DriveClient,
    DriveError,
    DriveFile,
)
from lisa.ingestion.manifest import GDRIVE_ENGINE

GEMINI_ENGINE = "gemini"
MIME_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

_DATA_URI = r"data:(image/[\w.+-]+);base64,([A-Za-z0-9+/=\s]+)"
_DEFINITION_RE = re.compile(rf"^[ \t]*\[([^\]]+)\]:[ \t]*<?{_DATA_URI}>?[ \t]*$", re.MULTILINE)
_INLINE_RE = re.compile(rf"[ \t]*!\[([^\]]*)\]\(<?{_DATA_URI}>?\)[ \t]*")


def supported(file: DriveFile) -> bool:
    return file.native or PurePosixPath(file.rel_path).suffix.lower() in MIME_TYPES


def _tidy(text: str) -> str:
    text = text.replace("\r\n", "\n").lstrip("\ufeff")
    return re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"


def describe_images(markdown: str, gemini: Gemini) -> str:
    """Replace the base64 images of a Docs export with their transcription."""
    cache: dict[str, str] = {}

    def text_for(mime: str, payload: str) -> str:
        if payload not in cache:
            data = base64.b64decode(re.sub(r"\s+", "", payload))
            cache[payload] = gemini.describe_image(data, mime) or "*[Image]*"
        return cache[payload]

    definitions: dict[str, str] = {}

    def take_definition(match: re.Match) -> str:
        definitions[match[1]] = text_for(match[2], match[3])
        return ""

    markdown = _DEFINITION_RE.sub(take_definition, markdown)
    if definitions:
        labels = "|".join(re.escape(label) for label in definitions)
        markdown = re.sub(
            rf"[ \t]*!\[[^\]]*\]\[({labels})\][ \t]*",
            lambda m: f"\n\n{definitions[m[1]]}\n\n",
            markdown,
        )
    markdown = _INLINE_RE.sub(lambda m: f"\n\n{text_for(m[2], m[3])}\n\n", markdown)
    return _tidy(markdown)


def _cell(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).replace("|", "\\|").replace("\r\n", "\n").replace("\n", "<br>").strip()


def xlsx_to_markdown(data: bytes, title: str) -> str:
    """One table per visible worksheet, first row as header."""
    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    parts = [f"# {title}\n"]
    for sheet in workbook.worksheets:
        if sheet.sheet_state != "visible":
            continue
        rows = [[_cell(v) for v in row] for row in sheet.iter_rows(values_only=True)]
        rows = [row for row in rows if any(row)]
        parts.append(f"## {sheet.title}\n")
        if not rows:
            parts.append("_(empty sheet)_\n")
            continue
        width = max(i + 1 for row in rows for i, cell in enumerate(row) if cell)
        rows = [row[:width] + [""] * (width - len(row)) for row in rows]
        lines = ["| " + " | ".join(rows[0]) + " |", "|" + "---|" * width]
        lines += ["| " + " | ".join(row) + " |" for row in rows[1:]]
        parts.append("\n".join(lines) + "\n")
    return "\n".join(parts)


def convert(file: DriveFile, drive: DriveClient, gemini: Gemini) -> tuple[str, str]:
    """Return (markdown, engine)."""
    path = PurePosixPath(file.rel_path)
    if file.mime_type == MIME_DOC:
        try:
            text = drive.export(file, "text/markdown").decode("utf-8")
        except DriveError as exc:
            if "exportSizeLimitExceeded" not in str(exc):
                raise
            pdf = drive.export(file, "application/pdf")
            return gemini.ocr(pdf, ".pdf"), GEMINI_ENGINE
        return describe_images(_tidy(text), gemini), GDRIVE_ENGINE
    if file.mime_type == MIME_SHEET:
        return xlsx_to_markdown(drive.export(file, MIME_XLSX), path.stem), GDRIVE_ENGINE
    if file.mime_type == MIME_SLIDES:
        return _tidy(drive.export(file, "text/plain").decode("utf-8")), GDRIVE_ENGINE
    return gemini.ocr(drive.download(file), path.suffix), GEMINI_ENGINE
