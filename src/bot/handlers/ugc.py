"""Subscriber User-Generated Content (UGC) and Road Complaint Bot handlers.

Allows channel followers to submit road complaints (potholes, ice, unplowed snow, traffic light issues)
and traffic incidents via an interactive menu or direct photo/video messages.
Includes automatic album grouping, spam filtering, deduplication, and editorial routing.
"""

from __future__ import annotations

import asyncio
import datetime
import html
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Set
import uuid
from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from loguru import logger
from sqlalchemy import select

from src.bot.formatting import safe_telegram_text
from src.bot.handlers.editorial import send_editorial_card
from src.bot.handlers.fsm import ComplaintState
from src.config import Settings, get_settings
from src.database.models import MediaItem, MediaType, ModerationStatus, Post, Source, SourceType
from src.database.session import get_db_session
from src.services.ai_rewriter import AIRewriterService, get_ai_rewriter
from src.services.content_filter import ContentFilter
from src.services.deduplication import (
    DeduplicationService,
    compute_image_signature_async,
    compute_text_fingerprint,
    compute_video_signature_async,
    get_deduplication_service,
)
from src.services.watermark import WatermarkService, get_watermark_service

router = Router(name="ugc_router")
settings: Settings = get_settings()

ai_rewriter: AIRewriterService = get_ai_rewriter()
deduplicator: DeduplicationService = get_deduplication_service()
watermark_service: WatermarkService = get_watermark_service()

media_dir: Path = Path(settings.MEDIA_DIR)
media_dir.mkdir(parents=True, exist_ok=True)

# Album buffering for user submissions
_user_album_buffer: Dict[str, List[Message]] = {}
_user_album_timers: Dict[str, asyncio.TimerHandle] = {}
_background_tasks: Set[asyncio.Task] = set()

COMPLAINT_CATEGORIES: Dict[str, Dict[str, str]] = {
    "snow": {
        "title": "❄️ Гололёд / Не убран снег",
        "tag": "#Гололед38 #УборкаСнега",
        "keywords": ["гололед", "наледь", "снег", "не убран", "сугроб", "колея", "накат", "скользко", "гололедица"],
    },
    "pothole": {
        "title": "🕳 Яма / Дефект дороги / Люк",
        "tag": "#ЯмыИркутск #РемонтДорог",
        "keywords": ["яма", "люк", "провал", "асфальт", "колдобина", "ямы", "выбоина", "колея"],
    },
    "traffic_light": {
        "title": "🚦 Светофор / Знак / Разметка",
        "tag": "#Светофор38 #Безопасность",
        "keywords": ["светофор", "знак", "разметка", "зебра", "не работает светофор", "погас светофор"],
    },
    "transport": {
        "title": "🚌 Общественный транспорт",
        "tag": "#Транспорт38 #Автобус38",
        "keywords": ["автобус", "маршрутка", "трамвай", "троллейбус", "остановка", "транспорт"],
    },
    "accident": {
        "title": "🚨 ДТП / Авария / Перекрытие",
        "tag": "#ДТП38 #Инцидент38",
        "keywords": ["дтп", "авария", "столкнулись", "перевернулся", "сбил", "притерлись", "лобовое"],
    },
    "auto_news": {
        "title": "🚗 Автоновости / Видео с рега",
        "tag": "#Автоновости38 #Регистратор38",
        "keywords": ["видео", "регистратор", "курьез", "авто", "новинка", "машина", "прикол", "курьёз", "рег"],
    },
    "other": {
        "title": "📢 Предложить новость / Другое",
        "tag": "#НародныйКонтроль #Дороги38",
        "keywords": [],
    },
}


def get_complaint_menu_keyboard() -> InlineKeyboardMarkup:
    """Build interactive complaint and news category picker."""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="❄️ Гололёд / Снег", callback_data="ugc:cat:snow"),
        InlineKeyboardButton(text="🕳 Яма / Люк", callback_data="ugc:cat:pothole"),
    )
    builder.row(
        InlineKeyboardButton(text="🚦 Светофор / Знак", callback_data="ugc:cat:traffic_light"),
        InlineKeyboardButton(text="🚌 Общественный транспорт", callback_data="ugc:cat:transport"),
    )
    builder.row(
        InlineKeyboardButton(text="🚨 ДТП / Перекрытие", callback_data="ugc:cat:accident"),
        InlineKeyboardButton(text="🚗 Автоновости / Видео", callback_data="ugc:cat:auto_news"),
    )
    builder.row(
        InlineKeyboardButton(text="📢 Предложить новость / Другое", callback_data="ugc:cat:other"),
    )
    return builder.as_markup()


def detect_category_by_text(text: str) -> str:
    """Auto-detect complaint category from user text keywords."""
    clean = (text or "").lower()
    for cat_key, info in COMPLAINT_CATEGORIES.items():
        if cat_key == "other":
            continue
        for kw in info["keywords"]:
            if kw in clean:
                return cat_key
    return "other"


@router.message(CommandStart(), F.chat.type == "private")
async def handle_ugc_start(message: Message, state: FSMContext) -> None:
    """Welcome subscriber and guide them on how to submit road news, complaints, and dashcam videos."""
    await state.clear()
    channel_name = html.escape(settings.CHANNEL_NAME or "На колёсах | Иркутская область")
    welcome_text = (
        f"👋 <b>Добро пожаловать в бот-предложку канала «{channel_name}»!</b>\n\n"
        f"Здесь вы можете предложить новость, поделиться видео с регистратора или направить обращение:\n"
        f"• 🚨 <b>ДТП, пробки, дорожные работы</b> и перекрытия\n"
        f"• ❄️ <b>Гололёд, неубранный снег</b> и опасная колея\n"
        f"• 🕳 <b>Ямы на дорогах</b>, открытые люки, дефекты полотна\n"
        f"• 🚦 <b>Неработающие светофоры</b>, сбитые знаки\n"
        f"• 🚌 <b>Проблемы с автобусами</b> и маршрутками\n"
        f"• 🚗 <b>Интересные автоновости</b>, дорожные курьёзы и видео с регистратора\n\n"
        f"👇 <b>Выберите тему кнопкой ниже</b> или просто <b>пришлите фото/видео с описанием и адресом!</b>"
    )
    safe_text = safe_telegram_text(welcome_text, max_length=4000)
    await message.answer(safe_text, reply_markup=get_complaint_menu_keyboard(), parse_mode="HTML")


@router.message(Command("help"), F.chat.type == "private")
async def handle_ugc_help(message: Message, state: FSMContext) -> None:
    """Explain how subscribers can submit road news or complaints."""
    channel_name = html.escape(settings.CHANNEL_NAME or "На колёсах | Иркутская область")
    help_text = (
        f"ℹ️ <b>Как предложить новость в канал «{channel_name}»</b>\n\n"
        f"1. Нажмите /start и выберите категорию кнопкой (ДТП, яма, гололёд, автоновости и др.).\n"
        f"2. Прикрепите фото или видео с места событий (по возможности).\n"
        f"3. Укажите точный адрес (улица, перекрёсток, ориентир или километр тракта).\n"
        f"4. Опишите своими словами, что произошло.\n\n"
        f"Ваше сообщение поступит редакторам канала на проверку и публикацию!\n"
        f"Если хотите сбросить ввод — отправьте /cancel."
    )
    await message.answer(help_text, reply_markup=get_complaint_menu_keyboard(), parse_mode="HTML")


@router.message(Command("cancel"), F.chat.type == "private")
async def handle_ugc_cancel(message: Message, state: FSMContext) -> None:
    """Cancel any active input state and return user to main menu."""
    await state.clear()
    channel_name = html.escape(settings.CHANNEL_NAME or "На колёсах | Иркутская область")
    await message.answer(
        f"❌ Ввод отменён. Вы в главном меню бота канала «{channel_name}».\n\n"
        f"Выберите тему, чтобы предложить новость или обращение:",
        reply_markup=get_complaint_menu_keyboard(),
        parse_mode="HTML",
    )


@router.message(F.chat.type == "private", F.text.startswith("/"))
async def handle_unknown_command_in_private(message: Message) -> None:
    """Block any staff, admin, or unrecognized commands in private bot chat."""
    channel_name = html.escape(settings.CHANNEL_NAME or "На колёсах | Иркутская область")
    await message.reply(
        f"🔒 <b>Служебные команды в этом диалоге недоступны.</b>\n\n"
        f"Бот работает исключительно как <b>предложка новостей</b> для канала «{channel_name}».\n"
        f"Здесь нет команд редактирования или публикации.\n\n"
        f"• Чтобы отправить новость или жалобу, нажмите /start\n"
        f"• Справка: /help",
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("ugc:cat:"), F.message.chat.type == "private")
async def handle_category_choice(callback: CallbackQuery, state: FSMContext) -> None:
    """Store chosen category and guide user to send media and location."""
    parts = (callback.data or "").split(":")
    cat_code = parts[2] if len(parts) > 2 else "other"
    cat_info = COMPLAINT_CATEGORIES.get(cat_code, COMPLAINT_CATEGORIES["other"])
    cat_title = cat_info["title"]

    await state.set_state(ComplaintState.waiting_for_details)
    await state.update_data(chosen_category=cat_code, category_title=cat_title)

    instructions = (
        f"🏷 Выбрана категория: <b>{cat_title}</b>\n\n"
        f"📸 <b>Что нужно отправить:</b>\n"
        f"1. Фотографию или видео (по возможности)\n"
        f"2. Точный адрес или улицу/перекресток (например: <i>ул. Байкальская, 120</i> или <i>плотина ГЭС</i>)\n"
        f"3. Краткое описание проблемы\n\n"
        f"<i>Ждем ваше сообщение (отправьте текст или фото с подписью прямо сейчас):</i>"
    )
    await callback.message.edit_text(instructions, parse_mode="HTML")
    await callback.answer()


@router.message(F.chat.type == "private")
async def handle_ugc_message(message: Message, bot: Bot, state: FSMContext) -> None:
    """Capture subscriber submissions (single or album) with FSM or direct mode."""
    mg_id = message.media_group_id
    fsm_data = await state.get_data()
    category_code = fsm_data.get("chosen_category")

    if mg_id:
        if mg_id not in _user_album_buffer:
            _user_album_buffer[mg_id] = []
        _user_album_buffer[mg_id].append(message)

        if mg_id in _user_album_timers:
            _user_album_timers[mg_id].cancel()

        def _schedule_flush(gid: str = mg_id) -> None:
            task = asyncio.create_task(_flush_user_album(gid, bot, category_code, state))
            _background_tasks.add(task)
            task.add_done_callback(_background_tasks.discard)

        loop = asyncio.get_running_loop()
        _user_album_timers[mg_id] = loop.call_later(2.0, _schedule_flush)
    else:
        await _process_user_submission([message], bot, category_code, state)


async def _flush_user_album(media_group_id: str, bot: Bot, category_code: Optional[str], state: FSMContext) -> None:
    try:
        messages = _user_album_buffer.pop(media_group_id, [])
        _user_album_timers.pop(media_group_id, None)
        if messages:
            await _process_user_submission(messages, bot, category_code, state)
    except Exception as exc:
        logger.error(f"Error processing flushed user album {media_group_id}: {exc}")


async def _process_user_submission(
    messages: List[Message],
    bot: Bot,
    category_code: Optional[str] = None,
    state: Optional[FSMContext] = None,
) -> None:
    """Process UGC submission: filter -> watermark -> deduplicate -> format complaint -> staff card."""
    if not messages:
        return

    primary_msg = messages[0]
    user = primary_msg.from_user
    if not user:
        return

    # Aggregate text
    raw_text = ""
    for msg in messages:
        t = msg.text or msg.caption
        if t:
            raw_text += ("\n" if raw_text else "") + t.strip()

    # Determine category
    final_cat_code = category_code or detect_category_by_text(raw_text)
    cat_info = COMPLAINT_CATEGORIES.get(final_cat_code, COMPLAINT_CATEGORIES["other"])
    cat_title = cat_info["title"]
    cat_tag = cat_info["tag"]

    # Download media files & compute hashes/signatures on original unwatermarked media
    downloaded_media: List[Dict[str, Any]] = []
    media_hashes: List[str] = []
    media_signatures: List[Dict[str, Any]] = []

    for idx, msg in enumerate(messages):
        target_file_id: Optional[str] = None
        media_type = MediaType.PHOTO
        ext = ".jpg"

        if msg.photo:
            target_file_id = msg.photo[-1].file_id
            media_type = MediaType.PHOTO
            ext = ".jpg"
        elif msg.video:
            target_file_id = msg.video.file_id
            media_type = MediaType.VIDEO
            ext = ".mp4"
        elif msg.document and getattr(msg.document, "mime_type", None) and "video" in msg.document.mime_type:
            target_file_id = msg.document.file_id
            media_type = MediaType.VIDEO
            ext = ".mp4"

        if target_file_id:
            filename = f"ugc_{uuid.uuid4().hex}{ext}"
            file_path = media_dir / filename
            try:
                file_obj = await bot.get_file(target_file_id)
                if file_obj.file_path:
                    await bot.download_file(file_obj.file_path, destination=file_path)

                    phash: Optional[str] = None
                    if media_type == MediaType.PHOTO and file_path.is_file():
                        sig = await compute_image_signature_async(str(file_path))
                        if sig:
                            phash = sig.get("dhash")
                            media_signatures.append(sig)
                            if phash:
                                media_hashes.append(phash)
                    elif media_type == MediaType.VIDEO and file_path.is_file():
                        sig = await compute_video_signature_async(str(file_path))
                        if sig:
                            phash = sig.get("primary_hash")
                            media_signatures.append(sig)
                            if phash:
                                media_hashes.append(phash)

                    downloaded_media.append({
                        "file_path": str(file_path),
                        "media_type": media_type,
                        "perceptual_hash": phash,
                        "order_index": idx,
                        "file_size": file_path.stat().st_size if file_path.exists() else 0,
                    })
            except Exception as dl_err:
                logger.error(f"UGC: Failed to download media from user {user.id}: {dl_err}")

    def _cleanup_ugc_files() -> None:
        for item in downloaded_media:
            try:
                Path(item["file_path"]).unlink(missing_ok=True)
            except Exception:
                pass

    if not raw_text and not downloaded_media:
        await primary_msg.reply(
            "Пожалуйста, отправьте фото/видео или текстовое описание ситуации на дороге.",
            reply_markup=get_complaint_menu_keyboard(),
        )
        return

    # Level 1 Anti-Spam / Filter
    if settings.FILTER_ADS_ENABLED:
        require_auto_topic = (not bool(downloaded_media)) and (category_code is None)
        is_clean, filter_reason = ContentFilter.check_is_clean(
            text=raw_text,
            has_media=bool(downloaded_media),
            min_length_no_media=settings.FILTER_MIN_TEXT_LENGTH,
            require_auto_topic=require_auto_topic,
        )
        if not is_clean:
            _cleanup_ugc_files()
            logger.info(f"UGC submission from user {user.id} rejected: {filter_reason}")
            await primary_msg.reply(
                "Спасибо за обращение. Сообщение отклонено фильтром (содержит рекламу, спам или не относится к дорожной ситуации)."
            )
            return

    # Deduplication check BEFORE AI rewrite & watermarking (short DB session 1)
    async with get_db_session() as session:
        is_dup, dup_id, score, dup_reason = await deduplicator.find_duplicate(
            session=session,
            raw_text=raw_text,
            media_hashes=media_hashes,
            media_signatures=media_signatures,
        )

    if is_dup:
        _cleanup_ugc_files()
        logger.info(f"UGC submission from user {user.id} is duplicate of #{dup_id} ({dup_reason})")
        await primary_msg.reply(
            "✅ <b>Спасибо!</b> Сообщение об этом участке или инциденте уже поступило и находится на проверке редакции."
        )
        return

    # AI rewrite & media watermarking run outside DB transactions
    ai_data: Dict[str, Any] = {}
    cleaned_text: Optional[str] = None
    title: Optional[str] = None
    suggested_poll: Optional[Dict[str, Any]] = None

    if raw_text:
        photo_cnt = sum(1 for item in downloaded_media if item.get("media_type") == MediaType.PHOTO)
        video_cnt = sum(1 for item in downloaded_media if item.get("media_type") == MediaType.VIDEO)
        media_parts = []
        if photo_cnt:
            media_parts.append(f"фото ({photo_cnt} шт.)")
        if video_cnt:
            media_parts.append(f"видео ({video_cnt} шт.)")
        media_summary = ", ".join(media_parts) if media_parts else "без медиа"
        ai_data = await ai_rewriter.rewrite_post(
            raw_text,
            media_summary=media_summary,
            source_name="Очевидец (Народный контроль)",
            original_created_at=datetime.datetime.now(datetime.timezone.utc),
        )
        if ai_data.get("is_rejected"):
            _cleanup_ugc_files()
            await primary_msg.reply(
                "Спасибо за сообщение. К сожалению, оно не подходит для публикации в дорожном канале."
            )
            return
        cleaned_text = ai_data.get("cleaned_text")
        title = ai_data.get("title")
        suggested_poll = ai_data.get("suggested_poll")

    # Apply watermarks ONLY after passing filter, dedup, and AI check
    for item in downloaded_media:
        fpath = Path(item["file_path"])
        if not fpath.is_file():
            continue
        if item["media_type"] == MediaType.PHOTO:
            await watermark_service.apply_watermark_to_image(str(fpath))
        elif item["media_type"] == MediaType.VIDEO:
            await watermark_service.apply_watermark_to_video(str(fpath))
        item["file_size"] = fpath.stat().st_size if fpath.exists() else item["file_size"]

    # Format as complaint if it's a citizen complaint
    if not title:
        title = f"{cat_title.split()[0]} {cat_title.split()[1] if len(cat_title.split()) > 1 else 'Жалоба'}: сообщение очевидца"

    if not cleaned_text:
        safe_title = html.escape(title)
        safe_raw = html.escape(raw_text)
        cleaned_text = (
            f"<b>{safe_title}</b>\n\n"
            f"📍 <b>Локация:</b> Иркутск / область\n"
            f"⚠️ <b>Проблема:</b> {safe_raw}\n\n"
            f"#НародныйКонтроль #НаКолёсах38 #ИркутскаяОбласть {cat_tag}"
        )

    # Short DB session 2 to persist Source, Post, and MediaItem records
    source_identifier = f"ugc_{user.id}"
    source_name = f"Водитель @{user.username}" if user.username else f"Водитель {user.full_name}"

    async with get_db_session() as session:
        stmt = select(Source).where(Source.identifier == source_identifier)
        source_row = (await session.execute(stmt)).scalar_one_or_none()
        if not source_row:
            source_row = Source(
                name=source_name,
                identifier=source_identifier,
                source_type=SourceType.TELEGRAM_GROUP,
            )
            session.add(source_row)
            await session.flush()

        new_post = Post(
            source_id=source_row.id,
            source_url=f"tg://user?id={user.id}",
            raw_text=raw_text or f"[{cat_title} - фото/видео без описания]",
            title=title,
            cleaned_text=cleaned_text,
            moderation_status=ModerationStatus.PENDING,
            text_fingerprint=compute_text_fingerprint(raw_text),
            extra_data={
                "is_ugc": True,
                "is_complaint": True,
                "complaint_category": final_cat_code,
                "category_title": cat_title,
                "media_signatures": media_signatures,
                "ugc_author": {
                    "id": user.id,
                    "username": user.username,
                    "full_name": user.full_name,
                    "is_complaint": True,
                    "category_title": cat_title,
                },
                "ai_metadata": ai_data,
                "poll_data": suggested_poll,
                "include_poll": bool(suggested_poll),
            },
        )
        session.add(new_post)
        await session.flush()

        for item in downloaded_media:
            media_rec = MediaItem(
                post_id=new_post.id,
                media_type=item["media_type"],
                file_path=item["file_path"],
                perceptual_hash=item["perceptual_hash"],
                order_index=item["order_index"],
                file_size=item["file_size"],
            )
            session.add(media_rec)

        await session.commit()
        post_id = new_post.id

    if state:
        await state.clear()

    logger.info(f"UGC complaint #{post_id} created from user {user.id} (@{user.username}). Sending to editorial review...")

    # Notify subscriber
    channel_name = html.escape(str(settings.CHANNEL_NAME or settings.PUBLIC_CHANNEL_ID))
    reply_notification = (
        f"✅ <b>Ваша жалоба принята в обработку!</b>\n\n"
        f"🏷 <b>Категория:</b> {cat_title}\n\n"
        f"Редакция канала «{channel_name}» проверит информацию и подготовит публикацию, "
        f"чтобы привлечь внимание ответственных дорожных и коммунальных служб города.\n\n"
        f"Спасибо за ваш вклад в безопасность на дорогах!"
    )
    safe_reply = safe_telegram_text(reply_notification, max_length=4000)
    await primary_msg.reply(safe_reply, parse_mode="HTML")

    # Send card to Staff Group
    try:
        await send_editorial_card(bot=bot, post_id=post_id)
    except Exception as card_err:
        logger.error(f"Failed to deliver UGC card #{post_id} to staff chat: {card_err}")
