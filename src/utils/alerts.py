"""System alerts utility to notify editorial staff of critical pipeline issues."""

from __future__ import annotations

import datetime
import html
from typing import Dict
from aiogram import Bot
from loguru import logger
from src.bot.formatting import safe_telegram_text
from src.config import Settings, get_settings

settings: Settings = get_settings()

_last_alert_time: Dict[str, datetime.datetime] = {}
_ALERT_THROTTLE_SECONDS: int = 300  # Do not spam same category more than once per 5 minutes


async def send_system_alert(
    bot: Bot,
    category: str,
    details: str,
    force: bool = False,
) -> bool:
    """
    Send high-priority system alerts (Telegram session errors, API quotas, etc.)
    directly to the private Staff Editorial Group.
    """
    now = datetime.datetime.now(settings.tz)
    if not force and category in _last_alert_time:
        if (now - _last_alert_time[category]).total_seconds() < _ALERT_THROTTLE_SECONDS:
            logger.debug(f"Suppressed throttled alert: {category}")
            return False

    _last_alert_time[category] = now

    safe_category = html.escape(category)
    safe_details = html.escape(details[:1500])

    alert_text = (
        f"🚨 <b>СИСТЕМНОЕ ОПОВЕЩЕНИЕ БОТА</b>\n\n"
        f"⚙️ <b>Категория:</b> <code>{safe_category}</code>\n"
        f"🕒 <b>Время:</b> <code>{now.strftime('%d.%m.%Y %H:%M:%S')}</code>\n\n"
        f"📋 <b>Подробности:</b>\n{safe_details}"
    )
    safe_text = safe_telegram_text(alert_text, max_length=4000)

    try:
        await bot.send_message(
            chat_id=settings.EDITORIAL_CHAT_ID,
            text=safe_text,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        logger.info(f"Delivered system alert '{category}' to editorial chat.")
        return True
    except Exception as exc:
        try:
            # Fallback without HTML if special characters broke parsing
            await bot.send_message(
                chat_id=settings.EDITORIAL_CHAT_ID,
                text=f"🚨 СИСТЕМНОЕ ОПОВЕЩЕНИЕ: {category}\n\n{details[:1500]}",
                parse_mode=None,
                disable_web_page_preview=True,
            )
            return True
        except Exception as e2:
            logger.error(f"Failed to deliver system alert to editorial chat ({exc}): {e2}")
            return False
