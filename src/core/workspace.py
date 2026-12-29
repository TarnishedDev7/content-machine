"""Folder setup (`init`) and health checks (`doctor`).

These functions return plain data and the CLI decides how to show it, so a future
web dashboard can reuse them unchanged.
"""

import csv
import re
import sys
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from src.core.config import Settings
from src.core.files import FileStats, file_stats, images_without_notes, iter_files
from src.core.schemas import (
    KNOWLEDGE_DOMAINS,
    PERFORMANCE_COLUMNS,
    RESOURCE_TOPIC_FOLDERS,
    TIER_FOLDERS,
    Ownership,
    Partition,
    SourceType,
    policy_for,
)
from src.knowledge.wiki import CATALOG, unread_resources
from src.retrieval.index import index_stats

IDENTITY_FILES = (
    "brand_positioning.md",
    "voice_profile.md",
    "target_audience.md",
    "content_strategy.md",
)
LIBRARY_FILES = ("hooks.md", "angles.md", "formats.md", "engagement.md", "learnings.md", "changelog.md")
KNOWLEDGE_FILES = ("index.md", "benchmarks.md")
FILL_IN_MARKER = "[FILL IN"
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)


# --------------------------------------------------------------------------- init


def required_directories(settings: Settings) -> list[Path]:
    """Every folder the machine expects, in a stable order."""
    paths = settings.paths
    folders: list[Path] = [paths.brain, paths.identity, paths.research, paths.knowledge]
    folders.extend(paths.knowledge / domain for domain in KNOWLEDGE_DOMAINS)
    folders.extend([paths.library, paths.content, paths.inbox])
    for source in settings.sources:
        folders.append(source.path)
        if source.source_type is SourceType.MY_POST:
            folders.extend(source.path / name for name in TIER_FOLDERS)
        elif source.source_type is SourceType.MY_THOUGHT:
            folders.append(source.path / "interviews")  # step 4: your answers, word for word
        elif source.source_type is SourceType.RESOURCE:
            folders.extend(source.path / name for name in RESOURCE_TOPIC_FOLDERS)
    folders.extend(
        [
            paths.analytics_csv.parent,
            paths.analytics_imports,
            paths.analytics_reports,
            paths.search_index,
            paths.logs,
        ]
    )
    return list(dict.fromkeys(folders))


@dataclass
class InitReport:
    created_dirs: list[Path] = field(default_factory=list)
    created_files: list[Path] = field(default_factory=list)
    gitkeeps: int = 0

    @property
    def changed(self) -> bool:
        return bool(self.created_dirs or self.created_files or self.gitkeeps)


def init_workspace(settings: Settings) -> InitReport:
    """Create missing folders and the analytics CSV. Never modifies existing files."""
    report = InitReport()
    folders = required_directories(settings)
    for folder in folders:
        if not folder.is_dir():
            folder.mkdir(parents=True, exist_ok=True)
            report.created_dirs.append(folder)

    # An empty .gitkeep lets git track empty folders, so the structure survives a clone.
    for folder in folders:
        if not any(folder.iterdir()):
            (folder / ".gitkeep").touch()
            report.gitkeeps += 1

    csv_path = settings.paths.analytics_csv
    if not csv_path.exists():
        with csv_path.open("w", newline="", encoding="utf-8") as handle:
            csv.writer(handle).writerow(PERFORMANCE_COLUMNS)
        report.created_files.append(csv_path)
    return report


# --------------------------------------------------------------------------- doctor


class Status(StrEnum):
    OK = "ok"
    INFO = "info"
    WARN = "warn"
    FAIL = "fail"


@dataclass(frozen=True)
class Check:
    section: str
    name: str
    status: Status
    detail: str
    hint: str = ""


@dataclass(frozen=True)
class SourceInventory:
    name: str
    path: Path
    source_type: SourceType
    partition: Partition
    ownership: Ownership
    voice_eligible: bool
    exists: bool
    stats: FileStats
    screenshots_without_notes: tuple[Path, ...] = ()


@dataclass
class DoctorReport:
    checks: list[Check]
    sources: list[SourceInventory]

    def count(self, status: Status) -> int:
        return sum(1 for check in self.checks if check.status is status)


def source_inventory(settings: Settings) -> list[SourceInventory]:
    inventory: list[SourceInventory] = []
    for source in settings.sources:
        policy = policy_for(source.source_type)
        files = list(iter_files(source.path, recursive=source.recursive))
        inventory.append(
            SourceInventory(
                name=source.name,
                path=source.path,
                source_type=source.source_type,
                partition=policy.partition,
                ownership=policy.ownership,
                voice_eligible=policy.voice_eligible,
                exists=source.path.is_dir(),
                stats=file_stats(files),
                screenshots_without_notes=tuple(images_without_notes(files)),
            )
        )
    return inventory


def run_doctor(settings: Settings) -> DoctorReport:
    inventory = source_inventory(settings)
    checks = [
        *_environment_checks(settings),
        *_folder_checks(settings),
        *_identity_checks(settings),
        *_library_checks(settings),
        *_knowledge_checks(settings),
        *_analytics_checks(settings),
        *_source_checks(settings, inventory),
        *_index_checks(settings),
    ]
    return DoctorReport(checks=checks, sources=inventory)


def _environment_checks(settings: Settings) -> list[Check]:
    section = "Environment"
    checks: list[Check] = []
    v = sys.version_info
    label = f"{v.major}.{v.minor}.{v.micro}"
    if v < (3, 11):
        checks.append(Check(section, "Python", Status.FAIL, label, "Python 3.11 or newer is required."))
    elif sys.prefix == sys.base_prefix:
        checks.append(
            Check(
                section,
                "Python",
                Status.WARN,
                f"{label} (not the project's virtual environment)",
                r"Activate it first: .\.venv\Scripts\Activate.ps1",
            )
        )
    else:
        checks.append(Check(section, "Python", Status.OK, f"{label} (virtual environment)"))

    if (settings.root / "CLAUDE.md").is_file():
        checks.append(Check(section, "CLAUDE.md", Status.OK, "found (the operating manual Claude Code follows)"))
    else:
        checks.append(
            Check(
                section,
                "CLAUDE.md",
                Status.WARN,
                "missing",
                "Claude Code reads it at the start of every session. Restore it from git.",
            )
        )

    workflows = _count_workflows(settings.root)
    checks.append(
        Check(
            section,
            "Workflows",
            Status.OK if workflows else Status.INFO,
            f"{workflows} Claude Code workflow(s) in .claude/skills" if workflows else "none yet",
        )
    )
    return checks


def _count_workflows(root: Path) -> int:
    skills = list((root / ".claude" / "skills").glob("*/SKILL.md"))
    commands = list((root / ".claude" / "commands").glob("*.md"))
    return len(skills) + len(commands)


def _folder_checks(settings: Settings) -> list[Check]:
    section = "Folders"
    checks: list[Check] = []
    missing = [folder for folder in required_directories(settings) if not folder.is_dir()]
    if missing:
        detail = f"{len(missing)} missing, e.g. {settings.relative(missing[0])}"
        checks.append(Check(section, "Structure", Status.WARN, detail, "Run: python main.py init"))
    else:
        checks.append(Check(section, "Structure", Status.OK, "all in place"))

    waiting = list(iter_files(settings.paths.inbox))
    if waiting:
        checks.append(
            Check(section, "Inbox", Status.INFO, f"{len(waiting)} file(s) waiting", 'Tell Claude: "process the inbox"')
        )
    else:
        checks.append(Check(section, "Inbox", Status.OK, "empty"))
    return checks


def _identity_checks(settings: Settings) -> list[Check]:
    section = "Brand identity"
    checks: list[Check] = []
    for name in IDENTITY_FILES:
        path = settings.paths.identity / name
        if not path.is_file():
            checks.append(
                Check(section, name, Status.WARN, "missing", "Claude reads these files before every task.")
            )
            continue
        text = path.read_text(encoding="utf-8")
        if not text.strip():
            checks.append(Check(section, name, Status.WARN, "empty"))
            continue
        todo = text.count(FILL_IN_MARKER)
        if todo:
            checks.append(Check(section, name, Status.INFO, f"{todo} [FILL IN] item(s) left"))
        else:
            checks.append(Check(section, name, Status.OK, "no [FILL IN] items left"))
    return checks


def _library_checks(settings: Settings) -> list[Check]:
    section = "Library"
    checks: list[Check] = []
    for name in LIBRARY_FILES:
        path = settings.paths.library / name
        if not path.is_file():
            checks.append(Check(section, name, Status.WARN, "missing"))
            continue
        entries = count_entries(path.read_text(encoding="utf-8"))
        checks.append(Check(section, name, Status.OK, f"{entries} entr{'y' if entries == 1 else 'ies'}"))
    return checks


def count_entries(markdown: str) -> int:
    """Number of `## ` entries in a library or knowledge file, ignoring templates in HTML comments."""
    visible = _HTML_COMMENT.sub("", markdown)
    return sum(1 for line in visible.splitlines() if line.startswith("## "))


def _knowledge_checks(settings: Settings) -> list[Check]:
    section = "Knowledge"
    knowledge = settings.paths.knowledge
    checks: list[Check] = []
    for domain in KNOWLEDGE_DOMAINS:
        topics = [path for path in iter_files(knowledge / domain) if path.suffix.lower() == ".md"]
        if topics:
            entries = sum(count_entries(path.read_text(encoding="utf-8")) for path in topics)
            detail = f"{len(topics)} topic(s), {entries} entr{'y' if entries == 1 else 'ies'}"
        else:
            detail = "nothing yet"
        checks.append(Check(section, f"{domain}/", Status.OK, detail))

    for name in KNOWLEDGE_FILES:
        path = knowledge / name
        if not path.is_file():
            checks.append(Check(section, name, Status.WARN, "missing", "Restore it from git."))
        elif name == "benchmarks.md":
            checks.append(Check(section, name, Status.OK, f"{count_entries(path.read_text(encoding='utf-8'))} number(s)"))
        else:
            checks.append(Check(section, name, Status.OK, "found"))

    if (knowledge / CATALOG).is_file():
        checks.append(Check(section, CATALOG, Status.OK, "found (rebuilt by main.py index)"))
    else:
        checks.append(Check(section, CATALOG, Status.INFO, "not built yet", "Run: python main.py index"))
    return checks


def _analytics_checks(settings: Settings) -> list[Check]:
    section = "Analytics"
    checks: list[Check] = []
    csv_path = settings.paths.analytics_csv
    if not csv_path.is_file():
        checks.append(
            Check(section, csv_path.name, Status.WARN, "missing", "Run: python main.py init")
        )
    else:
        with csv_path.open(newline="", encoding="utf-8-sig") as handle:
            reader = csv.reader(handle)
            header = next(reader, [])
            rows = sum(1 for row in reader if any(cell.strip() for cell in row))
        missing = [column for column in PERFORMANCE_COLUMNS if column not in header]
        if missing:
            checks.append(
                Check(section, csv_path.name, Status.WARN, f"missing column(s): {', '.join(missing)}")
            )
        else:
            checks.append(Check(section, csv_path.name, Status.OK, f"{rows} post(s) tracked"))

    waiting = list(iter_files(settings.paths.analytics_imports, recursive=False))
    if waiting:
        checks.append(
            Check(section, "Imports", Status.INFO, f"{len(waiting)} file(s) in {settings.relative(settings.paths.analytics_imports)}")
        )
    return checks


def _source_checks(settings: Settings, inventory: list[SourceInventory]) -> list[Check]:
    section = "Sources"
    checks: list[Check] = []
    for item in inventory:
        if not item.exists:
            checks.append(
                Check(section, item.name, Status.WARN, "folder missing", "Run: python main.py init")
            )
            continue
        if item.stats.unsupported_total:
            kinds = ", ".join(sorted(item.stats.unsupported))
            checks.append(
                Check(
                    section,
                    item.name,
                    Status.WARN,
                    f"{item.stats.unsupported_total} file(s) will be skipped ({kinds})",
                    "Supported: .md .txt .pdf .docx .csv .vtt .srt, and screenshots (.png .jpg .webp .gif)",
                )
            )
        if item.screenshots_without_notes:
            first = settings.relative(item.screenshots_without_notes[0])
            checks.append(
                Check(
                    section,
                    item.name,
                    Status.WARN,
                    f"{len(item.screenshots_without_notes)} screenshot(s) with no note, e.g. {first}",
                    "Ask Claude to write what each one shows in a .md file with the same name.",
                )
            )
    if not checks:
        checks.append(Check(section, "Files", Status.OK, "every file is a supported type"))

    unread = unread_resources(settings)
    if unread:
        checks.append(
            Check(
                section,
                "Not read yet",
                Status.INFO,
                f"{len(unread)} resource(s) with no note, e.g. {settings.relative(unread[0])}",
                'Tell Claude: "read the new resources" (main.py lint lists them)',
            )
        )
    return checks


def _index_checks(settings: Settings) -> list[Check]:
    section = "Search"
    stats = index_stats(settings)
    if not stats.built:
        return [Check(section, "Index", Status.INFO, "not built yet", "Run: python main.py index (searches build it too)")]
    checks = [Check(section, "Index", Status.OK, f"{stats.files} files, {stats.chunks} searchable pieces")]
    if stats.problems:
        path, problem = stats.problems[0]
        checks.append(
            Check(
                section,
                "Hard to read",
                Status.WARN,
                f"{len(stats.problems)} file(s), e.g. {path}: {problem}",
                "Run: python main.py index (it lists them all)",
            )
        )
    return checks
