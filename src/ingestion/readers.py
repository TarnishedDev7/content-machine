"""Turn any readable file into plain text that can be searched and read in parts.

Markdown and plain text are read as they are. PDFs, Word files, subtitles and CSVs are
converted once and the text is cached under the search index folder, so Claude can read
pages 40-45 of a long PDF without reading (or paying tokens for) the whole thing.
"""

import os
import re
from pathlib import Path

from src.core.config import Settings

TEXT_EXTENSIONS = frozenset({".md", ".markdown", ".txt"})
CONVERTED_EXTENSIONS = frozenset({".pdf", ".docx", ".csv", ".vtt", ".srt"})

# Each PDF page starts with a line like "[page 12]", so search results and notes can cite pages.
PAGE_LINE = re.compile(r"^\[page (\d+)\]$")

_TIMESTAMP = re.compile(r"^\d{1,2}:\d{2}(?::\d{2})?[.,]\d{1,3}\s+-->")
_CUE_NUMBER = re.compile(r"^\d+$")
_SUBTITLE_TAG = re.compile(r"<[^>]+>")
_MANY_BLANKS = re.compile(r"\n{3,}")


class ReadError(RuntimeError):
    """A file couldn't be read (damaged, password-protected, or an unknown type)."""


def is_readable(path: Path) -> bool:
    return path.suffix.lower() in TEXT_EXTENSIONS | CONVERTED_EXTENSIONS


def convert(path: Path) -> str:
    """The text of a file. Raises ReadError when it can't be read."""
    suffix = path.suffix.lower()
    if suffix in TEXT_EXTENSIONS:
        return path.read_text(encoding="utf-8", errors="replace")
    if suffix == ".pdf":
        return _pdf(path)
    if suffix == ".docx":
        return _docx(path)
    if suffix in (".vtt", ".srt"):
        return _subtitles(path.read_text(encoding="utf-8-sig", errors="replace"))
    if suffix == ".csv":
        return path.read_text(encoding="utf-8-sig", errors="replace")
    raise ReadError(f"can't read {suffix or 'files without an extension'}")


def cache_path(settings: Settings, path: Path) -> Path:
    """Where the converted text of `path` is kept (under the search index folder)."""
    relative = settings.relative(path)
    if Path(relative).is_absolute():  # outside the project: keep it apart, by name
        relative = f"_outside/{path.name}"
    return settings.paths.search_index / "text" / f"{relative}.txt"


def readable_text(settings: Settings, path: Path, *, force: bool = False) -> tuple[str, Path]:
    """The text of a file and the file to read it from.

    Markdown and text files are their own readable file. Anything else is converted once
    and cached; the cache is reused until the original changes.
    """
    if path.suffix.lower() in TEXT_EXTENSIONS:
        return convert(path), path
    cache = cache_path(settings, path)
    original = path.stat()
    # The cache gets the original's timestamp, so any change to the original (even an
    # older copy put in its place) makes the timestamps differ and triggers a fresh read.
    if not force and cache.is_file() and cache.stat().st_mtime_ns == original.st_mtime_ns:
        return cache.read_text(encoding="utf-8"), cache
    text = convert(path)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(text, encoding="utf-8")
    os.utime(cache, ns=(original.st_atime_ns, original.st_mtime_ns))
    return text, cache


def _clean(text: str) -> str:
    lines = [line.rstrip() for line in text.replace("\x00", "").replace("\r\n", "\n").split("\n")]
    return _MANY_BLANKS.sub("\n\n", "\n".join(lines)).strip()


def _pdf(path: Path) -> str:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(path)
        if reader.is_encrypted and not reader.decrypt(""):
            raise ReadError("the PDF is password-protected")
        pages = list(reader.pages)
    except (PdfReadError, OSError, ValueError) as exc:
        raise ReadError(f"couldn't open the PDF ({exc})") from exc
    parts: list[str] = []
    for number, page in enumerate(pages, start=1):
        try:
            text = page.extract_text() or ""
        except Exception:  # pypdf raises many kinds of errors on odd pages; keep the rest
            text = ""
        parts.append(f"[page {number}]\n{_clean(text)}".rstrip())
    return "\n\n".join(parts) + "\n"


def _docx(path: Path) -> str:
    from docx import Document
    from docx.opc.exceptions import PackageNotFoundError
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    try:
        document = Document(str(path))
    except (PackageNotFoundError, OSError, ValueError, KeyError) as exc:
        raise ReadError(f"couldn't open the Word file ({exc})") from exc

    lines: list[str] = []
    for child in document.element.body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            paragraph = Paragraph(child, document)
            text = paragraph.text.strip()
            if not text:
                continue
            style = (paragraph.style.name if paragraph.style is not None else "") or ""
            lines.append(_docx_line(text, style))
        elif tag == "tbl":
            for row in Table(child, document).rows:
                cells = [cell.text.strip().replace("\n", " ") for cell in row.cells]
                if any(cells):
                    lines.append(" | ".join(cells))
    return "\n\n".join(lines) + "\n"


def _docx_line(text: str, style: str) -> str:
    """Word headings become markdown headings, so outlines and search can use them."""
    if style == "Title":
        return f"# {text}"
    match = re.match(r"Heading (\d)", style)
    if match:
        return f"{'#' * min(int(match.group(1)) + 1, 6)} {text}"
    if "List" in style:
        return f"- {text}"
    return text


def _subtitles(raw: str) -> str:
    """Spoken text only: no cue numbers, timestamps, styling tags or repeated caption lines."""
    lines: list[str] = []
    for line in raw.splitlines():
        text = _SUBTITLE_TAG.sub("", line).strip()
        if (
            not text
            or text == "WEBVTT"
            or text.startswith(("NOTE", "Kind:", "Language:"))
            or _CUE_NUMBER.match(text)
            or _TIMESTAMP.match(text)
        ):
            continue
        if lines and lines[-1] == text:  # auto-captions repeat lines
            continue
        lines.append(text)
    return "\n".join(lines) + "\n"
