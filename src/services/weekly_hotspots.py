"""Weekly autonomous rubric: «Топ-5 аварийных мест недели в Иркутске».

Counts real road/accident post mentions from PostgreSQL over the last 7 days
across canonical Irkutsk bridges, highways, streets, and districts, renders a
branded infographic card, and auto-publishes it to the public channel.
"""

from __future__ import annotations

import asyncio
import datetime
import re
import uuid
from collections import Counter
from pathlib import Path
from typing import List, Optional, Tuple

from aiogram import Bot
from loguru import logger
from sqlalchemy import select

from src.config import Settings, get_settings
from src.database.models import MediaItem, MediaType, ModerationStatus, Post, Source, SourceType
from src.database.session import get_db_session
from src.services.infographic_card import render_hotspots_card
from src.utils.schedule_window import (
    is_post_delivered,
    is_within_daily_window,
    retry_cooldown_minutes,
)

# Canonical Irkutsk Oblast location patterns (label -> regex)
IRKUTSK_HOTSPOT_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("Байкальский тракт", re.compile(r"байкальск\w+\s+тракт", re.IGNORECASE)),
    ("Култукский тракт", re.compile(r"култукск\w+\s+тракт|серпантин\w*\s+култук", re.IGNORECASE)),
    ("Качугский тракт", re.compile(r"качугск\w+\s+тракт", re.IGNORECASE)),
    ("Александровский тракт", re.compile(r"александровск\w+\s+тракт", re.IGNORECASE)),
    ("Академический мост", re.compile(r"академическ\w+\s+мост", re.IGNORECASE)),
    ("Глазковский мост", re.compile(r"глазковск\w+\s+мост", re.IGNORECASE)),
    ("Иннокентьевский мост", re.compile(r"иннокентьевск\w+\s+мост", re.IGNORECASE)),
    ("Плотина ГЭС", re.compile(r"плотин[аыеу]\s+(?:иркутск\w+\s+)?гэс", re.IGNORECASE)),
    ("ул. Байкальская", re.compile(r"(?:ул\.|улиц\w+)\s*байкальск|байкальск\w+\s+(?:кольц|перекр)", re.IGNORECASE)),
    ("ул. Лермонтова", re.compile(r"лермонтова", re.IGNORECASE)),
    ("ул. Трактовая", re.compile(r"(?:ул\.|улиц\w+)\s*трактов|на\s+трактовой", re.IGNORECASE)),
    ("ул. Сергеева", re.compile(r"сергеева|джем\s+молл", re.IGNORECASE)),
    ("ул. Розы Люксембург", re.compile(r"роз[ыае]\s+люксембург", re.IGNORECASE)),
    ("ул. Декабрьских Событий", re.compile(r"декабрьск\w+\s+событий", re.IGNORECASE)),
    ("ул. Карла Маркса", re.compile(r"карла\s+маркса", re.IGNORECASE)),
    ("ул. Ленина", re.compile(r"(?:ул\.|улиц\w+)\s*ленина", re.IGNORECASE)),
    ("ул. Ширямова", re.compile(r"ширямова", re.IGNORECASE)),
    ("ул. Старокузьмихинская", re.compile(r"старокузьмихинск", re.IGNORECASE)),
    ("ул. Маяковского", re.compile(r"маяковского", re.IGNORECASE)),
    ("ул. Советская", re.compile(r"(?:ул\.|улиц\w+)\s*советск", re.IGNORECASE)),
    ("ул. Баррикад", re.compile(r"баррикад", re.IGNORECASE)),
    ("Маратовское кольцо", re.compile(r"маратовск\w+\s+(?:кольц|развязк)|кольц\w*\s+марата", re.IGNORECASE)),
    ("Ново-Ленино", re.compile(r"ново[-\s]?ленино", re.IGNORECASE)),
    ("Синюшина Гора", re.compile(r"синюшин\w+\s+гор", re.IGNORECASE)),
    ("мкр. Юбилейный", re.compile(r"юбилейн\w+", re.IGNORECASE)),
    ("Трасса Р-255 «Сибирь»", re.compile(r"р[-\s]?255|федеральн\w+\s+трасс\w+\s+сибир", re.IGNORECASE)),
    ("Трасса Р-258 «Байкал»", re.compile(r"р[-\s]?258|федеральн\w+\s+трасс\w+\s+байкал", re.IGNORECASE)),
    ("Шелехов", re.compile(r"\bшелехов\w*", re.IGNORECASE)),
    ("Ангарск", re.compile(r"\bангарск\w*", re.IGNORECASE)),
    ("Хомутово", re.compile(r"\bхомутово|\bхомутовск", re.IGNORECASE)),
    ("р.п. Маркова", re.compile(r"\bмаркова\b", re.IGNORECASE)),
)

_ROAD_INCIDENT_RE = re.compile(
    r"\bдтп\b|авари|столкн|сбил|наезд|перевернул|кювет|затор|пробк|перекрыт|голол[её]д",
    re.IGNORECASE,
)


def extract_irkutsk_hotspots(
    posts_texts: List[str],
    top_n: int = 5,
) -> Tuple[List[Tuple[str, int]], int]:
    """Count unique road-incident post mentions per canonical Irkutsk location.

    Returns ``(top_locations, total_incident_posts)``.
    """
    counts: Counter[str] = Counter()
    total_incidents = 0
    for text in posts_texts:
        if not text:
            continue
        if not _ROAD_INCIDENT_RE.search(text):
            continue
        total_incidents += 1
        matched_in_post = set()
        for label, pat in IRKUTSK_HOTSPOT_PATTERNS:
            if pat.search(text):
                matched_in_post.add(label)
        for label in matched_in_post:
            counts[label] += 1

    return counts.most_common(top_n), total_incidents


def _incident_word_ru(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "упоминание"
    if 2 <= n % 10 <= 4 and not (12 <= n % 100 <= 14):
        return "упоминания"
    return "упоминаний"


def _build_hotspots_caption(
    top_locations: List[Tuple[str, int]],
    period_label: str,
    total_incidents: int,
) -> str:
    """Build strictly grounded HTML caption for the weekly hotspots post."""
    medals = ["1.", "2.", "3.", "4.", "5."]
    lines = [
        f"🚨 <b>Топ-5 аварийных мест недели в Иркутске и Приангарье ({period_label})</b>",
        "",
        f"За последние 7 дней в нашей сводке зафиксировано <b>{total_incidents}</b> дорожных сообщений. Чаще всего в них фигурировали:",
        "",
    ]
    for idx, (loc, cnt) in enumerate(top_locations[:5]):
        prefix = medals[idx] if idx < len(medals) else f"{idx + 1}."
        lines.append(f"{prefix} <b>{loc}</b> — {cnt} {_incident_word_ru(cnt)}")
    lines.extend([
        "",
        "Сохраняйте карточку и учитывайте эти участки при планировании поездок на выходных.",
        "Какой перекрёсток или тракт в Иркутске сейчас считаете самым опасным?",
        "",
        "#ДТП38 #Иркутск",
    ])
    return "\n".join(lines)


class WeeklyHotspotsService:
    """Weekly scheduler that computes and publishes Top-5 accident hotspots infographic."""

    _MAX_WEEKLY_ATTEMPTS = 20
    _CATCHUP_WINDOW_MINUTES = 360

    def __init__(self, bot: Bot, settings: Optional[Settings] = None) -> None:
        self.bot: Bot = bot
        self.settings: Settings = settings or get_settings()
        self._task: Optional[asyncio.Task] = None
        self._is_running: bool = False
        self._last_run_week: Optional[tuple[int, int]] = None
        self._attempts: int = 0
        self._attempt_week: Optional[tuple[int, int]] = None
        self._next_retry_at: Optional[datetime.datetime] = None

    async def _init_last_run_week_from_db(self) -> None:
        try:
            now_local = datetime.datetime.now(self.settings.tz)
            iso = now_local.isocalendar()
            current_week = (iso[0], iso[1])
            cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=7)
            async with get_db_session() as session:
                stmt = select(Post).where(Post.created_at >= cutoff).order_by(Post.id.desc())
                posts = (await session.execute(stmt)).scalars().all()
                for p in posts:
                    ed = p.extra_data or {}
                    if not ed.get("is_weekly_hotspots"):
                        continue
                    if p.created_at:
                        p_iso = p.created_at.astimezone(self.settings.tz).isocalendar()
                        if (p_iso[0], p_iso[1]) == current_week and is_post_delivered(p):
                            self._last_run_week = current_week
                            logger.info(
                                f"Weekly hotspots already delivered this week (post #{p.id}). Skipping duplicate."
                            )
                            break
        except Exception as exc:
            logger.warning(f"Could not check existing weekly hotspots in DB: {exc}")

    async def start(self) -> None:
        self._is_running = True
        await self._init_last_run_week_from_db()
        self._task = asyncio.create_task(self._scheduler_loop())
        day = int(getattr(self.settings, "HOTSPOTS_DIGEST_DAY_OF_WEEK", 4))
        hour = int(getattr(self.settings, "HOTSPOTS_DIGEST_HOUR", 18))
        logger.info(f"WeeklyHotspotsService started (target: weekday {day} at {hour:02d}:00 local time).")

    async def stop(self) -> None:
        self._is_running = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("WeeklyHotspotsService stopped.")

    async def _scheduler_loop(self) -> None:
        day = int(getattr(self.settings, "HOTSPOTS_DIGEST_DAY_OF_WEEK", 4))
        hour = int(getattr(self.settings, "HOTSPOTS_DIGEST_HOUR", 18))

        while self._is_running:
            try:
                now_local = datetime.datetime.now(self.settings.tz)
                iso = now_local.isocalendar()
                current_week = (iso[0], iso[1])

                if self._attempt_week != current_week:
                    self._attempts = 0
                    self._attempt_week = current_week
                    self._next_retry_at = None

                if (
                    now_local.weekday() == day
                    and is_within_daily_window(now_local, hour, 0, self._CATCHUP_WINDOW_MINUTES)
                    and self._last_run_week != current_week
                    and self._attempts < self._MAX_WEEKLY_ATTEMPTS
                    and (self._next_retry_at is None or now_local >= self._next_retry_at)
                ):
                    self._attempts += 1
                    res = await self.create_and_publish_hotspots()
                    if res is not None:
                        self._last_run_week = current_week
                        self._next_retry_at = None
                    elif self._attempts >= self._MAX_WEEKLY_ATTEMPTS:
                        self._last_run_week = current_week
                    else:
                        cooldown = retry_cooldown_minutes(self._attempts)
                        self._next_retry_at = now_local + datetime.timedelta(minutes=cooldown)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"Error in WeeklyHotspotsService loop: {exc}")
            await asyncio.sleep(60)

    async def create_and_publish_hotspots(self) -> Optional[int]:
        """Compute last-7-days hotspots, render infographic, and auto-publish if enough real data."""
        try:
            now_utc = datetime.datetime.now(datetime.timezone.utc)
            now_local = now_utc.astimezone(self.settings.tz)
            start_local = now_local - datetime.timedelta(days=6)
            cutoff_utc = now_utc - datetime.timedelta(days=7)

            excluded_flags = (
                "is_morning_digest",
                "is_midday_traffic",
                "is_evening_traffic",
                "is_traffic_digest",
                "is_evening_digest",
                "is_fuel_digest",
                "is_weekly_digest",
                "is_weekly_hotspots",
            )

            async with get_db_session() as session:
                stmt = (
                    select(Post.raw_text, Post.cleaned_text, Post.extra_data)
                    .where(Post.created_at >= cutoff_utc)
                    .where(Post.moderation_status != ModerationStatus.DUPLICATE)
                    .where(Post.moderation_status != ModerationStatus.REJECTED)
                )
                rows = (await session.execute(stmt)).all()

            texts: List[str] = []
            for raw_text, cleaned_text, ed in rows:
                extra = ed or {}
                if any(extra.get(flag) for flag in excluded_flags):
                    continue
                txt = (cleaned_text or raw_text or "").strip()
                if txt:
                    texts.append(txt)

            top_locations, total_incidents = extract_irkutsk_hotspots(texts, top_n=5)
            qualified = [(loc, cnt) for loc, cnt in top_locations if cnt >= 2]
            if len(qualified) < 3:
                logger.info(
                    f"Weekly hotspots skipped: insufficient real data "
                    f"(qualified={len(qualified)}, total_incidents={total_incidents})."
                )
                return -1  # Mark week cleanly skipped so we don't spam retries

            period_label = f"{start_local.strftime('%d.%m')}–{now_local.strftime('%d.%m')}"
            caption = _build_hotspots_caption(qualified, period_label, total_incidents)

            media_dir = Path(self.settings.MEDIA_DIR)
            media_dir.mkdir(parents=True, exist_ok=True)
            img_path = media_dir / f"hotspots_{uuid.uuid4().hex[:8]}.jpg"
            rendered = await asyncio.to_thread(
                render_hotspots_card,
                qualified,
                period_label,
                total_incidents,
                img_path,
            )

            async with get_db_session() as session:
                src_stmt = select(Source).where(Source.identifier == "weekly_hotspots")
                src = (await session.execute(src_stmt)).scalar_one_or_none()
                if not src:
                    src = Source(
                        name="Антирейтинг дорог «На колёсах»",
                        identifier="weekly_hotspots",
                        source_type=SourceType.TELEGRAM_CHANNEL,
                    )
                    session.add(src)
                    await session.flush()

                post = Post(
                    source_id=src.id,
                    raw_text=caption,
                    title=f"🚨 Топ-5 аварийных мест недели ({period_label})",
                    cleaned_text=caption,
                    moderation_status=ModerationStatus.PENDING,
                    extra_data={
                        "is_weekly_hotspots": True,
                        "hotspots": [{"location": loc, "count": cnt} for loc, cnt in qualified],
                        "total_incidents": total_incidents,
                        "period_label": period_label,
                    },
                )
                session.add(post)
                await session.flush()
                post_id = post.id

                if rendered and rendered.is_file():
                    session.add(
                        MediaItem(
                            post_id=post_id,
                            media_type=MediaType.PHOTO,
                            file_path=str(rendered),
                            file_size=rendered.stat().st_size,
                            order_index=0,
                        )
                    )
                await session.commit()

            if getattr(self.settings, "HOTSPOTS_DIGEST_AUTO_PUBLISH", True):
                from src.services.publisher import get_publisher_service
                ok = await get_publisher_service(bot=self.bot).publish_post(post_id=post_id)
                if ok:
                    logger.info(f"Weekly hotspots post #{post_id} auto-published.")
                    return post_id
                logger.error(f"Failed to auto-publish weekly hotspots post #{post_id}.")
                return None

            if not getattr(self.settings, "EDITORIAL_NEWS_NOTIFICATIONS_ENABLED", True):
                logger.info(f"Editorial notifications disabled. Weekly hotspots post #{post_id} stays PENDING.")
                return None
            from src.bot.handlers.editorial import send_editorial_card
            msg_id = await send_editorial_card(bot=self.bot, post_id=post_id)
            return post_id if msg_id else None

        except Exception as exc:
            logger.error(f"Failed to generate weekly hotspots post: {exc}")
            return None
