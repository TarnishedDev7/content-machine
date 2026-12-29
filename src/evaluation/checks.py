"""Draft checks: the mechanical half of a review.

Claude judges voice, fun and substance. These checks catch what a machine catches better:
banned phrases, length, hashtags, open [SLOT?] markers, stacked catchphrases, tags that
aren't in config.yaml, and text that won't skim (long sentences, walls of text).
"""

import glob
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from src.core.config import Settings
from src.core.files import iter_files
from src.core.schemas import ContentMetadata, SourceType

LONG_POST_MAX_CHARS = 25_000  # X Premium long posts

_FRONT_MATTER = re.compile(r"\A---\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
_SECTION_HEADING = re.compile(r"^##\s", re.MULTILINE)
_THREAD_MARKER = re.compile(r"^[ \t]*\d{1,2}/(?=\s|$)", re.MULTILINE)  # "1/" but not "24/7"
_HASHTAG = re.compile(r"(?<![\w&/#])#[A-Za-z]\w*")
_SLOT = re.compile(r"\[[A-Z][A-Z0-9 '’/-]*\?\]")  # [NUMBER?], [YOUR STORY?], ...
_URL = re.compile(r"https?://\S+")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_SINGLE_WEIGHT_RANGES = ((0, 4351), (8192, 8205), (8208, 8223), (8242, 8247))
_QUOTES = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"'})
_DRAFT_EXTENSIONS = frozenset({".md", ".markdown", ".txt"})
_EXPECTED_TAGS = ("frame", "funnel", "pillar", "post_type", "format")


class Level(StrEnum):
    ERROR = "error"
    WARNING = "warning"


@dataclass(frozen=True)
class Issue:
    level: Level
    message: str


@dataclass
class DraftCheck:
    path: Path
    format: str | None = None
    posts: list[str] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)

    @property
    def errors(self) -> list[Issue]:
        return [issue for issue in self.issues if issue.level is Level.ERROR]

    @property
    def warnings(self) -> list[Issue]:
        return [issue for issue in self.issues if issue.level is Level.WARNING]


@dataclass
class BatchCheck:
    drafts: list[DraftCheck]
    issues: list[Issue] = field(default_factory=list)  # problems across the whole batch

    def count(self, level: Level) -> int:
        own = sum(1 for draft in self.drafts for issue in draft.issues if issue.level is level)
        return own + sum(1 for issue in self.issues if issue.level is level)


# --------------------------------------------------------------------------- text helpers


def x_length(text: str) -> int:
    """Length as X counts it, closely enough: links count 23, most emoji and CJK count 2."""
    links = _URL.findall(text)
    rest = _URL.sub("", text)
    weighted = sum(1 if _single_weight(ord(char)) else 2 for char in rest)
    return weighted + 23 * len(links)


def _single_weight(code: int) -> bool:
    return any(low <= code <= high for low, high in _SINGLE_WEIGHT_RANGES)


def split_front_matter(text: str) -> tuple[dict[str, Any], str]:
    match = _FRONT_MATTER.match(text)
    if not match:
        return {}, text
    data = yaml.safe_load(match.group(1)) or {}
    if not isinstance(data, dict):
        raise ValueError("front matter must be `key: value` lines")
    return data, text[match.end() :]


def post_text(body: str) -> str:
    """The post itself: everything before the first `## ` section (notes go after it)."""
    match = _SECTION_HEADING.search(body)
    return (body[: match.start()] if match else body).strip()


def split_thread(text: str) -> list[str]:
    """Split a thread written as `1/ ...`, `2/ ...` into its posts."""
    markers = [match.start() for match in _THREAD_MARKER.finditer(text)]
    if len(markers) < 2:
        return [text.strip()] if text.strip() else []
    bounds = [*markers, len(text)]
    posts = [text[start:end].strip() for start, end in zip(bounds, bounds[1:])]
    preamble = text[: markers[0]].strip()
    if preamble:
        posts[0] = f"{preamble}\n{posts[0]}"
    return posts


def long_sentences(text: str, max_words: int) -> list[str]:
    """Sentences with more than max_words words. A line break ends a sentence too."""
    return [
        sentence
        for line in text.splitlines()
        for sentence in _SENTENCE_END.split(line.strip())
        if len(sentence.split()) > max_words
    ]


def find_phrases(text: str, phrases: Iterable[str]) -> list[str]:
    """The phrases that occur in text, ignoring case and curly-versus-straight quotes."""
    haystack = text.translate(_QUOTES).lower()
    return [phrase for phrase in phrases if phrase.translate(_QUOTES).lower() in haystack]


# --------------------------------------------------------------------------- checks


def check_draft(path: Path, settings: Settings) -> DraftCheck:
    result = DraftCheck(path=path)
    try:
        meta, body = split_front_matter(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError) as exc:
        result.issues.append(Issue(Level.ERROR, f"can't read the file: {exc}"))
        return result

    result.issues.extend(_metadata_issues(meta, settings, path))
    post_format = meta.get("format")
    result.format = post_format if isinstance(post_format, str) else None

    text = post_text(body)
    result.posts = split_thread(text) if result.format == "thread" else ([text] if text else [])
    if not result.posts:
        result.issues.append(Issue(Level.ERROR, "no post text"))
        return result
    if result.format == "thread" and len(result.posts) < 2:
        result.issues.append(
            Issue(Level.WARNING, "format is thread, but there's only one post (number them 1/, 2/, ...)")
        )

    limit = LONG_POST_MAX_CHARS if result.format in ("long_post", "article") else settings.writing.single_post_max_chars
    for number, post in enumerate(result.posts, start=1):
        where = f"post {number}: " if len(result.posts) > 1 else ""
        length = x_length(post)
        if length > limit:
            result.issues.append(Issue(Level.ERROR, f"{where}{length} characters (limit {limit})"))
        for phrase in find_phrases(post, settings.writing.banned_phrases):
            result.issues.append(Issue(Level.ERROR, f'{where}banned phrase "{phrase}"'))
        catchphrases = find_phrases(post, settings.writing.signature_phrases)
        most = settings.writing.max_catchphrases_per_post
        if len(catchphrases) > most:
            result.issues.append(
                Issue(
                    Level.WARNING,
                    f"{where}{len(catchphrases)} catchphrases in one post ({', '.join(catchphrases)}); "
                    f"your real posts use {most} at most, so cut one",
                )
            )
        hashtags = _HASHTAG.findall(post)
        if hashtags:
            result.issues.append(Issue(Level.WARNING, f"{where}hashtags: {' '.join(hashtags)}"))
        result.issues.extend(_skim_issues(post, settings, where))

    slots = sorted(set(_SLOT.findall(text)))
    if slots:
        result.issues.append(Issue(Level.WARNING, f"needs you: {' '.join(slots)}"))
    return result


def _skim_issues(post: str, settings: Settings, where: str) -> list[Issue]:
    """Posts should skim on a phone: short sentences, and line breaks before a block gets long."""
    writing = settings.writing
    issues: list[Issue] = []
    for sentence in long_sentences(post, writing.max_sentence_words):
        words = sentence.split()
        issues.append(
            Issue(Level.WARNING, f'{where}long sentence ({len(words)} words): "{" ".join(words[:6])}..."; split it')
        )
    for line in post.splitlines():
        length = x_length(line)
        if length > writing.max_line_chars:
            issues.append(
                Issue(
                    Level.WARNING,
                    f"{where}wall of text: {length} characters with no line break (aim for {writing.max_line_chars} or less)",
                )
            )
    return issues


def check_drafts(paths: Iterable[Path], settings: Settings) -> BatchCheck:
    drafts = [check_draft(path, settings) for path in paths]
    batch = BatchCheck(drafts=drafts)
    phrases = settings.writing.signature_phrases
    with_catchphrase = [d for d in drafts if any(find_phrases(post, phrases) for post in d.posts)]
    if len(drafts) >= 3 and len(with_catchphrase) > len(drafts) / 2:
        batch.issues.append(
            Issue(
                Level.WARNING,
                f"catchphrases in {len(with_catchphrase)} of {len(drafts)} drafts; "
                "your real posts use them in about half",
            )
        )
    return batch


def collect_drafts(targets: Iterable[Path]) -> tuple[list[Path], list[Path]]:
    """Draft files from files, folders and patterns. Returns (files, targets that matched nothing).

    Patterns such as `content/drafts/2026-12-10_*` are expanded here, because PowerShell passes
    them to programs unexpanded.
    """
    files: list[Path] = []
    missing: list[Path] = []
    for target in targets:
        if target.is_file():
            files.append(target)
            continue
        matches = [target] if target.is_dir() else _expand(target)
        if not matches:
            missing.append(target)
        for match in matches:
            if match.is_dir():
                files.extend(path for path in iter_files(match) if path.suffix.lower() in _DRAFT_EXTENSIONS)
            elif match.suffix.lower() in _DRAFT_EXTENSIONS:
                files.append(match)
    return list(dict.fromkeys(path.resolve() for path in files)), missing


def _expand(pattern: Path) -> list[Path]:
    text = str(pattern)
    if not any(char in text for char in "*?["):
        return []
    return [Path(match) for match in sorted(glob.glob(text))]


def _metadata_issues(meta: dict[str, Any], settings: Settings, path: Path) -> list[Issue]:
    issues: list[Issue] = []
    try:
        ContentMetadata(source_type=SourceType.GENERATED, source_file=path.name, doc_id=path.name, **meta)
    except ValidationError as exc:
        for error in exc.errors():
            where = ".".join(str(part) for part in error["loc"]) or "front matter"
            issues.append(Issue(Level.ERROR, f"front matter {where}: {error['msg']}"))
    except TypeError as exc:  # a key like source_type, or keys that aren't text
        issues.append(Issue(Level.ERROR, f"front matter: {exc}"))

    taxonomy = settings.taxonomy
    vocabularies = {
        "frame": set(taxonomy.frames),
        "funnel": set(taxonomy.funnel_stages),
        "pillar": set(taxonomy.content_pillars),
        "post_type": set(taxonomy.post_types),
        "format": set(taxonomy.formats),
        "hook_type": set(taxonomy.hook_types),
        "tone": set(taxonomy.tones),
    }
    for name, allowed in vocabularies.items():
        value = meta.get(name)
        if value is None:
            if name in _EXPECTED_TAGS:
                issues.append(Issue(Level.WARNING, f"no {name} in front matter"))
        elif not isinstance(value, str) or value not in allowed:
            issues.append(
                Issue(Level.ERROR, f"{name} '{value}' isn't in config.yaml (options: {', '.join(sorted(allowed))})")
            )

    frame, post_type = meta.get("frame"), meta.get("post_type")
    owner = taxonomy.post_types.get(post_type) if isinstance(post_type, str) else None
    if frame in taxonomy.frames and owner is not None and owner != frame:
        issues.append(Issue(Level.ERROR, f"post type '{post_type}' belongs to the '{owner}' frame, not '{frame}'"))
    return issues
