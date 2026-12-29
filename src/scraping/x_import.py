"""Scraping the X accounts you study and filing their posts in research/.

1. `plan_scrape` works out one search per account: `from:<handle>` without replies and, by
   default, text only (no images, video or quoted posts). The first scrape fetches a big pool; a
   repeat fetches only posts since the last scrape (less a week, while new posts still gain views).
2. The Apify actor runs (src/scraping/apify.py) and its raw items are saved in research/_scrapes/.
3. `plan_x_import` reads the scrape files and ranks each account's posts by views (or likes);
   `apply_x_import` writes the plan: a file for every post (threads joined), the tag `top500` on
   the account's top N (config: top_posts) and off posts that fell out of it, and new numbers for
   posts already filed, found by their link or, for posts filed from screenshots, by their text.
   The text of a filed post never changes, and no file is ever moved or deleted.

Every post is the knowledge base; the top N are the virality study (the owner's rule, 2026-12-13).

Posts land unlabeled (no frame, pillar or hook): Claude labels the ones worth learning from.
Everything here is someone else's, so it goes to the competitor or creator folders only.
"""

import difflib
import json
import re
import statistics
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from src.analytics.importer import (
    StoredPost,
    how_same,
    normalize,
    read_stored_post,
    set_front_matter,
    slugify,
    upsert_note,
    yaml_scalar,
)
from src.analytics.x_export import posted_at
from src.core.config import Settings
from src.core.files import is_ignored, iter_files
from src.core.schemas import SourceType
from src.evaluation.checks import x_length
from src.utils.parsing import parse_count, parse_date
from src.scraping.x_posts import (
    METRICS,
    SCRAPE_EXTENSIONS,
    ScrapedGroup,
    ScrapeError,
    group_posts,
    merge_scrapes,
    read_scrape,
)

KINDS: dict[str, SourceType] = {"competitor": SourceType.COMPETITOR, "creator": SourceType.CREATOR_INSPIRATION}
RANK_NAMES = {"impressions": "views", "likes": "likes"}
NOTE_PREFIX = "- Numbers from an Apify scrape"
PROFILE_FILE = "profile.md"
MAX_QUERIES_PER_RUN = 5  # Kaito's actor reads at most 5 search terms per run; smaller runs also lose less when one fails
KAITO = "kaitoeasyapi/twitter-x-data-tweet-scraper-pay-per-result-cheapest"
XQUIK = "xquik/x-tweet-scraper"  # paid Apify plans only since about 2026-12-21: free-plan runs return nothing
BADGER = "scrape.badger/twitter-tweets-scraper"  # the default since 2026-12-24: one search per run
FREE_PLAN_CAPS = {KAITO: 50}  # posts a run returns on Apify's free plan, console or API (the actor's run logs, 2026-12-13)
TOP_TAG = re.compile(r"^top\d+$")  # the tag on an account's top posts, e.g. top500
_SIMILAR = 0.85  # how alike a screenshot transcription and the scraped text must be to match
_COMPARE_CHARS = 250


# --- Accounts -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Account:
    handle: str  # as on X, without "@"
    kind: str  # competitor | creator
    folder: Path


def kind_folder(settings: Settings, kind: str) -> Path:
    """research/competitors or research/creators (from config.yaml's sources)."""
    for source in settings.sources:
        if source.source_type is KINDS[kind]:
            return source.path
    raise KeyError(f"config.yaml has no source with source_type {KINDS[kind].value}")


def known_accounts(settings: Settings) -> dict[str, Account]:
    """Accounts with a folder already, plus the list in config.yaml, by lowercase handle.
    A folder wins over the list, so an account is never filed in two places."""
    accounts: dict[str, Account] = {}
    for kind in KINDS:
        base = kind_folder(settings, kind)
        if base.is_dir():
            for folder in sorted(base.iterdir()):
                if folder.is_dir() and not is_ignored(folder, base):
                    accounts.setdefault(folder.name.lower(), Account(folder.name, kind, folder))
    for kind, handles in (("competitor", settings.x_scraper.competitors), ("creator", settings.x_scraper.creators)):
        for handle in handles:
            key = handle.lower()
            if key in accounts:
                accounts[key] = Account(handle, accounts[key].kind, accounts[key].folder)
            else:
                accounts[key] = Account(handle, kind, kind_folder(settings, kind) / key)
    return accounts


def watchlist(settings: Settings) -> list[Account]:
    """The accounts in config.yaml (x_scraper.competitors and creators), in that order."""
    accounts = known_accounts(settings)
    return [accounts[h.lower()] for h in (*settings.x_scraper.competitors, *settings.x_scraper.creators)]


def resolve_accounts(settings: Settings, handles: list[str], kind: str | None = None) -> tuple[list[Account], list[str]]:
    """Accounts for handles typed by the owner; handles that can't be placed come back second."""
    accounts = known_accounts(settings)
    found: list[Account] = []
    unknown: list[str] = []
    for raw in handles:
        handle = raw.strip().removeprefix("@")
        account = accounts.get(handle.lower())
        if account is None and kind is not None:
            account = Account(handle, kind, kind_folder(settings, kind) / handle.lower())
        if account is None:
            unknown.append(handle)
        elif account not in found:
            found.append(account)
    return found, unknown


def account_posts(folder: Path) -> list[StoredPost]:
    """The post files in an account's folder (not its profile)."""
    posts: list[StoredPost] = []
    for path in iter_files(folder, recursive=False):
        if path.suffix.lower() == ".md" and path.name.lower() != PROFILE_FILE:
            post = read_stored_post(path)
            if post is not None:
                posts.append(post)
    return posts


# --- Planning a scrape ----------------------------------------------------------------------


@dataclass
class ScrapeRun:
    """One actor run: a search per account, each returning up to `max_items` posts, newest first."""

    accounts: list[Account]
    queries: list[str]
    max_items: int

    @property
    def max_posts(self) -> int:
        return len(self.queries) * self.max_items

    def input(self, actor: str) -> dict[str, Any]:
        """The actor's input. Scrape Badger's (the default) takes one search per run; Kaito's
        maxItems counts per search; Xquik's caps the whole run, with maxItemsPerTarget per search."""
        if actor == BADGER:
            if len(self.queries) != 1:
                raise ValueError(f"{BADGER} takes one search per run, not {len(self.queries)}")
            return {"mode": "Advanced Search", "query": self.queries[0], "query_type": "Latest", "max_results": self.max_items}
        if actor == KAITO:
            return {"searchTerms": self.queries, "maxItems": self.max_items, "queryType": "Latest"}
        return {
            "searchTerms": self.queries,
            "maxItems": self.max_items * len(self.queries),
            "maxItemsPerTarget": self.max_items,
            "queryType": "Latest",
        }


@dataclass
class ScrapePlan:
    runs: list[ScrapeRun]

    @property
    def max_posts(self) -> int:
        return sum(run.max_posts for run in self.runs)

    def cost(self, price_per_1000: float) -> float:
        return self.max_posts * price_per_1000 / 1000


def plan_scrape(
    settings: Settings,
    accounts: list[Account],
    max_items: int | None = None,
    since: date | None = None,
    until: date | None = None,
) -> ScrapePlan:
    """One search per account; accounts that need the same number of posts share a run.

    An account scraped before is searched only from its newest scraped post's day, less
    settle_days (X's since: is a UTC day; posts fetched twice merge on import). `until` (posts
    before that day) boxes a search in, to fill months a long search skipped."""
    config = settings.x_scraper
    seen = scraped_through(settings)
    per_run = 1 if config.actor == BADGER else MAX_QUERIES_PER_RUN
    runs: list[ScrapeRun] = []
    for account in accounts:
        newest = seen.get(account.handle.lower())
        start = since
        if start is None and newest is not None and until is None:
            start = posted_at(newest).astimezone(timezone.utc).date() - timedelta(days=config.settle_days)
        count = max_items or (config.update_max if newest is not None else config.first_max)
        run = next((r for r in runs if r.max_items == count and len(r.queries) < per_run), None)
        if run is None:
            run = ScrapeRun([], [], count)
            runs.append(run)
        run.accounts.append(account)
        run.queries.append(search_query(settings, account.handle, start, until))
    return ScrapePlan(runs)


def search_query(settings: Settings, handle: str, since: date | None = None, until: date | None = None) -> str:
    """X's advanced search for one account's posts.

    Scrape Badger's search stopped after about 40 days when it carried -filter:nativeretweets
    (seen 2026-12-24), so for it the search leaves out only replies; the import drops retweets,
    and posts with media or a quoted post, itself. Even then X skips whole months of a long
    history, so a first scrape is checked by month and thin months are searched again with
    since: and until: (feed skill, 4e)."""
    config = settings.x_scraper
    badger = config.actor == BADGER
    query = f"from:{handle}" if badger else f"from:{handle} -filter:nativeretweets"
    if not config.include_replies:
        query += " -filter:replies"
    if config.text_only and not badger:
        query += " -filter:media -filter:quote"
    if since is not None:
        query += f" since:{since.isoformat()}"
    if until is not None:
        query += f" until:{until.isoformat()}"
    return query


def scraped_through(settings: Settings) -> dict[str, str]:
    """The newest post id in the saved scrapes, by lowercase handle. A run the free plan cut off
    doesn't count, so the account still gets its first full scrape."""
    newest: dict[str, str] = {}
    for path in scrape_files(settings):
        try:
            posts, _ = read_scrape(path)
        except ScrapeError:
            continue
        if was_capped(path):
            continue
        for post in posts:
            key = post.handle.lower()
            if key not in newest or int(post.x_id) > int(newest[key]):
                newest[key] = post.x_id
    return newest


def was_capped(path: Path) -> bool:
    """A saved run of an actor with a free-plan cap that asked for more and got exactly the cap."""
    if path.suffix.lower() != ".json":
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict) or not isinstance(data.get("input"), dict):
        return False
    cap = FREE_PLAN_CAPS.get(str(data.get("actor") or KAITO))  # scrapes saved before the switch were Kaito's
    asked = data["input"].get("maxItems") or 0
    items = data.get("items") or []
    return cap is not None and isinstance(asked, int) and asked > cap and len(items) == cap


def save_scrape(
    settings: Settings,
    items: list[dict[str, Any]],
    meta: dict[str, Any],
    label: str,
    now: datetime | None = None,
    folder: Path | None = None,
) -> Path:
    """Keep a run's raw items (they were paid for) in research/_scrapes/, or in `folder`."""
    now = now or datetime.now()
    folder = folder or settings.paths.x_scrapes
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{now:%Y-%m-%d_%H%M%S}_{slugify(label, 3)}.json"
    number = 2
    while path.exists():
        path = folder / f"{now:%Y-%m-%d_%H%M%S}_{slugify(label, 3)}-{number}.json"
        number += 1
    payload = {**meta, "saved": now.isoformat(timespec="seconds"), "items": items}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return path


def scrape_files(settings: Settings) -> list[Path]:
    """Every saved scrape, oldest first."""
    folder = settings.paths.x_scrapes
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in SCRAPE_EXTENSIONS)


# --- Planning an import ---------------------------------------------------------------------


@dataclass
class NewFile:
    account: Account
    group: ScrapedGroup
    path: Path
    content: str


@dataclass
class Update:
    account: Account
    post: StoredPost
    group: ScrapedGroup
    changes: dict[str, tuple[Any, Any]]
    content: str
    by: str  # link | text


@dataclass
class XImportPlan:
    files: list[Path]
    posts_read: int = 0
    not_posts: int = 0
    new_files: list[NewFile] = field(default_factory=list)
    updates: list[Update] = field(default_factory=list)
    unchanged: int = 0
    left_out: Counter[str] = field(default_factory=Counter)
    not_listed: Counter[str] = field(default_factory=Counter)  # handle -> posts with nowhere to go
    followers: dict[str, int] = field(default_factory=dict)
    accounts: dict[str, Account] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    top: int = 0  # each account's top N get the tag top<N>; 0 tags none
    rank_by: str = "impressions"
    tagged: Counter[str] = field(default_factory=Counter)  # lowercase handle -> posts in its top N
    cutoffs: dict[str, int] = field(default_factory=dict)  # lowercase handle -> the Nth post's number
    # lowercase handle -> (posts scraped, their median views): the account's real baseline, since a
    # folder holding only its top posts has a higher median than the account
    pools: dict[str, tuple[int, float | None]] = field(default_factory=dict)

    def counts(self, account: Account) -> tuple[int, int]:
        new = sum(1 for item in self.new_files if item.account == account)
        return new, sum(1 for item in self.updates if item.account == account)


def plan_x_import(
    settings: Settings,
    files: list[Path],
    today: date | None = None,
    kind: str | None = None,
    top: int | None = None,
) -> XImportPlan:
    """Work out what the scrape files add or change. Writes nothing.

    `top` overrides config's top_posts (0 tags none). Pass every saved scrape, as
    `main.py x import` does, so the ranking sees all of an account's posts."""
    today = today or date.today()
    config = settings.x_scraper
    plan = XImportPlan(files=list(files), top=config.top_posts if top is None else top, rank_by=config.rank_by)
    scrapes = []
    for path in files:
        posts, skipped = read_scrape(path)
        plan.posts_read += len(posts)
        plan.not_posts += skipped
        scrapes.append(posts)
    groups, plan.left_out = group_posts(merge_scrapes(scrapes))
    sources = {path.name: settings.relative(path) for path in files}
    known = known_accounts(settings)

    by_account: dict[str, list[ScrapedGroup]] = {}
    for group in groups:
        head = group.head
        if head.followers is not None:
            plan.followers[head.handle.lower()] = max(head.followers, plan.followers.get(head.handle.lower(), 0))
        account = known.get(head.handle.lower())
        if account is None and kind is not None:
            account = Account(head.handle, kind, kind_folder(settings, kind) / head.handle.lower())
            known[head.handle.lower()] = account
        if account is None:
            plan.not_listed[head.handle] += 1
            continue
        plan.accounts[head.handle.lower()] = account
        by_account.setdefault(head.handle.lower(), []).append(group)

    for key, account_groups in by_account.items():
        _plan_account(settings, plan, plan.accounts[key], account_groups, sources, today)
    return plan


def _plan_account(
    settings: Settings,
    plan: XImportPlan,
    account: Account,
    groups: list[ScrapedGroup],
    sources: dict[str, str],
    today: date,
) -> None:
    key = account.handle.lower()
    if settings.x_scraper.text_only:
        text = [group for group in groups if not _has_media_or_quote(group)]
        if len(text) < len(groups):
            plan.left_out["posts with media or a quoted post"] += len(groups) - len(text)
        groups = text
    ranked = sorted(groups, key=lambda group: _rank_key(group, plan.rank_by), reverse=True)
    top_tag = f"top{plan.top}" if plan.top else None
    keep = {group.head.x_id for group in ranked[: plan.top]} if plan.top else set()
    plan.tagged[key] = len(keep)
    if plan.top and len(ranked) > plan.top:
        plan.cutoffs[key] = ranked[plan.top - 1].head.metrics.get(plan.rank_by) or 0
    views = [value for group in groups if (value := group.head.metrics.get("impressions")) is not None]
    plan.pools[key] = (len(groups), statistics.median(views) if views else None)

    stored = account_posts(account.folder)
    by_id = {post.x_id: post for post in stored if post.x_id}
    unlinked = [post for post in stored if not post.x_id]
    taken = {path.name for path in account.folder.iterdir()} if account.folder.is_dir() else set()
    for group in groups:
        head = group.head
        note = f"{NOTE_PREFIX} (`{sources.get(head.source, head.source)}`) on {today.isoformat()}."
        post, by = by_id.get(head.x_id), "link"
        if post is None:
            post, by = _text_match(group, unlinked, settings.project.tz), "text"
            if post is not None:
                unlinked.remove(post)
        tag = top_tag if head.x_id in keep else None
        if post is None:
            name = _unique_name(today, head.text or head.article_title or "post", taken)
            taken.add(name)
            content = new_post_file(group, today, note, settings.project.tz, [tag] if tag else [])
            plan.new_files.append(NewFile(account, group, account.folder / name, content))
            continue
        update = _update(account, post, group, by, note, tag)
        if isinstance(update, str):
            plan.warnings.append(update)
        elif update is None:
            plan.unchanged += 1
        else:
            plan.updates.append(update)


def _has_media_or_quote(group: ScrapedGroup) -> bool:
    return any(part.media or part.is_quote for part in group.parts)


def _rank_key(group: ScrapedGroup, rank_by: str) -> tuple[int, int, int]:
    """Most popular first: the chosen number, then the other one, then the newer post."""
    other = "likes" if rank_by == "impressions" else "impressions"
    metrics = group.head.metrics
    first, second = metrics.get(rank_by), metrics.get(other)
    return (-1 if first is None else first, -1 if second is None else second, int(group.head.x_id))


def _text_match(group: ScrapedGroup, candidates: list[StoredPost], tz: Any) -> StoredPost | None:
    """A post filed without a link (from a screenshot) that holds the same text and, when the file
    has a date, was posted within a day of it: accounts repost the same text months apart."""
    scraped = normalize(group.head.text)
    if len(scraped) < 10:
        return None
    day = group.head.posted_at.astimezone(tz).date()
    best: StoredPost | None = None
    best_gap = 99
    for post in candidates:
        published = _day(post.meta.get("published"))
        gap = abs((published - day).days) if published else 2
        if published is not None and gap > 1:
            continue
        filed = normalize(post.first_part)
        same = (
            how_same(scraped, filed)
            or how_same(filed, scraped)
            or difflib.SequenceMatcher(None, scraped[:_COMPARE_CHARS], filed[:_COMPARE_CHARS]).ratio() >= _SIMILAR
        )
        if same and gap < best_gap:
            best, best_gap = post, gap
    return best


def _update(
    account: Account, post: StoredPost, group: ScrapedGroup, by: str, note: str, top_tag: str | None = None
) -> Update | str | None:
    """New numbers, the link and the top tag for a filed post; None when nothing changed; a warning
    when the file has more views than the scrape (it isn't overwritten)."""
    head = group.head
    changes: dict[str, tuple[Any, Any]] = {}
    old_views = _count(post.meta.get("impressions"))
    exact = not _rounded(post.meta.get("impressions"))
    if exact and old_views is not None and head.metrics.get("impressions") is not None and head.impressions < old_views:
        return (
            f"{post.path.name}: the file has {old_views} views, the scrape {head.impressions}; kept the file's numbers"
        )
    if not post.meta.get("url"):
        changes["url"] = (None, head.url)
    for metric in METRICS:
        new = head.metrics.get(metric)
        old = _count(post.meta.get(metric))
        if new is not None and new != old:
            changes[metric] = (post.meta.get(metric), new)
    old_tags = tag_list(post.meta.get("tags"))
    new_tags = [tag for tag in old_tags if not TOP_TAG.match(tag)] + ([top_tag] if top_tag else [])
    if new_tags != old_tags:
        changes["tags"] = (old_tags, new_tags)
    if not changes:
        return None
    values = {key: ("[" + ", ".join(new) + "]" if key == "tags" else str(new)) for key, (_, new) in changes.items()}
    front = set_front_matter(post.front, values)
    body = upsert_note(post.body, NOTE_PREFIX, note)
    return Update(account, post, group, changes, post.render(front, body), by)


def tag_list(value: Any) -> list[str]:
    """Tags from front matter: a list, or text separated by commas."""
    if value is None:
        return []
    items = value if isinstance(value, list) else str(value).strip("[]").split(",")
    return [str(item).strip().lower() for item in items if str(item).strip()]


def new_post_file(group: ScrapedGroup, today: date, note: str, tz: Any = timezone.utc, tags: list[str] | None = None) -> str:
    """A post file in the same shape as posts filed by hand (see the feed skill)."""
    head = group.head
    lines = [
        "---",
        f"author: {yaml_scalar('@' + head.handle)}",
        f"published: {head.posted_at.astimezone(tz).date().isoformat()}",
        f"captured: {today.isoformat()}",
        f"url: {head.url}",
    ]
    if head.article_title:
        lines.append(f"title: {yaml_scalar(head.article_title)}")
    lines.append(f"format: {post_format(group)}")
    if tags:
        lines.append("tags: [" + ", ".join(tags) + "]")
    for metric in METRICS:
        value = head.metrics.get(metric)
        if value is not None:
            lines.append(f"{metric}: {value}")
    lines.append("---")

    notes = [note]
    if group.is_thread:
        others = ", ".join(
            "?" if part.metrics.get("impressions") is None else str(part.metrics["impressions"]) for part in group.parts[1:]
        )
        notes.append(f"- A thread of {len(group.parts)} posts. The numbers are the first post's; the others had {others} views.")
    media = [item for part in group.parts for item in part.media]
    if media:
        shown = ", ".join(f"{kind} {url}" for kind, url in media[:4]) + (", ..." if len(media) > 4 else "")
        notes.append(f"- Media, not saved: {shown}")
    if head.is_quote:
        notes.append(f"- Quotes another post: {head.quoted_url}" if head.quoted_url else "- Quotes another post (not scraped).")
    if head.article_title:
        notes.append("- An X Article: only its title and preview were scraped. Open the link to read it.")
    if any(part.cut for part in group.parts):
        notes.append("- The scraper gave only the start of this long post. Paste the full text to complete it.")
    return "\n".join(lines) + "\n" + group.text + "\n\n## Notes\n" + "\n".join(notes) + "\n"


def post_format(group: ScrapedGroup) -> str:
    """The taxonomy's format (config.yaml taxonomy.formats), from the post's shape."""
    head = group.head
    if group.is_thread:
        return "thread"
    if head.article_title:
        return "article"
    if head.is_quote:
        return "quote_post"
    return "long_post" if head.cut or x_length(head.text) > 280 else "single"


def _unique_name(today: date, text: str, taken: set[str]) -> str:
    slug = slugify(text)
    name = f"{today.isoformat()}_{slug}.md"
    number = 2
    while name in taken:
        name = f"{today.isoformat()}_{slug}-{number}.md"
        number += 1
    return name


def _count(value: object) -> int | None:
    try:
        return parse_count(value)
    except ValueError:
        return None


def _day(value: object) -> date | None:
    try:
        return parse_date(value)
    except ValueError:
        return None


def _rounded(value: object) -> bool:
    """A count copied from a screen ("1.6K"), not an exact number."""
    return isinstance(value, str) and value.strip()[-1:].lower() in ("k", "m")


# --- Writing --------------------------------------------------------------------------------


@dataclass
class XImportResult:
    created: int
    updated: int


def apply_x_import(plan: XImportPlan) -> XImportResult:
    """Write the plan: new post files and updated numbers. Nothing is deleted or renamed."""
    for new in plan.new_files:
        new.path.parent.mkdir(parents=True, exist_ok=True)
        new.path.write_text(new.content, encoding="utf-8", newline="\n")
    for update in plan.updates:
        update.post.path.write_bytes(update.content.encode("utf-8"))
    return XImportResult(len(plan.new_files), len(plan.updates))
