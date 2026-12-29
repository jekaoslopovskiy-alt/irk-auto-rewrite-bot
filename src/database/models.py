from __future__ import annotations
import enum
from datetime import datetime
from typing import Any, Dict, List, Optional
from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
)
import json
from loguru import logger
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, validates

MAX_EXTRA_DATA_BYTES = 64 * 1024  # 64 KB limit for JSONB extra_data
MAX_TEXT_FIELD_LENGTH = 10000  # 10k character limit for raw text


class Base(DeclarativeBase):
    pass


class ModerationStatus(str, enum.Enum):
    PENDING = "PENDING"
    APPROVED_NOW = "APPROVED_NOW"
    QUEUED = "QUEUED"
    PUBLISHED = "PUBLISHED"
    REJECTED = "REJECTED"
    DUPLICATE = "DUPLICATE"


class SourceType(str, enum.Enum):
    TELEGRAM_CHANNEL = "TELEGRAM_CHANNEL"
    TELEGRAM_GROUP = "TELEGRAM_GROUP"
    RSS_FEED = "RSS_FEED"


class MediaType(str, enum.Enum):
    PHOTO = "PHOTO"
    VIDEO = "VIDEO"
    DOCUMENT = "DOCUMENT"


class Source(Base):
    __tablename__ = "sources"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    source_type: Mapped[SourceType] = mapped_column(
        Enum(SourceType, name="source_type_enum"),
        nullable=False,
        default=SourceType.TELEGRAM_CHANNEL,
    )
    identifier: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    posts: Mapped[List[Post]] = relationship("Post", back_populates="source", cascade="all, delete-orphan")


class Post(Base):
    __tablename__ = "posts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("sources.id", ondelete="SET NULL"), nullable=True, index=True
    )
    source_url: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True, index=True)

    raw_text: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    cleaned_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    moderation_status: Mapped[ModerationStatus] = mapped_column(
        Enum(ModerationStatus, name="moderation_status_enum"),
        nullable=False,
        default=ModerationStatus.PENDING,
        index=True,
    )

    # Telegram Message Tracking
    review_chat_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    review_message_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    published_message_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)

    # Scheduling
    publish_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    published_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Deduplication metadata
    text_fingerprint: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    duplicate_of_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("posts.id", ondelete="SET NULL"), nullable=True
    )
    similarity_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Extracted entities, tags, AI metadata
    extra_data: Mapped[Dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default="{}"
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    source: Mapped[Optional[Source]] = relationship("Source", back_populates="posts")
    media: Mapped[List[MediaItem]] = relationship(
        "MediaItem", back_populates="post", cascade="all, delete-orphan", order_by="MediaItem.order_index"
    )

    @validates("raw_text")
    def validate_raw_text(self, key: str, value: str) -> str:
        if value and len(value) > MAX_TEXT_FIELD_LENGTH:
            logger.warning(f"Post raw_text truncated from {len(value)} to {MAX_TEXT_FIELD_LENGTH} characters.")
            return value[:MAX_TEXT_FIELD_LENGTH]
        return value

    @validates("extra_data")
    def validate_extra_data(self, key: str, value: Any) -> Dict[str, Any]:
        if not isinstance(value, dict):
            if isinstance(value, str):
                try:
                    parsed = json.loads(value)
                    value = parsed if isinstance(parsed, dict) else {}
                except Exception:
                    value = {}
            elif isinstance(value, (list, tuple)) and all(isinstance(x, (list, tuple)) and len(x) == 2 for x in value):
                try:
                    value = dict(value)
                except Exception:
                    value = {}
            else:
                value = {}
        try:
            encoded_bytes = json.dumps(value, default=str).encode("utf-8")
        except Exception:
            encoded_bytes = b"{}"
        if len(encoded_bytes) > MAX_EXTRA_DATA_BYTES:
            logger.warning(
                f"Post extra_data exceeded {MAX_EXTRA_DATA_BYTES} bytes ({len(encoded_bytes)} bytes). Truncating non-essential fields."
            )
            # Retain critical metadata only
            retained = {}
            for k in ("is_ugc", "ugc_author", "include_poll", "rejection_reason", "deduplication_reason", "media_signatures", "cluster_sources", "cluster_count", "is_hot_topic", "auto_poll_sent", "tg_metrics"):
                if k in value:
                    retained[k] = value[k]
            retained["_truncated"] = True
            return retained
        return value

    __table_args__ = (
        Index("idx_posts_status_publish_at", "moderation_status", "publish_at"),
        Index("idx_posts_created_at_desc", created_at.desc()),
    )


class MediaItem(Base):
    __tablename__ = "media_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    post_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("posts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    media_type: Mapped[MediaType] = mapped_column(
        Enum(MediaType, name="media_type_enum"),
        nullable=False,
        default=MediaType.PHOTO,
    )
    file_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    telegram_file_id: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    perceptual_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    file_size: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    order_index: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    post: Mapped[Post] = relationship("Post", back_populates="media")
