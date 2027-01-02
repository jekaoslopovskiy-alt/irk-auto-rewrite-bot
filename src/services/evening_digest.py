"""Service to automatically generate and schedule evening traffic and retrospective briefings.

Features:
1. 17:45 Evening Rush Hour Congestion Analysis: live traffic jams, bridges, exits to suburbs.
2. 21:00 Evening Day Retrospective: summary of incidents, night road clearing and safety notes.
"""

from __future__ import annotations

import asyncio
import datetime
from typing import List, Optional
from aiogram import Bot
from loguru import logger
from sqlalchemy import select

from src.config import Settings, get_settings
from src.database.models import ModerationStatus, Post, Source, SourceType
from src.database.session import get_db_session
from src.services.ai_rewriter import AIRewriterService, get_ai_rewriter
from src.services.chat_highways import append_highways_block_safely, build_highways_block
from src.utils.schedule_window import (
    is_post_delivered,
    is_within_daily_window,
    retry_cooldown_minutes,
)


class EveningDigestService:
    """Service to automatically generate and schedule the daily evening traffic and summary briefings."""

    _MAX_DAILY_ATTEMPTS: int = 24
    _TRAFFIC_CATCHUP_WINDOW_MINUTES: int = 120
    _RETRO_CATCHUP_WINDOW_MINUTES: int = 150
    _RETRY_COOLDOWN_MINUTES: int = 5

    def __init__(self, bot: Bot, settings: Optional[Settings] = None) -> None:
        self.bot: Bot = bot
        self.settings: Settings = settings or get_settings()
        self.ai_rewriter: AIRewriterService = get_ai_rewriter()
        self._task: Optional[asyncio.Task] = None
        self._is_running: bool = False
        self._last_traffic_run_date: Optional[datetime.date] = None
        self._last_retro_run_date: Optional[datetime.date] = None
        self._traffic_attempts: int = 0
        self._traffic_attempt_date: Optional[datetime.date] = None
        self._traffic_next_retry_at: Optional[datetime.datetime] = None
        self._traffic_pending_post_id: Optional[int] = None
        self._retro_attempts: int = 0
        self._retro_attempt_date: Optional[datetime.date] = None
        self._retro_next_retry_at: Optional[datetime.datetime] = None
        self._retro_pending_post_id: Optional[int] = None

    async def _init_last_run_dates_from_db(self) -> None:
        """Query DB on startup to determine if briefings were already generated today, preventing duplicate runs on restart."""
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
                    if extra.get("is_evening_digest") and self._last_retro_run_date != now_local.date():
                        if is_post_delivered(p):
                            self._last_retro_run_date = now_local.date()
                            self._retro_pending_post_id = None
                            logger.info(
                                f"Evening retrospective already delivered today (post #{p.id}). Will not duplicate on restart."
                            )
                        elif self._retro_pending_post_id is None:
                            self._retro_pending_post_id = p.id
                            logger.info(
                                f"Found undelivered Evening retrospective from today (post #{p.id}). Will retry delivery."
                            )
                    if extra.get("is_evening_traffic") and self._last_traffic_run_date != now_local.date():
                        if is_post_delivered(p):
                            self._last_traffic_run_date = now_local.date()
                            self._traffic_pending_post_id = None
                            logger.info(
                                f"Evening traffic briefing already delivered today (post #{p.id}). Will not duplicate on restart."
                            )
                        elif self._traffic_pending_post_id is None:
                            self._traffic_pending_post_id = p.id
                            logger.info(
                                f"Found undelivered Evening traffic briefing from today (post #{p.id}). Will retry delivery."
                            )
        except Exception as exc:
            logger.warning(f"Could not check existing evening digests in DB: {exc}")

    async def start(self) -> None:
        """Start evening digest background scheduler with DB pre-check."""
        self._is_running = True
        await self._init_last_run_dates_from_db()
        self._task = asyncio.create_task(self._scheduler_loop())
        target_traffic_h = getattr(self.settings, "TRAFFIC_EVENING_HOUR", 17)
        target_traffic_m = getattr(self.settings, "TRAFFIC_EVENING_MINUTE", 40)
        target_retro_h = getattr(self.settings, "EVENING_RETRO_HOUR", 21)
        target_retro_m = getattr(self.settings, "EVENING_RETRO_MINUTE", 0)
        logger.info(
            f"EveningDigestService started (traffic target: {target_traffic_h:02d}:{target_traffic_m:02d}, "
            f"retrospective target: {target_retro_h:02d}:{target_retro_m:02d} local time)."
        )

    async def stop(self) -> None:
        """Stop evening digest scheduler cleanly."""
        self._is_running = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("EveningDigestService stopped.")

    async def _scheduler_loop(self) -> None:
        """Evaluate current time every 30 seconds and trigger briefings at target times."""
        target_traffic_h = getattr(self.settings, "TRAFFIC_EVENING_HOUR", 17)
        target_traffic_m = getattr(self.settings, "TRAFFIC_EVENING_MINUTE", 40)
        target_retro_h = getattr(self.settings, "EVENING_RETRO_HOUR", 21)
        target_retro_m = getattr(self.settings, "EVENING_RETRO_MINUTE", 0)

        while self._is_running:
            try:
                now_local = datetime.datetime.now(self.settings.tz)
                today = now_local.date()

                if self._traffic_attempt_date != today:
                    self._traffic_attempts = 0
                    self._traffic_attempt_date = today
                    self._traffic_next_retry_at = None
                    self._traffic_pending_post_id = None

                if self._retro_attempt_date != today:
                    self._retro_attempts = 0
                    self._retro_attempt_date = today
                    self._retro_next_retry_at = None
                    self._retro_pending_post_id = None

                # 1. Trigger evening rush hour traffic briefing within catchup window (default 17:40 + 120m)
                if (
                    is_within_daily_window(
                        now_local,
                        target_traffic_h,
                        target_traffic_m,
                        self._TRAFFIC_CATCHUP_WINDOW_MINUTES,
                    )
                    and self._last_traffic_run_date != today
                    and self._traffic_attempts < self._MAX_DAILY_ATTEMPTS
                    and (self._traffic_next_retry_at is None or now_local >= self._traffic_next_retry_at)
                ):
                    self._traffic_attempts += 1
                    logger.info(
                        f"Evening rush hour window active ({target_traffic_h:02d}:{target_traffic_m:02d}). "
                        f"Generating Evening Traffic Congestion Briefing (attempt {self._traffic_attempts}/{self._MAX_DAILY_ATTEMPTS})..."
                    )
                    res = await self.create_and_send_evening_traffic(reuse_pending=True)
                    if res:
                        self._last_traffic_run_date = today
                        self._traffic_pending_post_id = None
                        self._traffic_next_retry_at = None
                    elif self._traffic_attempts >= self._MAX_DAILY_ATTEMPTS:
                        self._last_traffic_run_date = today
                        logger.error(
                            f"Evening traffic briefing failed after {self._MAX_DAILY_ATTEMPTS} attempts today; "
                            "skipping further retries until tomorrow."
                        )
                    else:
                        cooldown = retry_cooldown_minutes(self._traffic_attempts)
                        self._traffic_next_retry_at = now_local + datetime.timedelta(minutes=cooldown)
                        logger.warning(
                            f"create_and_send_evening_traffic failed to deliver; next retry in {cooldown}m."
                        )

                # 2. Trigger evening retrospective within catchup window (default 21:00 + 150m)
                if (
                    is_within_daily_window(
                        now_local,
                        target_retro_h,
                        target_retro_m,
                        self._RETRO_CATCHUP_WINDOW_MINUTES,
                    )
                    and self._last_retro_run_date != today
                    and self._retro_attempts < self._MAX_DAILY_ATTEMPTS
                    and (self._retro_next_retry_at is None or now_local >= self._retro_next_retry_at)
                ):
                    self._retro_attempts += 1
                    logger.info(
                        f"{target_retro_h:02d}:{target_retro_m:02d} local time window active. "
                        f"Generating Evening Retrospective Digest (attempt {self._retro_attempts}/{self._MAX_DAILY_ATTEMPTS})..."
                    )
                    res = await self.create_and_send_evening_retrospective(reuse_pending=True)
                    if res:
                        self._last_retro_run_date = today
                        self._retro_pending_post_id = None
                        self._retro_next_retry_at = None
                    elif self._retro_attempts >= self._MAX_DAILY_ATTEMPTS:
                        self._last_retro_run_date = today
                        logger.error(
                            f"Evening retrospective failed after {self._MAX_DAILY_ATTEMPTS} attempts today; "
                            "skipping further retries until tomorrow."
                        )
                    else:
                        cooldown = retry_cooldown_minutes(self._retro_attempts)
                        self._retro_next_retry_at = now_local + datetime.timedelta(minutes=cooldown)
                        logger.warning(
                            f"create_and_send_evening_retrospective failed to deliver; next retry in {cooldown}m."
                        )

            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"Error in EveningDigest scheduler loop: {exc}")

            await asyncio.sleep(30)

    async def _deliver_evening_post(
        self,
        post_id: int,
        label: str,
        auto_publish_title: str,
    ) -> Optional[int]:
        """Publish or deliver an already-persisted evening digest post."""
        from src.bot.handlers.editorial import _send_safe_message, send_editorial_card
        from src.services.publisher import get_publisher_service

        auto_publish = getattr(self.settings, "EVENING_DIGEST_AUTO_PUBLISH", False)
        if auto_publish:
            logger.info(f"Auto-publishing {label} #{post_id} directly to public channel {self.settings.PUBLIC_CHANNEL_ID}...")
            publisher = get_publisher_service(bot=self.bot)
            published_success = await publisher.publish_post(post_id=post_id)
            if published_success:
                logger.info(f"{label} #{post_id} published automatically to {self.settings.PUBLIC_CHANNEL_ID}!")
                channel_label = self.settings.CHANNEL_NAME or str(self.settings.PUBLIC_CHANNEL_ID)
                max_note = (
                    " + MAX"
                    if getattr(self.settings, "MAX_AUTO_CROSSPOST", False)
                    and getattr(self.settings, "MAX_BOT_TOKEN", "")
                    and getattr(self.settings, "MAX_CHANNEL_ID", "")
                    else ""
                )
                notification_text = (
                    f"{auto_publish_title}\n\n"
                    f"📢 <b>Канал:</b> {channel_label}{max_note}\n"
                    f"🆔 <b>Пост в базе:</b> #{post_id}\n"
                )
                if getattr(self.settings, "EDITORIAL_NEWS_NOTIFICATIONS_ENABLED", True):
                    try:
                        await _send_safe_message(
                            bot=self.bot,
                            chat_id=self.settings.EDITORIAL_CHAT_ID,
                            text=notification_text,
                        )
                    except Exception as notif_err:
                        logger.warning(f"Could not send {label} notification to editorial chat: {notif_err}")
                return post_id
            if not getattr(self.settings, "EDITORIAL_NEWS_NOTIFICATIONS_ENABLED", True):
                logger.error(f"Failed to auto-publish {label} #{post_id}. Editorial notifications disabled; skipping fallback card.")
                return None
            logger.error(f"Failed to auto-publish {label} #{post_id}. Falling back to editorial review card.")
            review_msg_id = await send_editorial_card(bot=self.bot, post_id=post_id)
            return post_id if review_msg_id else None

        if not getattr(self.settings, "EDITORIAL_NEWS_NOTIFICATIONS_ENABLED", True):
            logger.info(f"Auto-publish and editorial notifications disabled. {label} #{post_id} stays PENDING.")
            return None
        logger.info(f"Delivering {label} #{post_id} to editorial group...")
        review_msg_id = await send_editorial_card(bot=self.bot, post_id=post_id)
        if review_msg_id:
            logger.info(f"{label} #{post_id} successfully delivered to editorial group (msg #{review_msg_id}).")
            return post_id
        logger.error(f"Failed to deliver {label} #{post_id} to editorial group.")
        return None


    async def _fetch_recent_road_incidents(self, hours: int = 3) -> str:
        """Load recent verified local road incidents from DB for honest evening traffic summaries."""
        try:
            period_start = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours)
            lines: List[str] = []
            async with get_db_session() as session:
                stmt = (
                    select(Post)
                    .where(Post.created_at >= period_start)
                    .where(
                        Post.moderation_status.in_([
                            ModerationStatus.PUBLISHED,
                            ModerationStatus.QUEUED,
                            ModerationStatus.PENDING,
                        ])
                    )
                    .order_by(Post.created_at.desc())
                    .limit(20)
                )
                rows = (await session.execute(stmt)).scalars().all()
                for p in rows:
                    extra = p.extra_data or {}
                    if any(extra.get(k) for k in ("is_morning_digest", "is_midday_traffic", "is_evening_traffic", "is_evening_digest", "is_fuel_digest")):
                        continue
                    cat = str(extra.get("news_category") or "").lower()
                    if cat in ("car_release", "federal_auto_news", "road_curiosity", "ad"):
                        continue
                    headline = str(p.title or (p.raw_text or "")[:140]).replace("\n", " ").strip()
                    if headline:
                        lines.append(f"- {headline}")
                    if len(lines) >= 6:
                        break
            return "\n".join(lines)
        except Exception as exc:
            logger.debug(f"Could not fetch recent road incidents for evening digest: {exc}")
            return ""

    async def create_and_send_evening_traffic(self, reuse_pending: bool = False) -> Optional[int]:
        """Fetch live Yandex traffic, generate evening rush hour briefing, and deliver."""
        try:
            post_id: Optional[int] = self._traffic_pending_post_id if reuse_pending else None
            if post_id is None:
                from src.services.morning_digest import MorningDigestService

                traffic_info = await MorningDigestService.fetch_yandex_traffic()
                if traffic_info:
                    logger.info(f"Retrieved live Yandex Traffic for Evening: {traffic_info.get('summary')}")

                incidents_summary = await self._fetch_recent_road_incidents(hours=3)
                text = await self.ai_rewriter.generate_evening_traffic(
                    incidents_summary=incidents_summary,
                    traffic_info=traffic_info,
                )

                highways_block: Optional[str] = None
                try:
                    highways_block = await build_highways_block(
                        ai_rewriter=self.ai_rewriter,
                        settings=self.settings,
                        hours=8,
                        max_bullets=3,
                    )
                    if highways_block:
                        text = append_highways_block_safely(
                            digest_text=text,
                            highways_block=highways_block,
                            max_length=3700,
                        )
                except Exception as hw_err:
                    logger.warning(f"Could not attach chat highways block to evening traffic: {hw_err}")

                async with get_db_session() as session:
                    source_id_str = "evening_traffic"
                    stmt = select(Source).where(Source.identifier == source_id_str)
                    source_row = (await session.execute(stmt)).scalar_one_or_none()

                    if not source_row:
                        source_row = Source(
                            name="Вечерние пробки «На колёсах»",
                            identifier=source_id_str,
                            source_type=SourceType.TELEGRAM_CHANNEL,
                        )
                        session.add(source_row)
                        await session.flush()

                    new_post = Post(
                        source_id=source_row.id,
                        source_url="",
                        raw_text=text,
                        title="🚦 Вечерний час пик | Пробки Иркутска",
                        cleaned_text=text,
                        moderation_status=ModerationStatus.PENDING,
                        extra_data={
                            "is_evening_traffic": True,
                            "has_chat_highways_block": bool(highways_block),
                            "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        },
                    )
                    session.add(new_post)
                    await session.commit()
                    post_id = new_post.id

                if reuse_pending:
                    self._traffic_pending_post_id = post_id
                logger.info(f"Evening Traffic #{post_id} generated.")
            else:
                logger.info(f"Retrying delivery for existing Evening Traffic #{post_id}...")

            delivered_id = await self._deliver_evening_post(
                post_id=post_id,
                label="Evening Traffic",
                auto_publish_title="🚦 <b>Вечерняя сводка о пробках автоматически опубликована в канал!</b>",
            )
            if delivered_id and reuse_pending:
                self._traffic_pending_post_id = None
            return delivered_id

        except Exception as exc:
            logger.error(f"Failed to generate evening traffic digest: {exc}")
            return None

    async def create_and_send_evening_retrospective(self, reuse_pending: bool = False) -> Optional[int]:
        """Generate evening retrospective digest and deliver."""
        try:
            post_id: Optional[int] = self._retro_pending_post_id if reuse_pending else None
            if post_id is None:
                events_summary = await self._fetch_recent_road_incidents(hours=14)
                digest_text = await self.ai_rewriter.generate_evening_digest(events_summary=events_summary)

                async with get_db_session() as session:
                    source_id_str = "evening_digest"
                    stmt = select(Source).where(Source.identifier == source_id_str)
                    source_row = (await session.execute(stmt)).scalar_one_or_none()

                    if not source_row:
                        source_row = Source(
                            name="Итоги дня «На колёсах»",
                            identifier=source_id_str,
                            source_type=SourceType.TELEGRAM_CHANNEL,
                        )
                        session.add(source_row)
                        await session.flush()

                    new_post = Post(
                        source_id=source_row.id,
                        source_url="",
                        raw_text=digest_text,
                        title="🌙 Итоги дня на дорогах | Иркутская область",
                        cleaned_text=digest_text,
                        moderation_status=ModerationStatus.PENDING,
                        extra_data={
                            "is_evening_digest": True,
                            "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        },
                    )
                    session.add(new_post)
                    await session.commit()
                    post_id = new_post.id

                if reuse_pending:
                    self._retro_pending_post_id = post_id
                logger.info(f"Evening Retrospective #{post_id} generated.")
            else:
                logger.info(f"Retrying delivery for existing Evening Retrospective #{post_id}...")

            delivered_id = await self._deliver_evening_post(
                post_id=post_id,
                label="Evening Retrospective",
                auto_publish_title="🌙 <b>Итоги дня на дорогах автоматически опубликованы в канал!</b>",
            )
            if delivered_id and reuse_pending:
                self._retro_pending_post_id = None
            return delivered_id

        except Exception as exc:
            logger.error(f"Failed to generate evening retrospective digest: {exc}")
            return None
