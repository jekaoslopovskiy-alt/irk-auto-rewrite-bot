"""Community chat moderation handler, highway buffer hook, and editorial admin commands."""

from __future__ import annotations

import asyncio
import datetime
import html
import re
import time
from typing import Optional

from aiogram import Bot, F, Router
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.types import (
    ChatPermissions,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from loguru import logger
from sqlalchemy import func, or_, select

from src.config import get_settings
from src.database.models import ChatModerationEvent, ChatPartner
from src.database.session import get_db_session
from src.services.chat_highways import record_chat_message
from src.services.tg_chat_moderation import (
    FloodGuard,
    ModerationDecision,
    check_message_for_ads_or_spam,
    check_promo_nickname,
)

community_chat_router = Router(name="community_chat")
community_admin_router = Router(name="community_admin")

_flood_guard = FloodGuard()
_admin_cache: dict[tuple[int, int], tuple[bool, float]] = {}
_notice_cooldown: dict[tuple[int, int], float] = {}
_ADMIN_CACHE_TTL_SECONDS = 600.0
_NOTICE_DELETE_DELAY_SECONDS = 60.0
_NOTICE_COOLDOWN_SECONDS = 300.0
_AD_CATEGORIES: frozenset[str] = frozenset({"commercial_ad", "promo_nickname", "invite_link"})
_TG_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,64}$")


def _build_contact_url(ad_contact: str) -> Optional[str]:
    raw = (ad_contact or "").strip()
    if raw.startswith("https://") or raw.startswith("http://"):
        return raw
    uname = raw.lstrip("@").strip()
    if _TG_USERNAME_RE.match(uname):
        return f"https://t.me/{uname}"
    return None


def build_ad_violation_notice(
    safe_user: str,
    reason: str,
    category: str,
    ad_contact: str = "@apapore",
    *,
    muted: bool = False,
    mute_hours: int = 24,
) -> tuple[str, Optional[InlineKeyboardMarkup]]:
    """Build moderation deletion notice with ad tariff pitch and safe https contact button."""
    clean_contact = (ad_contact or "@apapore").strip() or "@apapore"
    safe_contact = html.escape(clean_contact)
    safe_reason = html.escape(reason or "нарушение правил чата")
    lines = [f"⚠️ {safe_user}, сообщение удалено: {safe_reason}."]
    reply_markup: Optional[InlineKeyboardMarkup] = None

    if category in _AD_CATEGORIES:
        lines.append(
            "\n📢 Разместить рекламу в чате можно официально:\n"
            "• Пост — <b>600 ₽</b>\n"
            "• Закреп 24 ч — <b>1 000 ₽</b> · 48 ч — <b>1 500 ₽</b>\n"
            "• Пакет 12 постов — <b>4 000 ₽</b> (+ 2 закрепа — <b>5 000 ₽</b>)\n"
            "• «Партнёр чата» (1 место на нишу, белый список бота) — по согласованию"
        )
        lines.append(f"По всем вопросам и оплате пишите напрямую: {safe_contact}")
        url = _build_contact_url(clean_contact)
        if url:
            reply_markup = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=f"📩 Разместить рекламу ({clean_contact})",
                            url=url,
                        )
                    ]
                ]
            )

    if muted:
        lines.append(f"\n⛔ Повторные нарушения: ограничен доступ на {int(mute_hours)} ч.")

    return "\n".join(lines), reply_markup


def _is_editorial_chat_id(chat_id: int) -> bool:
    settings = get_settings()
    cfg = str(settings.EDITORIAL_CHAT_ID).strip()
    target = str(chat_id).strip()
    if target == cfg:
        return True
    if cfg.startswith("-100") and not target.startswith("-100"):
        return f"-100{target.lstrip('-')}" == cfg
    if target.startswith("-100") and not cfg.startswith("-100"):
        return f"-100{cfg.lstrip('-')}" == target
    return False


def _is_editor_allowed(user_id: Optional[int]) -> bool:
    if not user_id:
        return False
    allowed = get_settings().ALLOWED_EDITORS
    if not allowed:
        return True
    if isinstance(allowed, str):
        return str(user_id) in {part.strip() for part in allowed.split(",") if part.strip()}
    return user_id in allowed


community_admin_router.message.filter(
    F.chat.type.in_({"group", "supergroup"}),
    lambda m: _is_editorial_chat_id(m.chat.id),
)


async def _is_chat_admin(bot: Bot, chat_id: int, user_id: int) -> bool:
    key = (int(chat_id), int(user_id))
    now_mono = time.monotonic()
    cached = _admin_cache.get(key)
    if cached and (now_mono - cached[1]) < _ADMIN_CACHE_TTL_SECONDS:
        return cached[0]
    try:
        member = await bot.get_chat_member(chat_id=chat_id, user_id=user_id)
        is_admin = getattr(member, "status", "") in {"creator", "administrator"}
        _admin_cache[key] = (is_admin, now_mono)
        return is_admin
    except Exception as exc:
        logger.debug(f"Could not check admin status for user {user_id} in {chat_id}: {exc}")
        return False


def _get_moderated_chat_ids(settings: object) -> set[int]:
    """Return all Telegram chat IDs covered by community moderation."""
    ids: set[int] = set()
    primary = getattr(settings, "COMMUNITY_CHAT_ID", None)
    if primary is not None:
        try:
            ids.add(int(primary))
        except (ValueError, TypeError):
            pass
    extra = getattr(settings, "COMMUNITY_MODERATION_CHAT_IDS", None)
    if isinstance(extra, str):
        for part in extra.split(","):
            part = part.strip()
            if part:
                try:
                    ids.add(int(part))
                except ValueError:
                    pass
    elif isinstance(extra, (list, tuple, set, frozenset)):
        for item in extra:
            try:
                ids.add(int(item))
            except (ValueError, TypeError):
                pass
    return ids


async def _is_whitelisted_partner(
    chat_id: int,
    user_id: Optional[int],
    username: Optional[str],
) -> bool:
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    norm_user = (username or "").strip().lstrip("@").lower()
    conditions = []
    if user_id:
        conditions.append(ChatPartner.user_id == int(user_id))
    if norm_user:
        conditions.append(func.lower(ChatPartner.username) == norm_user)
    if not conditions:
        return False

    partner_chat_ids = {int(chat_id)}
    primary_chat_id = getattr(get_settings(), "COMMUNITY_CHAT_ID", None)
    if primary_chat_id is not None:
        try:
            partner_chat_ids.add(int(primary_chat_id))
        except (ValueError, TypeError):
            pass

    try:
        async with get_db_session() as session:
            stmt = (
                select(ChatPartner.id)
                .where(ChatPartner.chat_id.in_(partner_chat_ids))
                .where(ChatPartner.is_active.is_(True))
                .where(or_(ChatPartner.expires_at.is_(None), ChatPartner.expires_at > now_utc))
                .where(or_(*conditions))
                .limit(1)
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            return row is not None
    except Exception as exc:
        logger.warning(f"Partner whitelist check failed: {exc}")
        return False


async def _record_moderation_event(
    *,
    chat_id: int,
    user_id: int,
    message_id: Optional[int],
    decision: ModerationDecision,
    action: str,
    snippet: str,
    is_dry_run: bool,
) -> int:
    """Persist moderation event and return user's violation count in the last 24h."""
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=24)
    try:
        async with get_db_session() as session:
            event = ChatModerationEvent(
                chat_id=int(chat_id),
                user_id=int(user_id),
                message_id=int(message_id) if message_id else None,
                category=decision.category or "unknown",
                matched_rule=decision.matched_rule or "unknown",
                reason=(decision.reason or "")[:512],
                action=action[:64],
                snippet=(snippet or "")[:400],
                is_dry_run=is_dry_run,
            )
            session.add(event)
            await session.flush()

            count_stmt = (
                select(func.count(ChatModerationEvent.id))
                .where(ChatModerationEvent.chat_id == int(chat_id))
                .where(ChatModerationEvent.user_id == int(user_id))
                .where(ChatModerationEvent.created_at >= cutoff)
            )
            recent_count = int((await session.execute(count_stmt)).scalar_one() or 1)
            await session.commit()
            return recent_count
    except Exception as exc:
        logger.warning(f"Failed to record chat moderation event: {exc}")
        return 1


async def _delete_later(bot: Bot, chat_id: int, message_id: int, delay: float) -> None:
    await asyncio.sleep(delay)
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception as exc:
        logger.debug(f"Could not delete temporary notice #{message_id} in {chat_id}: {exc}")


async def _process_community_message(message: Message, *, is_edit: bool = False) -> None:
    settings = get_settings()
    moderated_ids = _get_moderated_chat_ids(settings)
    if not moderated_ids or message.chat.id not in moderated_ids:
        return
    if message.from_user and message.from_user.is_bot:
        return

    raw_text = (message.text or message.caption or "").strip()
    user = message.from_user
    user_id = user.id if user else 0
    username = user.username if user else None
    has_media = bool(
        message.photo or message.video or message.sticker or message.animation or message.document
    )

    if getattr(settings, "COMMUNITY_MODERATION_ENABLED", False) and user_id:
        bot = message.bot
        is_admin = await _is_chat_admin(bot, message.chat.id, user_id) if bot else False
        is_partner = (
            False
            if is_admin
            else await _is_whitelisted_partner(message.chat.id, user_id, username)
        )

        if not is_admin and not is_partner:
            decision = ModerationDecision(is_violation=False)
            if not is_edit:
                decision = _flood_guard.check_flood(
                    chat_id=message.chat.id,
                    user_id=user_id,
                    text=raw_text,
                    has_media=has_media,
                    max_messages=int(getattr(settings, "COMMUNITY_FLOOD_MAX_MESSAGES", 6)),
                    window_seconds=int(getattr(settings, "COMMUNITY_FLOOD_WINDOW_SECONDS", 15)),
                    duplicate_limit=int(getattr(settings, "COMMUNITY_DUPLICATE_LIMIT", 3)),
                    duplicate_window_seconds=int(getattr(settings, "COMMUNITY_DUPLICATE_WINDOW_SECONDS", 120)),
                )
            if not decision.is_violation and raw_text:
                allowed_links = (
                    settings.CHANNEL_LINK,
                    settings.COMMUNITY_CHAT_LINK,
                    settings.SUGGEST_BOT_LINK,
                )
                decision = check_message_for_ads_or_spam(raw_text, allowed_links=allowed_links)
            if not decision.is_violation and user:
                decision = check_promo_nickname(user.first_name, user.last_name, user.username)

            if decision.is_violation:
                is_dry_run = bool(getattr(settings, "COMMUNITY_MODERATION_DRY_RUN", True))
                action_label = "dry_run" if is_dry_run else "deleted"
                snippet = raw_text[:280] if raw_text else "[медиа]"
                full_name = f"{user.first_name or ''} {user.last_name or ''}".strip() if user else ""
                safe_user = html.escape(
                    f"@{username}" if username else full_name or f"id:{user_id}"
                )
                safe_reason = html.escape(decision.reason)
                safe_snippet = html.escape(snippet)
                chat_title = getattr(message.chat, "title", None) or str(message.chat.id)
                safe_chat = html.escape(str(chat_title))

                if is_dry_run:
                    await _record_moderation_event(
                        chat_id=message.chat.id,
                        user_id=user_id,
                        message_id=message.message_id,
                        decision=decision,
                        action=action_label,
                        snippet=snippet,
                        is_dry_run=True,
                    )
                    if bot:
                        report = (
                            "🛡 <b>[DRY-RUN] Модерация чата</b>\n"
                            f"• Чат: {safe_chat} (<code>{message.chat.id}</code>)\n"
                            f"• Пользователь: {safe_user} (<code>{user_id}</code>)\n"
                            f"• Правило: <code>{html.escape(decision.matched_rule)}</code>\n"
                            f"• Причина: {safe_reason}\n"
                            f"• Текст: <i>{safe_snippet}</i>"
                        )
                        try:
                            await bot.send_message(
                                chat_id=settings.EDITORIAL_CHAT_ID,
                                text=report,
                                parse_mode=ParseMode.HTML,
                                disable_web_page_preview=True,
                            )
                        except Exception as rep_err:
                            logger.warning(f"Failed to send dry-run moderation report: {rep_err}")
                else:
                    try:
                        await message.delete()
                    except Exception as del_err:
                        logger.warning(f"Failed to delete violating message #{message.message_id}: {del_err}")

                    recent_count = await _record_moderation_event(
                        chat_id=message.chat.id,
                        user_id=user_id,
                        message_id=message.message_id,
                        decision=decision,
                        action=action_label,
                        snippet=snippet,
                        is_dry_run=False,
                    )
                    threshold = int(getattr(settings, "COMMUNITY_WARN_MUTE_THRESHOLD", 3))
                    muted = False
                    if bot and recent_count >= threshold:
                        mute_hours = int(getattr(settings, "COMMUNITY_MUTE_HOURS", 24))
                        until_date = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
                            hours=max(1, mute_hours)
                        )
                        try:
                            await bot.restrict_chat_member(
                                chat_id=message.chat.id,
                                user_id=user_id,
                                permissions=ChatPermissions(can_send_messages=False),
                                until_date=until_date,
                            )
                            muted = True
                            action_label = f"deleted+mute_{mute_hours}h"
                        except Exception as mute_err:
                            logger.warning(f"Failed to mute user {user_id}: {mute_err}")

                    ad_contact = (getattr(settings, "COMMUNITY_AD_CONTACT", "") or "@apapore").strip()
                    mute_hours = int(getattr(settings, "COMMUNITY_MUTE_HOURS", 24))
                    notice_text, notice_markup = build_ad_violation_notice(
                        safe_user=safe_user,
                        reason=decision.reason,
                        category=decision.category,
                        ad_contact=ad_contact,
                        muted=muted,
                        mute_hours=mute_hours,
                    )

                    if bot:
                        now_mono = time.monotonic()
                        cool_key = (message.chat.id, user_id)
                        last_notice = _notice_cooldown.get(cool_key, 0.0)
                        if (now_mono - last_notice) >= _NOTICE_COOLDOWN_SECONDS:
                            _notice_cooldown[cool_key] = now_mono
                            try:
                                notice_msg = await bot.send_message(
                                    chat_id=message.chat.id,
                                    text=notice_text,
                                    parse_mode=ParseMode.HTML,
                                    disable_web_page_preview=True,
                                    message_thread_id=message.message_thread_id,
                                    reply_markup=notice_markup,
                                )
                                asyncio.create_task(
                                    _delete_later(
                                        bot,
                                        message.chat.id,
                                        notice_msg.message_id,
                                        _NOTICE_DELETE_DELAY_SECONDS,
                                    )
                                )
                            except Exception as notice_err:
                                logger.debug(f"Could not send moderation notice: {notice_err}")

                        if recent_count == 1 and decision.category in _AD_CATEGORIES:
                            try:
                                await bot.send_message(
                                    chat_id=user_id,
                                    text=notice_text,
                                    parse_mode=ParseMode.HTML,
                                    disable_web_page_preview=True,
                                    reply_markup=notice_markup,
                                )
                            except Exception as dm_err:
                                logger.debug(f"Could not DM ad pitch to user {user_id}: {dm_err}")

                        try:
                            await bot.send_message(
                                chat_id=settings.EDITORIAL_CHAT_ID,
                                text=(
                                    f"🛡 <b>Модерация чата ({action_label})</b>\n"
                                    f"• Чат: {safe_chat} (<code>{message.chat.id}</code>)\n"
                                    f"• Пользователь: {safe_user} (<code>{user_id}</code>)\n"
                                    f"• Причина: {safe_reason}\n"
                                    f"• Нарушений за 24 ч: {recent_count}\n"
                                    f"• Текст: <i>{safe_snippet}</i>"
                                ),
                                parse_mode=ParseMode.HTML,
                                disable_web_page_preview=True,
                            )
                        except Exception as log_err:
                            logger.warning(f"Failed to send live moderation report: {log_err}")

                    return

    # Stage 2 anonymized highway buffer: only clean, non-command messages
    if not is_edit and raw_text and not raw_text.startswith("/") and len(raw_text) >= 8:
        try:
            await record_chat_message(
                chat_id=message.chat.id,
                message_id=message.message_id,
                thread_id=message.message_thread_id,
                text=raw_text,
            )
        except Exception as exc:
            logger.warning(f"Failed to record community chat message #{message.message_id}: {exc}")


@community_chat_router.message()
async def handle_community_message(message: Message) -> None:
    await _process_community_message(message, is_edit=False)


@community_chat_router.edited_message()
async def handle_community_edited_message(message: Message) -> None:
    await _process_community_message(message, is_edit=True)


# ---------------------------------------------------------------------------
# Editorial admin commands for partner whitelist and paid ad slots
# ---------------------------------------------------------------------------


@community_admin_router.message(Command("partner_add"))
async def cmd_partner_add(message: Message) -> None:
    if not _is_editor_allowed(message.from_user.id if message.from_user else None):
        return
    settings = get_settings()
    if not settings.COMMUNITY_CHAT_ID:
        await message.answer("COMMUNITY_CHAT_ID не настроен в .env.")
        return

    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer(
            "Использование: <code>/partner_add &lt;user_id|@username&gt; [ниша] [дней]</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    target = parts[1].strip()
    niche = parts[2].strip()[:120] if len(parts) >= 3 else "general"
    expires_at: Optional[datetime.datetime] = None
    if len(parts) >= 4 and parts[3].isdigit():
        days = int(parts[3])
        if days > 0:
            expires_at = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=days)

    user_id = int(target) if target.lstrip("-").isdigit() else None
    username = None if user_id is not None else target.lstrip("@").lower()

    async with get_db_session() as session:
        partner = ChatPartner(
            chat_id=int(settings.COMMUNITY_CHAT_ID),
            user_id=user_id,
            username=username,
            niche=niche,
            expires_at=expires_at,
            is_active=True,
        )
        session.add(partner)
        await session.commit()
        await session.refresh(partner)

    exp_str = expires_at.astimezone(settings.tz).strftime("%d.%m.%Y") if expires_at else "бессрочно"
    await message.answer(
        f"✅ Партнёр добавлен (#{partner.id}): <code>{html.escape(target)}</code>\n"
        f"Ниша: <b>{html.escape(niche)}</b> | Срок: <b>{exp_str}</b>",
        parse_mode=ParseMode.HTML,
    )


@community_admin_router.message(Command("partner_list"))
async def cmd_partner_list(message: Message) -> None:
    if not _is_editor_allowed(message.from_user.id if message.from_user else None):
        return
    settings = get_settings()
    if not settings.COMMUNITY_CHAT_ID:
        await message.answer("COMMUNITY_CHAT_ID не настроен в .env.")
        return

    async with get_db_session() as session:
        stmt = (
            select(ChatPartner)
            .where(ChatPartner.chat_id == int(settings.COMMUNITY_CHAT_ID))
            .where(ChatPartner.is_active.is_(True))
            .order_by(ChatPartner.id.asc())
        )
        rows = (await session.execute(stmt)).scalars().all()

    if not rows:
        await message.answer("Список партнёров пуст.")
        return

    lines = ["🤝 <b>Активные партнёры чата:</b>"]
    for p in rows:
        who = f"@{p.username}" if p.username else f"id:{p.user_id}"
        exp = p.expires_at.astimezone(settings.tz).strftime("%d.%m.%Y") if p.expires_at else "∞"
        lines.append(f"• #{p.id} <code>{html.escape(who)}</code> — {html.escape(p.niche)} (до {exp})")
    await message.answer("\n".join(lines), parse_mode=ParseMode.HTML)


@community_admin_router.message(Command("partner_del"))
async def cmd_partner_del(message: Message) -> None:
    if not _is_editor_allowed(message.from_user.id if message.from_user else None):
        return
    settings = get_settings()
    if not settings.COMMUNITY_CHAT_ID:
        await message.answer("COMMUNITY_CHAT_ID не настроен в .env.")
        return

    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer("Использование: <code>/partner_del &lt;id|@username&gt;</code>", parse_mode=ParseMode.HTML)
        return

    target = parts[1].strip()
    async with get_db_session() as session:
        if target.isdigit():
            stmt = (
                select(ChatPartner)
                .where(ChatPartner.chat_id == int(settings.COMMUNITY_CHAT_ID))
                .where(ChatPartner.id == int(target))
            )
        else:
            norm = target.lstrip("@").lower()
            stmt = (
                select(ChatPartner)
                .where(ChatPartner.chat_id == int(settings.COMMUNITY_CHAT_ID))
                .where(func.lower(ChatPartner.username) == norm)
            )
        rows = (await session.execute(stmt)).scalars().all()
        if not rows:
            await message.answer("Партнёр не найден.")
            return
        for row in rows:
            row.is_active = False
        await session.commit()

    await message.answer(f"🗑 Удалено записей из списка партнёров: {len(rows)}")
