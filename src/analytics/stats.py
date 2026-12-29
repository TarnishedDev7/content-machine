"""Usual numbers from stored posts: medians, tiers and breakdowns, so evidence isn't mental math.

Works on any folder of post files with front matter: brain/my_content for you, or
research/competitors/<handle> for an account you study. Compare a post only with its own account.

Groups can be any front matter key, plus three worked out from the post's link and date: hour and
weekday (in your time zone), month and year. Rare counts (bookmarks, follows) are mostly 0, so groups
also get rates: the group's total per 1,000 of its views.
"""

import statistics
from dataclasses import dataclass, field
from datetime import timezone, tzinfo
from pathlib import Path
from typing import Any

from src.analytics.importer import read_stored_post
from src.analytics.x_export import posted_at, x_id_from_url
from src.core.files import iter_files
from src.utils.parsing import parse_count, parse_date

STAT_METRICS: tuple[str, ...] = (
    "impressions",
    "likes",
    "replies",
    "reposts",
    "bookmarks",
    "profile_visits",
    "new_follows",
)
RATE_METRICS: tuple[str, ...] = ("replies", "bookmarks", "profile_visits", "new_follows")
TIME_KEYS: tuple[str, ...] = ("hour", "weekday", "month", "year")
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


@dataclass
class PostNumbers:
    path: Path
    meta: dict[str, Any]

    def value(self, metric: str) -> int | None:
        try:
            return parse_count(self.meta.get(metric))
        except ValueError:
            return None


@dataclass
class Breakdown:
    value: str
    posts: list[PostNumbers]
    medians: dict[str, float | None]
    rates: dict[str, float | None] = field(default_factory=dict)


def load_posts(folder: Path) -> list[PostNumbers]:
    """Every post file under `folder` that has a view count."""
    posts: list[PostNumbers] = []
    for path in iter_files(folder):
        if path.suffix.lower() != ".md":
            continue
        post = read_stored_post(path)
        if post is not None and PostNumbers(path, post.meta).value("impressions") is not None:
            posts.append(PostNumbers(path, post.meta))
    return posts


def medians(posts: list[PostNumbers], metrics: tuple[str, ...] = STAT_METRICS) -> dict[str, float | None]:
    """The median of each metric over the posts that have it."""
    result: dict[str, float | None] = {}
    for metric in metrics:
        values = [value for post in posts if (value := post.value(metric)) is not None]
        result[metric] = statistics.median(values) if values else None
    return result


def rates(posts: list[PostNumbers], metrics: tuple[str, ...] = RATE_METRICS) -> dict[str, float | None]:
    """Each metric's total per 1,000 views, over the posts that have both numbers."""
    result: dict[str, float | None] = {}
    for metric in metrics:
        pairs = [(post.value(metric), post.value("impressions")) for post in posts]
        known = [(count, views) for count, views in pairs if count is not None and views]
        views = sum(views for _, views in known)
        result[metric] = 1000 * sum(count for count, _ in known) / views if views else None
    return result


def time_value(post: PostNumbers, key: str, tz: tzinfo = timezone.utc) -> str | None:
    """hour ("14:00") and weekday ("Mon") from the post's link, month ("2026-11") and year ("2026")
    from its date."""
    if key in ("month", "year"):
        try:
            day = parse_date(post.meta.get("published"))
        except ValueError:
            return None
        return day.strftime("%Y-%m" if key == "month" else "%Y") if day else None
    x_id = x_id_from_url(post.meta.get("url"))
    if x_id is None:
        return None
    local = posted_at(x_id).astimezone(tz)
    return f"{local.hour:02d}:00" if key == "hour" else _WEEKDAYS[local.weekday()]


def breakdown(posts: list[PostNumbers], key: str, tz: tzinfo = timezone.utc) -> list[Breakdown]:
    """Posts grouped by a front matter value (or hour, weekday, month, year), biggest group first; time
    groups in time order. A list (tags) counts each item."""
    groups: dict[str, list[PostNumbers]] = {}
    for post in posts:
        raw = time_value(post, key, tz) if key in TIME_KEYS else post.meta.get(key)
        for value in raw if isinstance(raw, list) else [raw]:
            name = "(none)" if value in (None, "") else str(value)
            groups.setdefault(name, []).append(post)
    result = [Breakdown(name, items, medians(items), rates(items)) for name, items in groups.items()]
    if key == "weekday":
        order = {day: number for number, day in enumerate(_WEEKDAYS)}
        result.sort(key=lambda group: order.get(group.value, 7))
    elif key in TIME_KEYS:
        result.sort(key=lambda group: group.value)
    else:
        result.sort(key=lambda group: (-len(group.posts), group.value))
    return result


def top_posts(posts: list[PostNumbers], metric: str, count: int) -> list[PostNumbers]:
    """The posts with the most of `metric` (posts without it are left out)."""
    ranked = [post for post in posts if post.value(metric) is not None]
    ranked.sort(key=lambda post: post.value(metric) or 0, reverse=True)
    return ranked[:count]
