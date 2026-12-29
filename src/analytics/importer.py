"""Importing X analytics exports into your posts: numbers, new posts and tiers.

`plan_import` works everything out and changes nothing; `apply_import` writes the plan:

1. Your filed posts get the export's numbers and link (front matter), plus a note saying so.
2. Rows the sorting file marks as your posts get a file and a row in post_performance.csv.
3. Every post is re-tiered against the new median; moved files keep their references.

Rows nobody has sorted yet are listed in analytics/reports/x_unsorted.csv for Claude to sort.
"""

import csv
import difflib
import json
import os
import re
import statistics
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from src.analytics.sorting import Sorted, read_sorting
from src.analytics.x_export import (
    EXPORT_METRICS,
    Group,
    group_threads,
    merge_exports,
    read_export,
    x_id_from_url,
)
from src.core.config import Settings
from src.core.files import iter_files
from src.core.schemas import METRIC_FIELDS, PERFORMANCE_COLUMNS, TIER_FOLDERS, SourceType
from src.evaluation.checks import post_text, x_length
from src.utils.parsing import parse_count

SORTING_FILE = "x_sorting.csv"  # next to post_performance.csv
UNSORTED_REPORT = "x_unsorted.csv"  # in analytics/reports
NO_NUMBERS_FOLDER = "posts"
MIN_POSTS_FOR_TIERS = 5
NOTE_PREFIX = "- Numbers from your X export"

_MATCH_CHARS = 60  # a post matches when the start of one copy is inside the other
_MIN_MATCH = 20  # shorter texts must match exactly
_LENGTH_CAP = 250  # export texts are cut, so lengths are compared up to here
_SIMILAR = 0.85  # how alike two copies must be to match when neither contains the other
_SLUG_WORDS = 5
_SKIP_DIRS = frozenset({".venv", "venv", ".git", "search_index", "node_modules", "__pycache__"})
_FRONT_MATTER = re.compile(r"\A---\n(.*?)\n---[ \t]*(?:\n|\Z)", re.DOTALL)
_KEY = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*):")
_NOT_WORD = re.compile(r"[^\w\s]+")
_PLAIN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.,'/&()$%+-]*$")
_YAML_WORDS = frozenset({"yes", "no", "on", "off", "true", "false", "null", "none", "y", "n"})
_KEY_ORDER = (
    "author",
    "published",
    "captured",
    "url",
    "title",
    "topic",
    "frame",
    "pillar",
    "post_type",
    "format",
    "hook_type",
    "tone",
    "tags",
    "origin",
    *METRIC_FIELDS,
)


# --- Your stored posts --------------------------------------------------------------------


@dataclass
class StoredPost:
    """One of your post files: front matter (as written), the rest, and the parsed values."""

    path: Path
    front: str
    body: str
    meta: dict[str, Any]
    crlf: bool = False

    @property
    def text(self) -> str:
        return post_text(self.body)

    @property
    def first_part(self) -> str:
        """The first post of a stored thread (posts are separated by a line holding `---`)."""
        return re.split(r"\n---[ \t]*\n", self.text, maxsplit=1)[0]

    @property
    def x_id(self) -> str | None:
        return x_id_from_url(self.meta.get("url"))

    @property
    def impressions(self) -> int | None:
        return _count(self.meta.get("impressions"))

    def render(self, front: str | None = None, body: str | None = None) -> str:
        text = f"---\n{self.front if front is None else front}\n---\n{self.body if body is None else body}"
        return text.replace("\n", "\r\n") if self.crlf else text


def posts_folder(settings: Settings) -> Path:
    """brain/my_content (the folder of the my_post source)."""
    for source in settings.sources:
        if source.source_type is SourceType.MY_POST:
            return source.path
    raise KeyError("config.yaml has no source with source_type my_post")


def read_stored_post(path: Path) -> StoredPost | None:
    """A post file with front matter, or None for anything else."""
    raw = path.read_bytes().decode("utf-8")
    text = raw.replace("\r\n", "\n")
    match = _FRONT_MATTER.match(text)
    if not match:
        return None
    try:
        meta = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError:
        return None
    if not isinstance(meta, dict):
        return None
    return StoredPost(path, match.group(1), text[match.end() :], meta, "\r\n" in raw)


def load_stored_posts(settings: Settings) -> list[StoredPost]:
    """Every post file in brain/my_content's tier folders."""
    base = posts_folder(settings)
    posts: list[StoredPost] = []
    for folder in TIER_FOLDERS:
        for path in iter_files(base / folder, recursive=False):
            if path.suffix.lower() == ".md":
                post = read_stored_post(path)
                if post is not None:
                    posts.append(post)
    return posts


def tier_for(views: int | None, median: float | None) -> str:
    """The folder for a post: 2x the median or more is top, under half is under."""
    if views is None or median is None:
        return NO_NUMBERS_FOLDER
    if views >= 2 * median:
        return "top_performing"
    if views < median / 2:
        return "underperforming"
    return "average_performing"


# --- Front matter and notes, edited line by line so the rest stays as written --------------


def set_front_matter(front: str, updates: dict[str, str]) -> str:
    """Set `key: value` lines, adding missing keys where the usual key order puts them."""
    lines = front.split("\n") if front else []
    for key, value in updates.items():
        line = f"{key}: {value}"
        index = next((i for i, text in enumerate(lines) if _key_of(text) == key), None)
        if index is not None:
            lines[index] = line
            continue
        rank = _rank(key)
        insert_at = 0
        for i, text in enumerate(lines):
            other = _key_of(text)
            if other is not None and _rank(other) <= rank:
                insert_at = i + 1
        while insert_at < len(lines) and lines[insert_at][:1] in (" ", "\t", "-"):
            insert_at += 1  # stay after a key's continuation lines
        lines.insert(insert_at, line)
    return "\n".join(lines)


def upsert_note(body: str, prefix: str, line: str) -> str:
    """Replace the note starting with `prefix`, or add `line` at the end of `## Notes`."""
    lines = body.split("\n")
    for i, text in enumerate(lines):
        if text.startswith(prefix):
            lines[i] = line
            return "\n".join(lines)
    heading = next((i for i, text in enumerate(lines) if text.strip() == "## Notes"), None)
    if heading is None:
        return body.rstrip("\n") + f"\n\n## Notes\n{line}\n"
    end = heading + 1
    while end < len(lines) and lines[end].startswith(("- ", "  ")):
        end += 1
    lines.insert(end, line)
    return "\n".join(lines)


def _key_of(line: str) -> str | None:
    match = _KEY.match(line)
    return match.group(1) if match else None


def _rank(key: str) -> int:
    return _KEY_ORDER.index(key) if key in _KEY_ORDER else len(_KEY_ORDER)


def yaml_scalar(value: str) -> str:
    """A front matter value: plain when that's safe, double-quoted otherwise."""
    if _PLAIN.match(value) and value.lower() not in _YAML_WORDS and ": " not in value:
        return value
    return json.dumps(value, ensure_ascii=False)


# --- Matching export rows to stored posts -------------------------------------------------


@dataclass
class Match:
    post: StoredPost
    group: Group
    how: str  # link | text | partial (the stored copy lacks its beginning) | similar
    changes: dict[str, tuple[Any, str]] = field(default_factory=dict)
    content: str = ""  # the file after the update, when there are changes


def normalize(text: str) -> str:
    """Lowercase words only: punctuation, emoji and spacing don't decide a match."""
    return " ".join(_NOT_WORD.sub(" ", text.lower()).split())


def how_same(a: str, b: str) -> str | None:
    """Compare an export text with a stored copy, both normalized: 'text' when the export's start
    is in the copy, 'partial' when the copy's start is in the export's text (the copy lacks a
    beginning), None when neither."""
    if not a or not b:
        return None
    if min(len(a), len(b)) < _MIN_MATCH:
        return "text" if a == b else None
    shorter, longer = sorted((min(len(a), _LENGTH_CAP), min(len(b), _LENGTH_CAP)))
    if shorter < longer / 2:
        return None  # a short reply inside a long post isn't the post
    if a[:_MATCH_CHARS] in b:
        return "text"
    if b[:_MATCH_CHARS] in a:
        return "partial"
    return None


def match_posts(groups: list[Group], stored: list[StoredPost]) -> tuple[list[Match], list[str]]:
    """Find each stored post in the export: by link, then by text, then by similar text."""
    warnings: list[str] = []
    matches: list[Match] = []
    used: set[str] = set()
    by_id = {group.x_id: group for group in groups}
    heads = {group.x_id: normalize(group.head.text) for group in groups}

    waiting: list[StoredPost] = []
    for post in stored:
        group = by_id.get(post.x_id or "")
        if group is not None and group.x_id not in used:
            matches.append(Match(post, group, "link"))
            used.add(group.x_id)
        else:
            waiting.append(post)

    order = {"text": 0, "partial": 1}
    still_waiting: list[StoredPost] = []
    for post in waiting:
        stored_text = normalize(post.first_part)
        found = [
            (how, group)
            for group in groups
            if group.x_id not in used and (how := how_same(heads[group.x_id], stored_text))
        ]
        if not found:
            still_waiting.append(post)
            continue
        found.sort(key=lambda item: (order[item[0]], -item[1].head.impressions))
        how, group = found[0]
        if len(found) > 1:
            others = ", ".join(other.x_id for _, other in found[1:4])
            warnings.append(f"{post.path.name} also matches {others}; took {group.x_id} (most views)")
        matches.append(Match(post, group, how))
        used.add(group.x_id)

    for post in still_waiting:
        best, best_ratio = None, 0.0
        stored_text = normalize(post.first_part)[:200]
        if len(stored_text) < _MIN_MATCH:
            continue
        for group in groups:
            if group.x_id in used:
                continue
            matcher = difflib.SequenceMatcher(None, stored_text, heads[group.x_id][:200], autojunk=False)
            if matcher.real_quick_ratio() < _SIMILAR or matcher.quick_ratio() < _SIMILAR:
                continue
            ratio = matcher.ratio()
            if ratio > best_ratio:
                best, best_ratio = group, ratio
        if best is not None and best_ratio >= _SIMILAR:
            matches.append(Match(post, best, "similar"))
            used.add(best.x_id)
    return matches, warnings


def _changes(post: StoredPost, group: Group) -> dict[str, tuple[Any, str]]:
    """Fields to set on a stored post: the export's numbers, and its link and date if missing."""
    head = group.head
    changes: dict[str, tuple[Any, str]] = {}
    for metric in EXPORT_METRICS:
        new = head.metrics.get(metric)
        if new is not None and _count(post.meta.get(metric)) != new:
            changes[metric] = (post.meta.get(metric), str(new))
    if x_id_from_url(post.meta.get("url")) != head.x_id:
        changes["url"] = (post.meta.get("url"), head.url)
    if not post.meta.get("published"):
        changes["published"] = (None, head.published.isoformat())
    return changes


def _date_warning(post: StoredPost, group: Group) -> str | None:
    published = post.meta.get("published")
    if published and str(published) != group.head.published.isoformat():
        return f"{post.path.name}: published {published} here, {group.head.published.isoformat()} in X's export"
    return None


# --- The plan -------------------------------------------------------------------------------


@dataclass
class NewPost:
    group: Group
    entry: Sorted
    path: Path
    content: str
    row: dict[str, str]


@dataclass
class ImportPlan:
    exports: list[Path]
    rows_read: int
    groups: list[Group]
    matches: list[Match]
    new_posts: list[NewPost]
    left_out: Counter[str]
    unsorted: list[Group]
    moves: list[tuple[Path, Path]]
    median: float | None
    with_numbers: int
    csv_columns: list[str]
    csv_rows: list[dict[str, str]]
    csv_changed: bool
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def threads(self) -> int:
        return sum(1 for group in self.groups if group.is_thread)

    @property
    def updated(self) -> list[Match]:
        return [match for match in self.matches if match.changes]


def sorting_path(settings: Settings) -> Path:
    return settings.paths.analytics_csv.parent / SORTING_FILE


def plan_import(settings: Settings, exports: list[Path], today: date | None = None) -> ImportPlan:
    """Everything an import would do, without changing a file. ExportError for a bad export."""
    today = today or date.today()
    errors: list[str] = []
    warnings: list[str] = []

    per_file = [read_export(path, settings.project.tz) for path in exports]
    rows = merge_exports(per_file)
    sorting, problems = read_sorting(sorting_path(settings), settings.taxonomy)
    errors.extend(problems)
    links = {entry.x_id: entry.parent for entry in sorting.values() if entry.kind == "thread" and entry.parent}
    standalone = {entry.x_id for entry in sorting.values() if entry.kind != "thread"}
    groups, problems = group_threads(rows, links, standalone)
    warnings.extend(problems)

    stored = load_stored_posts(settings)
    matches, problems = match_posts(groups, stored)
    warnings.extend(problems)
    for match in matches:
        if (warning := _date_warning(match.post, match.group)) is not None:
            warnings.append(warning)
        if match.how in ("partial", "similar"):
            what = "lacks the beginning X has" if match.how == "partial" else "differs a little from X's"
            warnings.append(f"{match.post.path.name} matched {match.group.x_id}, but its text {what}: check it")

    matched_ids = {match.group.x_id for match in matches}
    chosen: list[tuple[Group, Sorted]] = []
    unsorted: list[Group] = []
    left_out: Counter[str] = Counter()
    for group in groups:
        entry = sorting.get(group.x_id)
        if group.x_id in matched_ids:
            if entry is not None and entry.kind != "post":
                warnings.append(f"{group.x_id} is sorted as {entry.kind}, but it's one of your filed posts")
            continue
        if entry is None:
            unsorted.append(group)
        elif entry.kind == "post":
            if group.text.strip():
                chosen.append((group, entry))
            else:
                errors.append(f"{group.x_id} is sorted as a post but has no text; sort it as skip")
        else:
            left_out[entry.kind] += 1

    # Views after the import, for the median and the tiers.
    views: dict[Path, int | None] = {post.path: post.impressions for post in stored}
    for match in matches:
        new = match.group.head.metrics.get("impressions")
        if new is not None:
            views[match.post.path] = new
    known = [value for value in views.values() if value is not None]
    known += [v for group, _ in chosen if (v := group.head.metrics.get("impressions")) is not None]
    median = statistics.median(known) if len(known) >= MIN_POSTS_FOR_TIERS else None

    base = posts_folder(settings)
    note = _note_line(settings, exports, today)
    for match in matches:
        match.changes = _changes(match.post, match.group)
        if match.changes:
            front = set_front_matter(match.post.front, {key: new for key, (_, new) in match.changes.items()})
            body = upsert_note(match.post.body, NOTE_PREFIX, note(match.group))
            match.content = match.post.render(front, body)

    names = {path.name for folder in TIER_FOLDERS for path in iter_files(base / folder, recursive=False)}
    new_posts: list[NewPost] = []
    for group, entry in chosen:
        folder = tier_for(group.head.metrics.get("impressions"), median)
        name = _unique_name(today, entry.labels.get("topic") or group.head.text, names)
        names.add(name)
        new_posts.append(
            NewPost(group, entry, base / folder / name, _new_post_file(group, entry, today, note(group)), {})
        )

    moves: list[tuple[Path, Path]] = []
    for post in stored:
        folder = tier_for(views[post.path], median)
        if post.path.parent.name != folder:
            target = base / folder / post.path.name
            if target.exists():
                errors.append(f"can't move {post.path.name} to {folder}/: a file there has that name")
            else:
                moves.append((post.path, target))

    columns, csv_rows, original = _read_performance(settings.paths.analytics_csv)
    for match in matches:
        _update_row(csv_rows, columns, match)
    for new in new_posts:
        new.row = _new_row(columns, new)
        csv_rows.append(new.row)
    csv_changed = original != csv_rows

    return ImportPlan(
        exports=list(exports),
        rows_read=len(rows),
        groups=groups,
        matches=matches,
        new_posts=new_posts,
        left_out=left_out,
        unsorted=unsorted,
        moves=moves,
        median=median,
        with_numbers=len(known),
        csv_columns=columns,
        csv_rows=csv_rows,
        csv_changed=csv_changed,
        warnings=warnings,
        errors=errors,
    )


def _note_line(settings: Settings, exports: list[Path], today: date) -> Callable[[Group], str]:
    paths = {path.name: settings.relative(path) for path in exports}

    def line(group: Group) -> str:
        return f"{NOTE_PREFIX} (`{paths.get(group.head.source, group.head.source)}`), imported {today.isoformat()}."

    return line


def _unique_name(today: date, words: str, taken: set[str]) -> str:
    slug = slugify(words)
    name = f"{today.isoformat()}_{slug}.md"
    number = 2
    while name in taken:
        name = f"{today.isoformat()}_{slug}-{number}.md"
        number += 1
    return name


def slugify(text: str, words: int = _SLUG_WORDS) -> str:
    tokens = re.findall(r"[a-z0-9]+", text.lower().replace("'", "").replace("’", ""))
    return "-".join(tokens[:words])[:60].rstrip("-") or "post"


def default_format(group: Group) -> str:
    if group.is_thread:
        return "thread"
    head = group.head
    return "long_post" if head.may_be_cut or x_length(head.text) > 280 else "single"


def _new_post_file(group: Group, entry: Sorted, today: date, note: str) -> str:
    head = group.head
    labels = dict(entry.labels)
    labels.setdefault("format", default_format(group))
    lines = ["---", "author: me", f"published: {head.published.isoformat()}", f"captured: {today.isoformat()}"]
    lines.append(f"url: {head.url}")
    for key in ("topic", "frame", "pillar", "post_type", "format", "hook_type", "tone"):
        if labels.get(key):
            lines.append(f"{key}: {yaml_scalar(labels[key])}")
    if entry.tags:
        lines.append("tags: [" + ", ".join(entry.tags) + "]")
    lines.append(f"origin: {entry.origin}")
    for metric in EXPORT_METRICS:
        value = head.metrics.get(metric)
        if value is not None:
            lines.append(f"{metric}: {value}")
    lines.append("---")

    notes = [note, "- X's export drops line breaks, so the words are exact but the layout isn't yours."]
    if group.is_thread:
        others = ", ".join(str(part.impressions) for part in group.parts[1:])
        notes.append(f"- A thread of {len(group.parts)} posts. The numbers are the first post's; the others had {others} views.")
    if any(part.may_be_cut for part in group.parts):
        notes.append(
            "- X's export cuts long posts at about 278 characters, so this may be cut off. "
            "Paste the full text to complete it."
        )
    if any(part.has_media for part in group.parts):
        notes.append("- It had an image or video (X counted media views); the export doesn't include it.")
    if entry.promo:
        notes.append("- Promotional: it counts toward the 1 post in 10 that sells.")
    return "\n".join(lines) + "\n" + group.text + "\n\n## Notes\n" + "\n".join(notes) + "\n"


# --- post_performance.csv -----------------------------------------------------------------


def _read_performance(path: Path) -> tuple[list[str], list[dict[str, str]], list[dict[str, str]]]:
    """Columns, rows to edit, and an untouched copy to compare with."""
    if not path.is_file():
        return list(PERFORMANCE_COLUMNS), [], []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        columns = list(reader.fieldnames or [])
        rows = [dict(row) for row in reader]
    columns += [column for column in PERFORMANCE_COLUMNS if column not in columns]
    rows = [{column: row.get(column) or "" for column in columns} for row in rows]
    return columns, rows, [dict(row) for row in rows]


def _find_row(rows: list[dict[str, str]], stem: str, x_id: str) -> dict[str, str] | None:
    for row in rows:
        if row.get("post_id") in (stem, x_id) or x_id_from_url(row.get("url")) == x_id:
            return row
    return None


def _update_row(rows: list[dict[str, str]], columns: list[str], match: Match) -> None:
    head = match.group.head
    row = _find_row(rows, match.post.path.stem, head.x_id)
    if row is None:
        row = {column: "" for column in columns}
        meta = match.post.meta
        for key in ("frame", "pillar", "post_type", "format", "hook_type", "topic", "origin"):
            row[key] = str(meta.get(key) or "")
        row["published"] = str(meta.get("published") or head.published.isoformat())
        row["text"] = match.post.text
        row["has_media"] = "true" if head.has_media else "false"
        row["is_promotional"] = "false"
        row["quotes"] = str(meta.get("quotes") or "")
        rows.append(row)
    row["post_id"] = head.x_id
    row["url"] = head.url
    if not row.get("published"):
        row["published"] = head.published.isoformat()
    for metric in EXPORT_METRICS:
        value = head.metrics.get(metric)
        if value is not None:
            row[metric] = str(value)


def _new_row(columns: list[str], new: NewPost) -> dict[str, str]:
    head, entry = new.group.head, new.entry
    row = {column: "" for column in columns}
    row.update(
        post_id=head.x_id,
        published=head.published.isoformat(),
        text=new.group.text,
        url=head.url,
        topic=entry.labels.get("topic", ""),
        origin=entry.origin,
        has_media="true" if any(part.has_media for part in new.group.parts) else "false",
        is_promotional="true" if entry.promo else "false",
    )
    for key in ("frame", "pillar", "post_type", "hook_type"):
        row[key] = entry.labels.get(key, "")
    row["format"] = entry.labels.get("format") or default_format(new.group)
    for metric in EXPORT_METRICS:
        value = head.metrics.get(metric)
        row[metric] = "" if value is None else str(value)
    notes = []
    if new.group.is_thread:
        notes.append(f"thread of {len(new.group.parts)} posts; numbers are the first post's")
    if any(part.may_be_cut for part in new.group.parts):
        notes.append("text may be cut off by the export")
    row["notes"] = "; ".join(notes)
    return {column: row.get(column, "") for column in columns}


# --- Writing ------------------------------------------------------------------------------


@dataclass
class ImportResult:
    updated: int
    created: int
    moved: int
    references: list[Path]
    csv_written: bool


def apply_import(settings: Settings, plan: ImportPlan) -> ImportResult:
    """Write a plan. Refuses while the sorting file has problems. Never overwrites a new file."""
    if plan.errors:
        raise ValueError("the plan has errors; fix them before importing")
    for match in plan.updated:
        match.post.path.write_bytes(match.content.encode("utf-8"))
    for new in plan.new_posts:
        new.path.parent.mkdir(parents=True, exist_ok=True)
        with new.path.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(new.content)
    renamed = [(settings.relative(source), settings.relative(target)) for source, target in plan.moves]
    for source, target in plan.moves:
        target.parent.mkdir(parents=True, exist_ok=True)
        source.rename(target)
    references = rewrite_references(settings.root, renamed)
    if plan.csv_changed:
        csv_path = settings.paths.analytics_csv
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        with csv_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=plan.csv_columns)
            writer.writeheader()
            writer.writerows(plan.csv_rows)
    return ImportResult(len(plan.updated), len(plan.new_posts), len(plan.moves), references, plan.csv_changed)


def rewrite_references(root: Path, replacements: list[tuple[str, str]]) -> list[Path]:
    """Point every .md file that names a moved file at its new path (bytes, so line endings stay)."""
    if not replacements:
        return []
    pairs = [(old.encode(), new.encode()) for old, new in replacements]
    changed: list[Path] = []
    for folder, dirs, files in os.walk(root):
        dirs[:] = [name for name in dirs if name not in _SKIP_DIRS]
        for name in files:
            if not name.lower().endswith(".md"):
                continue
            path = Path(folder) / name
            data = path.read_bytes()
            updated = data
            for old, new in pairs:
                updated = updated.replace(old, new)
            if updated != data:
                path.write_bytes(updated)
                changed.append(path)
    return sorted(changed)


def write_unsorted_report(settings: Settings, plan: ImportPlan) -> Path | None:
    """List the rows to sort (one line each) in analytics/reports/x_unsorted.csv.

    Removes an old list when nothing is left to sort. Returns the path when there's a list.
    """
    path = settings.paths.analytics_reports / UNSORTED_REPORT
    if not plan.unsorted:
        if path.is_file():
            path.unlink()
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    columns = ("x_id", "posted", "views", "likes", "replies", "bookmarks", "profile_visits", "parts", "text")
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(columns)
        for group in plan.unsorted:
            head = group.head
            text = " ‖ ".join(" / ".join(line for line in part.text.split("\n") if line.strip()) for part in group.parts)
            writer.writerow(
                [
                    head.x_id,
                    head.posted_at.astimezone(settings.project.tz).strftime("%Y-%m-%d %H:%M"),
                    *(head.metrics.get(key) if head.metrics.get(key) is not None else "" for key in
                      ("impressions", "likes", "replies", "bookmarks", "profile_visits")),
                    len(group.parts),
                    text,
                ]
            )
    return path


def _count(value: object) -> int | None:
    try:
        return parse_count(value)
    except ValueError:
        return None
