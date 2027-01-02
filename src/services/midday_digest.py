"""Service to automatically generate and schedule the daily midday / lunch traffic briefing.

Runs daily during the lunch rush hour (default 13:00 local time).
Analyzes live traffic congestion, central bottlenecks, bridge status, and morning incidents.
"""

from __future__ import annotations

import asyncio
import datetime
from pathlib import Path
from typing import List, Optional
import uuid
from aiogram import Bot
from loguru import logger
from sqlalchemy import select

from src.config import Settings, get_settings
from src.database.models import MediaItem, MediaType, ModerationStatus, Post, Source, SourceType
from src.database.session import get_db_session
from src.services.ai_rewriter import AIRewriterService, get_ai_rewriter
from src.utils.schedule_window import (
    is_post_delivered,
    is_within_daily_window,
    retry_cooldown_minutes,
)


class MiddayDigestService:
    """Service to automatically generate and schedule the daily midday traffic briefing."""

    _MAX_DAILY_ATTEMPTS: int = 24
    _CATCHUP_WINDOW_MINUTES: int = 120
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

    async def _init_last_run_date_from_db(self) -> None:
        """Query DB on startup to determine if midday briefing was already generated today."""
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
                    if extra.get("is_midday_traffic"):
                        if is_post_delivered(p):
                            self._last_run_date = now_local.date()
                            logger.info(
                                f"Midday traffic briefing already delivered today (post #{p.id}). Will not duplicate on restart."
                            )
                        else:
                            self._pending_post_id = p.id
                            logger.info(
                                f"Found undelivered Midday traffic briefing from today (post #{p.id}). Will retry delivery."
                            )
                        break
        except Exception as exc:
            logger.warning(f"Could not check existing midday digests in DB: {exc}")

    async def start(self) -> None:
        """Start midday digest background scheduler."""
        self._is_running = True
        await self._init_last_run_date_from_db()
        self._task = asyncio.create_task(self._scheduler_loop())
        target_h = getattr(self.settings, "TRAFFIC_MIDDAY_HOUR", 13)
        target_m = getattr(self.settings, "TRAFFIC_MIDDAY_MINUTE", 0)
        auto_pub = getattr(self.settings, "MIDDAY_DIGEST_AUTO_PUBLISH", True)
        logger.info(
            f"MiddayDigestService started (target: {target_h:02d}:{target_m:02d} local time, "
            f"auto_publish={auto_pub})."
        )

    async def stop(self) -> None:
        """Stop midday digest scheduler cleanly."""
        self._is_running = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("MiddayDigestService stopped.")

    async def _scheduler_loop(self) -> None:
        """Evaluate current time every 30 seconds and trigger midday briefing at target time."""
        target_h = getattr(self.settings, "TRAFFIC_MIDDAY_HOUR", 13)
        target_m = getattr(self.settings, "TRAFFIC_MIDDAY_MINUTE", 0)

        while self._is_running:
            try:
                now_local = datetime.datetime.now(self.settings.tz)
                today = now_local.date()

                if self._attempt_date != today:
                    self._attempts = 0
                    self._attempt_date = today
                    self._next_retry_at = None
                    self._pending_post_id = None

                if (
                    is_within_daily_window(now_local, target_h, target_m, self._CATCHUP_WINDOW_MINUTES)
                    and self._last_run_date != today
                    and self._attempts < self._MAX_DAILY_ATTEMPTS
                    and (self._next_retry_at is None or now_local >= self._next_retry_at)
                ):
                    self._attempts += 1
                    logger.info(
                        f"Midday window active ({target_h:02d}:{target_m:02d}). "
                        f"Generating Midday Traffic Briefing (attempt {self._attempts}/{self._MAX_DAILY_ATTEMPTS})..."
                    )
                    res = await self.create_and_send_midday_traffic(reuse_pending=True)
                    if res:
                        self._last_run_date = today
                        self._pending_post_id = None
                        self._next_retry_at = None
                    elif self._attempts >= self._MAX_DAILY_ATTEMPTS:
                        self._last_run_date = today
                        logger.error(
                            f"Midday traffic briefing failed after {self._MAX_DAILY_ATTEMPTS} attempts today; "
                            "skipping further retries until tomorrow."
                        )
                    else:
                        cooldown = retry_cooldown_minutes(self._attempts)
                        self._next_retry_at = now_local + datetime.timedelta(minutes=cooldown)
                        logger.warning(
                            f"create_and_send_midday_traffic failed to deliver; next retry in {cooldown}m."
                        )

            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"Error in MiddayDigest scheduler loop: {exc}")

            await asyncio.sleep(30)

    async def _deliver_midday_post(self, post_id: int) -> Optional[int]:
        """Publish or deliver an already-persisted midday traffic post."""
        from src.bot.handlers.editorial import _send_safe_message, send_editorial_card
        from src.services.publisher import get_publisher_service

        auto_publish = getattr(self.settings, "MIDDAY_DIGEST_AUTO_PUBLISH", True)
        if auto_publish:
            logger.info(f"Auto-publishing Midday Traffic #{post_id} directly to public channel {self.settings.PUBLIC_CHANNEL_ID}...")
            publisher = get_publisher_service(bot=self.bot)
            published_success = await publisher.publish_post(post_id=post_id)
            if published_success:
                logger.info(f"Midday Traffic #{post_id} published automatically to {self.settings.PUBLIC_CHANNEL_ID}!")
                channel_label = self.settings.CHANNEL_NAME or str(self.settings.PUBLIC_CHANNEL_ID)
                max_note = (
                    " + MAX"
                    if getattr(self.settings, "MAX_AUTO_CROSSPOST", False)
                    and getattr(self.settings, "MAX_BOT_TOKEN", "")
                    and getattr(self.settings, "MAX_CHANNEL_ID", "")
                    else ""
                )
                notification_text = (
                    f"☀️ <b>Обеденная сводка о пробках автоматически опубликована в канал{max_note}!</b>\n\n"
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
                        logger.warning(f"Could not send midday traffic notification to editorial chat: {notif_err}")
                return post_id
            if not getattr(self.settings, "EDITORIAL_NEWS_NOTIFICATIONS_ENABLED", True):
                logger.error(f"Failed to auto-publish Midday Traffic #{post_id}. Editorial notifications disabled; skipping fallback card.")
                return None
            logger.error(f"Failed to auto-publish Midday Traffic #{post_id}. Falling back to editorial review card.")
            review_msg_id = await send_editorial_card(bot=self.bot, post_id=post_id)
            return post_id if review_msg_id else None

        if not getattr(self.settings, "EDITORIAL_NEWS_NOTIFICATIONS_ENABLED", True):
            logger.info(f"Auto-publish and editorial notifications disabled. Midday Traffic #{post_id} stays PENDING.")
            return None
        logger.info(f"Delivering Midday Traffic #{post_id} to editorial group...")
        review_msg_id = await send_editorial_card(bot=self.bot, post_id=post_id)
        if review_msg_id:
            logger.info(f"Midday Traffic #{post_id} successfully delivered to editorial group (msg #{review_msg_id}).")
            return post_id
        logger.error(f"Failed to deliver Midday Traffic #{post_id} to editorial group.")
        return None


    async def _fetch_recent_road_incidents(self, hours: int = 3) -> str:
        """Load recent verified local road incidents from DB for honest traffic summaries."""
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
                    .limit(15)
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
            logger.debug(f"Could not fetch recent road incidents for midday digest: {exc}")
            return ""

    async def create_and_send_midday_traffic(self, reuse_pending: bool = False) -> Optional[int]:
        """Fetch live Yandex traffic, generate midday briefing, and publish/deliver."""
        try:
            post_id: Optional[int] = self._pending_post_id if reuse_pending else None
            if post_id is None:
                from src.services.morning_digest import MorningDigestService

                traffic_info = await MorningDigestService.fetch_yandex_traffic()
                if traffic_info:
                    logger.info(f"Retrieved live Yandex Traffic for Midday: {traffic_info.get('summary')}")

                incidents_summary = await self._fetch_recent_road_incidents(hours=3)
                text = await self.ai_rewriter.generate_midday_traffic(
                    incidents_summary=incidents_summary,
                    traffic_info=traffic_info,
                )

                card_path: Optional[str] = None
                if getattr(self.settings, "MIDDAY_CARD_ENABLED", True):
                    try:
                        from src.services.morning_card import fetch_open_weather_irkutsk, render_morning_card

                        now_local = datetime.datetime.now(self.settings.tz)
                        weather_data = await fetch_open_weather_irkutsk()
                        card_dir = Path(self.settings.MEDIA_DIR) / "cards"
                        card_dir.mkdir(parents=True, exist_ok=True)
                        dest = card_dir / f"midday_{now_local.strftime('%Y%m%d')}_{uuid.uuid4().hex[:6]}.jpg"
                        card_path = render_morning_card(
                            weather_data=weather_data,
                            traffic_info=traffic_info,
                            style=getattr(self.settings, "MORNING_CARD_STYLE", "dark"),
                            output_path=dest,
                            now_local=now_local,
                            period_label="ОБЕД НА ДОРОГАХ",
                        )
                    except Exception as card_exc:
                        logger.warning(f"Could not render midday traffic card (continuing text-only): {card_exc}")
                        card_path = None

                async with get_db_session() as session:
                    source_id_str = "midday_traffic"
                    stmt = select(Source).where(Source.identifier == source_id_str)
                    source_row = (await session.execute(stmt)).scalar_one_or_none()

                    if not source_row:
                        source_row = Source(
                            name="Дневные пробки «На колёсах»",
                            identifier=source_id_str,
                            source_type=SourceType.TELEGRAM_CHANNEL,
                        )
                        session.add(source_row)
                        await session.flush()

                    new_post = Post(
                        source_id=source_row.id,
                        source_url="",
                        raw_text=text,
                        title="☀️ Обед на дорогах | Пробки Иркутска",
                        cleaned_text=text,
                        moderation_status=ModerationStatus.PENDING,
                        extra_data={
                            "is_midday_traffic": True,
                            "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        },
                    )
                    session.add(new_post)
                    await session.flush()
                    if card_path:
                        session.add(
                            MediaItem(
                                post_id=new_post.id,
                                media_type=MediaType.PHOTO,
                                file_path=card_path,
                            )
                        )
                    await session.commit()
                    post_id = new_post.id

                if reuse_pending:
                    self._pending_post_id = post_id
                logger.info(f"Midday Traffic #{post_id} generated.")
            else:
                logger.info(f"Retrying delivery for existing Midday Traffic #{post_id}...")

            delivered = await self._deliver_midday_post(post_id)
            if delivered and reuse_pending:
                self._pending_post_id = None
            return delivered

        except Exception as exc:
            logger.error(f"Failed to generate midday traffic digest: {exc}")
            return None

