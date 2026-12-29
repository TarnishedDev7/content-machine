from collections.abc import Callable
from pathlib import Path

import pytest

from src.core.config import Settings
from src.core.workspace import init_workspace
from src.retrieval.index import (
    PER_FILE,
    UnknownCollection,
    build_match,
    database_path,
    duplicates_of,
    refresh,
    resolve_collections,
    search,
)

MakePdf = Callable[[Path, list[str]], Path]

KNOWLEDGE_PAGE = """# Winback

Bringing lapsed customers back.

## Wait 60 days before the first win-back email
- Do: start the flow at day 60
- Source: `research/resources/retention/2026-12-10_guide.md`, 2026-12-10
- Confidence: one source
"""


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _project(settings: Settings, make_pdf: MakePdf) -> None:
    """Six files: a knowledge page, your post, a competitor's post, a PDF and its note, a draft."""
    init_workspace(settings)
    _write(settings.paths.knowledge / "retention" / "winback.md", KNOWLEDGE_PAGE)
    _write(
        settings.source("my_posts").path / "posts" / "2026-12-10_welcome.md",
        "---\nauthor: me\n---\nEcom bros,\n\nPut the welcome code in the first line.\n",
    )
    _write(
        settings.source("competitors").path / "rival" / "2026-12-10_welcome.md",
        '---\nauthor: "@rival"\n---\nYour welcome code belongs in the subject line.\n',
    )
    resources = settings.source("resources").path / "retention"
    make_pdf(resources / "2026-12-10_guide.pdf", ["Winback timing matters", "Sunset unengaged profiles"])
    _write(resources / "2026-12-10_guide.md", "---\ntitle: Retention guide\n---\nA guide to winback timing.\n")
    _write(settings.paths.content / "drafts" / "2026-12-10_draft.md", "---\nframe: educational\n---\nWelcome code draft.\n")


def test_refresh_reads_new_files_once(settings: Settings, make_pdf: MakePdf) -> None:
    _project(settings, make_pdf)
    first = refresh(settings)
    assert len(first.added) == 6
    assert first.chunks >= 6
    second = refresh(settings)
    assert not second.changed
    assert second.unchanged == 6


def test_refresh_notices_edits_and_deletions(settings: Settings, make_pdf: MakePdf) -> None:
    _project(settings, make_pdf)
    refresh(settings)
    page = settings.paths.knowledge / "retention" / "winback.md"
    page.write_text(KNOWLEDGE_PAGE.replace("60 days", "45 to 50 days"), encoding="utf-8")
    (settings.source("resources").path / "retention" / "2026-12-10_guide.md").unlink()

    report = refresh(settings)
    assert report.updated == ["knowledge/retention/winback.md"]
    assert report.removed == ["research/resources/retention/2026-12-10_guide.md"]
    assert search(settings, "45 days").hits[0].path == "knowledge/retention/winback.md"


def test_a_search_points_at_the_lines_to_read(settings: Settings, make_pdf: MakePdf) -> None:
    _project(settings, make_pdf)
    hit = search(settings, "winback email timing", within=["knowledge"]).hits[0]  # "winback" finds "win-back"
    lines = (settings.root / hit.path).read_text(encoding="utf-8").split("\n")
    assert lines[hit.line_start - 1] == "## Wait 60 days before the first win-back email"
    assert hit.label == "facts"


def test_default_search_leaves_out_drafts_and_raw_originals(settings: Settings, make_pdf: MakePdf) -> None:
    _project(settings, make_pdf)
    query = "welcome code winback timing"
    paths = {hit.path for hit in search(settings, query, limit=20).hits}
    assert "content/drafts/2026-12-10_draft.md" not in paths
    assert "research/resources/retention/2026-12-10_guide.pdf" not in paths
    assert "research/resources/retention/2026-12-10_guide.md" in paths

    wider = search(settings, query, within=["content", "research"], include_raw=True, limit=20)
    raw = next(hit for hit in wider.hits if hit.kind == "raw")
    assert raw.path == "research/resources/retention/2026-12-10_guide.pdf"
    assert raw.page == 1
    assert raw.read_path.startswith("search_index/text/")
    assert any(hit.path == "content/drafts/2026-12-10_draft.md" for hit in wider.hits)


def test_voice_search_only_returns_the_owners_words(settings: Settings, make_pdf: MakePdf) -> None:
    _project(settings, make_pdf)
    hits = search(settings, "welcome code", voice_only=True).hits
    assert [hit.path for hit in hits] == ["brain/my_content/posts/2026-12-10_welcome.md"]
    assert hits[0].label == "your voice"


def test_queries_with_odd_characters_are_safe(settings: Settings, make_pdf: MakePdf) -> None:
    _project(settings, make_pdf)
    for query in ['a/b "test', "NEAR(x y) OR -flow*", "c++ :: ^ $", "   ", "the and of"]:
        search(settings, query)  # must not raise
    assert not search(settings, "the and of").terms


def test_build_match_quotes_terms_and_adds_synonyms() -> None:
    match, terms = build_match('"welcome flow" for winback', [["winback", "win-back"]])
    assert terms == ["welcome flow", "winback", "win back"]
    assert match == '"welcome flow" OR "winback" OR "win back"'


def test_collections_and_groups(settings: Settings) -> None:
    brain = {c.name for c in resolve_collections(settings, ["brain"])}
    assert brain == {"my_posts", "thought_bank", "voice_transcripts"}
    assert {c.name for c in resolve_collections(settings, voice_only=True)} == brain
    assert "drafts" not in {c.name for c in resolve_collections(settings)}
    with pytest.raises(UnknownCollection, match="competitors"):
        resolve_collections(settings, ["competitorz"])


def test_a_topic_searches_its_knowledge_and_resource_folders(settings: Settings) -> None:
    init_workspace(settings)
    _write(
        settings.paths.knowledge / "mogul" / "content_vehicles.md",
        "# Vehicles\n\nPost formats.\n\n## Checklist screenshot\n- Do: four sections\n",
    )
    _write(
        settings.source("resources").path / "mogul" / "2026-12-10_workbook.md",
        "---\ntitle: Workbook\n---\nA checklist vehicle.\n",
    )
    _write(settings.paths.knowledge / "klaviyo" / "audit.md", "# Audit\n\nAudits.\n\n## Audit checklist\n- Do: flows\n")

    result = search(settings, "checklist", within=["mogul"])
    assert result.topics == ("mogul",)
    assert {hit.path for hit in result.hits} == {
        "knowledge/mogul/content_vehicles.md",
        "research/resources/mogul/2026-12-10_workbook.md",
    }
    assert len({hit.path for hit in search(settings, "checklist", within=["mogul", "klaviyo"]).hits}) == 3
    assert {c.name for c in resolve_collections(settings, ["mogul"])} == {"knowledge", "resources"}
    assert not search(settings, "checklist", within=["mogul"], voice_only=True).hits  # never your voice
    with pytest.raises(UnknownCollection, match="or a topic: .*mogul"):
        search(settings, "checklist", within=["mogull"])


def test_one_file_cannot_crowd_out_the_rest(settings: Settings) -> None:
    init_workspace(settings)
    entries = "\n".join(f"## Welcome tip {n}\n- Do: welcome email {n}\n" for n in range(6))
    _write(settings.paths.knowledge / "email_marketing" / "welcome.md", "# Welcome\n\nTips.\n\n" + entries)
    assert len(search(settings, "welcome").hits) == PER_FILE


def test_duplicate_resources_are_spotted(settings: Settings) -> None:
    init_workspace(settings)
    _write(settings.source("resources").path / "email_marketing" / "a.txt", "Send   the WELCOME email now.")
    refresh(settings)
    copy = settings.paths.inbox / "b.txt"
    copy.write_text("send the welcome email now.", encoding="utf-8")
    assert duplicates_of(settings, copy) == ["research/resources/email_marketing/a.txt"]


def test_a_damaged_index_is_rebuilt(settings: Settings, make_pdf: MakePdf) -> None:
    _project(settings, make_pdf)
    database_path(settings).parent.mkdir(parents=True, exist_ok=True)
    database_path(settings).write_bytes(b"garbage, not a database")
    assert len(refresh(settings).added) == 6
