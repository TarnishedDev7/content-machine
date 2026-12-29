"""Reading X analytics exports: the "account_analytics_content" CSV that X lets you download.

X's export mixes posts, thread parts and replies with no column to tell them apart, and it cuts
long posts at about 278 characters. This module only reads, merges and groups the rows. Which
rows are your posts is decided once, in the sorting file (src/analytics/sorting.py).
"""

import csv
from dataclasses import dataclass, field
from datetime import date, datetime, timezone, tzinfo
from pathlib import Path

from src.utils.parsing import parse_count

# X ids carry the time they were made: milliseconds since this moment, shifted left 22 bits.
_X_EPOCH_MS = 1288834974657

# The export cuts long posts at about 278 characters. From this length on, a text may be cut.
CUT_AT = 270

# Parts of a thread go out within seconds of each other.
THREAD_GAP_SECONDS = 10

# The metrics the export has, by our names (src/core/schemas.py METRIC_FIELDS). It has no quotes.
EXPORT_METRICS: tuple[str, ...] = (
    "impressions",
    "likes",
    "reposts",
    "replies",
    "bookmarks",
    "profile_visits",
    "link_clicks",
    "new_follows",
)

# Our name -> the export's column names (any case), today's format first, the older one after.
_COLUMNS: dict[str, tuple[str, ...]] = {
    "x_id": ("post id", "tweet id"),
    "text": ("post text", "tweet text"),
    "url": ("post link", "tweet permalink"),
    "impressions": ("impressions",),
    "likes": ("likes",),
    "reposts": ("reposts", "retweets"),
    "replies": ("replies",),
    "bookmarks": ("bookmarks",),
    "profile_visits": ("profile visits", "user profile clicks"),
    "link_clicks": ("url clicks",),
    "new_follows": ("new follows", "follows"),
    "media_views": ("media views",),
    "video_views": ("video views",),
}
_REQUIRED = ("x_id", "text", "impressions")


class ExportError(ValueError):
    """The file isn't an X analytics export this tool can read."""


@dataclass
class ExportRow:
    """One row of an export: a post, a thread part or a reply.

    `published` is the day in your time zone, read from the post id. (The export's Date column is
    the day in UTC, which can be a day off from what you see on X.)
    """

    x_id: str
    published: date
    text: str
    url: str
    metrics: dict[str, int | None]
    has_media: bool
    source: str  # the export file it came from

    @property
    def posted_at(self) -> datetime:
        return posted_at(self.x_id)

    @property
    def impressions(self) -> int:
        return self.metrics.get("impressions") or 0

    @property
    def may_be_cut(self) -> bool:
        return len(self.text) >= CUT_AT


@dataclass
class Group:
    """A post with the thread parts that follow it (just the post when it isn't a thread)."""

    parts: list[ExportRow] = field(default_factory=list)

    @property
    def head(self) -> ExportRow:
        return self.parts[0]

    @property
    def x_id(self) -> str:
        return self.head.x_id

    @property
    def text(self) -> str:
        """The parts, separated by a line holding only `---`, as threads are stored."""
        return "\n\n---\n\n".join(part.text for part in self.parts)

    @property
    def is_thread(self) -> bool:
        return len(self.parts) > 1


def posted_at(x_id: str) -> datetime:
    """When a post went out (UTC), read from its id."""
    return datetime.fromtimestamp(((int(x_id) >> 22) + _X_EPOCH_MS) / 1000, tz=timezone.utc)


def x_id_from_url(url: object) -> str | None:
    """The post id at the end of an X link (x.com/<handle>/status/<id>), if there is one."""
    if not url:
        return None
    tail = str(url).strip().rstrip("/").split("/status/")
    if len(tail) != 2:
        return None
    candidate = tail[1].split("?")[0].split("/")[0]
    return candidate if candidate.isdigit() else None


def read_export(path: Path, tz: tzinfo = timezone.utc) -> list[ExportRow]:
    """Every row of one export, dated in `tz`. Raises ExportError for a file that isn't one."""
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        header = {name.strip().lower(): name for name in (reader.fieldnames or [])}
        columns: dict[str, str] = {}
        for key, names in _COLUMNS.items():
            found = next((header[name] for name in names if name in header), None)
            if found is not None:
                columns[key] = found
        missing = [_COLUMNS[key][0] for key in _REQUIRED if key not in columns]
        if missing:
            raise ExportError(
                f"{path.name} isn't an X analytics export: no {', '.join(repr(m) for m in missing)} column"
            )

        rows: list[ExportRow] = []
        for raw in reader:
            x_id = (raw.get(columns["x_id"]) or "").strip()
            if not x_id:
                continue
            try:
                rows.append(_row(raw, columns, x_id, path.name, tz))
            except ValueError as exc:
                raise ExportError(f"{path.name}, line {reader.line_num}: {exc}") from exc
    return rows


def _row(raw: dict[str, str], columns: dict[str, str], x_id: str, source: str, tz: tzinfo) -> ExportRow:
    if not x_id.isdigit():
        raise ValueError(f"post id {x_id!r} isn't a number")

    def value(key: str) -> str | None:
        return raw.get(columns[key]) if key in columns else None

    published = posted_at(x_id).astimezone(tz).date()
    metrics = {metric: parse_count(value(metric)) for metric in EXPORT_METRICS}
    media = (parse_count(value("media_views")) or 0) + (parse_count(value("video_views")) or 0)
    text = (value("text") or "").replace("\r\n", "\n").strip()
    url = (value("url") or "").strip() or f"https://x.com/i/status/{x_id}"
    return ExportRow(x_id, published, text, url, metrics, media > 0, source)


def merge_exports(exports: list[list[ExportRow]]) -> list[ExportRow]:
    """One row per post across several exports, oldest first.

    When a post is in more than one, the row with the most views wins: numbers only grow, so
    that's the newest count. On a tie, the export given last wins.
    """
    best: dict[str, ExportRow] = {}
    for rows in exports:
        for row in rows:
            kept = best.get(row.x_id)
            if kept is None or row.impressions >= kept.impressions:
                best[row.x_id] = row
    return sorted(best.values(), key=lambda row: int(row.x_id))


def group_threads(
    rows: list[ExportRow],
    links: dict[str, str] | None = None,
    standalone: set[str] | None = None,
    gap_seconds: int = THREAD_GAP_SECONDS,
) -> tuple[list[Group], list[str]]:
    """Group rows (oldest first) into posts with their thread parts.

    A row that went out within `gap_seconds` of the row before it is a part of that row's thread.
    `links` (part id -> the id of the post it continues) adds parts the timing misses, such as a
    second post added a minute later; `standalone` ids are never joined by timing. Returns the
    groups and problems (a link to a post that isn't in the export, or that comes later).
    """
    links = links or {}
    standalone = standalone or set()
    groups: list[Group] = []
    group_of: dict[str, Group] = {}
    problems: list[str] = []
    previous: ExportRow | None = None
    for row in rows:
        parent = links.get(row.x_id)
        group: Group | None = None
        if parent is not None:
            group = group_of.get(parent)
            if group is None:
                problems.append(f"{row.x_id} continues {parent}, which isn't an earlier post in the export")
        elif (
            previous is not None
            and row.x_id not in standalone
            and (row.posted_at - previous.posted_at).total_seconds() <= gap_seconds
        ):
            group = group_of[previous.x_id]
        if group is None:
            group = Group()
            groups.append(group)
        group.parts.append(row)
        group_of[row.x_id] = group
        previous = row
    return groups, problems
