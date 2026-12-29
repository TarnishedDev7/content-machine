"""Finding content files on disk, with one set of rules shared by every command."""

from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

READABLE_EXTENSIONS = frozenset({".md", ".markdown", ".txt", ".pdf", ".docx", ".csv", ".vtt", ".srt"})
# Screenshots are kept as originals; what they say goes in a same-name .md note beside them.
IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
SUPPORTED_EXTENSIONS = READABLE_EXTENSIONS | IMAGE_EXTENSIONS
IGNORED_NAMES = frozenset({"readme.md", "readme.txt", ".gitkeep", "thumbs.db", "desktop.ini", ".ds_store"})


def is_ignored(path: Path, base: Path) -> bool:
    """True for files the machine skips.

    That's READMEs, OS junk, Office lock files ("~$..."), and anything whose name, or
    any folder name below `base`, starts with "." or "_". Use a leading "_" to keep
    private notes next to your content without them being read.
    """
    try:
        parts = path.relative_to(base).parts
    except ValueError:
        parts = (path.name,)
    if any(part.startswith((".", "_", "~$")) for part in parts):
        return True
    return path.name.lower() in IGNORED_NAMES


def iter_files(base: Path, *, recursive: bool = True) -> Iterator[Path]:
    """Yield the non-ignored files under `base`, in a stable order."""
    if not base.is_dir():
        return
    candidates = base.rglob("*") if recursive else base.iterdir()
    for path in sorted(candidates):
        if path.is_file() and not is_ignored(path, base):
            yield path


@dataclass
class FileStats:
    supported: Counter[str] = field(default_factory=Counter)
    unsupported: Counter[str] = field(default_factory=Counter)

    @property
    def supported_total(self) -> int:
        return sum(self.supported.values())

    @property
    def unsupported_total(self) -> int:
        return sum(self.unsupported.values())


def images_without_notes(paths: Iterable[Path]) -> list[Path]:
    """Screenshots with no same-name .md note beside them to say what they show."""
    return [
        path
        for path in paths
        if path.suffix.lower() in IMAGE_EXTENSIONS and not path.with_suffix(".md").is_file()
    ]


def file_stats(paths: Iterable[Path]) -> FileStats:
    """Count files by extension, split into supported and unsupported."""
    stats = FileStats()
    for path in paths:
        extension = path.suffix.lower() or "(no extension)"
        bucket = stats.supported if extension in SUPPORTED_EXTENSIONS else stats.unsupported
        bucket[extension] += 1
    return stats
