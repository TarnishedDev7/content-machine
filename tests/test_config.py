from pathlib import Path

import pytest

from src.core.config import PROJECT_ROOT, ConfigError, PathsConfig, Settings, load_settings
from src.core.schemas import SourceType


def test_shipped_config_is_valid() -> None:
    settings = load_settings()
    assert settings.root == PROJECT_ROOT
    assert settings.sources


def test_all_paths_are_absolute_and_inside_the_project(settings: Settings, project_dir: Path) -> None:
    root = project_dir.resolve()
    paths = [getattr(settings.paths, name) for name in PathsConfig.model_fields]
    paths += [source.path for source in settings.sources] + [settings.logging.file]
    for path in paths:
        assert path.is_absolute()
        assert root in path.parents


def test_every_source_type_has_a_folder(settings: Settings) -> None:
    assert {source.source_type for source in settings.sources} == set(SourceType)


def test_unknown_source_type_is_rejected(edit_config) -> None:
    path = edit_config(lambda c: c["sources"][0].update(source_type="my_tweets"))
    with pytest.raises(ConfigError, match=r"sources\.0\.source_type"):
        load_settings(path)


def test_duplicate_source_names_are_rejected(edit_config) -> None:
    path = edit_config(lambda c: c["sources"][1].update(name=c["sources"][0]["name"]))
    with pytest.raises(ConfigError, match="unique"):
        load_settings(path)


def test_a_folder_cannot_belong_to_two_sources(edit_config) -> None:
    nested = {"name": "nested", "path": "research/competitors/somehandle", "source_type": "creator_inspiration"}
    path = edit_config(lambda c: c["sources"].append(nested))
    with pytest.raises(ConfigError, match="inside source"):
        load_settings(path)


def test_sources_cannot_overlap_the_identity_folder(edit_config) -> None:
    brand = {"name": "brand", "path": "brain/identity", "source_type": "my_thought"}
    path = edit_config(lambda c: c["sources"].append(brand))
    with pytest.raises(ConfigError, match="identity"):
        load_settings(path)


def test_sources_cannot_overlap_the_knowledge_base_or_inbox(edit_config) -> None:
    for folder in ("knowledge/email_marketing", "inbox"):
        extra = {"name": "extra", "path": folder, "source_type": "research_note"}
        path = edit_config(lambda c, extra=extra: c["sources"].append(extra))
        with pytest.raises(ConfigError, match="overlaps"):
            load_settings(path)
        edit_config(lambda c: c["sources"].pop())


def test_pillar_shares_must_add_up_to_one(edit_config) -> None:
    path = edit_config(lambda c: c["taxonomy"]["content_pillars"]["klaviyo"].update(target_share=0.5))
    with pytest.raises(ConfigError, match="add up to"):
        load_settings(path)


def test_taxonomy_keys_must_be_snake_case(edit_config) -> None:
    path = edit_config(
        lambda c: c["taxonomy"]["frames"]["relatable"]["post_types"].update({"Hot Take": "A take."})
    )
    with pytest.raises(ConfigError, match="snake_case"):
        load_settings(path)


def test_frame_shares_must_add_up_to_one(edit_config) -> None:
    path = edit_config(lambda c: c["taxonomy"]["frames"]["educational"].update(target_share=0.9))
    with pytest.raises(ConfigError, match="frames target_share"):
        load_settings(path)


def test_a_post_type_belongs_to_one_frame(edit_config) -> None:
    path = edit_config(
        lambda c: c["taxonomy"]["frames"]["authority"]["post_types"].update(tip="Also a tip.")
    )
    with pytest.raises(ConfigError, match="both"):
        load_settings(path)


def test_shipped_frames_follow_the_owners_mix() -> None:
    # About a third each.
    taxonomy = load_settings().taxonomy
    shares = {name: frame.target_share for name, frame in taxonomy.frames.items()}
    assert shares == {"authority": 0.33, "educational": 0.34, "relatable": 0.33}
    assert taxonomy.post_types["process"] == "authority"
    assert taxonomy.post_types["ecom_humor"] == "relatable"


def test_funnel_shares_must_add_up_to_one(edit_config) -> None:
    path = edit_config(lambda c: c["taxonomy"]["funnel_stages"]["bof"].update(target_share=0.9))
    with pytest.raises(ConfigError, match="funnel_stages target_share"):
        load_settings(path)


def test_unknown_settings_are_rejected(edit_config) -> None:
    path = edit_config(lambda c: c.update(typo_section={}))
    with pytest.raises(ConfigError, match="typo_section"):
        load_settings(path)


def test_banned_phrases_are_deduplicated(edit_config) -> None:
    path = edit_config(lambda c: c["writing"].update(banned_phrases=["Unlock", "unlock ", "delve"]))
    assert load_settings(path).writing.banned_phrases == ["Unlock", "delve"]


def test_shipped_config_bans_the_em_dash() -> None:
    assert "—" in load_settings().writing.banned_phrases


def test_missing_config_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_settings(tmp_path / "nope.yaml")


def test_invalid_yaml(tmp_path: Path) -> None:
    bad = tmp_path / "config.yaml"
    bad.write_text("sources: [unclosed\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="not valid YAML"):
        load_settings(bad)
