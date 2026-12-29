"""Settings from config.yaml, validated with pydantic.

Claude Code does the thinking, so there are no AI API keys. The one optional secret is the Apify
token for scraping X and Meta's Ad Library (`main.py x scrape`, `main.py leads scrape`), and it
lives in .env, never in config.yaml.
"""

import re
from datetime import timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from src.core.schemas import SourceType

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.yaml"

_KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
_UTC_OFFSET = re.compile(r"^([+-])(\d{2}):(\d{2})$")
_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})
_X_HANDLE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
_COUNTRY = re.compile(r"^(?:[A-Z]{2}|ALL)$")


class ConfigError(RuntimeError):
    """config.yaml is missing or invalid."""


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProjectConfig(_Section):
    name: str = "Content Machine"
    x_handle: str = ""
    utc_offset: str = "+00:00"  # your time zone, as "+05:45": post dates and hours are shown in it

    @field_validator("utc_offset")
    @classmethod
    def _offset(cls, value: str) -> str:
        match = _UTC_OFFSET.match(value.strip())
        if not match or int(match[2]) > 14 or int(match[3]) > 59:
            raise ValueError('use a UTC offset such as "+05:45" or "-04:00"')
        return value.strip()

    @property
    def tz(self) -> timezone:
        match = _UTC_OFFSET.match(self.utc_offset)
        assert match is not None
        sign = -1 if match[1] == "-" else 1
        return timezone(sign * timedelta(hours=int(match[2]), minutes=int(match[3])))


class PathsConfig(_Section):
    brain: Path = Path("brain")
    identity: Path = Path("brain/identity")
    research: Path = Path("research")
    knowledge: Path = Path("knowledge")
    library: Path = Path("library")
    content: Path = Path("content")
    inbox: Path = Path("inbox")
    analytics_csv: Path = Path("analytics/post_performance.csv")
    analytics_imports: Path = Path("analytics/imports")
    analytics_reports: Path = Path("analytics/reports")
    search_index: Path = Path("search_index")
    logs: Path = Path("logs")
    x_scrapes: Path = Path("research/_scrapes")  # raw Apify results, kept so nothing paid for is lost
    leads: Path = Path("leads")  # brands to pitch (`main.py leads`): not knowledge, never searched


class SourceConfig(_Section):
    name: str
    path: Path
    source_type: SourceType
    recursive: bool = True

    @field_validator("name")
    @classmethod
    def _snake_case_name(cls, value: str) -> str:
        if not _KEY_PATTERN.match(value):
            raise ValueError("use lowercase letters, digits and underscores, e.g. my_posts")
        return value


class WritingConfig(_Section):
    single_post_max_chars: int = Field(default=280, gt=0)
    max_promotional_share: float = Field(default=0.10, ge=0, le=1)
    max_sentence_words: int = Field(default=25, gt=0)
    max_line_chars: int = Field(default=200, gt=0)
    max_catchphrases_per_post: int = Field(default=3, ge=0)
    banned_phrases: list[str] = Field(default_factory=list)
    signature_phrases: list[str] = Field(default_factory=list)

    @field_validator("banned_phrases", "signature_phrases")
    @classmethod
    def _dedupe_phrases(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for value in values:
            phrase = value.strip()
            if phrase and phrase.lower() not in seen:
                cleaned.append(phrase)
                seen.add(phrase.lower())
        return cleaned


class SearchConfig(_Section):
    """`main.py search`: how many results by default, and words that mean the same thing."""

    results: int = Field(default=8, gt=0, le=50)
    synonyms: list[list[str]] = Field(default_factory=list)

    @field_validator("synonyms")
    @classmethod
    def _clean_groups(cls, groups: list[list[str]]) -> list[list[str]]:
        cleaned: list[list[str]] = []
        for group in groups:
            members = list(dict.fromkeys(member.strip().lower() for member in group if member.strip()))
            if len(members) < 2:
                raise ValueError(f"a synonym group needs at least two words, got {group}")
            cleaned.append(members)
        return cleaned


class PillarConfig(_Section):
    description: str
    target_share: float | None = Field(default=None, ge=0, le=1)


class FrameConfig(_Section):
    """Why a post exists (authority, educational, relatable) and the post types that serve it."""

    description: str
    target_share: float | None = Field(default=None, ge=0, le=1)
    post_types: dict[str, str] = Field(min_length=1)


class TaxonomyConfig(_Section):
    frames: dict[str, FrameConfig]
    funnel_stages: dict[str, PillarConfig]
    content_pillars: dict[str, PillarConfig]
    formats: dict[str, str]
    hook_types: dict[str, str]
    tones: dict[str, str]

    @property
    def post_types(self) -> dict[str, str]:
        """Every post type, mapped to the frame it belongs to."""
        return {post_type: frame for frame, config in self.frames.items() for post_type in config.post_types}

    @model_validator(mode="after")
    def _check_vocabularies(self) -> "TaxonomyConfig":
        vocabularies = {
            "frames": list(self.frames),
            "funnel_stages": list(self.funnel_stages),
            "content_pillars": list(self.content_pillars),
            "formats": list(self.formats),
            "hook_types": list(self.hook_types),
            "tones": list(self.tones),
        }
        for frame, config in self.frames.items():
            vocabularies[f"frames.{frame}.post_types"] = list(config.post_types)
        for section, keys in vocabularies.items():
            if not keys:
                raise ValueError(f"{section} needs at least one entry")
            bad = [key for key in keys if not _KEY_PATTERN.match(key)]
            if bad:
                raise ValueError(f"{section}: keys must be snake_case, got {bad}")

        owner: dict[str, str] = {}
        for frame, config in self.frames.items():
            for post_type in config.post_types:
                if post_type in owner:
                    raise ValueError(
                        f"post type '{post_type}' is in both the '{owner[post_type]}' and '{frame}' frames"
                    )
                owner[post_type] = frame

        _check_shares("frames", [frame.target_share for frame in self.frames.values()])
        _check_shares("funnel_stages", [stage.target_share for stage in self.funnel_stages.values()])
        _check_shares("content_pillars", [pillar.target_share for pillar in self.content_pillars.values()])
        return self


def _check_shares(section: str, values: list[float | None]) -> None:
    shares = [value for value in values if value is not None]
    if shares and abs(sum(shares) - 1.0) > 0.011:
        raise ValueError(
            f"{section} target_share values add up to {sum(shares):.2f}; they should add up to 1.0"
        )


class XScraperConfig(_Section):
    """Scraping X posts of the accounts you study with an Apify actor (`main.py x scrape`).

    `ScrapeRun.input` writes the input of the default actor (Scrape Badger's), Xquik's or Kaito's;
    another actor needs its input added there.
    """

    actor: str = "scrape.badger/twitter-tweets-scraper"
    price_per_1000: float = Field(default=0.15, ge=0)  # USD per 1,000 posts, for the estimate and each run's spending cap
    top_posts: int = Field(default=500, ge=0)  # file only each account's N most popular posts; 0 files all
    rank_by: Literal["impressions", "likes"] = "impressions"  # what "most popular" means
    text_only: bool = True  # leave out posts with images, video or a quoted post
    first_max: int = Field(default=2000, ge=20)  # posts fetched per account the first time (at least 20: Kaito's actor's minimum)
    update_max: int = Field(default=200, ge=20)  # per account later: only posts since the last scrape
    settle_days: int = Field(default=7, ge=0, le=60)  # later scrapes re-fetch this many days: new posts still gain views
    include_replies: bool = False  # replies cost the same and are mostly chatter
    competitors: list[str] = Field(default_factory=list)
    creators: list[str] = Field(default_factory=list)

    @field_validator("actor")
    @classmethod
    def _actor_id(cls, value: str) -> str:
        value = value.strip().replace("~", "/")
        if not re.match(r"^[\w.-]+/[\w.-]+$", value):
            raise ValueError('use the Apify actor id, e.g. "username/actor-name"')
        return value

    @field_validator("competitors", "creators")
    @classmethod
    def _handles(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for value in values:
            handle = str(value).strip().removeprefix("@")
            if not _X_HANDLE.match(handle):
                raise ValueError(f"{value!r} isn't an X handle (letters, digits and _, up to 15)")
            if handle.lower() not in (known.lower() for known in cleaned):
                cleaned.append(handle)
        return cleaned

    @model_validator(mode="after")
    def _one_list_each(self) -> "XScraperConfig":
        if self.top_posts > self.first_max:
            raise ValueError(f"first_max ({self.first_max}) must be at least top_posts ({self.top_posts})")
        both = {h.lower() for h in self.competitors} & {h.lower() for h in self.creators}
        if both:
            raise ValueError(f"in both competitors and creators: {', '.join(sorted(both))}")
        return self


class MetaAdsConfig(_Section):
    """Brands running many ads on Meta, for outreach (`main.py leads scrape`).

    One Apify run searches Meta's Ad Library for each keyword (active ads in `country`); every ad
    carries its advertiser's total of active ads there and its Instagram. Advertisers with at least
    `min_active_ads` go to leads/meta_ads.csv.
    """

    actor: str = "automly/facebook-ad-library-scraper"
    price_per_1000: float = Field(default=0.90, ge=0)  # USD per 1,000 ads: $0.70 an ad plus $0.10 each for the page totals and Instagram
    start_fee: float = Field(default=0.05, ge=0)  # USD per run
    country: str = "US"  # two letters (US, AU, GB...) or ALL
    keywords: list[str] = Field(default_factory=list)  # each one is its own Ad Library search
    max_ads_per_keyword: int = Field(default=200, ge=1, le=10000)
    min_active_ads: int = Field(default=51, ge=1)  # 51 = "more than 50"
    max_instagram_followers: int = Field(default=0, ge=0)  # skip giants above this; 0 = no limit
    stores_only: bool = True  # keep only advertisers that look like online stores
    read_sites: bool = True  # read each brand's homepage once: store platform, email tools, socials
    site_refresh_days: int = Field(default=30, ge=0)  # read a homepage again after this many days

    @field_validator("actor")
    @classmethod
    def _actor_id(cls, value: str) -> str:
        value = value.strip().replace("~", "/")
        if not re.match(r"^[\w.-]+/[\w.-]+$", value):
            raise ValueError('use the Apify actor id, e.g. "username/actor-name"')
        return value

    @field_validator("country")
    @classmethod
    def _country(cls, value: str) -> str:
        value = value.strip().upper()
        if not _COUNTRY.match(value):
            raise ValueError(f"{value!r}: use a two-letter country code (US, AU, GB) or ALL")
        return value

    @field_validator("keywords")
    @classmethod
    def _keywords(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for value in values:
            keyword = " ".join(str(value).split())
            if keyword and keyword.lower() not in (known.lower() for known in cleaned):
                cleaned.append(keyword)
        return cleaned


class LoggingConfig(_Section):
    level: str = "INFO"
    file: Path = Path("logs/app.log")

    @field_validator("level")
    @classmethod
    def _known_level(cls, value: str) -> str:
        level = value.upper()
        if level not in _LOG_LEVELS:
            raise ValueError(f"must be one of {', '.join(sorted(_LOG_LEVELS))}")
        return level


class Settings(_Section):
    """All settings. Every path is absolute once loaded."""

    root: Path = PROJECT_ROOT
    project: ProjectConfig = Field(default_factory=ProjectConfig)
    paths: PathsConfig = Field(default_factory=PathsConfig)
    sources: list[SourceConfig] = Field(min_length=1)
    writing: WritingConfig = Field(default_factory=WritingConfig)
    search: SearchConfig = Field(default_factory=SearchConfig)
    taxonomy: TaxonomyConfig
    x_scraper: XScraperConfig = Field(default_factory=XScraperConfig)
    meta_ads: MetaAdsConfig = Field(default_factory=MetaAdsConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)

    @model_validator(mode="after")
    def _resolve_paths(self) -> "Settings":
        self.root = self.root.resolve()
        for name in PathsConfig.model_fields:
            setattr(self.paths, name, self._absolute(getattr(self.paths, name)))
        self.logging.file = self._absolute(self.logging.file)
        for source in self.sources:
            source.path = self._absolute(source.path)
        self._check_sources()
        return self

    def _absolute(self, path: Path) -> Path:
        return path if path.is_absolute() else (self.root / path).resolve()

    def _check_sources(self) -> None:
        names = [source.name for source in self.sources]
        repeated = sorted({name for name in names if names.count(name) > 1})
        if repeated:
            raise ValueError(f"source names must be unique; repeated: {', '.join(repeated)}")

        for a in self.sources:
            for b in self.sources:
                if a is b:
                    continue
                if a.path == b.path:
                    raise ValueError(f"sources '{a.name}' and '{b.name}' use the same folder")
                if a.path in b.path.parents:
                    raise ValueError(
                        f"source '{b.name}' is inside source '{a.name}'; "
                        "a folder can belong to only one source"
                    )

        # These folders are read directly (or generated), never ingested as a source.
        reserved = {
            "identity": self.paths.identity,
            "knowledge": self.paths.knowledge,
            "library": self.paths.library,
            "inbox": self.paths.inbox,
            "search_index": self.paths.search_index,
            "logs": self.paths.logs,
            "x_scrapes": self.paths.x_scrapes,
            "leads": self.paths.leads,
        }
        for source in self.sources:
            for label, folder in reserved.items():
                if _overlaps(source.path, folder):
                    raise ValueError(f"source '{source.name}' overlaps the {label} folder ({folder})")

    def relative(self, path: Path) -> str:
        """Project-relative path with forward slashes, for display."""
        try:
            return path.resolve().relative_to(self.root).as_posix()
        except ValueError:
            return str(path)

    def source(self, name: str) -> SourceConfig:
        for source in self.sources:
            if source.name == name:
                return source
        raise KeyError(f"No source named {name!r} in config.yaml")


def _overlaps(a: Path, b: Path) -> bool:
    return a == b or a in b.parents or b in a.parents


def load_settings(config_path: Path | str | None = None) -> Settings:
    """Load and validate config.yaml. Relative paths resolve against the file's folder."""
    path = Path(config_path).resolve() if config_path else DEFAULT_CONFIG_PATH
    if not path.is_file():
        raise ConfigError(f"Config file not found: {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path.name} is not valid YAML:\n{exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{path.name} must contain sections like `paths:` and `sources:`")
    try:
        return Settings.model_validate({**raw, "root": path.parent})
    except ValidationError as exc:
        raise ConfigError(_describe(path.name, exc)) from exc


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """The project's settings, loaded once per process."""
    return load_settings()


def _describe(filename: str, exc: ValidationError) -> str:
    lines = [f"{filename} has {exc.error_count()} problem(s):"]
    for error in exc.errors():
        location = ".".join(str(part) for part in error["loc"]) or "(top level)"
        lines.append(f"  - {location}: {error['msg']}")
    return "\n".join(lines)
