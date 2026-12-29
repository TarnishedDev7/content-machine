from pathlib import Path

from src.core.files import file_stats, images_without_notes, iter_files


def _touch(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x", encoding="utf-8")
    return path


def test_iter_files_skips_readmes_private_notes_and_junk(tmp_path: Path) -> None:
    keep = [_touch(tmp_path / "a.md"), _touch(tmp_path / "posts" / "b.txt")]
    for name in ["README.md", ".gitkeep", "_notes.md", "_private/c.md", ".hidden/d.md", "~$draft.docx", "Thumbs.db"]:
        _touch(tmp_path / name)
    assert list(iter_files(tmp_path)) == sorted(keep)


def test_iter_files_can_stay_at_the_top_level(tmp_path: Path) -> None:
    top = _touch(tmp_path / "a.md")
    _touch(tmp_path / "sub" / "b.md")
    assert list(iter_files(tmp_path, recursive=False)) == [top]


def test_iter_files_on_a_missing_folder(tmp_path: Path) -> None:
    assert list(iter_files(tmp_path / "missing")) == []


def test_file_stats_splits_supported_and_unsupported() -> None:
    stats = file_stats([Path("a.md"), Path("b.PDF"), Path("c.png"), Path("clip.mp4"), Path("notes")])
    assert stats.supported == {".md": 1, ".pdf": 1, ".png": 1}
    assert stats.unsupported == {".mp4": 1, "(no extension)": 1}
    assert (stats.supported_total, stats.unsupported_total) == (3, 2)


def test_screenshots_need_a_same_name_note(tmp_path: Path) -> None:
    noted = _touch(tmp_path / "post.png")
    note = _touch(tmp_path / "post.md")
    lonely = _touch(tmp_path / "email.JPG")
    assert images_without_notes([noted, note, lonely]) == [lonely]
