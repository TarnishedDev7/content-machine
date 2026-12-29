"""Split text into small, titled pieces with line numbers.

A search result points at one piece (one knowledge entry, one post, a page or two of a PDF)
and the lines it sits on, so Claude reads those lines instead of the whole file.
"""

import re
from dataclasses import dataclass
from typing import Any

import yaml

from src.ingestion.readers import PAGE_LINE

MAX_WORDS = 300  # a piece longer than this is split at paragraph breaks...
TARGET_WORDS = 220  # ...into parts of about this size

_FRONT_MATTER = re.compile(r"\A---\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_FENCE = re.compile(r"^\s*(```|~~~)")
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_DATE_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}[_-]")

NumberedLine = tuple[int, str]  # (0-based index in the file's lines, text)


@dataclass(frozen=True)
class Chunk:
    heading: str
    body: str
    line_start: int  # 1-based, inclusive, in the file Claude reads
    line_end: int
    page: int | None = None


@dataclass(frozen=True)
class Document:
    title: str
    context: str  # words about the whole file (title, topic, tags, author, folder)
    chunks: list[Chunk]


def split_front_matter(text: str) -> tuple[dict[str, Any], str, int]:
    """Front matter, the rest of the text, and how many lines the front matter took."""
    match = _FRONT_MATTER.match(text)
    if not match:
        return {}, text, 0
    try:
        meta = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError:
        meta = {}
    consumed = match.group(0)
    return (meta if isinstance(meta, dict) else {}), text[len(consumed) :], consumed.count("\n")


def title_from_name(stem: str) -> str:
    """'2026-12-10_cellulite-supplements' -> 'cellulite supplements'."""
    return _DATE_PREFIX.sub("", stem).replace("_", " ").replace("-", " ").strip() or stem


def chunk_markdown(text: str, fallback_title: str, folder: str = "", *, keep_intro: bool = True) -> Document:
    """Markdown: one piece per `## ` section (one knowledge entry, one library entry), plus
    the text before the first section (a post, a page intro). Front matter feeds the context.

    keep_intro=False drops the text before the first section: on knowledge and library pages
    it's only a title and summary, which the catalog already lists. A "## Notes" section
    stays with the text above it, so a post and the notes about it come back as one result.
    """
    meta, body, offset = split_front_matter(text)
    lines = _HTML_COMMENT.sub(lambda m: "\n" * m.group(0).count("\n"), body).split("\n")

    title: str | None = None
    h1_index: int | None = None
    sections: list[int] = []
    in_fence = False
    for index, line in enumerate(lines):
        if _FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if line.startswith("## "):
            sections.append(index)
        elif line.startswith("# ") and title is None and not sections:
            title, h1_index = line[2:].strip(), index

    title = title or _text(meta.get("title")) or _text(meta.get("topic")) or fallback_title
    tags = meta.get("tags")
    parts = (
        title,
        _text(meta.get("topic")),
        " ".join(_text(tag) for tag in tags if tag) if isinstance(tags, list) else "",
        _text(meta.get("author")),
        folder.replace("_", " "),
    )
    context = " ".join(dict.fromkeys(part for part in parts if part))

    # (heading, numbered lines, line of the heading) for the intro and each section
    blocks: list[tuple[str, list[NumberedLine], int | None]] = []
    bounds = [0, *sections, len(lines)]
    for start, end in zip(bounds, bounds[1:]):
        if start == end:
            continue
        if start in sections:
            heading = lines[start][3:].strip()
            numbered = [(i, lines[i]) for i in range(start + 1, end)]
            if heading.lower() == "notes" and blocks and blocks[-1][2] is None:
                intro_heading, intro_lines, _ = blocks[-1]
                blocks[-1] = (intro_heading, intro_lines + [(start, lines[start])] + numbered, None)
                continue
            blocks.append((heading, numbered, start))
        else:
            if not keep_intro:
                continue
            blocks.append((title, [(i, lines[i]) for i in range(start, end) if i != h1_index], None))

    chunks: list[Chunk] = []
    for heading, numbered, first in blocks:
        chunks.extend(_pieces(heading, numbered, offset, first_line=first))
    return Document(title=title, context=context, chunks=chunks)


def chunk_plain(text: str, title: str, folder: str = "") -> Document:
    """Converted text (PDF, Word, subtitles, CSV): pieces of about TARGET_WORDS words that
    don't cross a heading, labelled with the page they start on."""
    lines = text.split("\n")
    page_at: list[int | None] = []
    page: int | None = None
    for line in lines:
        page_match = PAGE_LINE.match(line.strip())
        if page_match:
            page = int(page_match.group(1))
        page_at.append(page)

    chunks: list[Chunk] = []
    heading: str | None = None
    heading_line: int | None = None
    section: list[NumberedLine] = []

    def flush() -> None:
        chunks.extend(_pieces(heading, section, 0, first_line=heading_line, page_at=page_at, title=title))

    for index, line in enumerate(lines):
        stripped = line.strip()
        if PAGE_LINE.match(stripped):
            section.append((index, ""))  # a page break ends a paragraph
            continue
        heading_match = _HEADING.match(stripped)
        if heading_match:
            flush()
            heading, heading_line, section = heading_match.group(2), index, []
            continue
        section.append((index, line))
    flush()
    return Document(title=title, context=" ".join(p for p in (title, folder.replace("_", " ")) if p), chunks=chunks)


def _pieces(
    heading: str | None,
    numbered: list[NumberedLine],
    offset: int,
    *,
    first_line: int | None = None,
    page_at: list[int | None] | None = None,
    title: str = "",
) -> list[Chunk]:
    """Turn one section into one or more chunks, keeping exact line numbers (and pages)."""
    content = list(numbered)
    while content and not content[0][1].strip():
        content.pop(0)
    while content and not content[-1][1].strip():
        content.pop()
    if not content:
        if first_line is None or heading is None:
            return []
        line = first_line + 1 + offset
        return [Chunk(heading, "", line, line, page_at[first_line] if page_at else None)]

    chunks: list[Chunk] = []
    for number, part in enumerate(_pack(_units(content)), start=1):
        start = first_line if (number == 1 and first_line is not None) else part[0][0]
        page = page_at[part[0][0]] if page_at else None
        if heading:
            label = heading if number == 1 else f"{heading} ({number})"
        elif page is not None:
            label = f"{title}, page {page}"
        else:
            label = title if number == 1 else f"{title} ({number})"
        body = "\n".join(text for _, text in part).strip()
        chunks.append(Chunk(label, body, start + 1 + offset, part[-1][0] + 1 + offset, page))
    return chunks


def _units(numbered: list[NumberedLine]) -> list[list[NumberedLine]]:
    """Paragraphs (split at blank lines). An oversized paragraph is split into its lines,
    and an oversized single line into runs of words, so no piece gets huge."""
    paragraphs: list[list[NumberedLine]] = []
    current: list[NumberedLine] = []
    for index, text in numbered:
        if text.strip():
            current.append((index, text))
        elif current:
            paragraphs.append(current)
            current = []
    if current:
        paragraphs.append(current)

    units: list[list[NumberedLine]] = []
    for paragraph in paragraphs:
        if _words(paragraph) <= MAX_WORDS:
            units.append(paragraph)
            continue
        for index, text in paragraph:
            words = text.split()
            if len(words) <= MAX_WORDS:
                units.append([(index, text)])
            else:
                units.extend(
                    [(index, " ".join(words[i : i + TARGET_WORDS]))] for i in range(0, len(words), TARGET_WORDS)
                )
    return units


def _pack(units: list[list[NumberedLine]]) -> list[list[NumberedLine]]:
    """Group consecutive units into parts of about TARGET_WORDS words."""
    if sum(_words(unit) for unit in units) <= MAX_WORDS:
        return [[line for unit in units for line in unit]]
    parts: list[list[NumberedLine]] = []
    current: list[NumberedLine] = []
    count = 0
    for unit in units:
        size = _words(unit)
        if current and count + size > TARGET_WORDS:
            parts.append(current)
            current, count = [], 0
        current.extend(unit)
        count += size
    if current:
        parts.append(current)
    return parts


def _words(lines: list[NumberedLine]) -> int:
    return sum(len(text.split()) for _, text in lines)


def _text(value: object) -> str:
    return "" if value is None else str(value).strip()
