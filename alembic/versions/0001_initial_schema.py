"""Initial schema migration

Revision ID: 0001_initial
Revises: 
Create Date: 2026-10-16 13:00:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0001_initial"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Create Enums idempotently
    op.execute("""
        DO $$ BEGIN
            CREATE TYPE source_type_enum AS ENUM ('TELEGRAM_CHANNEL', 'TELEGRAM_GROUP', 'RSS_FEED');
        EXCEPTION
            WHEN duplicate_object THEN null;
        END $$;
    """)
    op.execute("""
        DO $$ BEGIN
            CREATE TYPE moderation_status_enum AS ENUM ('PENDING', 'APPROVED_NOW', 'QUEUED', 'PUBLISHED', 'REJECTED', 'DUPLICATE');
        EXCEPTION
            WHEN duplicate_object THEN null;
        END $$;
    """)
    op.execute("""
        DO $$ BEGIN
            CREATE TYPE media_type_enum AS ENUM ('PHOTO', 'VIDEO', 'DOCUMENT');
        EXCEPTION
            WHEN duplicate_object THEN null;
        END $$;
    """)

    # 2. Create Sources Table
    op.create_table(
        "sources",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("source_type", sa.Enum("TELEGRAM_CHANNEL", "TELEGRAM_GROUP", "RSS_FEED", name="source_type_enum", create_type=False), nullable=False),
        sa.Column("identifier", sa.String(length=255), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("identifier"),
    )

    # 3. Create Posts Table
    op.create_table(
        "posts",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("source_id", sa.Integer(), nullable=True),
        sa.Column("source_url", sa.String(length=1024), nullable=True),
        sa.Column("raw_text", sa.Text(), nullable=False),
        sa.Column("title", sa.String(length=512), nullable=True),
        sa.Column("cleaned_text", sa.Text(), nullable=True),
        sa.Column(
            "moderation_status",
            sa.Enum("PENDING", "APPROVED_NOW", "QUEUED", "PUBLISHED", "REJECTED", "DUPLICATE", name="moderation_status_enum", create_type=False),
            nullable=False,
            server_default="PENDING",
        ),
        sa.Column("review_chat_id", sa.BigInteger(), nullable=True),
        sa.Column("review_message_id", sa.BigInteger(), nullable=True),
        sa.Column("published_message_id", sa.BigInteger(), nullable=True),
        sa.Column("publish_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("text_fingerprint", sa.String(length=64), nullable=True),
        sa.Column("duplicate_of_id", sa.Integer(), nullable=True),
        sa.Column("similarity_score", sa.Float(), nullable=True),
        sa.Column("extra_data", postgresql.JSONB(astext_type=sa.Text()), server_default="{}", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["duplicate_of_id"], ["posts.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["source_id"], ["sources.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_posts_created_at"), "posts", ["created_at"], unique=False)
    op.create_index(op.f("ix_posts_moderation_status"), "posts", ["moderation_status"], unique=False)
    op.create_index(op.f("ix_posts_publish_at"), "posts", ["publish_at"], unique=False)
    op.create_index(op.f("ix_posts_source_id"), "posts", ["source_id"], unique=False)
    op.create_index(op.f("ix_posts_source_url"), "posts", ["source_url"], unique=False)
    op.create_index(op.f("ix_posts_text_fingerprint"), "posts", ["text_fingerprint"], unique=False)
    op.create_index("idx_posts_status_publish_at", "posts", ["moderation_status", "publish_at"], unique=False)

    # 4. Create MediaItems Table
    op.create_table(
        "media_items",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("post_id", sa.Integer(), nullable=False),
        sa.Column("media_type", sa.Enum("PHOTO", "VIDEO", "DOCUMENT", name="media_type_enum", create_type=False), nullable=False),
        sa.Column("file_path", sa.String(length=1024), nullable=False),
        sa.Column("telegram_file_id", sa.String(length=512), nullable=True),
        sa.Column("perceptual_hash", sa.String(length=64), nullable=True),
        sa.Column("file_size", sa.Integer(), nullable=True),
        sa.Column("order_index", sa.Integer(), server_default="0", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["post_id"], ["posts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_media_items_perceptual_hash"), "media_items", ["perceptual_hash"], unique=False)
    op.create_index(op.f("ix_media_items_post_id"), "media_items", ["post_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_media_items_post_id"), table_name="media_items")
    op.drop_index(op.f("ix_media_items_perceptual_hash"), table_name="media_items")
    op.drop_table("media_items")

    op.drop_index("idx_posts_status_publish_at", table_name="posts")
    op.drop_index(op.f("ix_posts_text_fingerprint"), table_name="posts")
    op.drop_index(op.f("ix_posts_source_url"), table_name="posts")
    op.drop_index(op.f("ix_posts_source_id"), table_name="posts")
    op.drop_index(op.f("ix_posts_publish_at"), table_name="posts")
    op.drop_index(op.f("ix_posts_moderation_status"), table_name="posts")
    op.drop_index(op.f("ix_posts_created_at"), table_name="posts")
    op.drop_table("posts")

    op.drop_table("sources")

    op.execute("DROP TYPE IF EXISTS media_type_enum")
    op.execute("DROP TYPE IF EXISTS moderation_status_enum")
    op.execute("DROP TYPE IF EXISTS source_type_enum")
