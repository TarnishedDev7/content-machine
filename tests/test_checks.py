from pathlib import Path
from typing import Any

from src.core.config import Settings
from src.evaluation.checks import (
    DraftCheck,
    Level,
    check_draft,
    check_drafts,
    collect_drafts,
    find_phrases,
    long_sentences,
    split_thread,
    x_length,
)

_DEFAULTS: dict[str, Any] = {
    "frame": "educational",
    "funnel": "mof",
    "pillar": "klaviyo",
    "post_type": "tip",
    "format": "single",
    "hook_type": "callout",
    "tone": "direct",
    "origin": "ai_assisted",
}


def _draft(folder: Path, name: str, body: str, **front: Any) -> Path:
    meta = {**_DEFAULTS, **front}
    lines = ["---", *(f"{key}: {value}" for key, value in meta.items()), "---", body]
    path = folder / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _messages(result: DraftCheck) -> str:
    return " | ".join(issue.message for issue in result.issues)


def test_a_clean_draft_passes(settings: Settings, tmp_path: Path) -> None:
    body = "Your welcome flow is a coupon with extra steps.\n\n## Notes\n- Built from: general expertise"
    result = check_draft(_draft(tmp_path, "a.md", body), settings)
    assert result.issues == []
    assert result.posts == ["Your welcome flow is a coupon with extra steps."]


def test_banned_phrases_and_em_dashes_are_errors(settings: Settings, tmp_path: Path) -> None:
    result = check_draft(_draft(tmp_path, "a.md", "Let’s unlock growth — it’s not just email."), settings)
    messages = _messages(result)
    assert '"unlock"' in messages
    assert '"—"' in messages
    assert "\"it's not just\"" in messages
    assert all(issue.level is Level.ERROR for issue in result.issues)


def test_single_posts_over_the_limit_fail(settings: Settings, tmp_path: Path) -> None:
    body = "\n".join(["x" * 40] * 6 + ["x" * 35])  # 281 characters in short lines
    result = check_draft(_draft(tmp_path, "a.md", body), settings)
    assert [issue.level for issue in result.issues] == [Level.ERROR]
    assert "281 characters (limit 280)" in result.issues[0].message


def test_long_posts_get_the_premium_limit(settings: Settings, tmp_path: Path) -> None:
    body = "\n".join(["x" * 100] * 20)
    assert check_draft(_draft(tmp_path, "a.md", body, format="long_post"), settings).issues == []


def test_articles_get_the_premium_limit(settings: Settings, tmp_path: Path) -> None:
    body = "\n".join(["x" * 100] * 20)
    assert check_draft(_draft(tmp_path, "a.md", body, format="article"), settings).issues == []


def test_threads_are_checked_post_by_post(settings: Settings, tmp_path: Path) -> None:
    body = "1/ Hook.\n\n2/ " + "y" * 300 + "\n\n3/ Close."
    result = check_draft(_draft(tmp_path, "t.md", body, format="thread"), settings)
    assert len(result.posts) == 3
    assert any("post 2: 303 characters" in issue.message for issue in result.errors)


def test_split_thread_ignores_numbers_like_24_7() -> None:
    text = "Support 24/7 is a lie.\n24/7 means nothing."
    assert split_thread(text) == [text]


def test_open_slots_hashtags_and_stacked_catchphrases_warn(settings: Settings, tmp_path: Path) -> None:
    body = "Ecom bros, what do you mean your flow made [NUMBER?]?\nGet it asap and watch it print #klaviyo"
    result = check_draft(_draft(tmp_path, "a.md", body), settings)
    messages = _messages(result)
    assert all(issue.level is Level.WARNING for issue in result.issues)
    assert "[NUMBER?]" in messages
    assert "#klaviyo" in messages
    assert "4 catchphrases in one post" in messages
    assert "use 3 at most" in messages


def test_three_catchphrases_like_the_badge_post_are_fine(settings: Settings, tmp_path: Path) -> None:
    body = "Ecom bros running health and supps,\nGet this badge asap.\nWatch it print!"
    result = check_draft(_draft(tmp_path, "a.md", body), settings)
    assert not any("catchphrases" in issue.message for issue in result.issues)


def test_long_sentences_and_walls_of_text_warn(settings: Settings, tmp_path: Path) -> None:
    sentence = "This sentence keeps going and going " + "and going " * 10 + "until nobody wants to read it."
    wall = ("Short one. " * 19).strip()  # 208 characters on one line
    body = f"{sentence}\n\n{wall}"
    result = check_draft(_draft(tmp_path, "a.md", body, format="long_post"), settings)
    messages = _messages(result)
    assert all(issue.level is Level.WARNING for issue in result.issues)
    assert 'long sentence (32 words): "This sentence keeps going and going..."' in messages
    assert "wall of text: 208 characters" in messages
    assert len(result.issues) == 2


def test_long_sentences_treats_line_breaks_as_sentence_ends() -> None:
    text = "One two three four\nfive six. Seven eight nine ten eleven."
    assert long_sentences(text, 4) == ["Seven eight nine ten eleven."]


def test_tags_must_come_from_config(settings: Settings, tmp_path: Path) -> None:
    result = check_draft(_draft(tmp_path, "a.md", "Post.", frame="viral", pillar="crypto"), settings)
    messages = _messages(result)
    assert "frame 'viral'" in messages
    assert "pillar 'crypto'" in messages


def test_post_type_must_match_its_frame(settings: Settings, tmp_path: Path) -> None:
    result = check_draft(_draft(tmp_path, "a.md", "Post.", frame="authority", post_type="tip"), settings)
    assert any("belongs to the 'educational' frame" in issue.message for issue in result.errors)


def test_unknown_front_matter_keys_are_errors(settings: Settings, tmp_path: Path) -> None:
    result = check_draft(_draft(tmp_path, "a.md", "Post.", vibe="immaculate"), settings)
    assert any("vibe" in issue.message for issue in result.errors)


def test_catchphrases_in_most_of_a_batch_warn(settings: Settings, tmp_path: Path) -> None:
    paths = [_draft(tmp_path, f"{n}.md", f"Ecom bros, post {n}.") for n in range(3)]
    batch = check_drafts(paths, settings)
    assert any("catchphrases in 3 of 3" in issue.message for issue in batch.issues)


def test_x_length_counts_links_and_emoji_like_x() -> None:
    assert x_length("hi https://example.com/a-very-long-path") == 3 + 23
    assert x_length("\U0001f525") == 2


def test_find_phrases_ignores_case_and_curly_quotes() -> None:
    assert find_phrases("IT’S NOT JUST email", ["it's not just"]) == ["it's not just"]


def test_collect_drafts_reports_missing_paths(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text("x", encoding="utf-8")
    files, missing = collect_drafts([tmp_path, tmp_path / "nope.md"])
    assert files == [(tmp_path / "a.md").resolve()]
    assert missing == [tmp_path / "nope.md"]


def test_collect_drafts_expands_patterns(tmp_path: Path) -> None:
    for name in ("2026-12-10_a.md", "2026-12-10_b.md", "2026-12-09_c.md", "2026-12-10_d.pdf"):
        (tmp_path / name).write_text("x", encoding="utf-8")
    files, missing = collect_drafts([tmp_path / "2026-12-10_*", tmp_path / "1999-*"])
    assert [path.name for path in files] == ["2026-12-10_a.md", "2026-12-10_b.md"]
    assert missing == [tmp_path / "1999-*"]


def test_an_unknown_funnel_stage_is_an_error(settings: Settings, tmp_path: Path) -> None:
    result = check_draft(_draft(tmp_path, "f.md", "A post.", funnel="top"), settings)
    assert "funnel 'top' isn't in config.yaml" in _messages(result)
