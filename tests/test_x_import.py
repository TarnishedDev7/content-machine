import csv
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from src.analytics.importer import (
    apply_import,
    how_same,
    normalize,
    plan_import,
    set_front_matter,
    slugify,
    upsert_note,
    write_unsorted_report,
    yaml_scalar,
)
from src.analytics.sorting import read_sorting
from src.analytics.x_export import ExportError, group_threads, merge_exports, posted_at, read_export, x_id_from_url
from src.cli import app
from src.core.config import ConfigError, Settings, load_settings

_X_EPOCH_MS = 1288834974657
TODAY = date(2026, 12, 10)
START = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
HEADER = [
    "Post id", "Date", "Post text", "Post Link", "Impressions", "Likes", "Engagements", "Bookmarks",
    "Shares", "New follows", "Replies", "Reposts", "Profile visits", "Detail Expands", "URL Clicks",
    "Hashtag Clicks", "Permalink Clicks", "Media views", "Video views",
]  # fmt: skip
SORTING_HEADER = "x_id,kind,parent,frame,pillar,post_type,format,hook_type,tone,promo,topic,tags\n"
LONG = "Your welcome flow's job isn't to convert. It's to build the relationship that converts on send 5."


def xid(minutes: float) -> str:
    """An X id for a post made `minutes` after START."""
    ms = int((START + timedelta(minutes=minutes)).timestamp() * 1000)
    return str((ms - _X_EPOCH_MS) << 22)


def export_row(x_id: str, text: str, views: int, **extra: Any) -> dict[str, Any]:
    row = dict.fromkeys(HEADER, 0)
    row.update({"Post id": x_id, "Date": "Tue, Nov 10, 2026", "Post text": text, "Impressions": views})
    row.update({"Post Link": f"https://x.com/me/status/{x_id}", "Media views": "", "Video views": ""})
    row.update(extra)
    return row


def write_export(path: Path, rows: list[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=HEADER)
        writer.writeheader()
        writer.writerows(rows)
    return path


def write_post(root: Path, folder: str, slug: str, text: str, views: int) -> Path:
    path = root / "brain" / "my_content" / folder / f"2026-12-10_{slug}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    front = (
        "---\nauthor: me\npublished: 2026-11-10\ncaptured: 2026-12-10\ntopic: test\nframe: educational\n"
        "pillar: email_marketing\npost_type: tip\nformat: single\nhook_type: callout\ntone: direct\n"
        f"tags: [flows]\norigin: handwritten\nimpressions: {views}\nlikes: 2\n---\n"
    )
    path.write_text(front + text + "\n\n## Notes\n- Screenshot: somewhere\n", encoding="utf-8", newline="\n")
    return path


# --- Reading exports ---------------------------------------------------------------------


def test_ids_carry_the_time_and_links_carry_the_id() -> None:
    assert posted_at("2120814514254041197").strftime("%Y-%m-%d %H:%M") == "2026-11-12 09:42"
    assert posted_at(xid(5)) == START + timedelta(minutes=5)
    assert x_id_from_url("https://x.com/your_handle/status/2120814514254041197?s=20") == "2120814514254041197"
    assert x_id_from_url("https://example.com/post") is None
    assert x_id_from_url(None) is None


def test_read_export_dates_rows_in_the_owners_time_zone(tmp_path: Path) -> None:
    late = xid(12 * 60 - 1)  # 23:59 UTC on Nov 10 is already Nov 11 at +05:45
    path = write_export(tmp_path / "x.csv", [export_row(late, "Hello  ", "1.2K", **{"Media views": 4})])
    [row] = read_export(path, timezone(timedelta(hours=5, minutes=45)))
    assert row.published == date(2026, 11, 11)
    assert (row.text, row.impressions, row.has_media, row.source) == ("Hello", 1200, True, "x.csv")
    assert row.metrics["link_clicks"] == 0 and row.metrics["new_follows"] == 0
    assert read_export(path)[0].published == date(2026, 11, 10)  # UTC by default


def test_read_export_knows_the_older_column_names(tmp_path: Path) -> None:
    path = tmp_path / "old.csv"
    path.write_text(
        "Tweet id,Tweet permalink,Tweet text,time,impressions,retweets,user profile clicks\n"
        f"{xid(0)},https://x.com/me/status/{xid(0)},Old one,2026-11-10 12:00 +0000,50,2,3\n",
        encoding="utf-8",
    )
    [row] = read_export(path)
    assert (row.impressions, row.metrics["reposts"], row.metrics["profile_visits"]) == (50, 2, 3)
    assert row.metrics["likes"] is None


def test_read_export_refuses_other_files(tmp_path: Path) -> None:
    path = tmp_path / "other.csv"
    path.write_text("name,score\nA,1\n", encoding="utf-8")
    with pytest.raises(ExportError, match="isn't an X analytics export"):
        read_export(path)
    bad = write_export(tmp_path / "bad.csv", [export_row("12ab", "text", 5)])
    with pytest.raises(ExportError, match="line 2"):
        read_export(bad)


def test_merge_keeps_the_row_with_the_most_views(tmp_path: Path) -> None:
    first = read_export(write_export(tmp_path / "a.csv", [export_row(xid(1), "A", 10), export_row(xid(0), "B", 5)]))
    second = read_export(write_export(tmp_path / "b.csv", [export_row(xid(1), "A", 12)]))
    merged = merge_exports([first, second])
    assert [row.x_id for row in merged] == [xid(0), xid(1)]  # oldest first
    assert merged[1].impressions == 12


def test_threads_join_by_timing_and_by_links(tmp_path: Path) -> None:
    rows = merge_exports(
        [
            read_export(
                write_export(
                    tmp_path / "x.csv",
                    [
                        export_row(xid(0), "Part 1", 100),
                        export_row(xid(0.05), "Part 2", 40),  # 3 seconds later
                        export_row(xid(1), "A minute later", 30),
                        export_row(xid(1.1), "Quick but separate", 20),
                        export_row(xid(30), "Another post", 10),
                    ],
                )
            )
        ]
    )
    groups, problems = group_threads(rows, links={xid(1): xid(0)}, standalone={xid(1.1)})
    assert problems == []
    assert [len(group.parts) for group in groups] == [3, 1, 1]
    assert groups[0].text == "Part 1\n\n---\n\nPart 2\n\n---\n\nA minute later"

    _, problems = group_threads(rows, links={xid(30): "999"})
    assert "isn't an earlier post" in problems[0]


# --- The sorting file --------------------------------------------------------------------


def test_sorting_file_is_validated_against_the_taxonomy(settings: Settings, tmp_path: Path) -> None:
    path = tmp_path / "x_sorting.csv"
    path.write_text(
        SORTING_HEADER
        + "1,post,,educational,email_marketing,tip,,callout,direct,yes,welcome flows,flows;Welcome Flow\n"
        + "2,reply,,,,,,,,,,\n"
        + "3,thread,1,,,,,,,,,\n"
        + "4,post,,authority,email_marketing,tip,,callout,direct,,x,\n"  # tip isn't authority
        + "5,post,,educational,email_marketing,tip,,callout,,,,\n"  # missing tone and topic
        + "6,maybe,,,,,,,,,,\n"
        + "2,reply,,,,,,,,,,\n"
        + "7,thread,,,,,,,,,,\n"
        + "8,post,,relatable,personal,life,,observation,casual,,gym,leg day: done\n",
        encoding="utf-8",
    )
    entries, problems = read_sorting(path, settings.taxonomy)
    assert entries["1"].promo and entries["1"].tags == ["flows", "welcome flow"]
    assert entries["1"].labels["topic"] == "welcome flows" and entries["1"].origin == "handwritten"
    assert entries["2"].kind == "reply" and entries["3"].parent == "1"
    joined = "\n".join(problems)
    assert "belongs to the educational frame" in joined
    assert "a post needs tone, topic" in joined
    assert "kind 'maybe'" in joined
    assert "2 is sorted twice" in joined
    assert "7: a thread part needs" in joined
    assert "tags can't hold" in joined
    assert read_sorting(tmp_path / "missing.csv", settings.taxonomy) == ({}, [])


# --- Small helpers -------------------------------------------------------------------------


def test_front_matter_edits_keep_the_rest_and_the_key_order() -> None:
    front = "author: me\ncaptured: 2026-12-10\ntopic: x\nimpressions: 10\nlikes: 2"
    updated = set_front_matter(front, {"impressions": "12", "url": "https://x.com/me/status/1", "bookmarks": "3"})
    assert updated.split("\n") == [
        "author: me",
        "captured: 2026-12-10",
        "url: https://x.com/me/status/1",
        "topic: x",
        "impressions: 12",
        "likes: 2",
        "bookmarks: 3",
    ]


def test_notes_are_added_once_and_then_replaced() -> None:
    body = "The post.\n\n## Notes\n- Screenshot: a\n"
    once = upsert_note(body, "- Numbers from", "- Numbers from export 1.")
    assert once == "The post.\n\n## Notes\n- Screenshot: a\n- Numbers from export 1.\n"
    assert upsert_note(once, "- Numbers from", "- Numbers from export 2.").count("- Numbers from") == 1
    assert upsert_note("Just text\n", "- N", "- N1").endswith("\n\n## Notes\n- N1\n")


def test_matching_ignores_punctuation_but_not_short_replies() -> None:
    assert how_same(normalize(LONG.replace("'", "’") + " 🔥"), normalize(LONG)) == "text"
    # X has a first line the stored copy lacks.
    assert how_same(normalize("Most bros: Abandoned carts. 1000s of carts"), normalize("Abandoned carts. 1000s of carts")) == "partial"
    assert how_same(normalize("facts"), normalize("facts")) == "text"
    assert how_same(normalize("welcome flow's job isn't to convert"), normalize(LONG * 3)) is None


def test_small_formatting_helpers() -> None:
    assert slugify("Your welcome flow's job isn't to convert") == "your-welcome-flows-job-isnt"
    assert slugify("🔥🔥") == "post"
    assert yaml_scalar("welcome flow discounts") == "welcome flow discounts"
    assert yaml_scalar("flows: the job") == '"flows: the job"'
    assert yaml_scalar("yes") == '"yes"'
    assert yaml_scalar("retention_ltv") == "retention_ltv"


# --- A whole import ------------------------------------------------------------------------


@pytest.fixture
def project(project_dir: Path) -> Path:
    """Four filed posts, one of them in the CSV and named in a knowledge page, an export with
    that post plus new rows, and a sorting file that sorts all but one of them."""
    root = project_dir
    stored = write_post(root, "average_performing", "welcome-flow-job", LONG, 100)
    write_post(root, "top_performing", "big-one", "A big post about flows that did numbers for real.", 1000)
    write_post(root, "underperforming", "small-one", "A small post about popups that nobody saw at all.", 30)
    write_post(root, "average_performing", "middle-one", "A middle post about SMS that some people saw.", 120)
    (root / "knowledge").mkdir()
    (root / "knowledge" / "flows.md").write_text(
        "- Source: `brain/my_content/average_performing/2026-12-10_welcome-flow-job.md`\n", encoding="utf-8"
    )
    csv_path = root / "analytics" / "post_performance.csv"
    csv_path.parent.mkdir(parents=True)
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            "post_id,published,text,url,frame,pillar,post_type,format,hook_type,topic,origin,has_media,"
            "is_promotional,impressions,likes,reposts,replies,quotes,bookmarks,profile_visits,link_clicks,"
            "new_follows,notes".split(",")
        )
        writer.writerow([stored.stem, "2026-11-10", LONG, "", "educational", "email_marketing", "tip", "single",
                         "callout", "test", "handwritten", "false", "false", "100", "2", "", "", "", "", "", "",
                         "", ""])  # fmt: skip
    write_export(
        root / "analytics" / "imports" / "export.csv",
        [
            export_row(xid(0), LONG.replace("\n", " "), 2000, Bookmarks=40, **{"New follows": 3}),
            export_row(xid(10), "Retention is the cheapest growth you will ever buy, bro.", 40),
            export_row(xid(20), "Five flows every supplement brand needs, a thread:", 500, **{"Media views": 9}),
            export_row(xid(20.05), "1. Welcome 2. Abandoned cart 3. Post purchase", 90),
            export_row(xid(30), "facts", 12),
            export_row(xid(40), "Doing >$50k/month? DM me", 300),
            export_row(xid(50), "What a day", 25),
        ],
    )
    (root / "analytics" / "x_sorting.csv").write_text(
        SORTING_HEADER
        + f"{xid(10)},post,,authority,retention_ltv,hot_take,,bold_claim,direct,,retention growth,retention\n"
        + f"{xid(20)},post,,educational,email_marketing,checklist,,list_promise,direct,,five flows,flows;supplements\n"
        + f"{xid(30)},reply,,,,,,,,,,\n"
        + f"{xid(40)},cta,{xid(0)},,,,,,,,,\n",
        encoding="utf-8",
    )
    return root


def _plan(root: Path) -> tuple[Settings, Any]:
    settings = load_settings(root / "config.yaml")
    return settings, plan_import(settings, [root / "analytics" / "imports" / "export.csv"], TODAY)


def test_an_import_updates_files_and_tiers_everything(project: Path) -> None:
    settings, plan = _plan(project)
    assert plan.errors == [] and plan.warnings == []
    assert [match.post.path.name for match in plan.matches] == ["2026-12-10_welcome-flow-job.md"]
    assert plan.left_out == {"reply": 1, "cta": 1}
    assert [group.head.text for group in plan.unsorted] == ["What a day"]
    # Views after: 2000, 1000, 120, 30 (filed) and 40, 500 (new): median 310.
    assert plan.median == 310
    moves = {source.name: target.parent.name for source, target in plan.moves}
    assert moves == {"2026-12-10_welcome-flow-job.md": "top_performing", "2026-12-10_middle-one.md": "underperforming"}

    result = apply_import(settings, plan)
    assert (result.updated, result.created, result.moved, result.csv_written) == (1, 2, 2, True)
    my_content = project / "brain" / "my_content"

    moved = (my_content / "top_performing" / "2026-12-10_welcome-flow-job.md").read_text(encoding="utf-8")
    assert "impressions: 2000\n" in moved and "bookmarks: 40\n" in moved and "new_follows: 3\n" in moved
    assert f"captured: 2026-12-10\nurl: https://x.com/me/status/{xid(0)}\ntopic: test\n" in moved
    assert "- Screenshot: somewhere\n- Numbers from your X export (`analytics/imports/export.csv`), imported 2026-12-10.\n" in moved
    assert "2026-12-10_welcome-flow-job.md" in (project / "knowledge" / "flows.md").read_text(encoding="utf-8")
    assert "top_performing/2026-12-10_welcome-flow-job.md" in (project / "knowledge" / "flows.md").read_text(encoding="utf-8")

    under = (my_content / "underperforming" / "2026-12-10_retention-growth.md").read_text(encoding="utf-8")
    assert under.startswith(f"---\nauthor: me\npublished: 2026-11-10\ncaptured: 2026-12-10\nurl: https://x.com/me/status/{xid(10)}\n")
    assert "topic: retention growth\nframe: authority\npillar: retention_ltv\npost_type: hot_take\nformat: single\n" in under
    assert "tags: [retention]\norigin: handwritten\nimpressions: 40\n" in under
    assert "\n---\nRetention is the cheapest growth you will ever buy, bro.\n\n## Notes\n" in under

    thread = (my_content / "average_performing" / "2026-12-10_five-flows.md").read_text(encoding="utf-8")
    assert "format: thread\n" in thread
    assert "a thread:\n\n---\n\n1. Welcome" in thread
    assert "A thread of 2 posts. The numbers are the first post's; the others had 90 views." in thread
    assert "It had an image or video" in thread

    with (project / "analytics" / "post_performance.csv").open(encoding="utf-8", newline="") as handle:
        rows = {row["post_id"]: row for row in csv.DictReader(handle)}
    assert set(rows) == {xid(0), xid(10), xid(20)}
    assert rows[xid(0)]["impressions"] == "2000" and rows[xid(0)]["frame"] == "educational"
    assert rows[xid(20)]["format"] == "thread" and rows[xid(20)]["has_media"] == "true"
    assert rows[xid(10)]["is_promotional"] == "false" and rows[xid(10)]["bookmarks"] == "0"

    report = write_unsorted_report(settings, plan)
    assert report is not None and "What a day" in report.read_text(encoding="utf-8")

    _, again = _plan(project)
    assert (again.updated, again.new_posts, again.moves, again.csv_changed) == ([], [], [], False)


def test_an_import_with_sorting_problems_writes_nothing(project: Path) -> None:
    with (project / "analytics" / "x_sorting.csv").open("a", encoding="utf-8") as handle:
        handle.write(f"{xid(50)},post,,educational,email_marketing,hot_take,,callout,direct,,a day,\n")
    settings, plan = _plan(project)
    assert any("belongs to the authority frame" in error for error in plan.errors)
    with pytest.raises(ValueError):
        apply_import(settings, plan)


def test_a_utc_offset_must_look_like_one(edit_config: Any) -> None:
    path = edit_config(lambda data: data["project"].update(utc_offset="5:45"))
    with pytest.raises(ConfigError, match="UTC offset"):
        load_settings(path)
    path = edit_config(lambda data: data["project"].update(utc_offset="-04:00"))
    assert load_settings(path).project.tz.utcoffset(None) == timedelta(hours=-4)


# --- The commands --------------------------------------------------------------------------

runner = CliRunner()
WIDE = {"COLUMNS": "200"}


def _run(root: Path, *args: str) -> Any:
    return runner.invoke(app, ["--config", str(root / "config.yaml"), *args], env=WIDE)


def test_performance_import_dry_run_then_for_real(project: Path) -> None:
    dry = _run(project, "performance", "import", "--dry-run", "--details")
    assert dry.exit_code == 0, dry.output
    assert "Your filed posts found in the export: 1, 1 with new numbers." in dry.output
    assert "New posts to file: 2 (1 average_performing, 1 underperforming)" in dry.output
    assert "1 row(s) to sort" in dry.output and "Dry run" in dry.output
    assert (project / "brain/my_content/average_performing/2026-12-10_welcome-flow-job.md").exists()

    real = _run(project, "performance", "import")
    assert real.exit_code == 0, real.output
    assert "1 post(s) updated, 2 filed, 2 moved, 1 file(s) with references updated" in real.output
    assert (project / "brain/my_content/top_performing/2026-12-10_welcome-flow-job.md").exists()


def test_performance_import_without_exports_says_where_to_put_them(project_dir: Path) -> None:
    result = _run(project_dir, "performance", "import")
    assert result.exit_code == 1
    assert "Drop X's CSV there" in result.output


def test_stats_gives_medians_groups_and_standouts(project: Path) -> None:
    result = _run(project, "stats", "--by", "frame", "--top", "2", "--metric", "likes")
    assert result.exit_code == 0, result.output
    assert "brain/my_content: 4 post(s) with numbers" in result.output
    assert "Median: 110 impressions · 2 likes" in result.output
    assert "Tier lines: top = 220+ views" in result.output
    assert "Per 1,000 views:" in result.output
    assert "educational" in result.output and "Top 2 by likes" in result.output
    assert _run(project, "stats", "--metric", "nope").exit_code == 2


def test_stats_groups_by_time_and_counts_rates(project: Path) -> None:
    settings, plan = _plan(project)
    apply_import(settings, plan)
    from src.analytics.stats import breakdown, load_posts, rates

    posts = load_posts(project / "brain" / "my_content")
    hours = breakdown(posts, "hour", settings.project.tz)
    # START is 12:00 UTC, 17:45 at +05:45; the filed posts without links have no hour.
    assert [group.value for group in hours] == ["(none)", "17:00", "18:00"]
    assert [group.value for group in breakdown(posts, "month")] == ["2026-11"]
    assert [group.value for group in breakdown(posts, "year")] == ["2026"]
    welcome = [post for post in posts if post.path.name == "2026-12-10_welcome-flow-job.md"]
    assert rates(welcome)["bookmarks"] == 20.0  # 40 bookmarks over 2,000 views
