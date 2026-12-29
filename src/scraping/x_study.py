"""Studying scraped accounts on few tokens: ranked digests to read, and labels written back in bulk.

Reading thousands of post files one by one costs a read each, plus their front matter. A digest puts
an account's posts in a few files, most viewed first, one short header line per post, with repeats
shown once. Labels (frame, pillar, post_type, hook_type, tone, topic, tags) come back as one CSV that
`apply_labels` writes into the files' front matter, instead of one edit per file.

Digests are generated: they live in research/_scrapes/digests/ (kept out of search) and are
rewritten each time.
"""

import csv
import statistics
from dataclasses import dataclass, field
from pathlib import Path

from src.analytics.importer import normalize, read_stored_post, set_front_matter, yaml_scalar
from src.core.config import Settings
from src.core.schemas import SourceType
from src.analytics.sorting import check_labels
from src.scraping.x_import import TOP_TAG, Account, account_posts, tag_list
from src.utils.parsing import parse_count

DIGEST_FOLDER = "digests"
LABEL_KEYS: tuple[str, ...] = ("frame", "pillar", "post_type", "hook_type", "tone", "topic")
_BAD_TAG_CHARACTERS = set("[]{}:#,\"'")
_DEDUPE_CHARS = 120


@dataclass
class Digest:
    account: Account
    parts: list[Path] = field(default_factory=list)
    posts: int = 0  # posts in the folder with a view count
    shown: int = 0
    repeats: int = 0  # posts left out as repeats of a post shown
    too_short: int = 0
    median: float | None = None
    characters: int = 0

    @property
    def tokens(self) -> int:
        """About how many tokens reading every part costs."""
        return self.characters // 4


def write_digest(
    settings: Settings,
    account: Account,
    top_only: bool = False,
    per_part: int = 250,
    min_chars: int = 0,
) -> Digest:
    """Write an account's posts, most viewed first, in parts of `per_part`."""
    digest = Digest(account)
    rows = []
    for post in account_posts(account.folder):
        views = _count(post.meta.get("impressions"))
        if views is None:
            continue
        digest.posts += 1
        rows.append((views, post))
    all_views = [views for views, _ in rows]
    digest.median = statistics.median(all_views) if all_views else None
    rows.sort(key=lambda row: (-row[0], row[1].path.name))

    shown: list[tuple[int, object, int]] = []  # views, post, times posted
    seen: dict[str, int] = {}
    for views, post in rows:
        tags = tag_list(post.meta.get("tags"))
        if top_only and not any(TOP_TAG.match(tag) for tag in tags):
            continue
        text = post.text
        if len(text) < min_chars:
            digest.too_short += 1
            continue
        key = normalize(text)[:_DEDUPE_CHARS]
        if key and key in seen:
            index = seen[key]
            shown[index] = (shown[index][0], shown[index][1], shown[index][2] + 1)
            digest.repeats += 1
            continue
        seen[key] = len(shown)
        shown.append((views, post, 1))
    digest.shown = len(shown)

    folder = settings.paths.x_scrapes / DIGEST_FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    prefix = f"{account.handle.lower()}_{'top' if top_only else 'all'}_"
    for old in folder.glob(prefix + "*.md"):
        old.unlink()  # generated: replaced every time
    chunks = [shown[i : i + per_part] for i in range(0, len(shown), per_part)] or [[]]
    for number, chunk in enumerate(chunks, start=1):
        path = folder / f"{prefix}{number:02d}.md"
        text = _part(settings, digest, top_only, chunk, number, len(chunks), (number - 1) * per_part)
        path.write_text(text, encoding="utf-8", newline="\n")
        digest.parts.append(path)
        digest.characters += len(text)
    return digest


def _part(settings: Settings, digest: Digest, top_only: bool, chunk: list, number: int, total: int, start: int) -> str:
    account = digest.account
    median = digest.median
    lines = [
        f"# @{account.handle}: {'top posts' if top_only else 'all posts'}, part {number} of {total}",
        "",
        f"A {account.kind}'s posts (someone else's: knowledge and patterns only, never their words as yours). "
        f"Files in `{settings.relative(account.folder)}/`. {digest.posts} posts with views; "
        f"the account's median is {_number(median)} views. Most viewed first; `x` is views over that median. "
        "A post repeated word for word is shown once.",
        "",
    ]
    for rank, (views, post, times) in enumerate(chunk, start=start + 1):
        meta = post.meta
        facts = [f"{views:,} views"]
        if median:
            facts[0] += f" ({views / median:.1f}x)"
        for metric, name in (("likes", "likes"), ("replies", "replies"), ("reposts", "reposts"), ("bookmarks", "bookmarks")):
            value = _count(meta.get(metric))
            if value:
                facts.append(f"{value:,} {name}")
        if meta.get("published"):
            facts.append(str(meta["published"]))
        if meta.get("format") and meta["format"] != "single":
            facts.append(str(meta["format"]))
        labels = [str(meta[key]) for key in ("hook_type", "tone") if meta.get(key)]
        if labels:
            facts.append("labeled " + "/".join(labels))
        if times > 1:
            facts.append(f"posted {times}x")
        lines.append(f"## {rank} · " + " · ".join(facts))
        lines.append(f"`{post.path.name}`")
        lines.append(post.text)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


# --- Labels ---------------------------------------------------------------------------------


@dataclass
class LabelResult:
    changed: list[Path] = field(default_factory=list)
    unchanged: int = 0
    problems: list[str] = field(default_factory=list)


def apply_labels(settings: Settings, csv_path: Path, dry_run: bool = False) -> LabelResult:
    """Write labels from a CSV into post files in the competitor and creator folders.

    Columns: `file` (the path from the project folder) and any of frame, pillar, post_type,
    hook_type, tone, topic, tags (tags separated by `;`, added to the file's own). Empty cells
    change nothing. Nothing is written if any row has a problem."""
    allowed = [s.path for s in settings.sources if s.source_type in (SourceType.COMPETITOR, SourceType.CREATOR_INSPIRATION)]
    result = LabelResult()
    edits: list[tuple[Path, str]] = []
    with csv_path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if "file" not in (reader.fieldnames or []):
            result.problems.append(f"{csv_path.name}: no `file` column")
            return result
        for raw in reader:
            row = {key.strip(): (value or "").strip() for key, value in raw.items() if key}
            if not any(row.values()):
                continue
            where = f"{csv_path.name}, line {reader.line_num}"
            path = (settings.root / row["file"]).resolve()
            if not any(folder in path.parents for folder in allowed):
                result.problems.append(f"{where}: {row['file']} isn't in a competitor or creator folder")
                continue
            post = read_stored_post(path) if path.is_file() else None
            if post is None:
                result.problems.append(f"{where}: no post file at {row['file']}")
                continue
            problems = [p for p in check_labels(row, settings.taxonomy) if not p.startswith("a post needs")]
            tags = [tag.strip().lower() for tag in row.get("tags", "").split(";") if tag.strip()]
            bad = [tag for tag in tags if _BAD_TAG_CHARACTERS & set(tag)]
            if bad:
                problems.append(f"tags can't hold [ ] {{ }} : # , or quotes: {bad}")
            if problems:
                result.problems.extend(f"{where}: {problem}" for problem in problems)
                continue
            updates = {key: yaml_scalar(row[key]) for key in LABEL_KEYS if row.get(key)}
            old_tags = tag_list(post.meta.get("tags"))
            new_tags = old_tags + [tag for tag in tags if tag not in old_tags]
            if new_tags != old_tags:
                updates["tags"] = "[" + ", ".join(new_tags) + "]"
            front = set_front_matter(post.front, updates)
            if front == post.front:
                result.unchanged += 1
                continue
            edits.append((path, post.render(front)))
    if result.problems or dry_run:
        result.changed = [path for path, _ in edits]
        return result
    for path, content in edits:
        path.write_bytes(content.encode("utf-8"))
        result.changed.append(path)
    return result


def _count(value: object) -> int | None:
    try:
        return parse_count(value)
    except ValueError:
        return None


def _number(value: float | None) -> str:
    return "-" if value is None else f"{value:,g}"
