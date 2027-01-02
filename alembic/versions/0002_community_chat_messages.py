"""Add community_chat_messages table for anonymized highway reports buffer

Revision ID: 0002_community_chat_messages
Revises: 0001_initial
Create Date: 2027-01-02 19:15:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0002_community_chat_messages"
down_revision: Union[str, None] = "0001_initial"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "community_chat_messages",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("message_id", sa.BigInteger(), nullable=False),
        sa.Column("thread_id", sa.BigInteger(), nullable=True),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("chat_id", "message_id", name="uq_community_chat_msg"),
    )
    op.create_index(
        op.f("ix_community_chat_messages_chat_id"),
        "community_chat_messages",
        ["chat_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_community_chat_messages_thread_id"),
        "community_chat_messages",
        ["thread_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_community_chat_messages_created_at"),
        "community_chat_messages",
        ["created_at"],
        unique=False,
    )
    op.create_index(
        "idx_community_chat_created_at",
        "community_chat_messages",
        ["chat_id", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("idx_community_chat_created_at", table_name="community_chat_messages")
    op.drop_index(op.f("ix_community_chat_messages_created_at"), table_name="community_chat_messages")
    op.drop_index(op.f("ix_community_chat_messages_thread_id"), table_name="community_chat_messages")
    op.drop_index(op.f("ix_community_chat_messages_chat_id"), table_name="community_chat_messages")
    op.drop_table("community_chat_messages")
