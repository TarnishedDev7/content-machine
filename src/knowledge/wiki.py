"""The knowledge base as a wiki: read its pages, rebuild the catalog, check its health.

Claude writes the pages. This module does the bookkeeping that would otherwise cost tokens:
the catalog (one line per page) is generated, and `lint` finds entries without sources,
broken links, duplicate entries and resources nobody has read yet.
"""

import re
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from src.core.config import Settings
from src.core.files import IMAGE_EXTENSIONS, iter_files
from src.core.schemas import KNOWLEDGE_DOMAINS, SourceType
from src.ingestion.readers import is_readable

CATALOG = "catalog.md"
RULES = "index.md"
BENCHMARKS = "benchmarks.md"
CONFIDENCE_VALUES = ("yours", "you confirmed", "one source", "several sources agree", "sources disagree")

_FIELD = re.compile(r"^- ([A-Za-z][A-Za-z ]*?):\s*(.*)$")
_LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
_BACKTICKED = re.compile(r"`([^`]+)`")
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)


@dataclass
class Entry:
    title: str
    line: int
    fields: dict[str, str] = field(default_factory=dict)  # "source" -> "`brain/...`, 2026-12-10"


@dataclass
class Page:
    path: Path
    relative: str  # project-relative, for messages
    domain: str  # the folder under knowledge/, or "" for a top-level file
    title: str | None
    summary: str | None
    entries: list[Entry]
    links: list[tuple[int, str]]  # (line, target) of every markdown link


def parse_page(path: Path, settings: Settings) -> Page:
    text = path.read_text(encoding="utf-8")
    lines = _HTML_COMMENT.sub(lambda m: "\n" * m.group(0).count("\n"), text).split("\n")
    title: str | None = None
    summary_lines: list[str] = []
    summary_done = False
    entries: list[Entry] = []
    links: list[tuple[int, str]] = []
    in_fence = False
    for number, line in enumerate(lines, start=1):
        if line.lstrip().startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        links.extend((number, target) for target in _LINK.findall(line))
        if line.startswith("# ") and title is None and not entries:
            title = line[2:].strip()
            continue
        if line.startswith("## "):
            entries.append(Entry(line[3:].strip(), number))
            summary_done = True
            continue
        if entries:
            match = _FIELD.match(line)
            if match:
                entries[-1].fields.setdefault(match.group(1).strip().lower(), match.group(2).strip())
            continue
        # The summary: the first paragraph under the title (not a "Related:" line or code).
        if title is not None and not summary_done:
            stripped = line.strip()
            if not stripped:
                summary_done = bool(summary_lines)
            elif stripped.startswith(("Related:", "#", "|", ">")) or line.startswith("    "):
                summary_done = bool(summary_lines)
            else:
                summary_lines.append(stripped)

    knowledge = settings.paths.knowledge
    parts = path.parent.relative_to(knowledge).parts if path.is_relative_to(knowledge) else ()
    summary = " ".join(summary_lines) or None
    if summary and len(summary) > 180:
        summary = summary[:177].rstrip() + "..."
    return Page(path, settings.relative(path), parts[0] if parts else "", title, summary, entries, links)


def load_pages(settings: Settings) -> list[Page]:
    """Every page of the knowledge base (topic pages and benchmarks), not the rules or the catalog."""
    root = settings.paths.knowledge
    pages: list[Page] = []
    for path in iter_files(root):
        if path.suffix.lower() != ".md":
            continue
        if path.parent == root and path.name.lower() in (CATALOG, RULES):
            continue
        pages.append(parse_page(path, settings))
    return pages


# --------------------------------------------------------------------------- catalog


def render_catalog(settings: Settings, pages: list[Page]) -> str:
    topic_pages = [page for page in pages if page.domain]
    benchmarks = next((p for p in pages if not p.domain and p.path.name.lower() == BENCHMARKS), None)
    entries = sum(len(page.entries) for page in topic_pages)
    numbers = len(benchmarks.entries) if benchmarks else 0
    lines = [
        "# Knowledge catalog",
        "",
        "Every page of the knowledge base, with its one-line summary and number of entries.",
        "`main.py index` rebuilds this file, so don't edit it by hand. To find something specific,",
        'search instead: `main.py search "<words>" --in knowledge`.',
        "",
        f"{_count(len(topic_pages), 'page')} · {_count(entries, 'entry', 'entries')} · "
        f"{_count(numbers, 'number')} in [Benchmarks](benchmarks.md)",
    ]
    for domain in sorted(set(KNOWLEDGE_DOMAINS) | {page.domain for page in topic_pages}):
        in_domain = sorted(
            (page for page in topic_pages if page.domain == domain),
            key=lambda page: (page.title or page.path.stem).lower(),
        )
        lines += ["", f"## {domain}"]
        if not in_domain:
            lines.append("Nothing yet.")
            continue
        for page in in_domain:
            link = page.path.relative_to(settings.paths.knowledge).as_posix()
            summary = f": {page.summary}" if page.summary else ""
            lines.append(f"- [{page.title or page.path.stem}]({link}){summary} ({len(page.entries)})")
    return "\n".join(lines) + "\n"


def write_catalog(settings: Settings) -> tuple[Path, bool]:
    """Rebuild knowledge/catalog.md. Returns its path and whether it changed."""
    path = settings.paths.knowledge / CATALOG
    content = render_catalog(settings, load_pages(settings))
    if path.is_file() and path.read_text(encoding="utf-8") == content:
        return path, False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path, True


# --------------------------------------------------------------------------- lint


class Severity(StrEnum):
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


@dataclass(frozen=True)
class LintIssue:
    severity: Severity
    path: str
    line: int | None
    message: str

    @property
    def where(self) -> str:
        return f"{self.path}:{self.line}" if self.line else self.path


def lint(settings: Settings) -> list[LintIssue]:
    """Health check of the knowledge base, plus what's still waiting to be read."""
    issues: list[LintIssue] = []
    seen_titles: dict[str, list[tuple[Page, Entry]]] = {}
    for page in load_pages(settings):
        issues.extend(_page_issues(settings, page))
        if page.domain:
            for entry in page.entries:
                seen_titles.setdefault(_normalize(entry.title), []).append((page, entry))

    for same in seen_titles.values():
        if len(same) > 1:
            page, entry = same[0]
            elsewhere = ", ".join(f"{p.relative}:{e.line}" for p, e in same[1:])
            issues.append(
                LintIssue(Severity.WARNING, page.relative, entry.line, f'"{entry.title}" is also at {elsewhere}; merge them')
            )

    for path in unread_resources(settings):
        issues.append(LintIssue(Severity.INFO, settings.relative(path), None, "not read yet (no same-name .md note)"))
    waiting = list(iter_files(settings.paths.inbox))
    if waiting:
        issues.append(
            LintIssue(Severity.INFO, settings.relative(settings.paths.inbox), None, f"{len(waiting)} file(s) waiting to be filed")
        )
    order = {Severity.ERROR: 0, Severity.WARNING: 1, Severity.INFO: 2}
    return sorted(issues, key=lambda issue: order[issue.severity])


def _page_issues(settings: Settings, page: Page) -> list[LintIssue]:
    issues: list[LintIssue] = []
    is_benchmarks = not page.domain and page.path.name.lower() == BENCHMARKS

    def add(severity: Severity, line: int | None, message: str) -> None:
        issues.append(LintIssue(severity, page.relative, line, message))

    if not page.domain and not is_benchmarks:
        add(Severity.WARNING, None, "page outside the domain folders; move it into one (email_marketing/, sms/...)")
    if page.title is None:
        add(Severity.WARNING, None, "no '# Title' line")
    if page.domain and not page.summary:
        add(Severity.WARNING, None, "no one-line summary under the title (the catalog shows it)")

    for entry in page.entries:
        required = ("number", "source") if is_benchmarks else ("source",)
        for name in required:
            if name not in entry.fields:
                add(Severity.ERROR, entry.line, f'"{entry.title}" has no {name.capitalize()} line')
        confidence = entry.fields.get("confidence", "").lower()
        if not confidence:
            add(Severity.WARNING, entry.line, f'"{entry.title}" has no Confidence line')
        elif not confidence.startswith(CONFIDENCE_VALUES):
            add(Severity.WARNING, entry.line, f'"{entry.title}": unknown Confidence "{entry.fields["confidence"]}"')

        source = entry.fields.get("source", "")
        cited = [c for c in _BACKTICKED.findall(source) if _looks_like_path(c)]
        for reference in cited:
            if not (settings.root / reference).exists():
                add(Severity.ERROR, entry.line, f"source not found: {reference}")
        if confidence.startswith("yours") and cited and not any(c.startswith("brain/") for c in cited):
            add(Severity.WARNING, entry.line, f'"{entry.title}": Confidence is "yours" but no source is one of your files')

    for line, target in page.links:
        if target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        if not (page.path.parent / target.split("#", 1)[0]).exists():
            add(Severity.ERROR, line, f"broken link: {target}")
    return issues


def unread_resources(settings: Settings) -> list[Path]:
    """Originals in research/resources (PDFs, Word files, screenshots...) with no same-name .md note yet."""
    found: list[Path] = []
    for source in settings.sources:
        if source.source_type is not SourceType.RESOURCE:
            continue
        for path in iter_files(source.path, recursive=source.recursive):
            suffix = path.suffix.lower()
            if suffix in (".md", ".markdown") or not (is_readable(path) or suffix in IMAGE_EXTENSIONS):
                continue
            if not path.with_suffix(".md").is_file():
                found.append(path)
    return found


def _count(number: int, singular: str, plural: str | None = None) -> str:
    return f"{number} {singular if number == 1 else (plural or singular + 's')}"


def _looks_like_path(text: str) -> bool:
    name = text.rsplit("/", 1)[-1]
    return "/" in text and "." in name and not any(mark in text for mark in ("<", "YYYY", "*", " "))


def _normalize(title: str) -> str:
    return " ".join(re.findall(r"\w+", title.lower()))
