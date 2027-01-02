"""Incoming community chat listener handler.

Records anonymized text messages from the configured community chat into the
short-lived highway report buffer (no user IDs, usernames, or names stored).
"""

from __future__ import annotations

from aiogram import Router
from aiogram.types import Message
from loguru import logger

from src.config import get_settings
from src.services.chat_highways import record_chat_message

router = Router(name="community_listener")


@router.message()
async def handle_community_chat_message(message: Message) -> None:
    """Store anonymized text messages from COMMUNITY_CHAT_ID for highway summaries."""
    settings = get_settings()
    if not settings.COMMUNITY_CHAT_ID or message.chat.id != settings.COMMUNITY_CHAT_ID:
        return
    if message.from_user and message.from_user.is_bot:
        return

    raw_text = (message.text or message.caption or "").strip()
    if not raw_text or raw_text.startswith("/") or len(raw_text) < 8:
        return

    try:
        await record_chat_message(
            chat_id=message.chat.id,
            message_id=message.message_id,
            thread_id=message.message_thread_id,
            text=raw_text,
        )
    except Exception as exc:
        logger.warning(f"Failed to handle community chat message #{message.message_id}: {exc}")
