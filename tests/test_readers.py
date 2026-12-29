import os
from collections.abc import Callable
from pathlib import Path

import pytest
from docx import Document as WordDocument

from src.core.config import Settings
from src.ingestion import readers
from src.ingestion.outline import estimate_tokens, outline
from src.ingestion.readers import ReadError, cache_path, convert, readable_text

MakePdf = Callable[[Path, list[str]], Path]


def test_markdown_is_its_own_readable_file(settings: Settings, project_dir: Path) -> None:
    note = project_dir / "note.md"
    note.write_text("# Note\nHello", encoding="utf-8")
    assert readable_text(settings, note) == ("# Note\nHello", note)


def test_pdf_pages_are_marked(project_dir: Path, make_pdf: MakePdf) -> None:
    pdf = make_pdf(project_dir / "guide.pdf", ["Welcome flows", "SMS basics"])
    assert convert(pdf) == "[page 1]\nWelcome flows\n\n[page 2]\nSMS basics\n"


def test_converted_text_is_cached_until_the_original_changes(
    settings: Settings, project_dir: Path, make_pdf: MakePdf, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf = make_pdf(project_dir / "research" / "guide.pdf", ["First version"])
    text, read_path = readable_text(settings, pdf)
    assert read_path == cache_path(settings, pdf)
    assert read_path.is_relative_to(settings.paths.search_index)
    assert "First version" in read_path.read_text(encoding="utf-8")

    def must_not_convert(path: Path) -> str:
        raise AssertionError(f"{path} should have come from the cache")

    monkeypatch.setattr(readers, "convert", must_not_convert)
    assert readable_text(settings, pdf)[0] == text
    monkeypatch.undo()

    make_pdf(pdf, ["Second version"])
    stat = pdf.stat()
    os.utime(pdf, ns=(stat.st_atime_ns, stat.st_mtime_ns - 10_000_000_000))  # even an older copy is a change
    assert "Second version" in readable_text(settings, pdf)[0]


def test_word_files_keep_headings_lists_and_tables(project_dir: Path) -> None:
    document = WordDocument()
    document.add_heading("Flows playbook", level=0)
    document.add_heading("Welcome flow", level=1)
    document.add_paragraph("Send the first email right away.")
    document.add_paragraph("Code in email one", style="List Bullet")
    table = document.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "Day 0"
    table.rows[0].cells[1].text = "Welcome"
    path = project_dir / "playbook.docx"
    document.save(str(path))

    assert [line for line in convert(path).splitlines() if line] == [
        "# Flows playbook",
        "## Welcome flow",
        "Send the first email right away.",
        "- Code in email one",
        "Day 0 | Welcome",
    ]


def test_subtitles_keep_only_the_words(project_dir: Path) -> None:
    vtt = project_dir / "talk.vtt"
    vtt.write_text(
        "WEBVTT\n\n1\n00:00:01.000 --> 00:00:03.000\n<v Speaker>Welcome flows first.</v>\n\n"
        "2\n00:00:03.000 --> 00:00:05.000\nWelcome flows first.\nThen winback.\n",
        encoding="utf-8",
    )
    assert convert(vtt) == "Welcome flows first.\nThen winback.\n"
    srt = project_dir / "talk.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:03,000\nHello there\n", encoding="utf-8")
    assert convert(srt) == "Hello there\n"


def test_broken_and_unknown_files_raise_read_errors(project_dir: Path) -> None:
    broken = project_dir / "broken.pdf"
    broken.write_bytes(b"not really a pdf")
    with pytest.raises(ReadError):
        convert(broken)
    with pytest.raises(ReadError, match=".mp4"):
        convert(project_dir / "clip.mp4")


def test_outline_splits_long_text_into_parts_with_pages() -> None:
    paragraph = " ".join(["word"] * 100)
    text = "\n\n".join(f"[page {n}]\n{paragraph}\n\n{paragraph}" for n in range(1, 6))
    parts = outline(text, part_words=400)
    assert [part.words for part in parts] == [400, 400, 200]
    assert [part.pages for part in parts] == ["pages 1-2", "pages 3-4", "page 5"]
    assert text.split("\n")[parts[1].line_start - 1].startswith("word")


def test_outline_follows_headings() -> None:
    text = "# Intro\n" + "a " * 50 + "\n\n# Welcome flow\n" + "b " * 50 + "\n"
    parts = outline(text, part_words=120)
    assert [part.heading for part in parts] == ["Intro", "Welcome flow"]
    assert estimate_tokens(300) == 400
