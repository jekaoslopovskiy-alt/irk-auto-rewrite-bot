"""Add chat_partners, chat_moderation_events, and chat_paid_campaigns tables

Revision ID: 0003_community_moderation
Revises: 0002_community_chat_messages
Create Date: 2027-01-02 19:20:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0003_community_moderation"
down_revision: Union[str, None] = "0002_community_chat_messages"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "chat_partners",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=True),
        sa.Column("username", sa.String(length=128), nullable=True),
        sa.Column("niche", sa.String(length=128), server_default="general", nullable=False),
        sa.Column("label", sa.String(length=255), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_chat_partners_chat_id"), "chat_partners", ["chat_id"], unique=False)
    op.create_index(op.f("ix_chat_partners_user_id"), "chat_partners", ["user_id"], unique=False)
    op.create_index(op.f("ix_chat_partners_username"), "chat_partners", ["username"], unique=False)

    op.create_table(
        "chat_moderation_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("message_id", sa.BigInteger(), nullable=True),
        sa.Column("category", sa.String(length=64), nullable=False),
        sa.Column("matched_rule", sa.String(length=128), nullable=False),
        sa.Column("reason", sa.String(length=512), nullable=False),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("snippet", sa.String(length=400), server_default="", nullable=False),
        sa.Column("is_dry_run", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_chat_moderation_events_chat_id"), "chat_moderation_events", ["chat_id"], unique=False)
    op.create_index(op.f("ix_chat_moderation_events_user_id"), "chat_moderation_events", ["user_id"], unique=False)
    op.create_index(op.f("ix_chat_moderation_events_created_at"), "chat_moderation_events", ["created_at"], unique=False)
    op.create_index(
        "idx_chat_mod_events_chat_user_created",
        "chat_moderation_events",
        ["chat_id", "user_id", "created_at"],
        unique=False,
    )

    op.create_table(
        "chat_paid_campaigns",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("thread_id", sa.BigInteger(), nullable=True),
        sa.Column("tariff_code", sa.String(length=32), nullable=False),
        sa.Column("price_rub", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("total_posts", sa.Integer(), server_default="1", nullable=False),
        sa.Column("posts_sent", sa.Integer(), server_default="0", nullable=False),
        sa.Column("pin_hours", sa.Integer(), server_default="0", nullable=False),
        sa.Column("pin_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("pins_used", sa.Integer(), server_default="0", nullable=False),
        sa.Column("next_publish_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("active_pin_message_id", sa.BigInteger(), nullable=True),
        sa.Column("unpin_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("created_by", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_chat_paid_campaigns_chat_id"), "chat_paid_campaigns", ["chat_id"], unique=False)
    op.create_index(op.f("ix_chat_paid_campaigns_next_publish_at"), "chat_paid_campaigns", ["next_publish_at"], unique=False)
    op.create_index(op.f("ix_chat_paid_campaigns_unpin_at"), "chat_paid_campaigns", ["unpin_at"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_chat_paid_campaigns_unpin_at"), table_name="chat_paid_campaigns")
    op.drop_index(op.f("ix_chat_paid_campaigns_next_publish_at"), table_name="chat_paid_campaigns")
    op.drop_index(op.f("ix_chat_paid_campaigns_chat_id"), table_name="chat_paid_campaigns")
    op.drop_table("chat_paid_campaigns")

    op.drop_index("idx_chat_mod_events_chat_user_created", table_name="chat_moderation_events")
    op.drop_index(op.f("ix_chat_moderation_events_created_at"), table_name="chat_moderation_events")
    op.drop_index(op.f("ix_chat_moderation_events_user_id"), table_name="chat_moderation_events")
    op.drop_index(op.f("ix_chat_moderation_events_chat_id"), table_name="chat_moderation_events")
    op.drop_table("chat_moderation_events")

    op.drop_index(op.f("ix_chat_partners_username"), table_name="chat_partners")
    op.drop_index(op.f("ix_chat_partners_user_id"), table_name="chat_partners")
    op.drop_index(op.f("ix_chat_partners_chat_id"), table_name="chat_partners")
    op.drop_table("chat_partners")
