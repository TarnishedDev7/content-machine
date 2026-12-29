"""Reading X posts scraped with Apify: the JSON the API returns, or a file downloaded from the console.

The default actor's items look like this (fields this module reads):

    {"type": "tweet", "id": "1846...", "url": "https://x.com/...", "text": "...",
     "createdAt": "Thu Oct 17 09:30:41 +0000 2024", "viewCount": 1200, "likeCount": 30,
     "retweetCount": 2, "replyCount": 5, "quoteCount": 0, "bookmarkCount": 9,
     "isReply": false, "inReplyToId": null, "inReplyToUsername": null, "conversationId": "1846...",
     "isRetweet": false, "isQuote": false, "author": {"userName": "...", "followers": 5400},
     "entities": {"urls": [...]}, "extendedEntities": {"media": [...]}}

Other actors name things a little differently, so each field has fallbacks, and a CSV export's
flattened columns ("author/userName", "author.userName") work too. Nothing here decides where a post
is filed: that's src/scraping/x_import.py.
"""

import csv
import html
import io
import json
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.analytics.x_export import posted_at, x_id_from_url
from src.utils.parsing import parse_count

SCRAPE_EXTENSIONS = frozenset({".json", ".jsonl", ".csv"})

# Our metric names (src/core/schemas.py METRIC_FIELDS) -> the item's field names, most likely first.
METRICS: dict[str, tuple[str, ...]] = {
    "impressions": ("viewCount", "views", "view_count", "viewsCount"),
    "likes": ("likeCount", "favoriteCount", "favorite_count", "likesCount"),
    "reposts": ("retweetCount", "retweet_count", "repostCount"),
    "replies": ("replyCount", "reply_count", "repliesCount"),
    "quotes": ("quoteCount", "quote_count"),
    "bookmarks": ("bookmarkCount", "bookmark_count"),
}

CUT_AT = 270  # a text this long that ends in "…" may be the start of a long post
# X began counting views in December 2022; earlier posts come back with 0 views, which means
# unknown. In the 2026-12-13 scrape the last zero is from Dec 15 and the first count from Dec 16.
VIEWS_FROM = datetime(2022, 12, 16, tzinfo=timezone.utc)
_TCO = re.compile(r"https?://t\.co/\w+")
_STATUS = re.compile(r"https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/(?:i/web|\w+)/status/(\d+)")
_HANDLE = re.compile(r"^[A-Za-z0-9_]{1,15}$")


class ScrapeError(ValueError):
    """A file that isn't a scrape this tool can read."""


@dataclass
class ScrapedPost:
    """One post as scraped. `metrics` uses our names; numbers are as of the scrape."""

    x_id: str
    handle: str  # as on X, without "@"
    text: str
    metrics: dict[str, int | None]
    is_reply: bool = False
    reply_to: str | None = None  # the handle it answers
    reply_to_id: str | None = None
    conversation_id: str | None = None
    is_retweet: bool = False
    is_quote: bool = False
    quoted_url: str | None = None
    media: list[tuple[str, str]] = field(default_factory=list)  # (image | video | gif | media, url)
    article_title: str | None = None
    followers: int | None = None
    cut: bool = False  # the scraper gave only the start of a long post
    source: str = ""  # the file it came from

    @property
    def url(self) -> str:
        return f"https://x.com/{self.handle}/status/{self.x_id}"

    @property
    def posted_at(self) -> datetime:
        return posted_at(self.x_id)

    @property
    def impressions(self) -> int:
        return self.metrics.get("impressions") or 0

    @property
    def is_self_reply(self) -> bool:
        return self.is_reply and (self.reply_to or "").lower() == self.handle.lower()


@dataclass
class ScrapedGroup:
    """A post with its thread parts (the author's replies to it), oldest first."""

    parts: list[ScrapedPost]

    @property
    def head(self) -> ScrapedPost:
        return self.parts[0]

    @property
    def text(self) -> str:
        """The parts, separated by a line holding only `---`, as threads are stored."""
        return "\n\n---\n\n".join(part.text for part in self.parts)

    @property
    def is_thread(self) -> bool:
        return len(self.parts) > 1


# --- Reading files --------------------------------------------------------------------------


def read_scrape(path: Path) -> tuple[list[ScrapedPost], int]:
    """The posts in one scrape file, and how many items weren't posts (empty results, profiles)."""
    items = _items(path)
    posts: list[ScrapedPost] = []
    skipped = 0
    for item in items:
        post = parse_item(item, path.name) if isinstance(item, Mapping) else None
        if post is None:
            skipped += 1
        else:
            posts.append(post)
    return posts, skipped


def _items(path: Path) -> list[Any]:
    suffix = path.suffix.lower()
    if suffix not in SCRAPE_EXTENSIONS:
        raise ScrapeError(f"{path.name}: use the .json, .jsonl or .csv that Apify gives")
    text = path.read_text(encoding="utf-8-sig")
    try:
        if suffix == ".csv":
            return list(csv.DictReader(io.StringIO(text, newline="")))
        if suffix == ".jsonl":
            return [json.loads(line) for line in text.splitlines() if line.strip()]
        data = json.loads(text) if text.strip() else []
    except (json.JSONDecodeError, csv.Error) as exc:
        raise ScrapeError(f"{path.name} isn't valid {suffix[1:].upper()}: {exc}") from exc
    if isinstance(data, Mapping):  # our saved runs: {"actor": ..., "input": ..., "items": [...]}
        data = data.get("items", data.get("data", data.get("tweets", [])))
    if not isinstance(data, list):
        raise ScrapeError(f"{path.name} doesn't hold a list of posts")
    return data


def merge_scrapes(scrapes: Iterable[list[ScrapedPost]]) -> list[ScrapedPost]:
    """One copy of each post, oldest first. Numbers only grow, so the copy with the most views
    wins; on a tie the later file wins."""
    best: dict[str, ScrapedPost] = {}
    for posts in scrapes:
        for post in posts:
            kept = best.get(post.x_id)
            if kept is None or post.impressions >= kept.impressions:
                best[post.x_id] = post
    return sorted(best.values(), key=lambda post: int(post.x_id))


def group_posts(posts: list[ScrapedPost]) -> tuple[list[ScrapedGroup], Counter[str]]:
    """Posts with their thread parts, and what was left out (retweets, replies to others, thread
    parts whose first post isn't in the scrape)."""
    groups: list[ScrapedGroup] = []
    group_of: dict[str, ScrapedGroup] = {}
    left_out: Counter[str] = Counter()
    for post in sorted(posts, key=lambda p: int(p.x_id)):
        if post.is_retweet:
            left_out["retweets"] += 1
        elif post.is_self_reply:
            group = group_of.get(post.reply_to_id or "") or group_of.get(post.conversation_id or "")
            if group is None:
                left_out["thread parts without their first post"] += 1
            else:
                group.parts.append(post)
                group_of[post.x_id] = group
        elif post.is_reply:
            left_out["replies"] += 1
        else:
            group = ScrapedGroup([post])
            groups.append(group)
            group_of[post.x_id] = group
    return groups, left_out


# --- One item -------------------------------------------------------------------------------


def parse_item(item: Mapping[str, Any], source: str = "") -> ScrapedPost | None:
    """A post from one item, or None when the item isn't a post."""
    if _truthy(_get(item, "noResults")) or str(_get(item, "type") or "tweet").lower() not in ("tweet", "post"):
        return None
    x_id = str(_get(item, "id", "id_str", "rest_id", "tweetId") or "").strip()
    if not x_id.isdigit():
        x_id = x_id_from_url(_get(item, "url", "twitterUrl")) or ""
    handle = str(
        _get(item, "author.userName", "author.username", "author.screen_name", "user.screen_name", "userName", "username")
        or ""
    ).strip().removeprefix("@")
    if not handle:
        handle = _handle_from_url(_get(item, "url", "twitterUrl")) or ""
    if not x_id.isdigit() or not _HANDLE.match(handle):
        return None

    metrics = {name: _count(_get(item, *names)) for name, names in METRICS.items()}
    if not metrics["impressions"] and posted_at(x_id) < VIEWS_FROM:
        metrics["impressions"] = None  # not counted back then, not unseen
    reply_to_id =_id(_get(item, "inReplyToId", "inReplyToStatusId", "in_reply_to_status_id_str", "in_reply_to_status_id"))
    reply_to = _get(item, "inReplyToUsername", "in_reply_to_screen_name", "inReplyToScreenName")
    is_reply = _truthy(_get(item, "isReply")) or reply_to_id is not None
    quoted = _get(item, "quoted_tweet", "quotedTweet", "quote", "quoted_status")
    quoted_id = _id(_get(item, "quoteId", "quotedStatusId", "quoted_status_id_str"))
    is_quote = _truthy(_get(item, "isQuote")) or isinstance(quoted, Mapping) or quoted_id is not None
    quoted_url = _quoted_url(quoted, quoted_id)

    raw_text = _longest(item, "fullText", "full_text", "text", "note_tweet.text", "noteTweet.text")
    media = _media(item)
    text, cut, found_quote = _clean_text(raw_text, item, x_id, bool(media), is_quote, quoted_url)
    article = _get(item, "article")
    title = None
    if isinstance(article, Mapping):
        title = str(article.get("title") or "").strip() or None
        preview = str(article.get("previewText") or "").strip()
        if preview and preview not in text:
            text = (text + "\n\n" + preview).strip()

    return ScrapedPost(
        x_id=x_id,
        handle=handle,
        text=text,
        metrics=metrics,
        is_reply=is_reply,
        reply_to=str(reply_to).strip().removeprefix("@") if reply_to else None,
        reply_to_id=reply_to_id,
        conversation_id=_id(_get(item, "conversationId", "conversation_id_str", "conversation_id")),
        is_retweet=_truthy(_get(item, "isRetweet")) or isinstance(_get(item, "retweeted_tweet", "retweetedTweet", "retweeted_status"), Mapping),
        is_quote=is_quote,
        quoted_url=quoted_url or found_quote,
        media=media,
        article_title=title,
        followers=_count(_get(item, "author.followers", "author.followers_count", "author.followersCount", "user.followers_count", "user_followers_count")),
        cut=cut,
        source=source,
    )


def _clean_text(
    text: str, item: Mapping[str, Any], x_id: str, has_media: bool, is_quote: bool, quoted_url: str | None
) -> tuple[str, bool, str | None]:
    """The text as X shows it: entities decoded, t.co links expanded, the links X adds for media,
    a quoted post or a long post's "show more" taken off. Returns the text, whether it was cut and
    the quoted post's link when only the text had it."""
    text = html.unescape(text.replace("\r\n", "\n"))
    for entity in _list(item, "entities.urls"):
        short, full = entity.get("url"), entity.get("expanded_url") or entity.get("expandedUrl")
        if short and full:
            text = text.replace(str(short), str(full))
    for entity in (*_list(item, "extendedEntities.media"), *_list(item, "entities.media")):
        if entity.get("url"):
            text = text.replace(str(entity["url"]), "")

    cut = False
    found_quote: str | None = None
    while True:  # links X appends at the end
        match = re.search(r"\s*(\S+)\s*$", text)
        tail = match.group(1) if match else ""
        status = _STATUS.fullmatch(tail)
        if status and status.group(1) == x_id or "/i/web/status/" in tail:
            cut = True  # a long post's link to itself: the text stops early
        elif status and is_quote and (quoted_url is None or status.group(1) == x_id_from_url(quoted_url)):
            found_quote = found_quote or tail
        elif _TCO.fullmatch(tail) and (has_media or is_quote):
            pass  # a media or quote link X didn't expand
        else:
            break
        text = text[: match.start()] if match else text
    text = text.strip()
    if text.endswith("…") and len(text) >= CUT_AT:
        cut = True
    return text, cut, found_quote


def _media(item: Mapping[str, Any]) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    kinds = {"photo": "image", "image": "image", "video": "video", "animated_gif": "gif", "gif": "gif"}
    candidates = [*_list(item, "extendedEntities.media"), *_list(item, "entities.media"), *_list(item, "media")]
    for entry in candidates:
        url = entry.get("media_url_https") or entry.get("mediaUrl") or entry.get("url") or ""
        kind = kinds.get(str(entry.get("type", "")).lower(), "media")
        if url and not _TCO.fullmatch(str(url)) and (kind, url) not in found:
            found.append((kind, str(url)))
    return found


def _quoted_url(quoted: Any, quoted_id: str | None) -> str | None:
    if isinstance(quoted, Mapping):
        url = quoted.get("url") or quoted.get("twitterUrl")
        if url and x_id_from_url(url):
            return str(url)
        handle = _get(quoted, "author.userName", "author.screen_name", "user.screen_name")
        qid = _id(quoted.get("id") or quoted.get("id_str"))
        if handle and qid:
            return f"https://x.com/{handle}/status/{qid}"
        quoted_id = quoted_id or qid
    return f"https://x.com/i/status/{quoted_id}" if quoted_id else None


# --- Field access: nested JSON or flattened CSV columns --------------------------------------


def _get(item: Mapping[str, Any], *paths: str) -> Any:
    """The first of `paths` ("author.userName") that has a value."""
    for path in paths:
        value = _dig(item, path)
        if value not in (None, ""):
            return value
    return None


def _dig(item: Mapping[str, Any], path: str) -> Any:
    for flat in (path, path.replace(".", "/")):
        if flat in item:
            return item[flat]
    value: Any = item
    for key in path.split("."):
        if isinstance(value, Mapping):
            value = value.get(key)
        elif isinstance(value, list) and key.isdigit() and int(key) < len(value):
            value = value[int(key)]
        else:
            return None
    return value


def _list(item: Mapping[str, Any], path: str) -> list[Mapping[str, Any]]:
    value = _dig(item, path)
    if isinstance(value, list):
        return [entry for entry in value if isinstance(entry, Mapping)]
    found: list[Mapping[str, Any]] = []
    index = 0
    while True:  # CSV: "extendedEntities/media/0/url" ...
        prefix = f"{path.replace('.', '/')}/{index}/"
        entry = {key[len(prefix) :]: value for key, value in item.items() if str(key).startswith(prefix)}
        if not entry:
            return found
        found.append(entry)
        index += 1


def _longest(item: Mapping[str, Any], *paths: str) -> str:
    texts = [str(value) for path in paths if isinstance(value := _dig(item, path), str)]
    return max(texts, key=len, default="")


def _count(value: Any) -> int | None:
    if isinstance(value, Mapping):  # {"count": "1234", "state": "EnabledWithCount"}
        value = value.get("count")
    try:
        return parse_count(value)
    except ValueError:
        return None


def _id(value: Any) -> str | None:
    text = str(value).strip() if value not in (None, "") else ""
    return text if text.isdigit() else None


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return bool(value)


def _handle_from_url(url: Any) -> str | None:
    match = re.search(r"(?:x|twitter)\.com/(\w{1,15})/status/", str(url or ""))
    return match.group(1) if match and match.group(1) != "i" else None
