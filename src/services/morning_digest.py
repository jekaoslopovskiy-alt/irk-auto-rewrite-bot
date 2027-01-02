"""Service to automatically generate and schedule the daily morning traffic briefing.

Runs daily before morning commute (default 07:30 local time).
Analyzes current traffic bottlenecks, bridge status, municipal notices, and weather.
"""

from __future__ import annotations

import asyncio
import datetime
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional
from aiogram import Bot
from loguru import logger
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from src.config import Settings, get_settings
from src.database.models import MediaItem, MediaType, ModerationStatus, Post, Source, SourceType
from src.database.session import get_db_session
from src.services.ai_rewriter import AIRewriterService, get_ai_rewriter
from src.services.chat_highways import append_highways_block_safely, build_highways_block
from src.services.morning_card import fetch_open_weather_irkutsk, render_morning_card
from src.services.publisher import get_publisher_service
from src.utils.schedule_window import (
    is_post_delivered,
    is_within_daily_window,
    retry_cooldown_minutes,
)


class MorningDigestService:
    """Service to automatically generate and schedule the daily morning traffic & automotive briefing."""

    _MAX_DAILY_ATTEMPTS: int = 24
    _CATCHUP_WINDOW_MINUTES: int = 180
    _RETRY_COOLDOWN_MINUTES: int = 5

    def __init__(self, bot: Bot, settings: Optional[Settings] = None) -> None:
        self.bot: Bot = bot
        self.settings: Settings = settings or get_settings()
        self.ai_rewriter: AIRewriterService = get_ai_rewriter()
        self._task: Optional[asyncio.Task] = None
        self._is_running: bool = False
        self._last_run_date: Optional[datetime.date] = None
        self._attempts: int = 0
        self._attempt_date: Optional[datetime.date] = None
        self._next_retry_at: Optional[datetime.datetime] = None
        self._pending_post_id: Optional[int] = None
        self._pending_verified_count: int = 0

    async def _init_last_run_date_from_db(self) -> None:
        """Query DB on startup to determine if morning digest was already generated today, preventing duplicate runs on restart."""
        try:
            now_local = datetime.datetime.now(self.settings.tz)
            today_start = datetime.datetime.combine(
                now_local.date(), datetime.time.min, tzinfo=self.settings.tz
            ).astimezone(datetime.timezone.utc)

            async with get_db_session() as session:
                stmt = select(Post).where(Post.created_at >= today_start).order_by(Post.id.desc())
                posts = (await session.execute(stmt)).scalars().all()
                for p in posts:
                    extra = p.extra_data or {}
                    if extra.get("is_morning_digest"):
                        if is_post_delivered(p):
                            self._last_run_date = now_local.date()
                            logger.info(
                                f"Morning digest already delivered today (post #{p.id}). Will not duplicate on restart."
                            )
                        else:
                            self._pending_post_id = p.id
                            logger.info(
                                f"Found undelivered Morning digest from today (post #{p.id}). Will retry delivery."
                            )
                        break
        except Exception as exc:
            logger.warning(f"Could not check existing morning digest in DB: {exc}")

    async def start(self) -> None:
        """Start morning traffic digest background scheduler."""
        self._is_running = True
        await self._init_last_run_date_from_db()
        self._task = asyncio.create_task(self._scheduler_loop())
        target_h = getattr(self.settings, "TRAFFIC_MORNING_HOUR", 7)
        target_m = getattr(self.settings, "TRAFFIC_MORNING_MINUTE", 30)
        auto_pub = getattr(self.settings, "MORNING_DIGEST_AUTO_PUBLISH", True)
        logger.info(
            f"MorningDigestService started (target: {target_h:02d}:{target_m:02d} local time, "
            f"auto_publish={auto_pub})."
        )

    async def stop(self) -> None:
        """Stop morning digest scheduler cleanly."""
        self._is_running = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("MorningDigestService stopped.")

    async def _scheduler_loop(self) -> None:
        """Evaluate current time every 30 seconds and trigger digest once per day at target local time."""
        target_h = getattr(self.settings, "TRAFFIC_MORNING_HOUR", 7)
        target_m = getattr(self.settings, "TRAFFIC_MORNING_MINUTE", 30)

        while self._is_running:
            try:
                now_local = datetime.datetime.now(self.settings.tz)
                today = now_local.date()

                if self._attempt_date != today:
                    self._attempts = 0
                    self._attempt_date = today
                    self._next_retry_at = None
                    self._pending_post_id = None
                    self._pending_verified_count = 0

                if (
                    is_within_daily_window(now_local, target_h, target_m, self._CATCHUP_WINDOW_MINUTES)
                    and self._last_run_date != today
                    and self._attempts < self._MAX_DAILY_ATTEMPTS
                    and (self._next_retry_at is None or now_local >= self._next_retry_at)
                ):
                    self._attempts += 1
                    logger.info(
                        f"{target_h:02d}:{target_m:02d} local time window active. "
                        f"Triggering Morning Automotive Digest (attempt {self._attempts}/{self._MAX_DAILY_ATTEMPTS})..."
                    )
                    res = await self.create_and_send_digest(reuse_pending=True)
                    if res:
                        self._last_run_date = today
                        self._pending_post_id = None
                        self._next_retry_at = None
                    elif self._attempts >= self._MAX_DAILY_ATTEMPTS:
                        self._last_run_date = today
                        logger.error(
                            f"Morning digest generation/delivery failed after {self._MAX_DAILY_ATTEMPTS} attempts today; "
                            "skipping further retries until tomorrow."
                        )
                    else:
                        cooldown = retry_cooldown_minutes(self._attempts)
                        self._next_retry_at = now_local + datetime.timedelta(minutes=cooldown)
                        logger.warning(
                            f"Morning digest delivery failed; next retry in {cooldown}m "
                            f"(window open for {self._CATCHUP_WINDOW_MINUTES}m from {target_h:02d}:{target_m:02d})."
                        )

            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"Error in MorningDigest scheduler loop: {exc}")

            await asyncio.sleep(30)

    @staticmethod
    async def fetch_yandex_traffic(
        region_id: int = 63,
        timeout: float = 12.0,
        retries: int = 3,
    ) -> Dict[str, Any]:
        """Fetch real-time traffic congestion level and status for Irkutsk from Yandex export API.

        Uses retries with backoff and explicit Russian hint parsing.
        Always returns a single unified dict so digest text and card image stay 100% synchronized.
        """
        from defusedxml import ElementTree as ET
        import httpx

        urls = [
            f"https://export.yandex.ru/bar/reginfo.xml?region={region_id}",
            f"https://export.yandex.ru/bar/reginfo.xml?region={region_id}&lang=ru",
        ]
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept": "application/xml,text/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ru-RU,ru;q=0.9",
        }

        last_err: str = "no response"
        for attempt in range(1, retries + 1):
            url = urls[(attempt - 1) % len(urls)]
            try:
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(timeout, connect=min(8.0, timeout)),
                    follow_redirects=True,
                ) as client:
                    resp = await client.get(url, headers=headers)
                    if resp.status_code == 200 and resp.text.strip():
                        root = ET.fromstring(resp.text)
                        region_elem = root.find(".//traffic/region")
                        if region_elem is not None:
                            lvl_text = (region_elem.findtext("level") or "").strip()
                            hint_ru = region_elem.find("hint[@lang='ru']")
                            hint_text = (
                                hint_ru.text
                                if (hint_ru is not None and hint_ru.text)
                                else (region_elem.findtext("hint") or "")
                            ).strip()
                            icon_text = (region_elem.findtext("icon") or "").strip()
                            time_text = (region_elem.findtext("time") or "").strip()

                            level = int(lvl_text) if lvl_text.isdigit() else None
                            if level is not None:
                                summary = f"{level} из 10 баллов" + (f" ({hint_text})" if hint_text else "")
                                return {
                                    "is_live": True,
                                    "level": level,
                                    "hint": hint_text,
                                    "icon": icon_text or ("green" if level < 4 else ("yellow" if level < 7 else "red")),
                                    "time": time_text,
                                    "summary": summary,
                                }
                    last_err = f"HTTP {resp.status_code}"
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"

            if attempt < retries:
                await asyncio.sleep(1.5 * attempt)

        logger.warning(f"Could not fetch live Yandex traffic data for region {region_id} after {retries} attempts ({last_err})")
        return {
            "is_live": False,
            "level": None,
            "hint": "Данные обновляются",
            "icon": "yellow",
            "time": "",
            "summary": "данные Яндекс.Пробок временно недоступны",
        }

    async def _deliver_morning_digest(
        self, post_id: int, verified_count: int
    ) -> Optional[int]:
        """Publish or deliver an already-persisted morning digest post."""
        from src.bot.handlers.editorial import _send_safe_message, send_editorial_card

        auto_publish = getattr(self.settings, "MORNING_DIGEST_AUTO_PUBLISH", True)
        if auto_publish:
            logger.info(f"Auto-publishing Morning Digest #{post_id} directly to public channel {self.settings.PUBLIC_CHANNEL_ID}...")
            publisher = get_publisher_service(bot=self.bot)
            published_success = await publisher.publish_post(post_id=post_id)

            if published_success:
                logger.info(f"Morning Digest #{post_id} published automatically to {self.settings.PUBLIC_CHANNEL_ID}!")
                channel_label = self.settings.CHANNEL_NAME or str(self.settings.PUBLIC_CHANNEL_ID)
                max_note = (
                    " + MAX"
                    if getattr(self.settings, "MAX_AUTO_CROSSPOST", False)
                    and getattr(self.settings, "MAX_BOT_TOKEN", "")
                    and getattr(self.settings, "MAX_CHANNEL_ID", "")
                    else ""
                )
                notification_text = (
                    f"🌅 <b>Утренний дайджест автоматически опубликован в канал{max_note}!</b>\n\n"
                    f"📢 <b>Канал:</b> {channel_label}{max_note}\n"
                    f"📋 <b>Проверено фактов за сутки:</b> {verified_count}\n"
                    f"🆔 <b>Пост в базе:</b> #{post_id}\n\n"
                    f"<i>Дайджест прошел строгий фактчекинг и проверку на отсутствие выдуманных фактов.</i>"
                )
                if getattr(self.settings, "EDITORIAL_NEWS_NOTIFICATIONS_ENABLED", True):
                    try:
                        await _send_safe_message(
                            bot=self.bot,
                            chat_id=self.settings.EDITORIAL_CHAT_ID,
                            text=notification_text,
                        )
                    except Exception as notif_err:
                        logger.warning(f"Could not send morning digest notification to editorial chat: {notif_err}")

                return post_id

            if not getattr(self.settings, "EDITORIAL_NEWS_NOTIFICATIONS_ENABLED", True):
                logger.error(f"Failed to auto-publish Morning Digest #{post_id}. Editorial notifications disabled; skipping fallback card.")
                return None
            logger.error(f"Failed to auto-publish Morning Digest #{post_id}. Falling back to editorial review card.")
            review_msg_id = await send_editorial_card(bot=self.bot, post_id=post_id)
            return post_id if review_msg_id else None

        if not getattr(self.settings, "EDITORIAL_NEWS_NOTIFICATIONS_ENABLED", True):
            logger.info(f"Auto-publish and editorial notifications disabled. Morning Digest #{post_id} stays PENDING.")
            return None
        logger.info(f"Auto-publish disabled. Delivering Morning Digest #{post_id} to editorial group...")
        review_msg_id = await send_editorial_card(bot=self.bot, post_id=post_id)
        return post_id if review_msg_id else None

    async def create_and_send_digest(self, reuse_pending: bool = False) -> Optional[int]:
        """Aggregate 24h verified records, generate fact-checked briefing, and publish to channel without manual moderation."""
        try:
            if reuse_pending and self._pending_post_id is not None:
                logger.info(f"Retrying delivery for existing Morning Digest #{self._pending_post_id}...")
                delivered = await self._deliver_morning_digest(
                    self._pending_post_id, self._pending_verified_count
                )
                if delivered:
                    self._pending_post_id = None
                return delivered

            now_utc = datetime.datetime.now(datetime.timezone.utc)
            lookback_hours = 24
            period_start = now_utc - datetime.timedelta(hours=lookback_hours)

            # Query real verified posts from the last 24 hours across monitored sources (@drom, @admirk, @irkdtp, etc.)
            verified_events: List[Dict[str, Any]] = []
            async with get_db_session() as session:
                stmt = (
                    select(Post)
                    .options(selectinload(Post.source))
                    .where(Post.created_at >= period_start)
                    .where(
                        Post.moderation_status.in_([
                            ModerationStatus.PUBLISHED,
                            ModerationStatus.QUEUED,
                            ModerationStatus.PENDING,
                        ])
                    )
                    .order_by(Post.created_at.desc())
                    .limit(25)
                )
                posts = (await session.execute(stmt)).scalars().all()
                for p in posts:
                    if p.extra_data and p.extra_data.get("is_morning_digest"):
                        continue  # Skip previous morning digests

                    extra = p.extra_data or {}
                    ai_meta = extra.get("ai_metadata") or {}
                    src_name = p.source.name if p.source else "Открытый источник"
                    src_id = p.source.identifier if p.source else ""

                    verified_events.append({
                        "title": p.title or (p.raw_text[:80] if p.raw_text else "Новость"),
                        "summary": p.cleaned_text or p.raw_text or "",
                        "source_name": src_name,
                        "source_identifier": src_id,
                        "category": extra.get("news_category") or ai_meta.get("news_category") or "новость",
                        "location": ai_meta.get("location") or "Иркутск",
                        "created_at": p.created_at.strftime("%H:%M") if p.created_at else "",
                    })

            logger.info(
                f"Gathered {len(verified_events)} verified events from open sources over the last {lookback_hours}h "
                f"for morning digest grounding."
            )

            # Fetch live Yandex Traffic score for Irkutsk (single source of truth for text + card)
            traffic_info = await self.fetch_yandex_traffic()
            logger.info(
                f"Yandex Traffic for Irkutsk (live={traffic_info.get('is_live')}): {traffic_info.get('summary')}"
            )

            # Fetch live open weather forecast for Irkutsk (single source of truth for text + card)
            weather_data = await fetch_open_weather_irkutsk()
            logger.info(f"Retrieved live Open-Meteo weather for Irkutsk: {weather_data.get('range_str')}")

            # Generate rigorously verified digest synchronized with BOTH live traffic and live weather
            digest_text = await self.ai_rewriter.generate_morning_digest(
                verified_events=verified_events,
                traffic_info=traffic_info,
                weather_data=weather_data,
            )

            # Embed anonymized highway reports from community chat (if any)
            highways_block: Optional[str] = None
            try:
                highways_block = await build_highways_block(
                    ai_rewriter=self.ai_rewriter,
                    settings=self.settings,
                    hours=12,
                    max_bullets=3,
                )
                if highways_block:
                    digest_text = append_highways_block_safely(
                        digest_text=digest_text,
                        highways_block=highways_block,
                        max_length=900,
                    )
            except Exception as hw_err:
                logger.warning(f"Could not attach chat highways block to morning digest: {hw_err}")

            # Save post to database
            async with get_db_session() as session:
                source_id_str = "morning_traffic"
                stmt = select(Source).where(Source.identifier == source_id_str)
                source_row = (await session.execute(stmt)).scalar_one_or_none()

                if not source_row:
                    source_row = Source(
                        name="Утренний дайджест «На колёсах»",
                        identifier=source_id_str,
                        source_type=SourceType.TELEGRAM_CHANNEL,
                    )
                    session.add(source_row)
                    await session.flush()

                new_post = Post(
                    source_id=source_row.id,
                    source_url="",
                    raw_text=digest_text,
                    title="🌅 Утренний дайджест | На колёсах: Иркутская область",
                    cleaned_text=digest_text,
                    moderation_status=ModerationStatus.PENDING,
                    extra_data={
                        "is_morning_digest": True,
                        "is_traffic_digest": True,
                        "auto_publish": getattr(self.settings, "MORNING_DIGEST_AUTO_PUBLISH", True),
                        "verified_events_count": len(verified_events),
                        "has_chat_highways_block": bool(highways_block),
                        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    },
                )
                session.add(new_post)
                await session.flush()
                post_id = new_post.id

                # Render and attach branded morning weather & traffic infographic card
                try:
                    media_dir = Path(self.settings.MEDIA_DIR)
                    media_dir.mkdir(parents=True, exist_ok=True)
                    card_filename = f"morning_card_{post_id}_{uuid.uuid4().hex[:6]}.jpg"
                    card_path = media_dir / card_filename
                    style = getattr(self.settings, "MORNING_CARD_STYLE", "dark")
                    now_local = datetime.datetime.now(self.settings.tz)
                    await asyncio.to_thread(
                        render_morning_card,
                        weather_data=weather_data,
                        traffic_info=traffic_info,
                        style=style,
                        output_path=card_path,
                        now_local=now_local,
                    )

                    media_item = MediaItem(
                        post_id=post_id,
                        media_type=MediaType.PHOTO,
                        file_path=str(card_path),
                        file_size=card_path.stat().st_size,
                        order_index=0,
                    )
                    session.add(media_item)
                except Exception as card_err:
                    logger.error(f"Failed to render morning briefing card for post #{post_id}: {card_err}")

                await session.commit()

            if reuse_pending:
                self._pending_post_id = post_id
                self._pending_verified_count = len(verified_events)

            delivered = await self._deliver_morning_digest(post_id, len(verified_events))
            if delivered and reuse_pending:
                self._pending_post_id = None
            return delivered

        except Exception as exc:
            logger.error(f"Failed to generate and publish morning automotive digest: {exc}")
            return None
