"""The sorting file: which rows of X's exports are your posts, and the labels of new ones.

X's export doesn't say whether a row is a post or a reply. Claude decides once per row and writes
it to analytics/x_sorting.csv; `performance import` reads it every time. One row per post id:

- kind: post | thread | reply | cta | skip
  - post: your own post, or the first post of a thread. It gets a file and a row in
    post_performance.csv.
  - thread: a later part of a thread; parent is the id of the post it continues. Only needed when
    it went out more than 10 seconds after the post before it (faster parts are joined anyway).
  - reply: a reply to someone else's post. Not filed.
  - cta: a reply under your own post that only asks people to DM you. Not filed; parent can say
    which post it was under.
  - skip: anything else not worth filing, such as a post with no text.
- For a post: frame, pillar, post_type, hook_type, tone and topic, from config.yaml's taxonomy.
  format is optional (worked out as thread, single or long_post), promo is "yes" for a promotional
  post, tags are separated by ";", and origin defaults to handwritten.

A row listed here with any kind but thread is never joined to a thread by timing.
"""

import csv
from dataclasses import dataclass, field
from pathlib import Path

from src.core.config import TaxonomyConfig
from src.core.schemas import Origin

KINDS: tuple[str, ...] = ("post", "thread", "reply", "cta", "skip")
SORTING_COLUMNS: tuple[str, ...] = (
    "x_id",
    "kind",
    "parent",
    "frame",
    "pillar",
    "post_type",
    "format",
    "hook_type",
    "tone",
    "promo",
    "topic",
    "tags",
)
_LABELS = ("frame", "pillar", "post_type", "format", "hook_type", "tone", "topic")
_NEEDED_FOR_A_POST = ("frame", "pillar", "post_type", "hook_type", "tone", "topic")
_YES = frozenset({"yes", "y", "true", "1"})
_BAD_TAG_CHARACTERS = set("[]{}:#,\"'")


@dataclass
class Sorted:
    """Claude's decision about one row of the export."""

    x_id: str
    kind: str
    parent: str | None = None
    labels: dict[str, str] = field(default_factory=dict)
    tags: list[str] = field(default_factory=list)
    promo: bool = False
    origin: str = Origin.HANDWRITTEN.value


def read_sorting(path: Path, taxonomy: TaxonomyConfig) -> tuple[dict[str, Sorted], list[str]]:
    """The decisions in the sorting file, and its problems (bad kinds, labels or ids)."""
    if not path.is_file():
        return {}, []
    entries: dict[str, Sorted] = {}
    problems: list[str] = []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        missing = [column for column in ("x_id", "kind") if column not in (reader.fieldnames or [])]
        if missing:
            return {}, [f"{path.name}: no {' or '.join(missing)} column"]
        for raw in reader:
            row = {key.strip(): (value or "").strip() for key, value in raw.items() if key}
            if not any(row.values()):
                continue
            where = f"{path.name}, line {reader.line_num}"
            entry, entry_problems = _entry(row, taxonomy)
            problems.extend(f"{where}: {problem}" for problem in entry_problems)
            if entry is None:
                continue
            if entry.x_id in entries:
                problems.append(f"{where}: {entry.x_id} is sorted twice")
                continue
            entries[entry.x_id] = entry
    return entries, problems


def _entry(row: dict[str, str], taxonomy: TaxonomyConfig) -> tuple[Sorted | None, list[str]]:
    x_id, kind, parent = row.get("x_id", ""), row.get("kind", "").lower(), row.get("parent", "")
    if not x_id.isdigit():
        return None, [f"x_id {x_id!r} isn't a post id"]
    if kind not in KINDS:
        return None, [f"{x_id}: kind {kind!r}; use one of {', '.join(KINDS)}"]
    problems: list[str] = []
    if parent and not parent.isdigit():
        problems.append(f"{x_id}: parent {parent!r} isn't a post id")
    if kind == "thread" and not parent:
        problems.append(f"{x_id}: a thread part needs the id of the post it continues (parent)")
    entry = Sorted(x_id, kind, parent or None)
    if kind != "post":
        return entry, problems

    problems.extend(f"{x_id}: {problem}" for problem in check_labels(row, taxonomy))
    entry.labels = {key: row[key] for key in _LABELS if row.get(key)}
    entry.tags = [tag.strip().lower() for tag in row.get("tags", "").split(";") if tag.strip()]
    bad_tags = [tag for tag in entry.tags if _BAD_TAG_CHARACTERS & set(tag)]
    if bad_tags:
        problems.append(f"{x_id}: tags can't hold [ ] {{ }} : # , or quotes: {bad_tags}")
    entry.promo = row.get("promo", "").lower() in _YES
    origin = row.get("origin", "").lower()
    if origin:
        if origin not in {value.value for value in Origin}:
            problems.append(f"{x_id}: origin {origin!r}; use handwritten, ai_assisted or unknown")
        else:
            entry.origin = origin
    return entry, problems


def check_labels(row: dict[str, str], taxonomy: TaxonomyConfig) -> list[str]:
    """Problems with a post's labels: missing ones, and values config.yaml doesn't have."""
    problems: list[str] = []
    missing = [key for key in _NEEDED_FOR_A_POST if not row.get(key)]
    if missing:
        problems.append(f"a post needs {', '.join(missing)}")
    vocabularies = {
        "frame": taxonomy.frames,
        "pillar": taxonomy.content_pillars,
        "format": taxonomy.formats,
        "hook_type": taxonomy.hook_types,
        "tone": taxonomy.tones,
    }
    for key, allowed in vocabularies.items():
        value = row.get(key)
        if value and value not in allowed:
            problems.append(f"{key} {value!r} isn't in config.yaml")
    post_type, frame = row.get("post_type"), row.get("frame")
    if post_type:
        owner = taxonomy.post_types.get(post_type)
        if owner is None:
            problems.append(f"post_type {post_type!r} isn't in config.yaml")
        elif frame in taxonomy.frames and owner != frame:
            problems.append(f"post_type {post_type!r} belongs to the {owner} frame, not {frame}")
    return problems
