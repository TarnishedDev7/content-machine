from collections.abc import Callable
from pathlib import Path

from src.core.config import Settings, load_settings
from src.core.workspace import init_workspace
from src.knowledge.wiki import Severity, lint, load_pages, render_catalog, write_catalog

GOOD_PAGE = """# Welcome flow

What the first emails after sign-up should do.

Related: [Flows](flows.md)

## Put the code in the first email
- Do: give the code right away
- Source: `brain/thought_bank/2026-12-10_welcome.md`, 2026-12-10
- Confidence: yours
"""


def _write(settings: Settings, relative: str, text: str) -> Path:
    path = settings.root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _base(settings: Settings) -> None:
    init_workspace(settings)
    _write(settings, "brain/thought_bank/2026-12-10_welcome.md", "Code first, always.")
    _write(settings, "knowledge/email_marketing/welcome_flow.md", GOOD_PAGE)
    _write(settings, "knowledge/email_marketing/flows.md", "# Flows\n\nWhich flows to build first.\n")


def test_catalog_lists_pages_by_domain(settings: Settings) -> None:
    _base(settings)
    catalog = render_catalog(settings, load_pages(settings))
    assert (
        "- [Welcome flow](email_marketing/welcome_flow.md): What the first emails after sign-up should do. (1)"
        in catalog
    )
    assert "2 pages · 1 entry · 0 numbers" in catalog
    assert "## whatsapp\nNothing yet." in catalog


def test_catalog_is_only_rewritten_when_it_changes(settings: Settings) -> None:
    _base(settings)
    path, changed = write_catalog(settings)
    assert changed and path.name == "catalog.md"
    assert write_catalog(settings) == (path, False)


def test_a_healthy_knowledge_base_passes(settings: Settings) -> None:
    _base(settings)
    assert [issue for issue in lint(settings) if issue.severity is not Severity.INFO] == []


def test_lint_finds_what_needs_fixing(settings: Settings) -> None:
    _base(settings)
    _write(
        settings,
        "knowledge/retention/winback.md",
        "# Winback\n\n## Wait 60 days\n- Do: wait\n\n## Put the code in the first email\n- Do: x\n"
        "- Source: `research/resources/missing.md`\n- Confidence: maybe\n\nSee [Ghost](ghost.md)\n",
    )
    _write(settings, "knowledge/stray.md", "# Stray\n")
    issues = lint(settings)
    report = "\n".join(f"{issue.severity.value} {issue.where} {issue.message}" for issue in issues)
    assert 'error knowledge/retention/winback.md:3 "Wait 60 days" has no Source line' in report
    assert "source not found: research/resources/missing.md" in report
    assert "broken link: ghost.md" in report
    assert 'unknown Confidence "maybe"' in report
    assert "no one-line summary" in report
    assert "is also at knowledge/retention/winback.md:6" in report
    assert "page outside the domain folders" in report
    assert issues[0].severity is Severity.ERROR


def test_yours_must_cite_your_own_files(settings: Settings) -> None:
    _base(settings)
    _write(settings, "research/resources/email_marketing/2026-12-10_guide.md", "A guide.")
    _write(
        settings,
        "knowledge/email_marketing/popups.md",
        "# Pop-ups\n\nForms.\n\n## Test the offer\n"
        "- Source: `research/resources/email_marketing/2026-12-10_guide.md`\n- Confidence: yours\n",
    )
    assert any('Confidence is "yours"' in issue.message for issue in lint(settings))


def test_lint_lists_resources_not_read_yet(settings: Settings, make_pdf: Callable[[Path, list[str]], Path]) -> None:
    _base(settings)
    folder = settings.source("resources").path / "sms"
    make_pdf(folder / "2026-12-10_sms-guide.pdf", ["SMS"])
    (folder / "2026-12-10_flow.png").write_bytes(b"png")
    (settings.paths.inbox / "new.pdf").write_bytes(b"%PDF")
    infos = {issue.path for issue in lint(settings) if issue.severity is Severity.INFO}
    assert infos == {
        "research/resources/sms/2026-12-10_flow.png",
        "research/resources/sms/2026-12-10_sms-guide.pdf",
        "inbox",
    }


def test_the_real_knowledge_base_has_no_errors() -> None:
    errors = [issue for issue in lint(load_settings()) if issue.severity is Severity.ERROR]
    assert errors == [], "\n".join(f"{issue.where}: {issue.message}" for issue in errors)
