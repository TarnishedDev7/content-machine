"""Shared data contracts: source types, the ownership firewall and content metadata.

The most important rule in this project lives here. Content that isn't yours sits in
its own folders and search partitions, and it can never count as an example of your
voice or as your opinion. `SOURCE_POLICIES` decides that from the source type alone,
so no file, config value or front-matter field can relabel a competitor's post as yours.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    computed_field,
    field_validator,
    model_validator,
)

from src.utils.parsing import parse_count, parse_date


class SourceType(StrEnum):
    """What a piece of content is. This alone decides how it may be used."""

    MY_POST = "my_post"  # posts you published on X
    MY_THOUGHT = "my_thought"  # your opinions, stories, raw ideas, interview answers
    VOICE_TRANSCRIPT = "voice_transcript"  # transcripts of you talking
    CONTENT_IDEA = "content_idea"  # the idea backlog and weekly plans
    GENERATED = "generated"  # posts drafted with Claude: drafts, approved, published
    COMPETITOR = "competitor"  # competitors' posts
    CREATOR_INSPIRATION = "creator_inspiration"  # creators you learn formats from
    RESOURCE = "resource"  # articles, PDFs, courses, docs
    RESEARCH_NOTE = "research_note"  # trend notes and research briefs


class Ownership(StrEnum):
    OWN = "own"
    EXTERNAL = "external"


class Partition(StrEnum):
    """Search-index partitions. Your content and other people's never share one."""

    MY_CONTENT = "my_content"
    IDEAS = "ideas"
    PIPELINE = "pipeline"
    COMPETITORS = "competitors"
    CREATORS = "creators"
    RESOURCES = "resources"
    RESEARCH_NOTES = "research_notes"


class PerformanceTier(StrEnum):
    TOP = "top"
    AVERAGE = "average"
    UNDER = "under"
    UNKNOWN = "unknown"


class Origin(StrEnum):
    """How one of your posts was written. Voice examples prefer handwritten posts."""

    HANDWRITTEN = "handwritten"
    AI_ASSISTED = "ai_assisted"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class SourcePolicy:
    partition: Partition
    ownership: Ownership
    voice_eligible: bool  # may be shown as an example of how YOU write
    opinion_eligible: bool  # may be presented as something YOU believe


_P = SourcePolicy
_OWN, _EXT = Ownership.OWN, Ownership.EXTERNAL

# fmt: off
SOURCE_POLICIES: Mapping[SourceType, SourcePolicy] = MappingProxyType({
    #                                     partition                  owner  voice  opinion
    # Your own words: the only material that may teach your voice or state your opinions.
    SourceType.MY_POST:             _P(Partition.MY_CONTENT,     _OWN,  True,  True),
    SourceType.MY_THOUGHT:          _P(Partition.MY_CONTENT,     _OWN,  True,  True),
    SourceType.VOICE_TRANSCRIPT:    _P(Partition.MY_CONTENT,     _OWN,  True,  True),
    # Yours, but not your voice. Ideas can be half-formed or sparked by someone else, and
    # AI-assisted drafts must never teach the voice, or it would drift toward sounding like AI.
    SourceType.CONTENT_IDEA:        _P(Partition.IDEAS,          _OWN,  False, False),
    SourceType.GENERATED:           _P(Partition.PIPELINE,       _OWN,  False, False),
    # Other people's: ideas, patterns and facts only.
    SourceType.COMPETITOR:          _P(Partition.COMPETITORS,    _EXT,  False, False),
    SourceType.CREATOR_INSPIRATION: _P(Partition.CREATORS,       _EXT,  False, False),
    SourceType.RESOURCE:            _P(Partition.RESOURCES,      _EXT,  False, False),
    SourceType.RESEARCH_NOTE:       _P(Partition.RESEARCH_NOTES, _EXT,  False, False),
})
# fmt: on

VOICE_SOURCE_TYPES = frozenset(t for t, p in SOURCE_POLICIES.items() if p.voice_eligible)
OPINION_SOURCE_TYPES = frozenset(t for t, p in SOURCE_POLICIES.items() if p.opinion_eligible)


def policy_for(source_type: SourceType | str) -> SourcePolicy:
    return SOURCE_POLICIES[SourceType(source_type)]


# Sub-folders of brain/my_content and the performance tier each one implies.
TIER_FOLDERS: Mapping[str, PerformanceTier] = MappingProxyType(
    {
        "posts": PerformanceTier.UNKNOWN,
        "top_performing": PerformanceTier.TOP,
        "average_performing": PerformanceTier.AVERAGE,
        "underperforming": PerformanceTier.UNDER,
    }
)

# Starter topic folders for resources. Any sub-folder name works as a topic.
RESOURCE_TOPIC_FOLDERS: tuple[str, ...] = (
    "email_marketing",
    "klaviyo",
    "sms",
    "whatsapp",
    "ecommerce",
    "retention",
    "content_creation",
    "mogul",
)

# Domain folders of the knowledge base (knowledge/). Topic files inside them are created as needed.
# "mogul" is its own section: X growth, authority building and what content
# works. Its originals live in research/resources/mogul/.
KNOWLEDGE_DOMAINS: tuple[str, ...] = (
    "email_marketing",
    "sms",
    "whatsapp",
    "retention",
    "klaviyo",
    "ecommerce",
    "mogul",
)

METRIC_FIELDS: tuple[str, ...] = (
    "impressions",
    "likes",
    "reposts",
    "replies",
    "quotes",
    "bookmarks",
    "profile_visits",
    "link_clicks",
    "new_follows",
)

# Columns of analytics/post_performance.csv, in order.
PERFORMANCE_COLUMNS: tuple[str, ...] = (
    "post_id",
    "published",
    "text",
    "url",
    "frame",
    "pillar",
    "post_type",
    "format",
    "hook_type",
    "topic",
    "origin",
    "has_media",
    "is_promotional",
    *METRIC_FIELDS,
    "notes",
)

# Fields computed from source_type; stripped before validating stored metadata.
_DERIVED_FIELDS = frozenset(
    {"ownership", "partition", "voice_eligible", "opinion_eligible", "published_day"}
)


class ContentMetadata(BaseModel):
    """Metadata kept with every piece of content: front matter on disk, fields in the index.

    ownership, partition, voice_eligible and opinion_eligible are derived from
    source_type. They can't be passed in, so they can't be set wrong.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    # Where it came from
    source_type: SourceType
    source_file: str = Field(min_length=1, description="Path relative to the project folder.")
    doc_id: str = Field(min_length=1, description="Stable id: file plus position in the file.")
    chunk_index: int = Field(default=0, ge=0)
    chunk_count: int = Field(default=1, ge=1)
    content_hash: str = ""

    # What it is
    author: str = "unknown"
    title: str | None = None
    url: str | None = None
    published: date | None = None
    captured: date | None = None
    topic: str | None = None
    frame: str | None = None  # authority | educational | relatable (config.yaml taxonomy.frames)
    funnel: str | None = None  # tof | mof | bof (config.yaml taxonomy.funnel_stages)
    pillar: str | None = None
    post_type: str | None = None
    format: str | None = None
    tone: str | None = None
    hook: str | None = None
    hook_type: str | None = None
    tags: list[str] = Field(default_factory=list)
    origin: Origin = Origin.UNKNOWN
    performance_tier: PerformanceTier = PerformanceTier.UNKNOWN

    # How it performed, when known
    impressions: int | None = Field(default=None, ge=0)
    likes: int | None = Field(default=None, ge=0)
    reposts: int | None = Field(default=None, ge=0)
    replies: int | None = Field(default=None, ge=0)
    quotes: int | None = Field(default=None, ge=0)
    bookmarks: int | None = Field(default=None, ge=0)
    profile_visits: int | None = Field(default=None, ge=0)
    link_clicks: int | None = Field(default=None, ge=0)
    new_follows: int | None = Field(default=None, ge=0)

    @field_validator("published", "captured", mode="before")
    @classmethod
    def _parse_dates(cls, value: Any) -> date | None:
        return parse_date(value)

    @field_validator(*METRIC_FIELDS, mode="before")
    @classmethod
    def _parse_counts(cls, value: Any) -> int | None:
        return parse_count(value)

    @field_validator("tags", mode="before")
    @classmethod
    def _normalize_tags(cls, value: Any) -> list[str]:
        if value is None:
            return []
        items = value.split(",") if isinstance(value, str) else value
        tags: list[str] = []
        for item in items:
            for part in str(item).split(","):
                tag = part.strip().lower()
                if tag and tag not in tags:
                    tags.append(tag)
        return tags

    @model_validator(mode="after")
    def _default_author(self) -> "ContentMetadata":
        if self.ownership is Ownership.OWN and self.author in ("", "unknown"):
            self.author = "me"
        return self

    @computed_field  # type: ignore[prop-decorator]
    @property
    def ownership(self) -> Ownership:
        return policy_for(self.source_type).ownership

    @computed_field  # type: ignore[prop-decorator]
    @property
    def partition(self) -> Partition:
        return policy_for(self.source_type).partition

    @computed_field  # type: ignore[prop-decorator]
    @property
    def voice_eligible(self) -> bool:
        return policy_for(self.source_type).voice_eligible

    @computed_field  # type: ignore[prop-decorator]
    @property
    def opinion_eligible(self) -> bool:
        return policy_for(self.source_type).opinion_eligible

    def to_flat(self) -> dict[str, str | int | float | bool]:
        """Primitive values only (no None, no lists), as search indexes require."""
        data = self.model_dump(mode="json", exclude={"tags"})
        flat: dict[str, str | int | float | bool] = {
            key: value for key, value in data.items() if value is not None
        }
        if self.tags:
            flat["tags"] = ",".join(self.tags)
        if self.published is not None:
            flat["published_day"] = int(self.published.strftime("%Y%m%d"))
        return flat

    @classmethod
    def from_flat(cls, data: Mapping[str, Any]) -> "ContentMetadata":
        return cls.model_validate({k: v for k, v in data.items() if k not in _DERIVED_FIELDS})
