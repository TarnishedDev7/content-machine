"""Scraping X with Apify: reading items, planning searches, filing posts, the API client and the CLI."""

import csv
import io
import json
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from src.cli import app
from src.core.config import ConfigError, Settings, load_settings
from src.scraping import apify
from src.scraping.apify import ApifyClient, ApifyError, load_token, run_id_from
from src.scraping.x_import import (
    BADGER,
    KAITO,
    XQUIK,
    Account,
    apply_x_import,
    known_accounts,
    plan_scrape,
    plan_x_import,
    save_scrape,
    watchlist,
)
from src.scraping.x_posts import group_posts, merge_scrapes, parse_item, read_scrape
from src.scraping.x_study import apply_labels, write_digest

_X_EPOCH_MS = 1288834974657
TODAY = date(2026, 12, 11)
START = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
runner = CliRunner()


def xid(days: float) -> str:
    """An X id for a post made `days` after START."""
    ms = int((START + timedelta(days=days)).timestamp() * 1000)
    return str((ms - _X_EPOCH_MS) << 22)


def item(x_id: str, text: str, views: int = 1000, handle: str = "ExampleOne", **extra: Any) -> dict[str, Any]:
    """An item as the default actor returns it."""
    data: dict[str, Any] = {
        "type": "tweet",
        "id": x_id,
        "url": f"https://x.com/{handle}/status/{x_id}",
        "text": text,
        "createdAt": "Tue Nov 10 12:00:00 +0000 2026",
        "viewCount": views,
        "likeCount": 20,
        "retweetCount": 3,
        "replyCount": 4,
        "quoteCount": 1,
        "bookmarkCount": 9,
        "isReply": False,
        "inReplyToId": None,
        "inReplyToUsername": None,
        "conversationId": x_id,
        "isRetweet": False,
        "isQuote": False,
        "author": {"type": "user", "userName": handle, "name": "Someone", "followers": 5400},
        "entities": {},
        "extendedEntities": {},
    }
    data.update(extra)
    return data


def write_scrape(settings: Settings, items: list[dict[str, Any]], name: str = "2026-12-11_120000_test.json") -> Path:
    folder = settings.paths.x_scrapes
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(json.dumps({"actor": "test", "items": items}), encoding="utf-8")
    return path


def write_filed(settings: Settings, handle: str, name: str, text: str, front: str) -> Path:
    path = settings.paths.research / "competitors" / handle / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{front}\n---\n{text}\n\n## Notes\n- Screenshot: somewhere\n", encoding="utf-8", newline="\n")
    return path


# --- Reading items --------------------------------------------------------------------------


def test_an_item_becomes_a_post_with_clean_text() -> None:
    post = parse_item(
        item(
            xid(0),
            "Flows &amp; campaigns.\nRead this: https://t.co/abc https://t.co/img",
            entities={"urls": [{"url": "https://t.co/abc", "expanded_url": "https://everest.example/guide"}]},
            extendedEntities={"media": [{"type": "photo", "url": "https://t.co/img", "media_url_https": "https://pbs.twimg.com/a.jpg"}]},
        ),
        "scrape.json",
    )
    assert post is not None
    assert post.text == "Flows & campaigns.\nRead this: https://everest.example/guide"
    assert post.metrics == {"impressions": 1000, "likes": 20, "reposts": 3, "replies": 4, "quotes": 1, "bookmarks": 9}
    assert post.media == [("image", "https://pbs.twimg.com/a.jpg")]
    assert post.url == f"https://x.com/ExampleOne/status/{xid(0)}"
    assert post.followers == 5400 and post.source == "scrape.json"


def test_items_that_arent_posts_are_skipped() -> None:
    assert parse_item({"noResults": True}) is None
    assert parse_item({"type": "user", "id": "123", "userName": "x"}) is None
    assert parse_item({"text": "no id or author"}) is None


def test_zero_views_before_x_counted_them_are_unknown() -> None:
    def id_on(day: datetime) -> str:
        return str((int(day.timestamp() * 1000) - _X_EPOCH_MS) << 22)

    old = parse_item(item(id_on(datetime(2022, 12, 15, 20, tzinfo=timezone.utc)), "Before view counts", views=0))
    counted = parse_item(item(id_on(datetime(2022, 12, 16, 9, tzinfo=timezone.utc)), "After", views=0))
    assert old is not None and old.metrics["impressions"] is None and old.metrics["likes"] == 20
    assert counted is not None and counted.metrics["impressions"] == 0


def test_a_long_post_cut_by_the_scraper_is_flagged() -> None:
    text = "word " * 56 + "… https://t.co/more"
    post = parse_item(
        item(xid(0), text, entities={"urls": [{"url": "https://t.co/more", "expanded_url": f"https://twitter.com/i/web/status/{xid(0)}"}]})
    )
    assert post is not None and post.cut
    assert post.text.endswith("…") and "status" not in post.text


def test_a_quote_loses_the_quoted_link_but_keeps_it_in_a_note() -> None:
    quoted = "https://x.com/someone/status/123456789"
    post = parse_item(
        item(xid(0), "This is wrong. https://t.co/q", isQuote=True, entities={"urls": [{"url": "https://t.co/q", "expanded_url": quoted}]})
    )
    assert post is not None
    assert post.text == "This is wrong." and post.is_quote and post.quoted_url == quoted


def test_a_csv_download_with_flattened_columns(tmp_path: Path) -> None:
    path = tmp_path / "dataset.csv"
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=["id", "text", "viewCount", "likeCount", "isReply", "author/userName"])
    writer.writeheader()
    writer.writerow({"id": xid(0), "text": "Line one\nLine two", "viewCount": "1,200", "likeCount": "7", "isReply": "false", "author/userName": "exampletwo"})
    path.write_text(buffer.getvalue(), encoding="utf-8")
    posts, skipped = read_scrape(path)
    assert skipped == 0
    assert posts[0].handle == "exampletwo" and posts[0].text == "Line one\nLine two"
    assert posts[0].metrics["impressions"] == 1200 and not posts[0].is_reply


def test_threads_join_and_replies_and_retweets_are_left_out() -> None:
    head, part = xid(0), xid(0.0001)
    posts = [
        parse_item(item(head, "1/ The welcome flow")),
        parse_item(item(part, "2/ Send it fast", isReply=True, inReplyToId=head, inReplyToUsername="ExampleOne", conversationId=head)),
        parse_item(item(xid(1), "@someone agreed", isReply=True, inReplyToId="555", inReplyToUsername="someone")),
        parse_item(item(xid(2), "RT @x: hi", isRetweet=True)),
        parse_item(item(xid(3), "3/ lost part", isReply=True, inReplyToId="777", inReplyToUsername="ExampleOne", conversationId="777")),
    ]
    groups, left_out = group_posts([p for p in posts if p is not None])
    assert len(groups) == 1 and groups[0].is_thread
    assert groups[0].text == "1/ The welcome flow\n\n---\n\n2/ Send it fast"
    assert left_out == {"replies": 1, "retweets": 1, "thread parts without their first post": 1}


def test_merging_keeps_the_newest_numbers() -> None:
    old = parse_item(item(xid(0), "Same post", views=500))
    new = parse_item(item(xid(0), "Same post", views=900))
    assert old and new
    assert merge_scrapes([[new], [old]])[0].impressions == 900


# --- Planning searches ----------------------------------------------------------------------


def test_the_watchlist_comes_from_config_and_folders_win(settings: Settings) -> None:
    accounts = watchlist(settings)
    assert [a.handle for a in accounts] == ["ExampleOne", "exampletwo", "Example_Three", "examplefour", "ExampleFive", "ExampleSix", "ExampleSeven"]
    assert accounts[-1].kind == "creator" and accounts[-1].folder == settings.paths.research / "creators" / "exampleseven"
    assert accounts[0].folder == settings.paths.research / "competitors" / "exampleone"
    (settings.paths.research / "creators" / "exampletwo").mkdir(parents=True)
    assert known_accounts(settings)["exampletwo"].kind == "creator"


def test_a_first_scrape_takes_a_pool_and_a_repeat_only_whats_new(settings: Settings) -> None:
    write_scrape(settings, [item(xid(5), "Scraped before"), item(xid(1), "Older")])
    plan = plan_scrape(settings, watchlist(settings)[:2])
    first, repeat = {run.max_items: run for run in plan.runs}[2000], {run.max_items: run for run in plan.runs}[200]
    text_only = "-filter:replies"  # Scrape Badger's search stops early with more filters; the import drops the rest
    assert first.queries == [f"from:exampletwo {text_only}"]
    assert repeat.queries == [f"from:ExampleOne {text_only} since:2026-11-08"]  # newest scraped (Nov 15) less 7 days
    assert repeat.input(BADGER) == {"mode": "Advanced Search", "query": repeat.queries[0], "query_type": "Latest", "max_results": 200}
    assert repeat.input(XQUIK) == {
        "searchTerms": repeat.queries, "maxItems": 200, "maxItemsPerTarget": 200, "queryType": "Latest"
    }
    assert repeat.input(KAITO) == {"searchTerms": repeat.queries, "maxItems": 200, "queryType": "Latest"}  # per search
    settings.x_scraper.actor = XQUIK
    assert plan_scrape(settings, watchlist(settings)[:1]).runs[0].queries == [
        "from:ExampleOne -filter:nativeretweets -filter:replies -filter:media -filter:quote since:2026-11-08"
    ]
    assert next(r for r in plan_scrape(settings, watchlist(settings)).runs if len(r.queries) == 5).input(XQUIK)["maxItems"] == 10000
    with pytest.raises(ValueError, match="one search per run"):
        next(r for r in plan_scrape(settings, watchlist(settings)).runs if len(r.queries) == 5).input(BADGER)
    settings.x_scraper.actor = BADGER
    assert plan.max_posts == 2200 and plan.cost(0.14) == pytest.approx(0.308)

    chosen = plan_scrape(settings, watchlist(settings)[:1], max_items=50, since=date(2026, 1, 1))
    assert chosen.runs[0].queries == [f"from:ExampleOne {text_only} since:2026-01-01"] and chosen.runs[0].max_items == 50
    # a gap fill: boxed in by until:, and never started from the newest scraped post
    boxed = plan_scrape(settings, watchlist(settings)[:1], until=date(2026, 7, 1))
    assert boxed.runs[0].queries == [f"from:ExampleOne {text_only} until:2026-07-01"]
    window = plan_scrape(settings, watchlist(settings)[:1], since=date(2026, 6, 1), until=date(2026, 7, 1))
    assert window.runs[0].queries == [f"from:ExampleOne {text_only} since:2026-06-01 until:2026-07-01"]


def test_config_checks_the_handles(edit_config: Callable[..., Path]) -> None:
    def tidy(data: dict[str, Any]) -> None:
        data["x_scraper"]["creators"] = ["@SomeFounder", "somefounder"]

    assert load_settings(edit_config(tidy)).x_scraper.creators == ["SomeFounder"]

    def bad(data: dict[str, Any]) -> None:
        data["x_scraper"]["creators"] = ["not a handle!"]

    with pytest.raises(ConfigError, match="isn't an X handle"):
        load_settings(edit_config(bad))

    def both(data: dict[str, Any]) -> None:
        data["x_scraper"]["creators"] = ["exampleone"]

    with pytest.raises(ConfigError, match="in both"):
        load_settings(edit_config(both))

    def small_pool(data: dict[str, Any]) -> None:
        data["x_scraper"]["first_max"] = 100

    with pytest.raises(ConfigError, match="at least top_posts"):
        load_settings(edit_config(small_pool))


# --- Filing posts ---------------------------------------------------------------------------


def test_new_posts_are_filed_once(settings: Settings) -> None:
    head = xid(0)
    path = write_scrape(
        settings,
        [
            item(head, "Your welcome flow is a first date.\n\nAct like it."),
            item(xid(0.0001), "Part two", isReply=True, inReplyToId=head, inReplyToUsername="ExampleOne", viewCount=300),
            item(xid(1), "x" * 300, views=4000),
        ],
    )
    plan = plan_x_import(settings, [path], today=TODAY)
    assert len(plan.new_files) == 2 and not plan.updates
    thread = plan.new_files[0]
    assert thread.path == settings.paths.research / "competitors" / "exampleone" / "2026-12-11_your-welcome-flow-is-a.md"
    assert 'author: "@ExampleOne"' in thread.content and "published: 2026-11-10" in thread.content
    assert "format: thread" in thread.content and "impressions: 1000" in thread.content
    assert "Act like it.\n\n---\n\nPart two\n\n## Notes\n" in thread.content
    assert "the others had 300 views" in thread.content
    assert "research/_scrapes/2026-12-11_120000_test.json" in thread.content
    assert "format: long_post" in plan.new_files[1].content
    assert plan.followers == {"exampleone": 5400}

    apply_x_import(plan)
    again = plan_x_import(settings, [path], today=TODAY)
    assert not again.new_files and not again.updates and again.unchanged == 2


def test_every_text_post_is_filed_and_each_accounts_top_is_tagged(settings: Settings) -> None:
    text = "Plain words only. "
    georg = [item(xid(day), text + f"Post {day}", views=views) for day, views in ((0, 100), (1, 900), (2, 500), (3, 700))]
    max_posts = [item(xid(day + 0.5), text + f"Max {day}", views=views, handle="Example_Three") for day, views in ((0, 50), (1, 60))]
    picture = item(xid(4), text + "with a picture", views=5000, extendedEntities={"media": [{"type": "photo", "media_url_https": "https://pbs.twimg.com/p.jpg"}]})
    quote = item(xid(5), text + "quoting", views=6000, isQuote=True)
    path = write_scrape(settings, [*georg, *max_posts, picture, quote])
    filed = write_filed(settings, "exampleone", "2026-12-11_old.md", text + "Post 0", 'author: "@ExampleOne"\npublished: 2026-11-10\nimpressions: 90')

    plan = plan_x_import(settings, [path], today=TODAY, top=2)
    tagged = sorted(new.content.split("\n---\n")[1].split("\n")[0] for new in plan.new_files if "tags: [top2]" in new.content)
    assert tagged == [text + "Max 0", text + "Max 1", text + "Post 1", text + "Post 3"]  # each account's own top 2
    assert len(plan.new_files) == 5  # every text post is filed: the knowledge base
    assert plan.left_out["posts with media or a quoted post"] == 2
    assert plan.tagged == {"exampleone": 2, "example_three": 2} and plan.cutoffs == {"exampleone": 700}
    assert plan.pools["exampleone"] == (4, 600)  # the account's real median, not its top 2's
    assert [update.post.path for update in plan.updates] == [filed]  # filed from a screenshot: new numbers, no tag
    assert "tags" not in plan.updates[0].changes

    assert not any("tags:" in new.content for new in plan_x_import(settings, [path], today=TODAY, top=0).new_files)


def test_the_top_tag_follows_the_ranking_and_keeps_other_tags(settings: Settings) -> None:
    first = write_scrape(settings, [item(xid(0), "Alpha post here", views=900), item(xid(1), "Beta post here", views=100)], "a.json")
    apply_x_import(plan_x_import(settings, [first], today=TODAY, top=1))
    folder = settings.paths.research / "competitors" / "exampleone"
    beta = next(path for path in folder.glob("*.md") if "Beta" in path.read_text(encoding="utf-8"))
    alpha = next(path for path in folder.glob("*.md") if "Alpha" in path.read_text(encoding="utf-8"))
    alpha.write_text(alpha.read_text(encoding="utf-8").replace("tags: [top1]", "tags: [flows, top1]"), encoding="utf-8")

    later = write_scrape(settings, [item(xid(1), "Beta post here", views=5000)], "b.json")
    plan = plan_x_import(settings, [first, later], today=TODAY, top=1)
    apply_x_import(plan)
    assert "tags: [top1]" in beta.read_text(encoding="utf-8")
    assert "tags: [flows]" in alpha.read_text(encoding="utf-8")


def test_filed_posts_get_new_numbers_and_keep_their_text(settings: Settings) -> None:
    text = "70% of all email revenue comes from flows.\nNot campaigns."
    screenshot = write_filed(
        settings, "exampleone", "2026-12-11_flows.md", text, 'author: "@ExampleOne"\npublished: 2026-11-10\nimpressions: 1.6K\nlikes: 18'
    )
    linked = write_filed(
        settings, "exampleone", "2026-12-11_linked.md", "Another post", f"author: \"@ExampleOne\"\nurl: https://x.com/ExampleOne/status/{xid(2)}\nimpressions: 5000"
    )
    path = write_scrape(
        settings,
        [
            item(xid(0), "70% of all email revenue comes from flows. Not campaigns.", views=1634),
            item(xid(120), "70% of all email revenue comes from flows. Not campaigns.", views=800),  # a repost months later
            item(xid(2), "Another post", views=4000),
        ],
    )
    plan = plan_x_import(settings, [path], today=TODAY)
    assert [u.post.path for u in plan.updates] == [screenshot]
    update = plan.updates[0]
    assert update.by == "text" and update.changes["impressions"] == ("1.6K", 1634)
    assert len(plan.new_files) == 1 and "2027" in plan.new_files[0].content.split("published: ")[1][:4]
    assert any("5000 views" in w for w in plan.warnings)

    apply_x_import(plan)
    content = screenshot.read_text(encoding="utf-8")
    assert f"url: https://x.com/ExampleOne/status/{xid(0)}" in content and "impressions: 1634" in content
    assert text in content and "- Screenshot: somewhere" in content and "- Numbers from an Apify scrape" in content
    assert "impressions: 5000" in linked.read_text(encoding="utf-8")


def test_accounts_not_on_the_list_need_a_folder_choice(settings: Settings) -> None:
    path = write_scrape(settings, [item(xid(0), "Hello founders", handle="SomeFounder")])
    plan = plan_x_import(settings, [path], today=TODAY)
    assert plan.not_listed == {"SomeFounder": 1} and not plan.new_files

    plan = plan_x_import(settings, [path], today=TODAY, kind="creator")
    assert plan.new_files[0].path.parent == settings.paths.research / "creators" / "somefounder"
    assert plan.accounts["somefounder"] == Account("SomeFounder", "creator", settings.paths.research / "creators" / "somefounder")


def test_a_scrape_is_saved_whole(settings: Settings) -> None:
    path = save_scrape(settings, [item(xid(0), "Hi")], {"actor": "a/b"}, "ExampleOne", now=datetime(2026, 12, 11, 9, 30))
    assert path.name == "2026-12-11_093000_exampleone.json"
    assert read_scrape(path)[0][0].text == "Hi"
    assert save_scrape(settings, [], {}, "ExampleOne", now=datetime(2026, 12, 11, 9, 30)).name.endswith("-2.json")


# --- The Apify client -----------------------------------------------------------------------


def test_the_token_comes_from_the_environment_or_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APIFY_TOKEN", raising=False)
    assert load_token(tmp_path) is None
    (tmp_path / ".env").write_text("# secrets\nexport APIFY_TOKEN=\"apify_api_123\"\n", encoding="utf-8")
    assert load_token(tmp_path) == "apify_api_123"
    monkeypatch.setenv("APIFY_TOKEN", "from_env")
    assert load_token(tmp_path) == "from_env"
    monkeypatch.delenv("APIFY_TOKEN")
    (tmp_path / ".env").write_text("apify_api_just_the_token\n", encoding="utf-8")
    assert load_token(tmp_path) == "apify_api_just_the_token"
    (tmp_path / ".env").write_text("OTHER=1\nsomething else\n", encoding="utf-8")
    assert load_token(tmp_path) is None


class FakeApify:
    """Answers the client's requests from a script and records them."""

    def __init__(self, statuses: list[str], pages: list[list[dict[str, Any]]]) -> None:
        self.statuses = statuses
        self.pages = pages
        self.requests: list[urllib.request.Request] = []

    def __call__(self, request: urllib.request.Request, timeout: float) -> bytes:
        self.requests.append(request)
        url = request.full_url
        if request.get_method() == "POST":
            return json.dumps({"data": {"id": "run1", "status": "READY"}}).encode()
        if "/actor-runs/" in url:
            status = self.statuses.pop(0)
            return json.dumps({"data": {"id": "run1", "status": status, "statusMessage": "boom", "defaultDatasetId": "ds1"}}).encode()
        return json.dumps(self.pages.pop(0)).encode()


def test_a_run_waits_and_reads_every_page(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(apify, "_PAGE", 2)
    fake = FakeApify(["RUNNING", "SUCCEEDED"], [[{"id": 1}, {"id": 2}], [{"id": 3}]])
    waits: list[str] = []
    run, items = ApifyClient("tok", opener=fake).run("kaito/scraper", {"maxItems": 20}, on_wait=lambda r: waits.append(r["status"]))
    assert run["status"] == "SUCCEEDED" and [i["id"] for i in items] == [1, 2, 3] and waits == ["RUNNING"]
    start = fake.requests[0]
    assert start.full_url == "https://api.apify.com/v2/acts/kaito~scraper/runs"
    assert start.get_header("Authorization") == "Bearer tok" and json.loads(start.data) == {"maxItems": 20}
    assert "offset=2" in fake.requests[-1].full_url

    guarded = FakeApify(["SUCCEEDED"], [[]])
    ApifyClient("tok", opener=guarded).run("a/b", {}, max_charge_usd=0.4)
    assert guarded.requests[0].full_url == "https://api.apify.com/v2/acts/a~b/runs?maxTotalChargeUsd=0.40"


def test_a_failed_run_and_a_bad_token_raise() -> None:
    with pytest.raises(ApifyError, match="FAILED: boom"):
        ApifyClient("tok", opener=FakeApify(["FAILED"], [])).run("a/b", {})

    def refuse(request: urllib.request.Request, timeout: float) -> bytes:
        body = io.BytesIO(b'{"error": {"type": "token-not-valid", "message": "Authentication token is not valid."}}')
        raise urllib.error.HTTPError(request.full_url, 401, "Unauthorized", {}, body)  # type: ignore[arg-type]

    with pytest.raises(ApifyError, match="refused the token"):
        ApifyClient("bad", opener=refuse).start("a/b", {})


# --- The commands ---------------------------------------------------------------------------


def _run(project_dir: Path, *args: str) -> Any:
    return runner.invoke(app, ["--config", str(project_dir / "config.yaml"), *args], env={"COLUMNS": "200"})


def test_scrape_dry_run_and_no_token(project_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APIFY_TOKEN", raising=False)
    dry = _run(project_dir, "x", "scrape", "--dry-run")
    assert dry.exit_code == 0, dry.output
    assert "from:ExampleOne -filter:replies  ·" in dry.output
    gap = _run(project_dir, "x", "scrape", "ExampleOne", "--since", "2026-06-01", "--until", "2026-07-01", "--dry-run")
    assert gap.exit_code == 0 and "-filter:replies since:2026-06-01 until:2026-07-01" in gap.output, gap.output
    bad = _run(project_dir, "x", "scrape", "--until", "July", "--dry-run")
    assert bad.exit_code == 2 and "--until takes a day" in bad.output
    assert "Up to 14000 posts" in dry.output and "tags each account's top 500 by views top500" in dry.output

    no_token = _run(project_dir, "x", "scrape", "ExampleOne")
    assert no_token.exit_code == 1 and "APIFY_TOKEN=" in no_token.output

    stranger = _run(project_dir, "x", "scrape", "SomeFounder", "--dry-run")
    assert stranger.exit_code == 2 and "--as" in stranger.output
    assert _run(project_dir, "x", "scrape", "SomeFounder", "--as", "creator", "--dry-run").exit_code == 0


def test_import_command(project_dir: Path, settings: Settings) -> None:
    write_scrape(settings, [item(xid(0), "Your welcome flow is a first date.")])
    dry = _run(project_dir, "x", "import", "--dry-run", "--details")
    assert dry.exit_code == 0, dry.output
    assert (
        "@ExampleOne → research/competitors/exampleone/: 1 new, 0 updated, 1 tagged top500 · "
        "median of all 1 scraped: 1,000 views · 5,400 followers"
    ) in dry.output
    assert not (settings.paths.research / "competitors" / "exampleone").exists()

    done = _run(project_dir, "x", "import")
    assert done.exit_code == 0 and "1 post(s) filed" in done.output
    assert len(list((settings.paths.research / "competitors" / "exampleone").glob("*.md"))) == 1


# --- Studying: digests and labels -----------------------------------------------------------


def test_a_digest_ranks_posts_and_shows_repeats_once(settings: Settings) -> None:
    path = write_scrape(
        settings,
        [
            item(xid(0), "Welcome flows print money", views=300),
            item(xid(30), "Welcome flows print money", views=200),  # a repost, months apart
            item(xid(1), "Short", views=50),
            item(xid(2), "Abandoned cart: send the first email within an hour", views=900, likeCount=40),
        ],
    )
    apply_x_import(plan_x_import(settings, [path], today=TODAY, top=1))
    account = watchlist(settings)[0]
    digest = write_digest(settings, account, per_part=1)
    assert digest.posts == 4 and digest.shown == 3 and digest.repeats == 1 and digest.median == 250
    assert [p.name for p in digest.parts] == ["exampleone_all_01.md", "exampleone_all_02.md", "exampleone_all_03.md"]
    first = digest.parts[0].read_text(encoding="utf-8")
    assert "## 1 · 900 views (3.6x) · 40 likes" in first and "Abandoned cart" in first
    assert "posted 2x" in digest.parts[1].read_text(encoding="utf-8")

    top = write_digest(settings, account, top_only=True, min_chars=10)
    assert top.shown == 1 and top.parts[0].name == "exampleone_top_01.md"
    again = write_digest(settings, account, per_part=250)
    assert [p.name for p in again.parts] == ["exampleone_all_01.md"]
    assert not (settings.paths.x_scrapes / "digests" / "exampleone_all_02.md").exists()


def test_labels_from_a_csv(settings: Settings, tmp_path: Path) -> None:
    path = write_scrape(settings, [item(xid(0), "Welcome flows print money")])
    apply_x_import(plan_x_import(settings, [path], today=TODAY, top=1))
    post = next((settings.paths.research / "competitors" / "exampleone").glob("*.md"))
    relative = settings.relative(post)
    labels = tmp_path / "labels.csv"
    labels.write_text(
        "file,frame,pillar,post_type,hook_type,tone,topic,tags\n"
        f"{relative},educational,email_marketing,tip,bold_claim,direct,welcome flow,flows;welcome\n",
        encoding="utf-8",
    )
    assert apply_labels(settings, labels, dry_run=True).changed == [post.resolve()]
    assert "hook_type" not in post.read_text(encoding="utf-8")
    result = apply_labels(settings, labels)
    content = post.read_text(encoding="utf-8")
    assert len(result.changed) == 1 and "hook_type: bold_claim" in content and "topic: welcome flow" in content
    assert "tags: [top1, flows, welcome]" in content
    assert apply_labels(settings, labels).unchanged == 1

    bad = tmp_path / "bad.csv"
    bad.write_text(f"file,hook_type\n{relative},screaming\nbrain/identity/voice_profile.md,callout\n", encoding="utf-8")
    problems = apply_labels(settings, bad).problems
    assert any("hook_type 'screaming'" in p for p in problems) and any("isn't in a competitor" in p for p in problems)


def test_runs_hold_at_most_five_searches_and_capped_runs_dont_count(settings: Settings) -> None:
    assert settings.x_scraper.actor == BADGER  # the default: one search per run
    assert [len(run.queries) for run in plan_scrape(settings, watchlist(settings)).runs] == [1] * 7
    settings.x_scraper.actor = XQUIK
    assert [len(run.queries) for run in plan_scrape(settings, watchlist(settings)).runs] == [5, 2]

    capped = [item(xid(day / 10), f"Post {day}") for day in range(50)]
    save_scrape(settings, capped, {"input": {"searchTerms": ["from:ExampleOne"], "maxItems": 2000}}, "capped")  # Kaito's, from before the switch
    again = plan_scrape(settings, watchlist(settings)[:1])
    assert again.runs[0].max_items == 2000 and "since:" not in again.runs[0].queries[0]

    # Xquik's actor has no cap: 50 posts are simply all there were
    save_scrape(settings, capped, {"actor": "xquik/x-tweet-scraper", "input": {"maxItems": 2000}}, "fifty")
    assert plan_scrape(settings, watchlist(settings)[:1]).runs[0].max_items == 200


def test_run_ids_come_from_console_links() -> None:
    assert run_id_from("https://console.apify.com/actors/CJdippxWmn9uRfooo/runs/7XGHL5svTNpuv5KpJ#output") == "7XGHL5svTNpuv5KpJ"
    assert run_id_from("https://console.apify.com/view/runs/7XGHL5svTNpuv5KpJ") == "7XGHL5svTNpuv5KpJ"
    assert run_id_from(" 7XGHL5svTNpuv5KpJ ") == "7XGHL5svTNpuv5KpJ"
    assert run_id_from("not a run") is None


def test_fetch_files_a_console_run(project_dir: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    class Client:
        def __init__(self, token: str) -> None:
            assert token == "tok"

        def get_run(self, run_id: str) -> dict[str, Any]:
            return {"id": run_id, "status": "SUCCEEDED", "defaultDatasetId": "ds", "usageTotalUsd": 0.01}

        def items(self, dataset_id: str) -> list[dict[str, Any]]:
            return [item(xid(0), "Welcome flows print money"), item(xid(1), "Abandoned carts too")]

        def run_input(self, run: dict[str, Any]) -> dict[str, Any]:
            return {"searchTerms": ["from:ExampleOne"], "maxItems": 2000}

    monkeypatch.setattr("src.cli.ApifyClient", Client)
    monkeypatch.setenv("APIFY_TOKEN", "tok")
    result = _run(project_dir, "x", "fetch", "https://console.apify.com/view/runs/7XGHL5svTNpuv5KpJ")
    assert result.exit_code == 0, result.output
    assert "2 post(s) filed" in result.output
    saved = json.loads(next(settings.paths.x_scrapes.glob("*.json")).read_text(encoding="utf-8"))
    assert saved["origin"] == "console" and saved["input"]["maxItems"] == 2000


def test_scrape_badger_items_parse_with_views_and_followers() -> None:
    """Scrape Badger's actor writes snake_case fields (the test run of 2026-12-24)."""
    raw = {
        "id": xid(1), "full_text": "Welcome flow revenue per message", "text": "Welcome flow revenue per message",
        "created_at": "Wed Dec 23 18:15:40 +0000 2026", "view_count": 37, "favorite_count": 1, "retweet_count": 2,
        "reply_count": 3, "quote_count": 0, "bookmark_count": 4, "username": "Example_Three",
        "user_followers_count": 10878, "is_retweet": False, "is_quote_status": False, "conversation_id": xid(1),
    }
    post = parse_item(raw)
    assert post is not None and post.handle == "Example_Three" and post.followers == 10878
    assert post.metrics == {"impressions": 37, "likes": 1, "reposts": 2, "replies": 3, "quotes": 0, "bookmarks": 4}


def test_an_empty_run_shows_apifys_message(project_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class Client:
        def __init__(self, token: str) -> None:
            pass

        def run(self, actor: str, run_input: dict[str, Any], on_wait: Any = None, max_charge_usd: float | None = None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
            return {"id": "r1", "status": "SUCCEEDED", "statusMessage": "The Actor developer requires a paid Apify plan."}, []

    monkeypatch.setattr("src.cli.ApifyClient", Client)
    monkeypatch.setenv("APIFY_TOKEN", "tok")
    result = _run(project_dir, "x", "scrape", "ExampleOne", "--max", "20")
    assert "No posts came back. Apify's message: The Actor developer requires a paid Apify plan." in result.output
