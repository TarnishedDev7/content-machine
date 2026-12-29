from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from src.cli import app

runner = CliRunner()
WIDE = {"COLUMNS": "200"}  # keep Rich tables from wrapping in captured output


def _run(project_dir: Path, *args: str) -> Any:
    return runner.invoke(app, ["--config", str(project_dir / "config.yaml"), *args], env=WIDE)


def test_help_lists_the_commands() -> None:
    result = runner.invoke(app, ["--help"], env=WIDE)
    assert result.exit_code == 0
    for command in ("init", "doctor", "check", "index", "search", "extract", "lint"):
        assert command in result.output


def test_init_then_doctor(project_dir: Path) -> None:
    first = _run(project_dir, "init")
    assert first.exit_code == 0, first.output
    assert (project_dir / "brain" / "my_content" / "posts").is_dir()
    assert "already in place" in _run(project_dir, "init").output

    doctor = _run(project_dir, "doctor")
    assert doctor.exit_code == 0, doctor.output
    assert "Brand identity" in doctor.output
    assert "someone else's" in doctor.output


def test_check_passes_clean_drafts_and_fails_broken_ones(project_dir: Path) -> None:
    drafts = project_dir / "content" / "drafts"
    drafts.mkdir(parents=True)
    tags = "---\nframe: educational\nfunnel: mof\npillar: klaviyo\npost_type: tip\nformat: single\n---\n"
    (drafts / "good.md").write_text(tags + "Put the code in the first line.\n", encoding="utf-8")

    clean = _run(project_dir, "check")
    assert clean.exit_code == 0, clean.output
    assert "1 draft(s): 0 error(s), 0 warning(s)" in clean.output

    (drafts / "bad.md").write_text(tags + "Time to unlock growth.\n", encoding="utf-8")
    broken = _run(project_dir, "check")
    assert broken.exit_code == 1
    assert 'banned phrase "unlock"' in broken.output


def test_check_reports_paths_that_dont_exist(project_dir: Path) -> None:
    result = _run(project_dir, "check", str(project_dir / "nope.md"))
    assert result.exit_code == 1
    assert "not found" in result.output


def test_a_broken_config_exits_with_a_clear_message(project_dir: Path) -> None:
    (project_dir / "config.yaml").write_text("sources: []\n", encoding="utf-8")
    result = _run(project_dir, "doctor")
    assert result.exit_code == 2
    assert "config.yaml has" in result.output


def test_index_search_and_lint(project_dir: Path) -> None:
    _run(project_dir, "init")
    page = project_dir / "knowledge" / "email_marketing" / "welcome_flow.md"
    page.write_text(
        "# Welcome flow\n\nFirst emails.\n\n## Put the code in the first email\n- Do: code first\n"
        "- Source: `brain/thought_bank/x.md`\n- Confidence: yours\n",
        encoding="utf-8",
    )
    built = _run(project_dir, "index")
    assert built.exit_code == 0, built.output
    assert "1 new" in built.output
    assert "catalog.md rebuilt" in built.output

    found = _run(project_dir, "search", "welcome code", "--in", "knowledge")
    assert found.exit_code == 0, found.output
    assert "knowledge/email_marketing/welcome_flow.md:5-8" in found.output
    assert "[code]" in found.output
    assert _run(project_dir, "search", "welcome", "--in", "nowhere").exit_code == 2

    broken = _run(project_dir, "lint")
    assert broken.exit_code == 1
    assert "source not found: brain/thought_bank/x.md" in broken.output
    (project_dir / "brain" / "thought_bank" / "x.md").write_text("Code first.", encoding="utf-8")
    assert _run(project_dir, "lint").exit_code == 0


def test_extract_shows_an_outline(project_dir: Path, make_pdf: Any) -> None:
    _run(project_dir, "init")
    pdf = make_pdf(project_dir / "inbox" / "guide.pdf", ["Welcome flows that convert", "Winback timing"])
    result = _run(project_dir, "extract", str(pdf))
    assert result.exit_code == 0, result.output
    assert "2 pages · 6 words" in result.output
    assert "search_index/text/inbox/guide.pdf.txt" in result.output
    assert "note: inbox/guide.md (none yet)" in result.output
    assert "1. lines 2-5 · pages 1-2" in result.output

    image = project_dir / "inbox" / "shot.png"
    image.write_bytes(b"png")
    assert _run(project_dir, "extract", str(image)).exit_code == 1
