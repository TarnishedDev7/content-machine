from collections import defaultdict
from datetime import date
from typing import Any

import pytest
from pydantic import ValidationError

from src.core.schemas import (
    METRIC_FIELDS,
    OPINION_SOURCE_TYPES,
    PERFORMANCE_COLUMNS,
    SOURCE_POLICIES,
    VOICE_SOURCE_TYPES,
    ContentMetadata,
    Ownership,
    Partition,
    SourcePolicy,
    SourceType,
)

# --- The ownership firewall ---------------------------------------------------------


def test_every_source_type_has_a_policy() -> None:
    assert set(SOURCE_POLICIES) == set(SourceType)


def test_other_peoples_content_never_counts_as_voice_or_opinion() -> None:
    for source_type, policy in SOURCE_POLICIES.items():
        if policy.ownership is Ownership.EXTERNAL:
            assert not policy.voice_eligible, source_type
            assert not policy.opinion_eligible, source_type


def test_only_the_owners_own_words_teach_the_voice() -> None:
    own_words = {SourceType.MY_POST, SourceType.MY_THOUGHT, SourceType.VOICE_TRANSCRIPT}
    assert VOICE_SOURCE_TYPES == own_words
    assert OPINION_SOURCE_TYPES == own_words


def test_ai_assisted_drafts_never_teach_the_voice() -> None:
    assert not SOURCE_POLICIES[SourceType.GENERATED].voice_eligible


def test_no_partition_mixes_own_and_external_content() -> None:
    owners: dict[Partition, set[Ownership]] = defaultdict(set)
    for policy in SOURCE_POLICIES.values():
        owners[policy.partition].add(policy.ownership)
    assert all(len(found) == 1 for found in owners.values()), owners


def test_policies_cannot_be_changed_at_runtime() -> None:
    forged = SourcePolicy(Partition.MY_CONTENT, Ownership.OWN, True, True)
    with pytest.raises(TypeError):
        SOURCE_POLICIES[SourceType.COMPETITOR] = forged  # type: ignore[index]


# --- Content metadata ---------------------------------------------------------------


def _meta(**fields: Any) -> ContentMetadata:
    values: dict[str, Any] = {
        "source_type": "my_post",
        "source_file": "brain/my_content/posts/a.md",
        "doc_id": "a#0",
    }
    values.update(fields)
    return ContentMetadata(**values)


def test_ownership_comes_from_the_source_type() -> None:
    meta = _meta(source_type="competitor", author="@someone")
    assert meta.ownership is Ownership.EXTERNAL
    assert meta.partition is Partition.COMPETITORS
    assert meta.voice_eligible is False


@pytest.mark.parametrize(
    "field, value",
    [("ownership", "own"), ("partition", "my_content"), ("voice_eligible", True), ("opinion_eligible", True)],
)
def test_derived_fields_cannot_be_set(field: str, value: Any) -> None:
    with pytest.raises(ValidationError):
        _meta(source_type="competitor", **{field: value})


def test_the_owners_content_is_authored_by_me() -> None:
    assert _meta().author == "me"
    assert _meta(source_type="resource").author == "unknown"


def test_flat_form_has_only_primitive_values() -> None:
    meta = _meta(
        published="2026-11-02",
        tags=["Klaviyo", "flows", "klaviyo"],
        likes="1,204",
        impressions="12.5K",
        origin="handwritten",
    )
    flat = meta.to_flat()
    assert all(isinstance(value, (str, int, float, bool)) for value in flat.values())
    assert flat["tags"] == "klaviyo,flows"
    assert flat["published"] == "2026-11-02"
    assert flat["published_day"] == 20261102
    assert flat["likes"] == 1204
    assert flat["impressions"] == 12500
    assert flat["ownership"] == "own"
    assert flat["voice_eligible"] is True
    assert "title" not in flat


def test_flat_form_round_trips() -> None:
    meta = _meta(
        source_type="competitor",
        author="@someone",
        published=date(2026, 11, 2),
        tags="hooks, klaviyo",
        replies=40,
    )
    assert ContentMetadata.from_flat(meta.to_flat()) == meta


def test_negative_or_garbage_metrics_are_rejected() -> None:
    with pytest.raises(ValidationError):
        _meta(likes=-1)
    with pytest.raises(ValidationError):
        _meta(likes="lots")


def test_metric_fields_and_csv_columns_stay_in_sync() -> None:
    assert set(METRIC_FIELDS) <= set(ContentMetadata.model_fields)
    assert set(METRIC_FIELDS) <= set(PERFORMANCE_COLUMNS)
    assert len(PERFORMANCE_COLUMNS) == len(set(PERFORMANCE_COLUMNS))
