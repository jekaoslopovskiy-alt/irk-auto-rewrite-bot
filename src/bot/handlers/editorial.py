"""Editorial review and curation handlers for the private Staff supergroup.

Provides interactive controls for editors:
- Immediate and scheduled (delayed) publication
- AI-assisted retitling and shortening via Google Gemini
- Interactive poll toggle
- In-place text editing and follow-up updates
- Polite rejection feedback for user-submitted (UGC) content
"""

from __future__ import annotations

import asyncio
import datetime
import html
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Tuple
from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardMarkup, Message
from aiogram.utils.media_group import MediaGroupBuilder
from loguru import logger
from sqlalchemy import func, select, update

from src.bot.formatting import (
    append_channel_footer,
    edit_safe_card_message,
    format_editorial_card,
    format_poll_preview,
    safe_telegram_caption,
    safe_telegram_text,
    strip_all_formatting,
    to_telegram_html,
)
from src.bot.handlers.fsm import AppendPostState, EditPostState
from src.bot.keyboards import (
    get_archived_keyboard,
    get_delay_keyboard,
    get_editorial_keyboard,
    get_poll_review_keyboard,
    get_rejection_reasons_keyboard,
)
from src.config import Settings, get_settings
from src.database.models import MediaItem, MediaType, ModerationStatus, Post, Source
from src.database.session import get_db_session
from src.services.ai_rewriter import get_ai_rewriter
from src.services.publisher import get_publisher_service

router = Router(name="editorial_router")
settings: Settings = get_settings()


def _is_editorial_chat(chat_id: int | str) -> bool:
    """Verify if chat matches configured EDITORIAL_CHAT_ID."""
    cfg = str(settings.EDITORIAL_CHAT_ID).strip()
    target = str(chat_id).strip()
    if target == cfg:
        return True
    if cfg.startswith("-100") and not target.startswith("-100"):
        if f"-100{target.lstrip('-')}" == cfg:
            return True
    if target.startswith("-100") and not cfg.startswith("-100"):
        if f"-100{cfg.lstrip('-')}" == target:
            return True
    return False


# Strictly isolate ALL editorial messages and callbacks to the configured staff group
router.message.filter(
    F.chat.type.in_({"group", "supergroup"}),
    lambda m: _is_editorial_chat(m.chat.id),
)
def _is_editorial_callback(c: CallbackQuery) -> bool:
    msg = c.message
    if not msg:
        return False
    chat = getattr(msg, "chat", None)
    if not chat:
        return False
    chat_type = getattr(chat, "type", None)
    chat_id = getattr(chat, "id", None)
    return bool(chat_type in {"group", "supergroup"} and chat_id and _is_editorial_chat(chat_id))


router.callback_query.filter(_is_editorial_callback)


def _is_editor_authorized(user_id: Optional[int]) -> bool:
    """Verify if user is authorized to perform editorial and publishing actions."""
    if not user_id:
        return False
    allowed = settings.ALLOWED_EDITORS
    # If ALLOWED_EDITORS is empty, any staff member in the editorial group is permitted
    if not allowed:
        return True
    return user_id in allowed


async def _answer_callback_safe(
    callback: CallbackQuery,
    text: Optional[str] = None,
    show_alert: bool = False,
) -> None:
    """Safely answer callback query ignoring timeout errors on expired callbacks."""
    try:
        await callback.answer(text=text, show_alert=show_alert)
    except TelegramBadRequest:
        pass
    except Exception as exc:
        logger.debug(f"Could not answer callback query: {exc}")


def _extract_callback_int(callback_data: Optional[str], index: int) -> Optional[int]:
    """Extract integer field from colon-separated callback data safely."""
    try:
        parts = (callback_data or "").split(":")
        if len(parts) > index and parts[index].lstrip("-").isdigit():
            return int(parts[index])
    except Exception as exc:
        logger.debug(f"Could not parse callback int from {callback_data!r}: {exc}")
    return None


async def _send_safe_message(
    bot: Bot,
    chat_id: int,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> Message:
    """Send text message with HTML parsing and automatic clean plain-text fallback."""
    html_text = to_telegram_html(text)
    safe_text = safe_telegram_text(html_text, max_length=4000)
    try:
        return await bot.send_message(
            chat_id=chat_id,
            text=safe_text,
            reply_markup=reply_markup,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    except TelegramBadRequest as tbr:
        logger.warning(f"HTML send failed ({tbr}), retrying clean plain: chat_id={chat_id}")
        plain_text = safe_telegram_text(strip_all_formatting(text), max_length=4000)
        return await bot.send_message(
            chat_id=chat_id,
            text=plain_text,
            reply_markup=reply_markup,
            parse_mode=None,
            disable_web_page_preview=True,
        )


async def _send_safe_media(
    bot: Bot,
    chat_id: int,
    file_input: FSInputFile,
    is_video: bool,
    caption: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> Message:
    """Send photo or video with caption length check and HTML fallback."""
    html_caption = to_telegram_html(caption)
    safe_caption = safe_telegram_caption(html_caption, max_length=1000)
    try:
        if is_video:
            return await bot.send_video(
                chat_id=chat_id,
                video=file_input,
                caption=safe_caption,
                reply_markup=reply_markup,
                parse_mode="HTML",
            )
        else:
            return await bot.send_photo(
                chat_id=chat_id,
                photo=file_input,
                caption=safe_caption,
                reply_markup=reply_markup,
                parse_mode="HTML",
            )
    except TelegramBadRequest as tbr:
        logger.warning(f"HTML media caption send failed ({tbr}), retrying clean plain: chat_id={chat_id}")
        plain_caption = safe_telegram_caption(strip_all_formatting(caption), max_length=1000)
        if is_video:
            return await bot.send_video(
                chat_id=chat_id,
                video=file_input,
                caption=plain_caption,
                reply_markup=reply_markup,
                parse_mode=None,
            )
        else:
            return await bot.send_photo(
                chat_id=chat_id,
                photo=file_input,
                caption=plain_caption,
                reply_markup=reply_markup,
                parse_mode=None,
            )


async def send_editorial_card(bot: Bot, post_id: int) -> Optional[int]:
    """
    Render and send a draft review card into the private Staff Group.
    Returns the message ID of the control card.
    """
    async with get_db_session() as session:
        stmt = select(Post).where(Post.id == post_id)
        post = (await session.execute(stmt)).scalar_one_or_none()
        if not post:
            return None

        media_stmt = (
            select(MediaItem)
            .where(MediaItem.post_id == post_id)
            .order_by(MediaItem.order_index.asc())
        )
        media_items = (await session.execute(media_stmt)).scalars().all()
        valid_media = [
            (item.file_path, item.media_type)
            for item in media_items
            if item.file_path and Path(item.file_path).is_file()
        ]

        content = post.cleaned_text or post.raw_text
        extra: Dict[str, Any] = dict(post.extra_data or {})
        source_url = post.source_url

    include_poll = bool(extra.get("include_poll", False))
    sent_to_max = bool(extra.get("max_published", False))
    is_ugc = bool(extra.get("is_ugc", False))
    ugc_author = extra.get("ugc_author") or {}

    card_text = format_editorial_card(
        post_id=post_id,
        content=content,
        is_ugc=is_ugc,
        ugc_author=ugc_author,
        status_text="Ожидает модерации",
    )

    keyboard = get_editorial_keyboard(
        post_id=post_id,
        source_url=source_url,
        include_poll=include_poll,
        sent_to_max=sent_to_max,
    )
    chat_id = settings.EDITORIAL_CHAT_ID
    review_msg_id: Optional[int] = None

    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            if not valid_media:
                msg = await _send_safe_message(
                    bot=bot,
                    chat_id=chat_id,
                    text=card_text,
                    reply_markup=keyboard,
                )
                review_msg_id = msg.message_id

            elif len(valid_media) == 1:
                fpath, mtype = valid_media[0]
                file_input = FSInputFile(fpath)
                is_video = mtype == MediaType.VIDEO

                # If card_text fits inside caption limit (<= 950 chars), attach directly to media
                if len(card_text) <= 950:
                    msg = await _send_safe_media(
                        bot=bot,
                        chat_id=chat_id,
                        file_input=file_input,
                        is_video=is_video,
                        caption=card_text,
                        reply_markup=keyboard,
                    )
                    review_msg_id = msg.message_id
                else:
                    # Large text: send media with short header, then text message with full content
                    await _send_safe_media(
                        bot=bot,
                        chat_id=chat_id,
                        file_input=file_input,
                        is_video=is_video,
                        caption=f"📸 Материалы к заявке #{post_id}",
                    )
                    msg = await _send_safe_message(
                        bot=bot,
                        chat_id=chat_id,
                        text=card_text,
                        reply_markup=keyboard,
                    )
                    review_msg_id = msg.message_id

            else:
                # Album of 2-10 items
                mg_builder = MediaGroupBuilder(caption=f"📸 Материалы к заявке #{post_id}")
                for fpath, mtype in valid_media[:10]:
                    file_input = FSInputFile(fpath)
                    if mtype == MediaType.VIDEO:
                        mg_builder.add_video(media=file_input)
                    else:
                        mg_builder.add_photo(media=file_input)

                try:
                    await bot.send_media_group(chat_id=chat_id, media=mg_builder.build())
                except Exception as mg_err:
                    logger.warning(f"Failed to send album media group: {mg_err}")

                control_msg = await _send_safe_message(
                    bot=bot,
                    chat_id=chat_id,
                    text=card_text,
                    reply_markup=keyboard,
                )
                review_msg_id = control_msg.message_id
            break

        except TelegramBadRequest as tbr:
            logger.error(f"Failed to send editorial review card for post #{post_id} due to bad request: {tbr}")
            if "too large" in str(tbr).lower() or "entity too large" in str(tbr).lower():
                logger.warning(f"Media is too large for Telegram Bot API (50 MB limit) in post #{post_id}.")
                break
            if attempt == max_attempts:
                break
            await asyncio.sleep(2)
        except Exception as exc:
            if "too large" in str(exc).lower() or "entity too large" in str(exc).lower():
                logger.warning(f"Media is too large for Telegram Bot API (50 MB limit) in post #{post_id}: {exc}")
                break
            if attempt < max_attempts:
                logger.warning(
                    f"Attempt {attempt}/{max_attempts} failed to send editorial card for post #{post_id}: {exc}. Retrying in 2s..."
                )
                await asyncio.sleep(2)
            else:
                logger.error(f"All {max_attempts} attempts failed to send editorial review card for post #{post_id}: {exc}")
                break

    # Fallback: if media sending failed (e.g. file size > 50MB, corrupt media, or Telegram HTTP 413),
    # deliver the editorial card as clean text with a clear warning and link to the original source.
    if review_msg_id is None:
        try:
            logger.warning(
                f"Media delivery failed for post #{post_id}. Delivering text-only fallback card to avoid losing material..."
            )
            escaped_source_url = html.escape(source_url, quote=True) if source_url else ""
            source_link_html = (
                f"🔗 <a href='{escaped_source_url}'>Открыть первоисточник с медиа</a>\n\n"
                if escaped_source_url
                else ""
            )
            media_count = len(valid_media)
            media_desc = "видео" if any(mtype == MediaType.VIDEO for _, mtype in valid_media) else "фото"
            fallback_warning = (
                f"⚠️ <b>Внимание:</b> не удалось загрузить {media_desc} ({media_count} шт.) в Telegram "
                f"— возможно, превышен лимит 50 МБ.\n"
                f"{source_link_html}"
            )
            fallback_card_text = f"{fallback_warning}{card_text}"
            msg = await _send_safe_message(
                bot=bot,
                chat_id=chat_id,
                text=fallback_card_text,
                reply_markup=keyboard,
            )
            review_msg_id = msg.message_id
            logger.info(f"Fallback text-only editorial card sent for post #{post_id} (msg #{review_msg_id})")
        except Exception as fb_err:
            logger.error(f"Text-only fallback delivery also failed for post #{post_id}: {fb_err}")
            return None

    if review_msg_id is not None:
        async with get_db_session() as session:
            await session.execute(
                update(Post)
                .where(Post.id == post_id)
                .values(review_chat_id=chat_id, review_message_id=review_msg_id)
            )
            await session.commit()

    return review_msg_id


@router.callback_query(F.data.startswith("pub:now:") | F.data.startswith("pub:both:"))
async def handle_publish_now(callback: CallbackQuery, bot: Bot) -> None:
    """Publish post to Telegram and automatically cross-post to MAX (with full photo/video media)."""
    user = callback.from_user
    if not _is_editor_authorized(user.id if user else None):
        await _answer_callback_safe(callback, "⛔ У вас нет прав на публикацию.", show_alert=True)
        return

    post_id = _extract_callback_int(callback.data, 2)
    if post_id is None:
        await _answer_callback_safe(callback, "Ошибка: неверный ID поста!", show_alert=True)
        return
    editor_name = (callback.from_user.username or callback.from_user.first_name) if callback.from_user else "Редактор"
    explicit_both = (callback.data or "").startswith("pub:both:")
    want_max = explicit_both or bool(getattr(settings, "MAX_AUTO_CROSSPOST", False))

    async with get_db_session() as session:
        upd = (
            update(Post)
            .where(
                Post.id == post_id,
                Post.moderation_status.notin_([
                    ModerationStatus.PUBLISHED,
                    ModerationStatus.REJECTED,
                    ModerationStatus.APPROVED_NOW,
                ]),
            )
            .values(moderation_status=ModerationStatus.APPROVED_NOW)
            .returning(Post.source_url)
        )
        source_row = (await session.execute(upd)).first()
        if source_row is None:
            existing_status = (
                await session.execute(select(Post.moderation_status).where(Post.id == post_id))
            ).scalar_one_or_none()
            await session.commit()
            if existing_status is None:
                await _answer_callback_safe(callback, "Ошибка: пост не найден!", show_alert=True)
            else:
                await _answer_callback_safe(
                    callback, f"Пост уже обработан: {existing_status.value}", show_alert=True
                )
            return

        await session.commit()
        source_url = source_row[0]

    publisher = get_publisher_service(bot=bot)

    if want_max:
        await _answer_callback_safe(callback, "🚀 Публикую в Telegram и MAX...")
        tg_ok, max_ok, max_detail = await publisher.publish_post_with_max(post_id=post_id)

        if tg_ok:
            now_str = datetime.datetime.now(settings.tz).strftime("%H:%M")
            status_label = (
                f"✅ В TG и MAX (@{editor_name}, {now_str})"
                if max_ok
                else f"✅ В TG (@{editor_name}, {now_str}) · ⚠️ MAX: ошибка"
            )
            archived_kb = get_archived_keyboard(
                status_text=status_label,
                source_url=source_url,
                post_id=post_id,
                can_append=True,
                show_send_max=not max_ok,
            )
            if callback.message:
                try:
                    await callback.message.edit_reply_markup(reply_markup=archived_kb)
                except TelegramBadRequest:
                    pass
                if not max_ok:
                    try:
                        await callback.message.reply(
                            f"⚠️ Пост #{post_id} опубликован в Telegram, но не отправлен в MAX:\n"
                            f"<code>{html.escape(str(max_detail)[:300])}</code>\n"
                            f"<i>Медиафайлы сохранены — нажмите «📣 Отправить в MAX» на карточке для повтора.</i>",
                            parse_mode="HTML",
                        )
                    except Exception:
                        pass
        else:
            async with get_db_session() as session:
                stmt = select(Post).where(Post.id == post_id)
                post = (await session.execute(stmt)).scalar_one_or_none()
                if post and post.moderation_status == ModerationStatus.APPROVED_NOW:
                    post.moderation_status = ModerationStatus.PENDING
                    await session.commit()
            if callback.message:
                try:
                    await callback.message.reply(f"❌ Не удалось опубликовать пост #{post_id} в Telegram. См. логи.")
                except Exception:
                    pass
        return

    success = await publisher.publish_post(post_id=post_id, publish_max=False)

    if success:
        now_str = datetime.datetime.now(settings.tz).strftime("%H:%M")
        archived_kb = get_archived_keyboard(
            status_text=f"✅ Опубликовано @{editor_name} в {now_str}",
            source_url=source_url,
            post_id=post_id,
            can_append=True,
            show_send_max=True,
        )
        if callback.message:
            try:
                await callback.message.edit_reply_markup(reply_markup=archived_kb)
            except TelegramBadRequest:
                pass

        await _answer_callback_safe(callback, "Пост опубликован в канал!")
    else:
        async with get_db_session() as session:
            stmt = select(Post).where(Post.id == post_id)
            post = (await session.execute(stmt)).scalar_one_or_none()
            if post and post.moderation_status == ModerationStatus.APPROVED_NOW:
                post.moderation_status = ModerationStatus.PENDING
                await session.commit()
        await _answer_callback_safe(callback, "Ошибка при отправке в канал. См. логи.", show_alert=True)


handle_publish_both = handle_publish_now


@router.callback_query(F.data.startswith("pub:max:"))
async def handle_publish_max_only(callback: CallbackQuery, bot: Bot) -> None:
    """Send a pending draft post to the MAX channel while keeping the editorial card active for Telegram."""
    user = callback.from_user
    if not _is_editor_authorized(user.id if user else None):
        await _answer_callback_safe(callback, "⛔ У вас нет прав на публикацию.", show_alert=True)
        return

    post_id = _extract_callback_int(callback.data, 2)
    if post_id is None:
        await _answer_callback_safe(callback, "Ошибка: неверный ID поста!", show_alert=True)
        return

    publisher = get_publisher_service(bot=bot)
    ok, detail = await publisher.publish_to_max_only(post_id=post_id)

    if not ok:
        await _answer_callback_safe(callback, f"⚠️ {detail[:180]}", show_alert=True)
        return

    async with get_db_session() as session:
        post = (await session.execute(select(Post).where(Post.id == post_id))).scalar_one_or_none()
        source_url = post.source_url if post else None
        extra = (post.extra_data or {}) if post else {}
        include_poll = bool(extra.get("include_poll", False))

    updated_kb = get_editorial_keyboard(
        post_id=post_id,
        source_url=source_url,
        include_poll=include_poll,
        sent_to_max=True,
    )
    if callback.message:
        try:
            await callback.message.edit_reply_markup(reply_markup=updated_kb)
        except TelegramBadRequest:
            pass

    msg = "Пост уже был отправлен в MAX!" if detail == "already_published" else "✅ Пост отправлен в канал MAX!"
    await _answer_callback_safe(callback, msg)


@router.callback_query(F.data.startswith("pub:max_after:"))
async def handle_publish_max_after(callback: CallbackQuery, bot: Bot) -> None:
    """Send an already TG-published or queued post to the MAX channel from its archived review card."""
    user = callback.from_user
    if not _is_editor_authorized(user.id if user else None):
        await _answer_callback_safe(callback, "⛔ У вас нет прав на публикацию.", show_alert=True)
        return

    post_id = _extract_callback_int(callback.data, 2)
    if post_id is None:
        await _answer_callback_safe(callback, "Ошибка: неверный ID поста!", show_alert=True)
        return
    editor_name = (callback.from_user.username or callback.from_user.first_name) if callback.from_user else "Редактор"

    publisher = get_publisher_service(bot=bot)
    ok, detail = await publisher.publish_to_max_only(post_id=post_id)

    if not ok:
        await _answer_callback_safe(callback, f"⚠️ {detail[:180]}", show_alert=True)
        return

    async with get_db_session() as session:
        post = (await session.execute(select(Post).where(Post.id == post_id))).scalar_one_or_none()
        source_url = post.source_url if post else None

    now_str = datetime.datetime.now(settings.tz).strftime("%H:%M")
    archived_kb = get_archived_keyboard(
        status_text=f"✅ В TG и MAX (@{editor_name}, {now_str})",
        source_url=source_url,
        post_id=post_id,
        can_append=True,
        show_send_max=False,
    )
    if callback.message:
        try:
            await callback.message.edit_reply_markup(reply_markup=archived_kb)
        except TelegramBadRequest:
            pass

    msg = "Пост уже был отправлен в MAX!" if detail == "already_published" else "✅ Пост дослан в канал MAX!"
    await _answer_callback_safe(callback, msg)


@router.callback_query(F.data.startswith("pub:delay_menu:"))
async def handle_delay_menu(callback: CallbackQuery) -> None:
    user = callback.from_user
    if not _is_editor_authorized(user.id if user else None):
        await _answer_callback_safe(callback, "⛔ У вас нет прав редактора.", show_alert=True)
        return

    post_id = _extract_callback_int(callback.data, 2)
    if post_id is None:
        await _answer_callback_safe(callback, "Ошибка: неверный ID поста!", show_alert=True)
        return
    delay_kb = get_delay_keyboard(post_id=post_id)
    if callback.message:
        try:
            await callback.message.edit_reply_markup(reply_markup=delay_kb)
        except TelegramBadRequest:
            pass
    await _answer_callback_safe(callback, "Выберите время отложенной публикации:")


@router.callback_query(F.data.startswith("pub:delay:"))
async def handle_delay_apply(callback: CallbackQuery) -> None:
    user = callback.from_user
    if not _is_editor_authorized(user.id if user else None):
        await _answer_callback_safe(callback, "⛔ У вас нет прав редактора.", show_alert=True)
        return

    post_id = _extract_callback_int(callback.data, 2)
    minutes = _extract_callback_int(callback.data, 3)
    if post_id is None or minutes is None:
        await _answer_callback_safe(callback, "Ошибка: неверные данные кнопки!", show_alert=True)
        return
    editor_name = (callback.from_user.username or callback.from_user.first_name) if callback.from_user else "Редактор"

    async with get_db_session() as session:
        stmt = select(Post).where(Post.id == post_id)
        post = (await session.execute(stmt)).scalar_one_or_none()
        if not post:
            await _answer_callback_safe(callback, "Пост не найден!", show_alert=True)
            return

        now_utc = datetime.datetime.now(datetime.timezone.utc)
        publish_slot = now_utc + datetime.timedelta(minutes=minutes)

        post.publish_at = publish_slot
        post.moderation_status = ModerationStatus.QUEUED
        await session.commit()

        irk_slot = publish_slot.astimezone(settings.tz)
        slot_str = irk_slot.strftime("%H:%M")

        archived_kb = get_archived_keyboard(
            status_text=f"⏱ В очереди на {slot_str} (@{editor_name})",
            source_url=post.source_url,
            post_id=post_id,
            can_append=True,
            show_send_max=not bool((post.extra_data or {}).get("max_published", False)),
        )
        if callback.message:
            try:
                await callback.message.edit_reply_markup(reply_markup=archived_kb)
            except TelegramBadRequest:
                pass

        await _answer_callback_safe(callback, f"Запланировано на {slot_str} (+{minutes} мин)")


@router.callback_query(F.data.startswith("pub:delay_cancel:"))
async def handle_delay_cancel(callback: CallbackQuery) -> None:
    user = callback.from_user
    if not _is_editor_authorized(user.id if user else None):
        await _answer_callback_safe(callback, "⛔ У вас нет прав редактора.", show_alert=True)
        return

    post_id = _extract_callback_int(callback.data, 2)
    if post_id is None:
        await _answer_callback_safe(callback, "Ошибка: неверный ID поста!", show_alert=True)
        return
    async with get_db_session() as session:
        stmt = select(Post).where(Post.id == post_id)
        post = (await session.execute(stmt)).scalar_one_or_none()
        if not post:
            await _answer_callback_safe(callback, "Пост не найден!")
            return
        extra = post.extra_data or {}
        include_poll = bool(extra.get("include_poll", False))
        sent_to_max = bool(extra.get("max_published", False))
        source_url = post.source_url

    kb = get_editorial_keyboard(
        post_id=post_id,
        source_url=source_url,
        include_poll=include_poll,
        sent_to_max=sent_to_max,
    )
    if callback.message:
        try:
            await callback.message.edit_reply_markup(reply_markup=kb)
        except TelegramBadRequest:
            pass
    await _answer_callback_safe(callback)


@router.callback_query(F.data.startswith("pub:poll:"))
async def handle_toggle_poll(callback: CallbackQuery, bot: Bot) -> None:
    """When clicking poll button: if already active, toggle off. If not active, preview poll for approval."""
    user = callback.from_user
    if not _is_editor_authorized(user.id if user else None):
        await _answer_callback_safe(callback, "⛔ У вас нет прав редактора.", show_alert=True)
        return

    post_id = _extract_callback_int(callback.data, 2)
    if post_id is None:
        await _answer_callback_safe(callback, "Ошибка: неверный ID поста!", show_alert=True)
        return
    async with get_db_session() as session:
        stmt = select(Post).where(Post.id == post_id)
        post = (await session.execute(stmt)).scalar_one_or_none()
        if not post or not callback.message:
            await _answer_callback_safe(callback, "Пост не найден!", show_alert=True)
            return

        extra = dict(post.extra_data or {})
        current = extra.get("include_poll", False)
        source_url = post.source_url
        text_for_poll = post.cleaned_text or post.raw_text

        # Case 1: Poll is already enabled -> clicking turns it off
        if current:
            extra["include_poll"] = False
            post.extra_data = extra
            await session.commit()

            kb = get_editorial_keyboard(
                post_id=post_id,
                source_url=source_url,
                include_poll=False,
                sent_to_max=bool(extra.get("max_published", False)),
            )
            try:
                await callback.message.edit_reply_markup(reply_markup=kb)
            except TelegramBadRequest:
                pass
            await _answer_callback_safe(callback, "❌ Опрос отключен от публикации поста.")
            return

        # Case 2: Poll is not enabled -> reuse cached poll or generate outside DB session
        poll_info = extra.get("poll_data")
        if not poll_info or not isinstance(poll_info, dict) or not poll_info.get("question"):
            ai_meta = extra.get("ai_metadata") or {}
            poll_info = ai_meta.get("suggested_poll")

    needs_generation = not poll_info or not isinstance(poll_info, dict) or not poll_info.get("question")
    if needs_generation:
        ai_rewriter = get_ai_rewriter()
        poll_info = await ai_rewriter.generate_poll_for_post(text_for_poll)

    async with get_db_session() as session:
        stmt = select(Post).where(Post.id == post_id)
        post = (await session.execute(stmt)).scalar_one_or_none()
        if post:
            ed = dict(post.extra_data or {})
            ed["poll_data"] = poll_info
            post.extra_data = ed
            await session.commit()

    question = poll_info.get("question", "📊 Кто, по вашему мнению, виноват в данном ДТП?")
    options = poll_info.get(
        "options",
        ["Водитель первого авто", "Водитель второго авто", "Дорожные службы / гололёд", "Обоюдная вина"],
    )

    preview_text = format_poll_preview(post_id=post_id, question=question, options=options)
    review_kb = get_poll_review_keyboard(post_id=post_id)

    await _send_safe_message(
        bot=bot,
        chat_id=callback.message.chat.id,
        text=preview_text,
        reply_markup=review_kb,
    )
    await _answer_callback_safe(callback, "📊 Вариант опроса направлен ниже на согласование!")


@router.callback_query(F.data.startswith("pub:poll_confirm:"))
async def handle_poll_confirm(callback: CallbackQuery, bot: Bot) -> None:
    """Approve poll and attach it to the post."""
    user = callback.from_user
    if not _is_editor_authorized(user.id if user else None):
        await _answer_callback_safe(callback, "⛔ У вас нет прав редактора.", show_alert=True)
        return

    post_id = _extract_callback_int(callback.data, 2)
    if post_id is None:
        await _answer_callback_safe(callback, "Ошибка: неверный ID поста!", show_alert=True)
        return
    async with get_db_session() as session:
        stmt = select(Post).where(Post.id == post_id)
        post = (await session.execute(stmt)).scalar_one_or_none()
        if not post or not callback.message:
            await _answer_callback_safe(callback, "Пост не найден!", show_alert=True)
            return

        extra = dict(post.extra_data or {})
        extra["include_poll"] = True
        post.extra_data = extra
        await session.commit()

        poll_info = extra.get("poll_data") or {}
        question = poll_info.get("question", "")
        options = poll_info.get("options", [])
        review_chat_id = post.review_chat_id
        review_msg_id = post.review_message_id
        source_url = post.source_url

    # Update preview message to confirmed state
    options_lines = "\n".join(
        f"{idx + 1}⃣ {html.escape(str(opt))}" for idx, opt in enumerate(options)
    )
    confirmed_text = (
        f"✅ <b>ОПРОС УТВЕРЖДЁН ДЛЯ ПОСТА #{post_id}</b>\n\n"
        f"❓ <b>Вопрос:</b>\n{html.escape(str(question))}\n\n"
        f"<b>Варианты ответа:</b>\n{options_lines}\n\n"
        f"<i>Опрос будет автоматически опубликован в канал сразу после текста поста!</i>"
    )
    try:
        await callback.message.edit_text(confirmed_text, parse_mode="HTML")
    except TelegramBadRequest:
        pass

    # Update main card's keyboard: button becomes "✅ Опрос включен"
    if review_chat_id and review_msg_id:
        main_kb = get_editorial_keyboard(
            post_id=post_id,
            source_url=source_url,
            include_poll=True,
            sent_to_max=bool(extra.get("max_published", False)),
        )
        try:
            await bot.edit_message_reply_markup(
                chat_id=review_chat_id,
                message_id=review_msg_id,
                reply_markup=main_kb,
            )
        except TelegramBadRequest:
            pass

    await _answer_callback_safe(callback, f"✅ Опрос утверждён и прикреплён к посту #{post_id}!")


@router.callback_query(F.data.startswith("pub:poll_regen:"))
async def handle_poll_regen(callback: CallbackQuery) -> None:
    """Regenerate a different question/options for the poll."""
    user = callback.from_user
    if not _is_editor_authorized(user.id if user else None):
        await _answer_callback_safe(callback, "⛔ У вас нет прав редактора.", show_alert=True)
        return

    await _answer_callback_safe(callback, "⏳ Генерирую другой вариант вопроса...")

    post_id = _extract_callback_int(callback.data, 2)
    if post_id is None:
        await _answer_callback_safe(callback, "Ошибка: неверный ID поста!", show_alert=True)
        return
    async with get_db_session() as session:
        stmt = select(Post).where(Post.id == post_id)
        post = (await session.execute(stmt)).scalar_one_or_none()
        if not post or not callback.message:
            await _answer_callback_safe(callback, "Пост не найден!", show_alert=True)
            return

        extra = dict(post.extra_data or {})
        prev_poll = extra.get("poll_data") or {}
        prev_q = prev_poll.get("question")
        text_for_poll = post.cleaned_text or post.raw_text

    ai_rewriter = get_ai_rewriter()
    new_poll = await ai_rewriter.generate_poll_for_post(
        text=text_for_poll,
        exclude_question=prev_q,
    )

    async with get_db_session() as session:
        stmt = select(Post).where(Post.id == post_id)
        post = (await session.execute(stmt)).scalar_one_or_none()
        if post:
            ed = dict(post.extra_data or {})
            ed["poll_data"] = new_poll
            post.extra_data = ed
            await session.commit()

    q = new_poll.get("question", "")
    opts = new_poll.get("options", [])
    preview_text = format_poll_preview(post_id=post_id, question=q, options=opts)
    review_kb = get_poll_review_keyboard(post_id=post_id)

    try:
        await callback.message.edit_text(preview_text, reply_markup=review_kb, parse_mode="HTML")
    except TelegramBadRequest:
        pass


@router.callback_query(F.data.startswith("pub:poll_dismiss:"))
async def handle_poll_dismiss(callback: CallbackQuery) -> None:
    """Dismiss poll creation."""
    user = callback.from_user
    if not _is_editor_authorized(user.id if user else None):
        await _answer_callback_safe(callback, "⛔ У вас нет прав редактора.", show_alert=True)
        return

    if callback.message:
        try:
            await callback.message.delete()
        except TelegramBadRequest:
            try:
                await callback.message.edit_text("❌ Добавление опроса отменено.", reply_markup=None)
            except Exception:
                pass
    await _answer_callback_safe(callback, "Добавление опроса отменено.")


@router.callback_query(F.data.startswith("pub:retitle:"))
async def handle_ai_retitle(callback: CallbackQuery, bot: Bot) -> None:
    user = callback.from_user
    if not _is_editor_authorized(user.id if user else None):
        await _answer_callback_safe(callback, "⛔ У вас нет прав редактора.", show_alert=True)
        return

    # Immediate feedback indicator
    await _answer_callback_safe(callback, "⏳ Генерирую альтернативный заголовок...")

    post_id = _extract_callback_int(callback.data, 2)
    if post_id is None:
        await _answer_callback_safe(callback, "Ошибка: неверный ID поста!", show_alert=True)
        return
    async with get_db_session() as session:
        stmt = select(Post).where(Post.id == post_id)
        post = (await session.execute(stmt)).scalar_one_or_none()
        if not post or not callback.message:
            await _answer_callback_safe(callback, "Пост не найден!", show_alert=True)
            return

        current_content = post.cleaned_text or post.raw_text
        current_title = post.title or ""

    ai_rewriter = get_ai_rewriter()
    new_title = await ai_rewriter.generate_alternative_title(current_content, current_title=current_title)

    clean_new_title = strip_all_formatting(new_title)
    lines = current_content.split("\n")
    replaced = False
    for idx, line in enumerate(lines):
        if line.strip():
            lines[idx] = f"<b>{clean_new_title}</b>"
            replaced = True
            break
    if not replaced:
        lines = [f"<b>{clean_new_title}</b>"]
    updated_content = "\n".join(lines)

    async with get_db_session() as session:
        stmt = select(Post).where(Post.id == post_id)
        post = (await session.execute(stmt)).scalar_one_or_none()
        if not post:
            await _answer_callback_safe(callback, "Пост не найден!", show_alert=True)
            return
        post.title = clean_new_title
        post.cleaned_text = updated_content
        await session.commit()

        extra = post.extra_data or {}
        include_poll = bool(extra.get("include_poll", False))
        sent_to_max = bool(extra.get("max_published", False))
        is_ugc = bool(extra.get("is_ugc", False))
        ugc_author = extra.get("ugc_author") or {}
        source_url = post.source_url

    card_text = format_editorial_card(
        post_id=post_id,
        content=updated_content,
        is_ugc=is_ugc,
        ugc_author=ugc_author,
        status_text="Заголовок обновлен нейросетью",
    )
    kb = get_editorial_keyboard(
        post_id=post_id,
        source_url=source_url,
        include_poll=include_poll,
        sent_to_max=sent_to_max,
    )
    await edit_safe_card_message(
        bot=bot,
        chat_id=callback.message.chat.id,
        message_id=callback.message.message_id,
        has_caption=bool(callback.message.caption),
        text=card_text,
        reply_markup=kb,
    )
    await _answer_callback_safe(callback, "🔄 Заголовок обновлен!")


@router.callback_query(F.data.startswith("pub:rewrite:") | F.data.startswith("pub:shorten:"))
async def handle_ai_rewrite(callback: CallbackQuery, bot: Bot) -> None:
    user = callback.from_user
    if not _is_editor_authorized(user.id if user else None):
        await _answer_callback_safe(callback, "⛔ У вас нет прав редактора.", show_alert=True)
        return

    # Immediate feedback indicator
    await _answer_callback_safe(callback, "⏳ Переписываю текст с помощью ИИ...")

    post_id = _extract_callback_int(callback.data, 2)
    if post_id is None:
        await _answer_callback_safe(callback, "Ошибка: неверный ID поста!", show_alert=True)
        return
    async with get_db_session() as session:
        stmt = select(Post).where(Post.id == post_id)
        post = (await session.execute(stmt)).scalar_one_or_none()
        if not post or not callback.message:
            await _answer_callback_safe(callback, "Пост не найден!", show_alert=True)
            return

        current_content = post.cleaned_text or post.raw_text

    ai_rewriter = get_ai_rewriter()
    rewritten = await ai_rewriter.rewrite_post_content(current_content)

    if not rewritten or rewritten.strip() == current_content.strip():
        await _answer_callback_safe(callback, "Не удалось изменить текст. Попробуйте еще раз.", show_alert=True)
        return

    async with get_db_session() as session:
        stmt = select(Post).where(Post.id == post_id)
        post = (await session.execute(stmt)).scalar_one_or_none()
        if not post:
            await _answer_callback_safe(callback, "Пост не найден!", show_alert=True)
            return

        post.cleaned_text = rewritten
        await session.commit()

        extra = post.extra_data or {}
        include_poll = bool(extra.get("include_poll", False))
        sent_to_max = bool(extra.get("max_published", False))
        is_ugc = bool(extra.get("is_ugc", False))
        ugc_author = extra.get("ugc_author") or {}
        source_url = post.source_url

    card_text = format_editorial_card(
        post_id=post_id,
        content=rewritten,
        is_ugc=is_ugc,
        ugc_author=ugc_author,
        status_text="Текст переписан ИИ",
    )
    kb = get_editorial_keyboard(
        post_id=post_id,
        source_url=source_url,
        include_poll=include_poll,
        sent_to_max=sent_to_max,
    )
    await edit_safe_card_message(
        bot=bot,
        chat_id=callback.message.chat.id,
        message_id=callback.message.message_id,
        has_caption=bool(callback.message.caption),
        text=card_text,
        reply_markup=kb,
    )
    await _answer_callback_safe(callback, "✍️ Текст успешно переписан!")


@router.callback_query(F.data.startswith("pub:reject:"))
async def handle_reject(callback: CallbackQuery) -> None:
    user = callback.from_user
    if not _is_editor_authorized(user.id if user else None):
        await _answer_callback_safe(callback, "⛔ У вас нет прав на отклонение заявок.", show_alert=True)
        return

    post_id = _extract_callback_int(callback.data, 2)
    if post_id is None:
        await _answer_callback_safe(callback, "Ошибка: неверный ID поста!", show_alert=True)
        return
    editor_name = (callback.from_user.username or callback.from_user.first_name) if callback.from_user else "Редактор"

    async with get_db_session() as session:
        stmt = select(Post).where(Post.id == post_id)
        post = (await session.execute(stmt)).scalar_one_or_none()
        if not post or not callback.message:
            await _answer_callback_safe(callback, "Пост не найден!", show_alert=True)
            return

        extra = post.extra_data or {}
        if extra.get("is_ugc"):
            reasons_kb = get_rejection_reasons_keyboard(post_id=post_id)
            try:
                await callback.message.edit_reply_markup(reply_markup=reasons_kb)
            except TelegramBadRequest:
                pass
            await _answer_callback_safe(callback, "Укажите причину для очевидца:")
            return

        post.moderation_status = ModerationStatus.REJECTED
        source_url = post.source_url
        await session.commit()

    # Immediately purge local media files after DB session is closed
    from src.services.media_cleaner import delete_post_media_files
    await delete_post_media_files(post_id=post_id)

    archived_kb = get_archived_keyboard(
        status_text=f"❌ Отклонено @{editor_name}",
        source_url=source_url,
    )
    try:
        await callback.message.edit_reply_markup(reply_markup=archived_kb)
    except TelegramBadRequest:
        pass

    await _answer_callback_safe(callback, "Пост отклонен.")


@router.callback_query(F.data.startswith("pub:rej_reason:"))
async def handle_rejection_reason(callback: CallbackQuery, bot: Bot) -> None:
    user = callback.from_user
    if not _is_editor_authorized(user.id if user else None):
        await _answer_callback_safe(callback, "⛔ У вас нет прав на отклонение заявок.", show_alert=True)
        return

    post_id = _extract_callback_int(callback.data, 2)
    parts = (callback.data or "").split(":")
    reason_code = parts[3] if len(parts) > 3 else "silent"
    if post_id is None:
        await _answer_callback_safe(callback, "Ошибка: неверный ID поста!", show_alert=True)
        return
    editor_name = (callback.from_user.username or callback.from_user.first_name) if callback.from_user else "Редактор"

    reasons_map: Dict[str, tuple[str, Optional[str]]] = {
        "dup": ("Дубликат", "Об этом происшествии уже поступила информация ранее, или новость уже вышла в ленте."),
        "nodetails": ("Недостаточно деталей", "В сообщении не указано точное место ДТП или отсутствуют фото/видео подтверждения."),
        "offtopic": ("Не по теме дорог", "Сообщение не соответствует дорожно-транспортной тематике канала или содержит рекламу/спам."),
        "silent": ("Отклонено", None),
    }

    reason_title, user_explanation = reasons_map.get(reason_code, ("Отклонено", None))

    async with get_db_session() as session:
        stmt = select(Post).where(Post.id == post_id)
        post = (await session.execute(stmt)).scalar_one_or_none()
        if not post or not callback.message:
            await _answer_callback_safe(callback, "Пост не найден!")
            return

        post.moderation_status = ModerationStatus.REJECTED
        extra = dict(post.extra_data or {})
        extra["rejection_reason"] = reason_title
        post.extra_data = extra
        source_url = post.source_url
        await session.commit()

    # Immediately purge local media files after DB session is closed
    from src.services.media_cleaner import delete_post_media_files
    await delete_post_media_files(post_id=post_id)

    if user_explanation:
        ugc_author = extra.get("ugc_author") or {}
        author_id = ugc_author.get("id")
        if author_id:
            user_msg = (
                f"Здравствуйте! Редакция канала рассмотрела ваше сообщение. "
                f"К сожалению, оно не было принято к публикации.\n\n"
                f"📌 <b>Причина:</b> {user_explanation}\n\n"
                f"Благодарим за участие и ждем новых материалов с дорог Иркутска! 🤝"
            )
            try:
                await bot.send_message(chat_id=author_id, text=user_msg, parse_mode="HTML")
            except Exception as fb_err:
                logger.warning(f"Could not deliver rejection reason to #{author_id}: {fb_err}")

    archived_kb = get_archived_keyboard(
        status_text=f"❌ Отклонено @{editor_name} ({reason_title})",
        source_url=source_url,
    )
    try:
        await callback.message.edit_reply_markup(reply_markup=archived_kb)
    except TelegramBadRequest:
        pass

    await _answer_callback_safe(callback, f"Отклонено: {reason_title}")


@router.callback_query(F.data.startswith("pub:rej_cancel:"))
async def handle_rejection_cancel(callback: CallbackQuery) -> None:
    user = callback.from_user
    if not _is_editor_authorized(user.id if user else None):
        await _answer_callback_safe(callback, "⛔ У вас нет прав редактора.", show_alert=True)
        return

    post_id = _extract_callback_int(callback.data, 2)
    if post_id is None:
        await _answer_callback_safe(callback, "Ошибка: неверный ID поста!", show_alert=True)
        return
    async with get_db_session() as session:
        stmt = select(Post).where(Post.id == post_id)
        post = (await session.execute(stmt)).scalar_one_or_none()
        if not post or not callback.message:
            return
        extra = post.extra_data or {}
        include_poll = bool(extra.get("include_poll", False))
        sent_to_max = bool(extra.get("max_published", False))
        source_url = post.source_url

    kb = get_editorial_keyboard(
        post_id=post_id,
        source_url=source_url,
        include_poll=include_poll,
        sent_to_max=sent_to_max,
    )
    try:
        await callback.message.edit_reply_markup(reply_markup=kb)
    except TelegramBadRequest:
        pass
    await _answer_callback_safe(callback)


@router.callback_query(F.data.startswith("pub:edit:"))
async def handle_edit_start(callback: CallbackQuery, state: FSMContext) -> None:
    user = callback.from_user
    if not _is_editor_authorized(user.id if user else None):
        await _answer_callback_safe(callback, "⛔ У вас нет прав на редактирование.", show_alert=True)
        return

    post_id = _extract_callback_int(callback.data, 2)
    if post_id is None:
        await _answer_callback_safe(callback, "Ошибка: неверный ID поста!", show_alert=True)
        return

    if not callback.message:
        await _answer_callback_safe(callback, "Ошибка сообщения!")
        return

    await state.set_state(EditPostState.waiting_for_text)
    await state.update_data(
        post_id=post_id,
        review_chat_id=callback.message.chat.id,
        review_message_id=callback.message.message_id,
        has_caption=bool(callback.message.caption),
    )

    await callback.message.reply(
        f"✏️ <b>Режим редактирования заявки #{post_id}</b>\n\n"
        f"Отправьте в ответ полный скорректированный текст новости.\n"
        f"Для отмены отправьте <code>/cancel</code>.",
        parse_mode="HTML",
    )
    await _answer_callback_safe(callback)


@router.message(EditPostState.waiting_for_text, Command("cancel", ignore_case=True, ignore_mention=True))
async def handle_edit_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.reply("Редактирование отменено.")


@router.message(EditPostState.waiting_for_text, F.text)
async def handle_edit_save(message: Message, state: FSMContext, bot: Bot) -> None:
    if not _is_editor_authorized(message.from_user.id if message.from_user else None):
        await message.reply("⛔ У вас нет прав на редактирование заявок.")
        await state.clear()
        return

    data = await state.get_data()
    post_id = data.get("post_id")
    if not post_id or not isinstance(post_id, int):
        await message.reply("Ошибка: идентификатор поста не найден в состоянии.")
        await state.clear()
        return

    review_chat_id = data.get("review_chat_id")
    review_message_id = data.get("review_message_id")
    has_caption = data.get("has_caption", False)

    new_text = to_telegram_html((message.text or "").strip())
    new_text = append_channel_footer(new_text)
    editor_name = (message.from_user.username or message.from_user.first_name) if message.from_user else "Редактор"

    async with get_db_session() as session:
        stmt = select(Post).where(Post.id == post_id)
        post = (await session.execute(stmt)).scalar_one_or_none()
        if not post:
            await message.reply("Ошибка: редактируемый пост не найден.")
            await state.clear()
            return

        post.cleaned_text = new_text
        source_url = post.source_url
        extra = post.extra_data or {}
        include_poll = bool(extra.get("include_poll", False))
        sent_to_max = bool(extra.get("max_published", False))
        is_ugc = bool(extra.get("is_ugc", False))
        ugc_author = extra.get("ugc_author") or {}
        await session.commit()

    card_text = format_editorial_card(
        post_id=post_id,
        content=new_text,
        is_ugc=is_ugc,
        ugc_author=ugc_author,
        status_text="Ожидает модерации",
        editor_action=f"Отредактировано @{editor_name}",
    )
    keyboard = get_editorial_keyboard(
        post_id=post_id,
        source_url=source_url,
        include_poll=include_poll,
        sent_to_max=sent_to_max,
    )
    card_updated = await edit_safe_card_message(
        bot=bot,
        chat_id=review_chat_id,
        message_id=review_message_id,
        has_caption=has_caption,
        text=card_text,
        reply_markup=keyboard,
    )

    await state.clear()
    if card_updated:
        await message.reply(f"✅ Текст заявки #{post_id} успешно обновлен и готов к публикации!")
    else:
        await message.reply(f"⚠️ Текст заявки #{post_id} сохранен в базе данных, но не удалось обновить карточку в чате.")


@router.callback_query(F.data.startswith("pub:append:"))
async def handle_append_start(callback: CallbackQuery, state: FSMContext) -> None:
    user = callback.from_user
    if not _is_editor_authorized(user.id if user else None):
        await _answer_callback_safe(callback, "⛔ У вас нет прав на дополнение новостей.", show_alert=True)
        return

    post_id = _extract_callback_int(callback.data, 2)
    if post_id is None:
        await _answer_callback_safe(callback, "Ошибка: неверный ID поста!", show_alert=True)
        return

    if not callback.message:
        await _answer_callback_safe(callback, "Ошибка сообщения!")
        return

    async with get_db_session() as session:
        stmt = select(Post).where(Post.id == post_id)
        post = (await session.execute(stmt)).scalar_one_or_none()
        if not post:
            await _answer_callback_safe(callback, "Пост не найден!", show_alert=True)
            return
        is_published = (post.moderation_status == ModerationStatus.PUBLISHED and bool(post.published_message_id))

    await state.set_state(AppendPostState.waiting_for_text)
    await state.update_data(
        post_id=post_id,
        is_published=is_published,
        review_chat_id=callback.message.chat.id,
        review_message_id=callback.message.message_id,
        has_caption=bool(callback.message.caption),
    )

    mode_hint = "прямо в канал ответом на опубликованный пост" if is_published else "в черновик заявки"
    await callback.message.reply(
        f"➕ <b>Режим дополнения новости #{post_id}</b> ({mode_hint})\n\n"
        f"Отправьте текст новых подробностей (например, данные от ГИБДД, сведения о пострадавших или возобновлении движения).\n"
        f"Для отмены отправьте <code>/cancel</code>.",
        parse_mode="HTML",
    )
    await _answer_callback_safe(callback)


@router.message(AppendPostState.waiting_for_text, Command("cancel", ignore_case=True, ignore_mention=True))
async def handle_append_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.reply("Дополнение отменено.")


@router.message(AppendPostState.waiting_for_text, F.text)
async def handle_append_save(message: Message, state: FSMContext, bot: Bot) -> None:
    if not _is_editor_authorized(message.from_user.id if message.from_user else None):
        await message.reply("⛔ У вас нет прав на дополнение новостей.")
        await state.clear()
        return
    data = await state.get_data()
    post_id = data.get("post_id")
    if not post_id or not isinstance(post_id, int):
        await message.reply("Ошибка: идентификатор поста не найден в состоянии.")
        await state.clear()
        return

    is_published = data.get("is_published", False)
    review_chat_id = data.get("review_chat_id")
    review_message_id = data.get("review_message_id")
    has_caption = data.get("has_caption", False)

    append_text = (message.text or "").strip()
    editor_name = (message.from_user.username or message.from_user.first_name) if message.from_user else "Редактор"

    if is_published:
        publisher = get_publisher_service(bot=bot)
        reply_msg_id = await publisher.publish_update_reply(post_id=post_id, update_text=append_text)
        await state.clear()
        if reply_msg_id:
            await message.reply(f"✅ Дополнение к посту #{post_id} успешно опубликовано в канале ответом на основной пост!")
        else:
            await message.reply("❌ Не удалось отправить дополнение в канал. См. логи.")
        return

    async with get_db_session() as session:
        stmt = select(Post).where(Post.id == post_id)
        post = (await session.execute(stmt)).scalar_one_or_none()
        if not post:
            await message.reply("Ошибка: редактируемый пост не найден.")
            await state.clear()
            return

        current_content = post.cleaned_text or post.raw_text
        updated_content = f"{current_content}\n\n⚡️ <b>Обновление:</b> {to_telegram_html(append_text)}"
        post.cleaned_text = updated_content
        source_url = post.source_url
        extra = post.extra_data or {}
        include_poll = bool(extra.get("include_poll", False))
        sent_to_max = bool(extra.get("max_published", False))
        is_ugc = bool(extra.get("is_ugc", False))
        ugc_author = extra.get("ugc_author") or {}
        await session.commit()

    card_text = format_editorial_card(
        post_id=post_id,
        content=updated_content,
        is_ugc=is_ugc,
        ugc_author=ugc_author,
        status_text="Дополнено новой информацией",
        editor_action=f"Дополнено @{editor_name}",
    )
    keyboard = get_editorial_keyboard(
        post_id=post_id,
        source_url=source_url,
        include_poll=include_poll,
        sent_to_max=sent_to_max,
    )
    card_updated = await edit_safe_card_message(
        bot=bot,
        chat_id=review_chat_id,
        message_id=review_message_id,
        has_caption=has_caption,
        text=card_text,
        reply_markup=keyboard,
    )

    await state.clear()
    if card_updated:
        await message.reply(f"✅ Дополнение успешно добавлено в текст заявки #{post_id}!")
    else:
        await message.reply(f"⚠️ Дополнение к посту #{post_id} сохранено в базе данных, но не удалось обновить карточку в чате.")


@router.callback_query(F.data == "pub:noop")
async def handle_noop(callback: CallbackQuery) -> None:
    await _answer_callback_safe(callback)


@router.message(Command("stats", ignore_case=True, ignore_mention=True))
async def handle_editorial_stats(message: Message, bot: Bot) -> None:
    """Generate comprehensive editorial statistics and metrics in a single SQL aggregation."""
    now_irk = datetime.datetime.now(settings.tz)
    today_start = datetime.datetime.combine(
        now_irk.date(), datetime.time.min, tzinfo=settings.tz
    ).astimezone(datetime.timezone.utc)

    async with get_db_session() as session:
        stmt_stats = select(
            func.count(Post.id).filter(Post.created_at >= today_start).label("today_total"),
            func.count(Post.id)
            .filter(Post.created_at >= today_start, Post.moderation_status == ModerationStatus.PUBLISHED)
            .label("today_pub"),
            func.count(Post.id)
            .filter(Post.created_at >= today_start, Post.moderation_status == ModerationStatus.QUEUED)
            .label("today_queued"),
            func.count(Post.id)
            .filter(Post.created_at >= today_start, Post.moderation_status == ModerationStatus.REJECTED)
            .label("today_rej"),
            func.count(Post.id)
            .filter(Post.created_at >= today_start, Post.moderation_status == ModerationStatus.PENDING)
            .label("today_pending"),
            func.count(Post.id).label("all_time_total"),
            func.count(Post.id)
            .filter(Post.moderation_status == ModerationStatus.PUBLISHED)
            .label("all_time_pub"),
        )
        row = (await session.execute(stmt_stats)).one()
        today_total = row.today_total or 0
        today_pub = row.today_pub or 0
        today_queued = row.today_queued or 0
        today_rej = row.today_rej or 0
        today_pending = row.today_pending or 0
        all_time_total = row.all_time_total or 0
        all_time_pub = row.all_time_pub or 0

    date_str = now_irk.strftime("%d.%m.%Y")
    time_str = now_irk.strftime("%H:%M")

    channel_title = html.escape((settings.CHANNEL_NAME or "НА КОЛЁСАХ | ИРКУТСКАЯ ОБЛАСТЬ").upper())
    report = (
        f"📊 <b>СТАТИСТИКА РЕДАКЦИИ «{channel_title}»</b>\n"
        f"📅 Дата: <code>{date_str}</code> | Время: <code>{time_str}</code> (Ирк)\n"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"📥 <b>Поступило за сегодня:</b> <code>{today_total}</code>\n"
        f"📈 <b>Результаты модерации за сегодня:</b>\n"
        f"• 🚀 Опубликовано: <code>{today_pub}</code>\n"
        f"• ⏱ В очереди: <code>{today_queued}</code>\n"
        f"• ❌ Отклонено: <code>{today_rej}</code>\n"
        f"• ⏳ Ожидает проверки: <code>{today_pending}</code>\n"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"🏆 <b>Всего в базе:</b> <code>{all_time_total}</code> новостей (<code>{all_time_pub}</code> опубликовано)"
    )

    await _send_safe_message(bot=bot, chat_id=message.chat.id, text=report)


@router.message(Command("morning_digest", "traffic_morning", "traffic", ignore_case=True, ignore_mention=True))
async def handle_manual_morning_digest(message: Message, bot: Bot) -> None:
    """Manually trigger morning traffic briefing generation by editorial staff."""
    if not _is_editor_authorized(message.from_user.id if message.from_user else None):
        await message.reply("⛔ У вас нет прав редактора для запуска этой команды.")
        return

    from src.services.morning_digest import MorningDigestService

    await message.reply("🚦 Анализирую утренние заторы и формирую сводку пробок через ИИ...")
    service = MorningDigestService(bot=bot)
    post_id = await service.create_and_send_digest()
    if post_id:
        await message.reply(f"✅ Утренняя сводка пробок #{post_id} сформирована и отправлена на согласование выше!")
    else:
        await message.reply("❌ Ошибка при генерации утренней сводки. См. логи.")


@router.message(Command("traffic_midday", "traffic_noon", "traffic_lunch", ignore_case=True, ignore_mention=True))
async def handle_manual_midday_traffic(message: Message, bot: Bot) -> None:
    """Manually trigger midday lunch traffic briefing."""
    if not _is_editor_authorized(message.from_user.id if message.from_user else None):
        await message.reply("⛔ У вас нет прав редактора для запуска этой команды.")
        return

    from src.services.midday_digest import MiddayDigestService

    await message.reply("☀️ Анализирую дневную дорожную обстановку и формирую сводку пробок через ИИ...")
    service = MiddayDigestService(bot=bot)
    post_id = await service.create_and_send_midday_traffic()
    if post_id:
        await message.reply(f"✅ Обеденная сводка пробок #{post_id} сформирована и отправлена!")
    else:
        await message.reply("❌ Ошибка при генерации обеденной сводки пробок. См. логи.")


@router.message(Command("traffic_evening", "traffic_rush", ignore_case=True, ignore_mention=True))
async def handle_manual_evening_traffic(message: Message, bot: Bot) -> None:
    """Manually trigger evening rush hour traffic briefing."""
    if not _is_editor_authorized(message.from_user.id if message.from_user else None):
        await message.reply("⛔ У вас нет прав редактора для запуска этой команды.")
        return

    from src.services.evening_digest import EveningDigestService

    await message.reply("🚦 Анализирую вечерний час пик, мосты и выезды из города через ИИ...")
    service = EveningDigestService(bot=bot)
    post_id = await service.create_and_send_evening_traffic()
    if post_id:
        await message.reply(f"✅ Вечерняя сводка пробок #{post_id} сформирована и отправлена на согласование выше!")
    else:
        await message.reply("❌ Ошибка при генерации вечерней сводки пробок. См. логи.")


@router.message(Command("evening_digest", "retro", ignore_case=True, ignore_mention=True))
async def handle_manual_evening_digest(message: Message, bot: Bot) -> None:
    """Manually trigger evening retrospective digest generation by editorial staff."""
    if not _is_editor_authorized(message.from_user.id if message.from_user else None):
        await message.reply("⛔ У вас нет прав редактора для запуска этой команды.")
        return

    from src.services.evening_digest import EveningDigestService

    await message.reply("🌙 Собираю события дня и генерирую вечернюю итоговую сводку через ИИ...")
    service = EveningDigestService(bot=bot)
    post_id = await service.create_and_send_evening_retrospective()
    if post_id:
        await message.reply(f"✅ Вечерний дайджест #{post_id} сформирован и отправлен на согласование выше!")
    else:
        await message.reply("❌ Ошибка при генерации вечернего дайджеста. См. логи.")


@router.message(Command("fuel", "fuel_digest", "gas", ignore_case=True, ignore_mention=True))
async def handle_manual_fuel_digest(message: Message, bot: Bot) -> None:
    """Manually trigger 'Топливная неделя' fuel price review generation."""
    if not _is_editor_authorized(message.from_user.id if message.from_user else None):
        await message.reply("⛔ У вас нет прав редактора для запуска этой команды.")
        return

    from src.services.fuel_digest import FuelDigestService

    custom_context = ""
    if message.text:
        parts = message.text.strip().split(maxsplit=1)
        if len(parts) > 1:
            custom_context = parts[1].strip()

    await message.reply("⛽ Анализирую динамику цен на АЗС Иркутской области (Роснефть, КрайсНефть, БРК, ОМНИ)...")
    service = FuelDigestService(bot=bot)
    post_id = await service.create_and_send_digest(custom_context=custom_context)
    if post_id:
        await message.reply(f"✅ Сводка «Топливная неделя» #{post_id} создана и отправлена на согласование выше!")
    else:
        await message.reply("❌ Ошибка при формировании обзора цен на бензин. См. логи.")


@router.message(Command("weekly", "weekly_digest", ignore_case=True, ignore_mention=True))
async def handle_manual_weekly_digest(message: Message, bot: Bot) -> None:
    """Manually trigger Sunday weekly automotive news digest."""
    if not _is_editor_authorized(message.from_user.id if message.from_user else None):
        await message.reply("⛔ У вас нет прав редактора для запуска этой команды.")
        return

    from src.database.models import Source, SourceType

    await message.reply("📰 Собираю ключевые новости за неделю и формирую воскресный автодайджест через ИИ...")
    week_cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=7)

    async with get_db_session() as session:
        stmt = (
            select(Post.title, Post.cleaned_text)
            .where(Post.moderation_status == ModerationStatus.PUBLISHED)
            .where(Post.published_at >= week_cutoff)
            .order_by(Post.published_at.desc())
            .limit(25)
        )
        rows = (await session.execute(stmt)).all()

    topics: List[str] = []
    for title_val, cleaned_val in rows:
        item_title = title_val or (cleaned_val.split("\n")[0] if cleaned_val else "")
        if item_title:
            topics.append(f"• {item_title.strip()[:140]}")
    weekly_context = "\n".join(topics)

    ai_rewriter = get_ai_rewriter()
    digest_text = await ai_rewriter.generate_weekly_digest(weekly_context=weekly_context)

    async with get_db_session() as session:
        src_identifier = "weekly_digest"
        src_row = (await session.execute(select(Source).where(Source.identifier == src_identifier))).scalar_one_or_none()
        if not src_row:
            src_row = Source(
                name="Воскресный автодайджест «На колёсах»",
                identifier=src_identifier,
                source_type=SourceType.TELEGRAM_CHANNEL,
            )
            session.add(src_row)
            await session.flush()

        new_post = Post(
            source_id=src_row.id,
            source_url="",
            raw_text=digest_text,
            title="📰 Главное за неделю | На колёсах: Иркутская область",
            cleaned_text=digest_text,
            moderation_status=ModerationStatus.PENDING,
            extra_data={
                "is_weekly_digest": True,
                "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            },
        )
        session.add(new_post)
        await session.commit()
        post_id = new_post.id

    review_msg_id = await send_editorial_card(bot=bot, post_id=post_id)
    if review_msg_id:
        await message.reply(f"✅ Воскресный дайджест #{post_id} сформирован и отправлен на согласование выше!")
    else:
        await message.reply("❌ Ошибка при доставке воскресного дайджеста в редакцию. См. логи.")


@router.message(Command("help", "commands", ignore_case=True, ignore_mention=True))
async def handle_editorial_help(message: Message, bot: Bot) -> None:
    """Display available editorial commands in staff chat."""
    help_text = (
        "🛠 <b>КОМАНДЫ РЕДАКЦИИ «НА КОЛЁСАХ | ИРКУТСКАЯ ОБЛАСТЬ»</b>\n\n"
        "🚦 <b>Рубрика «Пробки и заторы»:</b>\n"
        "• <code>/traffic_morning</code> (или <code>/traffic</code>) — утренняя сводка пробок (07:30)\n"
        "• <code>/traffic_midday</code> — обеденный разъезд и центр (13:00)\n"
        "• <code>/traffic_evening</code> — вечерний час пик и заторы (17:40)\n"
        "• <code>/evening_digest</code> — вечерние итоги дня (21:00)\n\n"
        "⛽ <b>Регулярные дайджесты:</b>\n"
        "• <code>/fuel</code> — «Топливная неделя» (мониторинг цен на бензин)\n"
        "• <code>/weekly</code> — воскресный автодайджест недели\n\n"
        "📥 <b>Мониторинг каналов:</b>\n"
        "• <code>/check_now</code> — немедленный опрос подключенных каналов (admirk, tachki, auto_manya, carsnosleep, AvtoPulse_news и др.)\n"
        "• <code>/rejected</code> (или <code>/rejected 15</code>) — показать новости, отклонённые фильтром, с причиной\n"
        "• <code>/stats</code> — статистика работы редакции и постов за сегодня\n\n"
        "📡 <b>Публикация в канал MAX:</b>\n"
        "• Каждый одобренный, отложенный и авто-опубликованный пост автоматически выходит в Telegram и в MAX\n"
        "• <code>/max_status</code> — проверить подключение бота к каналу MAX\n\n"
        "📮 <b>Предложка от водителей:</b>\n"
        "Жалобы автомобилистов (гололед, ямы, не убран снег, светофоры) поступают автоматически в виде карточек «НАРОДНЫЙ КОНТРОЛЬ»."
    )
    await _send_safe_message(bot=bot, chat_id=message.chat.id, text=help_text)


@router.message(Command("max_status", "max", "max_test", ignore_case=True, ignore_mention=True))
async def handle_max_status(message: Message, bot: Bot) -> None:
    """Check MAX Bot API configuration and live connection status from the Editorial Group."""
    if not _is_editor_authorized(message.from_user.id if message.from_user else None):
        await message.reply("⛔ У вас нет прав редактора для проверки MAX.")
        return

    from src.services.max_publisher import get_max_publisher_service

    max_pub = get_max_publisher_service(settings=settings)
    token_state = "✅ задан" if max_pub.token else "❌ не задан"
    channel_state = f"<code>{html.escape(max_pub.channel_id)}</code>" if max_pub.channel_id else "❌ не задан"
    link_val = (getattr(settings, "MAX_CHANNEL_LINK", "") or "").strip()
    link_state = html.escape(link_val) if link_val else "не задана (будет текстовый футер)"
    auto_state = (
        "✅ включён (автодайджесты и отложенные посты дублируются в MAX)"
        if getattr(settings, "MAX_AUTO_CROSSPOST", False)
        else "выкл (только вручную по кнопкам в Редакции)"
    )

    lines = [
        "📡 <b>СТАТУС ПОДКЛЮЧЕНИЯ К КАНАЛУ MAX</b>",
        "━━━━━━━━━━━━━━━━━━━",
        f"• <b>API:</b> <code>{html.escape(max_pub.base_url)}</code>",
        f"• <b>MAX_BOT_TOKEN:</b> {token_state}",
        f"• <b>MAX_CHANNEL_ID:</b> {channel_state}",
        f"• <b>MAX_CHANNEL_LINK:</b> {link_state}",
        f"• <b>Автодублирование (MAX_AUTO_CROSSPOST):</b> {auto_state}",
    ]

    if max_pub.token:
        me_data, me_err = await max_pub.get_me()
        if me_data:
            bot_name = html.escape(str(me_data.get("name") or me_data.get("first_name") or "MAX Bot"))
            bot_uname = me_data.get("username")
            uname_str = f" (@{html.escape(str(bot_uname))})" if bot_uname else ""
            lines.append(f"• <b>Бот MAX (/me):</b> 🟢 {bot_name}{uname_str}")
        else:
            lines.append(f"• <b>Бот MAX (/me):</b> 🔴 {html.escape(str(me_err))}")

    if max_pub.is_configured:
        chat_data, chat_err = await max_pub.get_chat_info()
        if chat_data:
            chat_title = html.escape(str(chat_data.get("title") or max_pub.channel_id))
            lines.append(f"• <b>Канал MAX:</b> 🟢 {chat_title}")
        else:
            lines.append(f"• <b>Канал MAX:</b> ⚠️ {html.escape(str(chat_err))}")
    else:
        lines.append(
            "\n💡 <i>Для активации заполните <code>MAX_BOT_TOKEN</code>, <code>MAX_CHANNEL_ID</code> "
            "и <code>MAX_CHANNEL_LINK</code> в файле <code>.env</code> и перезапустите бота.</i>"
        )

    await _send_safe_message(bot=bot, chat_id=message.chat.id, text="\n".join(lines))


def _build_rejected_report_chunks(
    items: List[Tuple[Post, Optional[str], Optional[str]]],
    period_label: str,
    max_chunk_chars: int = 3600,
) -> List[str]:
    """Format filter-rejected posts with rejection explanations into Telegram-safe HTML chunks."""
    header = (
        f"🛡 <b>НОВОСТИ, ОТКЛОНЁННЫЕ ФИЛЬТРОМ ({html.escape(period_label)})</b>\n"
        f"Показано материалов: <b>{len(items)}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━"
    )
    chunks: List[str] = []
    current = header

    for idx, (post, src_identifier, src_name) in enumerate(items, start=1):
        extra = post.extra_data or {}
        reason_raw = str(extra.get("rejection_reason") or "Отклонено фильтром (без пояснения)")
        is_ai = "ai_metadata" in extra or reason_raw.startswith("Сбой нейросети")
        filter_badge = "🤖 AI-фильтр" if is_ai else "🛡 Стоп-фильтр"

        time_str = (
            post.created_at.astimezone(settings.tz).strftime("%d.%m %H:%M")
            if getattr(post, "created_at", None)
            else "—"
        )
        if src_identifier and not src_identifier.startswith(("chat_", "http")):
            src_label = f"@{src_identifier}"
        else:
            src_label = src_name or src_identifier or "Источник"

        link_part = ""
        if post.source_url and str(post.source_url).startswith("http"):
            link_part = f' | <a href="{html.escape(str(post.source_url), quote=True)}">Открыть</a>'

        raw_compact = re.sub(r"\s+", " ", (post.raw_text or "")).strip()
        if len(raw_compact) > 180:
            raw_compact = raw_compact[:177].rstrip() + "..."
        snippet = html.escape(raw_compact or "[Без текста]")
        reason = html.escape(reason_raw)

        block = (
            f"\n\n<b>{idx}. #{post.id}</b> · <code>{time_str}</code> · {html.escape(src_label)}{link_part}\n"
            f"📝 <i>{snippet}</i>\n"
            f"🚫 <b>{filter_badge}:</b> {reason}"
        )

        if len(current) + len(block) > max_chunk_chars and current != header:
            chunks.append(current)
            current = f"🛡 <b>ОТКЛОНЁННЫЕ ФИЛЬТРОМ (продолжение)</b>{block}"
        else:
            current += block

    chunks.append(current)
    return chunks


@router.message(Command("rejected", "filtered", "rejected_news", ignore_case=True, ignore_mention=True))
async def handle_rejected_news(message: Message, bot: Bot) -> None:
    """Send recent filter-rejected news items with detailed rejection reasons to the editorial chat."""
    if not _is_editor_authorized(message.from_user.id if message.from_user else None):
        await message.reply("⛔ У вас нет прав редактора для просмотра отклонённых новостей.")
        return

    limit = 10
    if message.text:
        parts = message.text.strip().split(maxsplit=1)
        if len(parts) > 1 and parts[1].strip().isdigit():
            limit = max(1, min(25, int(parts[1].strip())))

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    cutoff_24h = now_utc - datetime.timedelta(hours=24)
    cutoff_7d = now_utc - datetime.timedelta(days=7)

    async def _fetch_rejected(cutoff: datetime.datetime) -> List[Tuple[Post, Optional[str], Optional[str]]]:
        async with get_db_session() as session:
            stmt = (
                select(Post, Source.identifier, Source.name)
                .outerjoin(Source, Post.source_id == Source.id)
                .where(Post.moderation_status == ModerationStatus.REJECTED)
                .where(Post.review_message_id.is_(None))
                .where(Post.created_at >= cutoff)
                .order_by(Post.created_at.desc())
                .limit(limit * 3)
            )
            rows = (await session.execute(stmt)).all()
        filtered: List[Tuple[Post, Optional[str], Optional[str]]] = []
        for post, src_id, src_name in rows:
            extra = post.extra_data or {}
            if extra.get("rejection_reason"):
                filtered.append((post, src_id, src_name))
                if len(filtered) >= limit:
                    break
        return filtered

    items = await _fetch_rejected(cutoff_24h)
    period_label = "за последние 24 часа"
    if not items:
        items = await _fetch_rejected(cutoff_7d)
        period_label = "за последние 7 дней"

    if not items:
        await _send_safe_message(
            bot=bot,
            chat_id=message.chat.id,
            text="ℹ️ Отклонённых фильтром новостей за последние 7 дней не найдено.",
        )
        return

    chunks = _build_rejected_report_chunks(items=items, period_label=period_label)
    for chunk in chunks:
        await _send_safe_message(bot=bot, chat_id=message.chat.id, text=chunk)


@router.message(Command("check_now", "poll_now", "check", ignore_case=True, ignore_mention=True))
async def handle_manual_channel_check(message: Message, bot: Bot) -> None:
    """Manually trigger immediate channel poll and news pack delivery."""
    if not _is_editor_authorized(message.from_user.id if message.from_user else None):
        await message.reply("⛔ У вас нет прав редактора для запуска этой команды.")
        return

    from src.services.listener import get_ingestion_service

    status_msg = await message.reply("🔍 Опрашиваю подключенные каналы (admirk, tachki, auto_manya, carsnosleep, AvtoPulse_news, irkdtp, dtp38rus)...")
    service = get_ingestion_service()
    if not service:
        await status_msg.edit_text("❌ Служба сбора каналов еще не готова. Попробуйте через несколько секунд.")
        return

    try:
        count = await service.poll_and_dispatch_news_pack()
        if count and count > 0:
            await status_msg.edit_text(f"✅ Проверка завершена! Найдено и сформировано постов: {count}. Карточки отправлены выше.")
        else:
            await status_msg.edit_text(
                "ℹ️ Проверка завершена: новых постов в каналах-источниках не обнаружено.\n\n"
                "💡 Чтобы проверить работу прямо сейчас, опубликуйте тестовое сообщение в подключенный канал и повторите /check_now."
            )
    except Exception as exc:
        logger.error(f"Error during manual check: {exc}")
        await status_msg.edit_text(f"❌ Ошибка при проверке каналов: {exc}")


@router.message(Command("owner_report", ignore_case=True, ignore_mention=True))
async def cmd_owner_report_editorial(message: Message, bot: Bot) -> None:
    """Trigger weekly channel report from Editorial group; deliver privately to OWNER_CHAT_ID DM."""
    owner_id = getattr(settings, "OWNER_CHAT_ID", None)
    if not owner_id:
        await message.reply("OWNER_CHAT_ID не задан в .env — некому отправить личный отчёт.")
        return
    status_msg = await message.reply("⏳ Обновляю статистику за 7 дней и отправляю вам в личку...")
    from src.services.analytics_report import AnalyticsReportService
    from src.services.listener import get_ingestion_service
    ing = get_ingestion_service()
    svc = AnalyticsReportService(
        bot=bot,
        telethon_client_getter=(lambda: ing.client) if ing else None,
        settings=settings,
    )
    try:
        await svc.collect_recent_metrics(lookback_days=8)
    except Exception as exc:
        logger.warning(f"On-demand metrics refresh warning: {exc}")
    ok = await svc.send_weekly_report_to_owner(target_chat_id=int(owner_id), period_days=7)
    try:
        if ok:
            await status_msg.edit_text("📊 Готово! Отчёт за 7 дней отправлен вам в личку.")
        else:
            await status_msg.edit_text("⚠️ Не удалось отправить отчёт в личку (проверьте, что вы запускали бота командой /start).")
    except Exception as exc:
        logger.debug(f"Could not update owner_report status message: {exc}")
