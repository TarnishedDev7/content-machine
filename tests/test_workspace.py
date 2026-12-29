import csv
from pathlib import Path

from src.core.config import Settings
from src.core.schemas import PERFORMANCE_COLUMNS, Ownership
from src.core.workspace import (
    Status,
    count_entries,
    init_workspace,
    required_directories,
    run_doctor,
    source_inventory,
)
from src.retrieval.index import refresh

EXPECTED_FOLDERS = [
    "brain/identity",
    "brain/my_content/posts",
    "brain/my_content/top_performing",
    "brain/my_content/average_performing",
    "brain/my_content/underperforming",
    "brain/thought_bank/interviews",
    "brain/voice_transcripts",
    "research/competitors",
    "research/creators",
    "research/notes",
    "research/resources/email_marketing",
    "research/resources/klaviyo",
    "research/resources/sms",
    "research/resources/whatsapp",
    "research/resources/ecommerce",
    "research/resources/retention",
    "research/resources/mogul",
    "knowledge/email_marketing",
    "knowledge/sms",
    "knowledge/whatsapp",
    "knowledge/retention",
    "knowledge/klaviyo",
    "knowledge/ecommerce",
    "knowledge/mogul",
    "inbox",
    "library",
    "content/ideas",
    "content/drafts",
    "content/approved",
    "content/published",
    "analytics/imports",
    "analytics/reports",
    "search_index",
]


def test_init_creates_the_whole_structure(settings: Settings, project_dir: Path) -> None:
    assert init_workspace(settings).changed
    for folder in EXPECTED_FOLDERS:
        assert (project_dir / folder).is_dir(), folder
    assert all(folder.is_dir() for folder in required_directories(settings))


def test_init_writes_the_analytics_header(settings: Settings, project_dir: Path) -> None:
    init_workspace(settings)
    with (project_dir / "analytics" / "post_performance.csv").open(newline="", encoding="utf-8") as handle:
        assert tuple(next(csv.reader(handle))) == PERFORMANCE_COLUMNS


def test_init_is_idempotent_and_never_overwrites(settings: Settings, project_dir: Path) -> None:
    init_workspace(settings)
    csv_path = project_dir / "analytics" / "post_performance.csv"
    csv_path.write_text("custom\n", encoding="utf-8")
    assert not init_workspace(settings).changed
    assert csv_path.read_text(encoding="utf-8") == "custom\n"


def test_init_keeps_empty_folders_in_git(settings: Settings, project_dir: Path) -> None:
    init_workspace(settings)
    assert (project_dir / "brain" / "my_content" / "top_performing" / ".gitkeep").exists()


def test_doctor_on_a_fresh_project(settings: Settings) -> None:
    init_workspace(settings)
    report = run_doctor(settings)
    by_name = {check.name: check for check in report.checks}
    assert report.count(Status.FAIL) == 0
    assert by_name["CLAUDE.md"].status is Status.WARN  # the scratch project has none
    assert by_name["voice_profile.md"].status is Status.WARN  # brand files not written yet
    assert by_name["post_performance.csv"].status is Status.OK
    assert by_name["Index"].status is Status.INFO


def test_doctor_counts_fill_in_items(settings: Settings) -> None:
    init_workspace(settings)
    (settings.paths.identity / "voice_profile.md").write_text(
        "# Voice\n- [FILL IN: emoji]\n- [FILL IN: caps]\n", encoding="utf-8"
    )
    check = next(c for c in run_doctor(settings).checks if c.name == "voice_profile.md")
    assert check.status is Status.INFO
    assert check.detail.startswith("2 ")


def test_doctor_flags_unsupported_files(settings: Settings) -> None:
    init_workspace(settings)
    (settings.source("competitors").path / "clip.mp4").write_bytes(b"mp4")
    check = next(c for c in run_doctor(settings).checks if c.name == "competitors")
    assert check.status is Status.WARN
    assert ".mp4" in check.detail


def test_doctor_flags_screenshots_without_a_note(settings: Settings) -> None:
    init_workspace(settings)
    folder = settings.source("competitors").path / "somehandle"
    folder.mkdir()
    (folder / "2026-12-10_post.png").write_bytes(b"png")
    check = next(c for c in run_doctor(settings).checks if c.name == "competitors")
    assert check.status is Status.WARN
    assert "no note" in check.detail

    (folder / "2026-12-10_post.md").write_text("The post, transcribed.", encoding="utf-8")
    assert not [c for c in run_doctor(settings).checks if c.name == "competitors"]


def test_doctor_counts_knowledge_and_the_inbox(settings: Settings) -> None:
    init_workspace(settings)
    topic = settings.paths.knowledge / "email_marketing" / "welcome_flow.md"
    topic.write_text("# Welcome flow\n<!-- ## template -->\n## Code first\n## Story second\n", encoding="utf-8")
    (settings.paths.inbox / "guide.pdf").write_bytes(b"%PDF")

    by_name = {check.name: check for check in run_doctor(settings).checks}
    assert by_name["email_marketing/"].detail == "1 topic(s), 2 entries"
    assert by_name["sms/"].detail == "nothing yet"
    assert by_name["index.md"].status is Status.WARN  # the scratch project has no knowledge files
    assert by_name["Inbox"].status is Status.INFO
    assert by_name["Inbox"].detail.startswith("1 ")


def test_doctor_shows_resources_not_read_yet_and_the_index(settings: Settings) -> None:
    init_workspace(settings)
    resources = settings.source("resources").path / "email_marketing"
    (resources / "2026-12-10_guide.txt").write_text("Send the welcome email right away.", encoding="utf-8")

    by_name = {check.name: check for check in run_doctor(settings).checks}
    assert by_name["Not read yet"].status is Status.INFO
    assert by_name["Not read yet"].detail.startswith("1 resource(s)")
    assert by_name["catalog.md"].status is Status.INFO

    (resources / "2026-12-10_guide.md").write_text("# Guide\nSummary.", encoding="utf-8")
    refresh(settings)
    by_name = {check.name: check for check in run_doctor(settings).checks}
    assert "Not read yet" not in by_name
    assert by_name["Index"].status is Status.OK
    assert by_name["Index"].detail.startswith("2 files")


def test_source_inventory_counts_files_and_shows_ownership(settings: Settings) -> None:
    init_workspace(settings)
    handle_dir = settings.source("competitors").path / "somehandle"
    handle_dir.mkdir()
    (handle_dir / "2026-12-10_post.md").write_text("A post", encoding="utf-8")
    inventory = {item.name: item for item in source_inventory(settings)}
    assert inventory["competitors"].stats.supported_total == 1
    assert inventory["competitors"].ownership is Ownership.EXTERNAL
    assert inventory["my_posts"].voice_eligible


def test_count_entries_ignores_templates_in_comments() -> None:
    text = "# Hooks\n<!-- template\n## <name>\n-->\n## First\n## Second\n"
    assert count_entries(text) == 2
