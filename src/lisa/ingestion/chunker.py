"""Heading-aware Markdown chunking."""

import re

_HEADING_RE = re.compile(r"^#{1,6}\s")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")


def _sections(text: str) -> list[str]:
    """Split before every heading that is not inside a code fence."""
    sections: list[str] = []
    current: list[str] = []
    fenced = False
    for line in text.splitlines(keepends=True):
        if _FENCE_RE.match(line):
            fenced = not fenced
        elif not fenced and _HEADING_RE.match(line) and current:
            sections.append("".join(current))
            current = []
        current.append(line)
    if current:
        sections.append("".join(current))
    return sections


def _split_long(text: str, size: int, overlap: int) -> list[str]:
    """Cut at paragraph, line or word boundaries, repeating `overlap` characters."""
    pieces = []
    start = 0
    while len(text) - start > size:
        window = text[start : start + size]
        cut = size
        for separator in ("\n\n", "\n", " "):
            position = window.rfind(separator)
            if position > max(overlap, size // 2):
                cut = position + len(separator)
                break
        pieces.append(text[start : start + cut])
        start += cut - overlap
    pieces.append(text[start:])
    return pieces


def chunk_markdown(text: str, size: int, overlap: int) -> list[str]:
    """Pack whole sections up to `size` characters; longer sections are split."""
    if size <= 0 or not 0 <= overlap < size:
        raise ValueError("chunk_size must be positive and chunk_overlap smaller than it")
    chunks: list[str] = []
    current = ""
    for section in _sections(text):
        if current and len(current) + len(section) > size:
            chunks.append(current)
            current = ""
        if len(section) > size:
            chunks.extend(_split_long(section, size, overlap))
        else:
            current += section
    chunks.append(current)
    return [chunk.strip() for chunk in chunks if chunk.strip()]
