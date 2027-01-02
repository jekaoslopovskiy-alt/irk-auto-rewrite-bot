"""Configuration and environment settings management.

Loads and validates all environment variables from .env using Pydantic Settings.
"""

from __future__ import annotations

import datetime
import re
from functools import lru_cache
from pathlib import Path
from typing import List, Optional, Union
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application configuration schema."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Bot Credentials & Chat IDs
    BOT_TOKEN: str = Field(..., description="Aiogram Bot Token from @BotFather")
    EDITORIAL_CHAT_ID: int = Field(..., description="Private supergroup ID for editorial review")
    EDITORIAL_NEWS_NOTIFICATIONS_ENABLED: bool = Field(
        default=True,
        description="Send ingested news packs and digest notices to EDITORIAL_CHAT_ID. Set False to keep editorial chat strictly for chat moderation.",
    )
    PUBLIC_CHANNEL_ID: str = Field(..., description="Destination channel username (@name) or integer ID")
    ALLOWED_EDITORS: Union[List[int], str] = Field(
        default=[],
        description="Authorized Telegram User IDs for editorial actions (empty allows all staff group members)",
    )
    TELEGRAM_PROXY: Optional[str] = Field(
        default=None,
        description="Optional HTTP/SOCKS proxy URL for Telegram Bot API and Telethon (e.g. http://host.docker.internal:10808)",
    )
    TELEGRAM_MTPROTO_PROXY: Optional[str] = Field(
        default=None,
        description="Optional MTProto proxy for Telethon in host:port:secret format",
    )

    # Telethon Ingestion
    TELEGRAM_API_ID: int = Field(..., description="API ID from my.telegram.org")
    TELEGRAM_API_HASH: str = Field(..., description="API HASH from my.telegram.org")
    TELEGRAM_SESSION_STRING: str = Field(default="", description="StringSession or empty")
    TELEGRAM_PHONE: str = Field(default="", description="User phone for Telethon")
    MONITORED_CHANNELS: Union[List[str], str] = Field(default="", description="Target channels to monitor")
    CHANNEL_POLL_INTERVAL_MINUTES: int = Field(default=15, description="Interval in minutes to poll channels")
    CHANNEL_POLL_MAX_NEW_PER_CHANNEL: int = Field(
        default=0,
        description="Max new messages to ingest per channel on each poll cycle (0 = unlimited)",
    )
    LAZY_AI_REWRITE: bool = Field(
        default=False,
        description="Defer LLM rewriting and AI watermark cleaning until a post is actually selected for publishing",
    )

    # RSS Ingestion
    RSS_FEEDS: Union[List[str], str] = Field(default="", description="Target RSS endpoints")

    # Database
    POSTGRES_USER: str = Field(default="irk_admin")
    POSTGRES_PASSWORD: str = Field(default="")
    POSTGRES_DB: str = Field(default="irk_auto_db")
    POSTGRES_HOST: str = Field(default="localhost")
    POSTGRES_PORT: int = Field(default=5432)
    DATABASE_URL: str = Field(default="")

    # Redis FSM Storage
    REDIS_PASSWORD: str = Field(default="", description="Redis password for authentication")
    REDIS_URL: str = Field(default="redis://localhost:6379/0")

    # LLM (Google Gemini / OpenAI compatible / DeepSeek)
    GEMINI_API_KEY: str = Field(default="")
    GOOGLE_API_KEY: str = Field(default="")
    OPENAI_API_KEY: str = Field(default="")
    GEMINI_BASE_URL: str = Field(default="https://generativelanguage.googleapis.com/v1beta/openai/")
    OPENAI_BASE_URL: str = Field(default="https://generativelanguage.googleapis.com/v1beta/openai/")
    GEMINI_MODEL: str = Field(default="gemini-3.8-flash")
    OPENAI_MODEL: str = Field(default="gemini-3.8-flash")
    LLM_TEMPERATURE: float = Field(default=0.2)
    LLM_TIMEOUT: float = Field(default=50.0, description="HTTP timeout for LLM calls (seconds)")
    LLM_MAX_RETRIES: int = Field(default=2, description="Max retries for transient LLM errors")
    LLM_PROXY: Optional[str] = Field(default=None, description="Optional HTTP/SOCKS proxy for LLM API calls")
    LLM_REASONING_EFFORT: str = Field(
        default="",
        description="Optional reasoning_effort sent with every LLM request (e.g. 'off' for gateways that enable thinking by default). Empty = do not send.",
    )
    STRICT_AI_REWRITE: bool = Field(default=True, description="Strictly require neural network for rewrites. Do not generate fake template fallbacks.")

    # Content Filtering (Anti-spam / Anti-ad / Flood protection)
    FILTER_ADS_ENABLED: bool = Field(default=True, description="Enable automatic ad and spam filtering")
    FILTER_MIN_TEXT_LENGTH: int = Field(default=15, description="Minimum characters for text-only messages")

    # Branding & Watermarking
    CHANNEL_NAME: str = Field(default="На колёсах | Иркутская область", description="Public channel title")
    CHANNEL_LINK: str = Field(
        default="https://t.me/+suDvkGpjBQwzN2Ey",
        description="Public or invite link to the publication channel",
    )
    CHANNEL_POST_FOOTER: Optional[str] = Field(
        default=None,
        description="Custom footer template for posts. E.g. '🚗 <a href=\"{link}\">На колёсах</a> | <a href=\"{link}\">Подписаться</a>'",
    )
    WATERMARK_ENABLED: bool = Field(default=True, description="Enable watermarking on photos")
    WATERMARK_TEXT: str = Field(default="На колёсах | Иркутская область", description="Watermark text overlay")
    WATERMARK_CLEAN_FOREIGN: bool = Field(default=True, description="Automatically detect and clean foreign watermarks")

    # MAX Messenger Channel Publishing (platform-api.max.ru)
    MAX_BOT_TOKEN: str = Field(
        default="",
        description="Bot token from MAX (@MasterBot / dev.max.ru) for publishing to a MAX channel",
    )
    MAX_CHANNEL_ID: str = Field(
        default="",
        description="Destination MAX channel chat_id (integer ID, e.g. -1234567890123)",
    )
    MAX_API_BASE_URL: str = Field(
        default="https://platform-api.max.ru",
        description="Base URL for MAX Bot API",
    )
    MAX_CHANNEL_LINK: str = Field(
        default="",
        description="Public or invite link to the MAX channel for post footers",
    )
    MAX_POST_FOOTER: Optional[str] = Field(
        default=None,
        description="Custom HTML footer template for MAX posts (supports {link})",
    )
    MAX_AUTO_CROSSPOST: bool = Field(
        default=False,
        description="If True, automatically cross-post every Telegram publication (including scheduled & auto-digests) to MAX",
    )

    # Automated Rubrics Scheduling
    TRAFFIC_MORNING_HOUR: int = Field(default=7, description="Hour for morning traffic briefing (local time)")
    TRAFFIC_MORNING_MINUTE: int = Field(default=30, description="Minute for morning traffic briefing")
    MORNING_DIGEST_AUTO_PUBLISH: bool = Field(
        default=True,
        description="Automatically publish morning digest directly to public channel without manual editorial approval",
    )
    MORNING_CARD_STYLE: str = Field(
        default="dark",
        description="Visual style of morning weather & traffic card: 'dark' or 'light'",
    )
    TRAFFIC_MIDDAY_HOUR: int = Field(default=13, description="Hour for midday lunch traffic briefing (local time)")
    TRAFFIC_MIDDAY_MINUTE: int = Field(default=0, description="Minute for midday lunch traffic briefing")
    MIDDAY_DIGEST_AUTO_PUBLISH: bool = Field(
        default=True,
        description="Automatically publish midday traffic briefing directly to public channel without manual editorial approval",
    )
    TRAFFIC_EVENING_HOUR: int = Field(default=17, description="Hour for evening traffic briefing (local time)")
    TRAFFIC_EVENING_MINUTE: int = Field(default=40, description="Minute for evening traffic briefing")
    EVENING_DIGEST_AUTO_PUBLISH: bool = Field(
        default=False,
        description="Automatically publish evening traffic briefing directly to public channel without manual editorial approval",
    )
    EVENING_RETRO_HOUR: int = Field(default=21, description="Hour for evening retrospective digest (local time)")
    EVENING_RETRO_MINUTE: int = Field(default=0, description="Minute for evening retrospective digest")
    FUEL_DIGEST_DAY_OF_WEEK: int = Field(default=2, description="Day of week for Fuel Week (0=Monday, 2=Wednesday)")
    FUEL_DIGEST_HOUR: int = Field(default=10, description="Hour for Fuel Week post")
    WEEKLY_DIGEST_DAY_OF_WEEK: int = Field(default=6, description="Day of week for Weekly Digest (6=Sunday)")
    WEEKLY_DIGEST_HOUR: int = Field(default=19, description="Hour for Sunday Weekly Digest")

    # Autonomous Media Growth & Owner Analytics
    OWNER_CHAT_ID: Optional[int] = Field(
        default=None,
        description="Owner Telegram user ID for private DM weekly analytics reports",
    )
    FUEL_DIGEST_AUTO_PUBLISH: bool = Field(
        default=True,
        description="Automatically publish weekly fuel index directly to public channel",
    )
    AUTO_POLL_ENABLED: bool = Field(
        default=True,
        description="Automatically attach interactive polls to debatable posts",
    )
    AUTO_POLL_COOLDOWN_HOURS: int = Field(
        default=24,
        description="Minimum hours between automatic polls (~3-4/week)",
    )
    HOTSPOTS_DIGEST_AUTO_PUBLISH: bool = Field(
        default=True,
        description="Automatically publish weekly Top-5 accident hotspots infographic",
    )
    HOTSPOTS_DIGEST_DAY_OF_WEEK: int = Field(
        default=4,
        description="Day of week for Top-5 hotspots post (0=Monday, 4=Friday)",
    )
    HOTSPOTS_DIGEST_HOUR: int = Field(
        default=18,
        description="Hour for Top-5 hotspots post (local time)",
    )
    ANALYTICS_REPORT_DAY_OF_WEEK: int = Field(
        default=6,
        description="Day of week for owner DM analytics report (6=Sunday)",
    )
    ANALYTICS_REPORT_HOUR: int = Field(
        default=20,
        description="Hour for owner DM analytics report (local time)",
    )
    CHEATSHEET_CARDS_ENABLED: bool = Field(
        default=True,
        description="Auto-render branded cheat-sheet card for media-less federal_irkutsk/road_changes posts",
    )

    # Hourly Auto-Publishing (random post from the ready PENDING pool)
    AUTO_PUBLISH_ENABLED: bool = Field(
        default=False,
        description="If True, publish a random ready post from the pending pool on a fixed interval",
    )
    AUTO_PUBLISH_INTERVAL_MINUTES: int = Field(
        default=60,
        description="Interval in minutes between automatic publications",
    )
    AUTO_PUBLISH_MAX_AGE_HOURS: int = Field(
        default=48,
        description="Only pick pending posts created within this many hours (0 = no age limit)",
    )
    AUTO_PUBLISH_INCIDENT_MAX_AGE_HOURS: int = Field(
        default=4,
        description="Max age in hours for operational road incidents/accidents in auto-publish pool (0 = use global max age)",
    )
    AUTO_PUBLISH_START_HOUR: int = Field(
        default=7,
        description="Local start hour (inclusive) for auto-publishing",
    )
    AUTO_PUBLISH_END_HOUR: int = Field(
        default=22,
        description="Local end hour (exclusive) for auto-publishing; quiet hours from this hour until start hour",
    )
    AUTO_PUBLISH_NON_LOCAL_DAILY_LIMIT: int = Field(
        default=2,
        description="Max non-Irkutsk / world auto-news posts published per local day (0 = unlimited)",
    )

    # Community Chat & Suggestion Bot Integration
    COMMUNITY_CHAT_ID: Optional[int] = Field(
        default=None,
        description="Telegram community chat ID (e.g. -1000000000001)",
    )
    COMMUNITY_MODERATION_CHAT_IDS: Union[List[int], str] = Field(
        default=[],
        description="Additional Telegram community chat IDs to moderate alongside COMMUNITY_CHAT_ID",
    )
    COMMUNITY_CHAT_LINK: str = Field(
        default="",
        description="Invite or public link to the community chat for post footers",
    )
    COMMUNITY_CHAT_ROADS_THREAD_ID: Optional[int] = Field(
        default=None,
        description="Forum topic thread_id for roads/traffic digests in community chat",
    )
    SUGGEST_BOT_LINK: str = Field(
        default="",
        description="Link to suggestion bot (e.g. https://t.me/NovieLydu_bot) for post footers",
    )
    COMMUNITY_BROADCAST_ENABLED: bool = Field(
        default=False,
        description="Broadcast key digests and emergency road closures to community chat",
    )
    COMMUNITY_MODERATION_ENABLED: bool = Field(
        default=False,
        description="Enable automated moderation for COMMUNITY_CHAT_ID",
    )
    COMMUNITY_MODERATION_DRY_RUN: bool = Field(
        default=True,
        description="Log violations to editorial chat without deleting messages or muting users",
    )
    COMMUNITY_AD_CONTACT: str = Field(
        default="@apapore",
        description="Contact handle shown in ad-removal notices",
    )
    COMMUNITY_FLOOD_MAX_MESSAGES: int = Field(
        default=6,
        description="Max messages per user within flood window",
    )
    COMMUNITY_FLOOD_WINDOW_SECONDS: int = Field(
        default=15,
        description="Sliding window in seconds for rate-limit flood check",
    )
    COMMUNITY_DUPLICATE_LIMIT: int = Field(
        default=3,
        description="Max identical or similar messages per user within duplicate window",
    )
    COMMUNITY_DUPLICATE_WINDOW_SECONDS: int = Field(
        default=120,
        description="Sliding window in seconds for duplicate check",
    )
    COMMUNITY_WARN_MUTE_THRESHOLD: int = Field(
        default=3,
        description="Violations in 24h before temporary mute",
    )
    COMMUNITY_MUTE_HOURS: int = Field(
        default=24,
        description="Temporary mute duration in hours",
    )
    COMMUNITY_PAID_AD_DAY_START_HOUR: int = Field(
        default=10,
        description="Start local hour for scheduled paid ad slots",
    )
    COMMUNITY_PAID_AD_DAY_END_HOUR: int = Field(
        default=20,
        description="End local hour for scheduled paid ad slots",
    )
    MIDDAY_CARD_ENABLED: bool = Field(
        default=True,
        description="Attach branded traffic card to midday traffic briefing",
    )

    # Scheduling & Deduplication
    QUEUE_INTERVAL_MINUTES: int = Field(default=45)
    SIMILARITY_THRESHOLD: float = Field(default=0.68)
    DHASH_DISTANCE_THRESHOLD: int = Field(default=8)
    LOOKBACK_HOURS: int = Field(default=48)
    MEDIA_DIR: Path = Field(default=Path("./media"))
    LOG_LEVEL: str = Field(default="INFO")

    # Timezone & Localization (Synchronized with user's local clock: Irkutsk UTC+8)
    TIMEZONE: str = Field(default="Asia/Irkutsk", description="IANA timezone name")
    TIMEZONE_OFFSET_HOURS: int = Field(default=8, description="UTC offset in hours matching user's local clock")

    @property
    def tz(self) -> datetime.tzinfo:
        """Return timezone object based on IANA name with fallback to configured offset."""
        try:
            import zoneinfo
            return zoneinfo.ZoneInfo(self.TIMEZONE)
        except Exception:
            return datetime.timezone(datetime.timedelta(hours=self.TIMEZONE_OFFSET_HOURS))

    @field_validator("MONITORED_CHANNELS", mode="before")
    @classmethod
    def parse_monitored_channels(cls, value: object) -> List[str]:
        if isinstance(value, str):
            raw_items = [ch.strip() for ch in value.split(",") if ch.strip()]
        elif isinstance(value, list):
            raw_items = [str(ch).strip() for ch in value if str(ch).strip()]
        else:
            return []

        cleaned: List[str] = []
        for ch in raw_items:
            clean = re.sub(r"^(https?://)?t\.me/", "", ch, flags=re.IGNORECASE).strip().lstrip("@")
            if clean:
                cleaned.append(clean)
        return cleaned

    @field_validator("RSS_FEEDS", mode="before")
    @classmethod
    def parse_rss_feeds(cls, value: object) -> List[str]:
        if isinstance(value, str):
            return [feed.strip() for feed in value.split(",") if feed.strip()]
        if isinstance(value, list):
            return [str(feed).strip() for feed in value if str(feed).strip()]
        return []

    @field_validator("ALLOWED_EDITORS", "COMMUNITY_MODERATION_CHAT_IDS", mode="before")
    @classmethod
    def parse_allowed_editors(cls, value: object) -> List[int]:
        if isinstance(value, str):
            raw = [v.strip() for v in value.split(",") if v.strip()]
            res = []
            for item in raw:
                try:
                    res.append(int(item))
                except ValueError:
                    pass
            return res
        if isinstance(value, list):
            res = []
            for item in value:
                try:
                    res.append(int(item))
                except (ValueError, TypeError):
                    pass
            return res
        return []

    @model_validator(mode="after")
    def assemble_database_url(self) -> Settings:
        """Construct DATABASE_URL and REDIS_URL dynamically if needed."""
        if not self.DATABASE_URL:
            auth = f"{self.POSTGRES_USER}:{self.POSTGRES_PASSWORD}@" if self.POSTGRES_PASSWORD else f"{self.POSTGRES_USER}@"
            self.DATABASE_URL = (
                f"postgresql+asyncpg://{auth}{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"
            )

        if self.REDIS_PASSWORD and "@" not in self.REDIS_URL and "://" in self.REDIS_URL:
            schema, rest = self.REDIS_URL.split("://", 1)
            self.REDIS_URL = f"{schema}://:{self.REDIS_PASSWORD}@{rest}"

        return self


@lru_cache()
def get_settings() -> Settings:
    """Return cached singleton Settings instance."""
    return Settings()
