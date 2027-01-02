"""Publishing and automated queue distribution service.

Publishes approved news reports to the public Telegram channel with:
1. Strict Telegram caption and message length validation.
2. Resilience against TelegramNetworkError, TelegramServerError, and FloodWait (TelegramRetryAfter).
3. Plain-text fallback if entity/markdown parsing encounters invalid characters.
4. Interactive poll and UGC feedback integration.
"""

from __future__ import annotations

import asyncio
import datetime
import html
import random
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import FSInputFile, Message
from aiogram.utils.media_group import MediaGroupBuilder
from loguru import logger
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from src.bot.formatting import (
    TELEGRAM_CAPTION_MAX_LENGTH,
    append_channel_footer,
    safe_telegram_caption,
    safe_telegram_text,
    strip_all_formatting,
    strip_channel_footer,
    to_telegram_html,
)
from src.config import Settings, get_settings
from src.database.models import MediaItem, MediaType, ModerationStatus, Post, Source
from src.database.session import get_db_session


MAX_TELEGRAM_UPLOAD_BYTES = 48 * 1024 * 1024
AUTO_PUBLISH_START_HOUR = 7
AUTO_PUBLISH_END_HOUR = 22
FEDERAL_TRIGGER_RE = re.compile(
    r"утильсбор|осаго|правый\s+руль|праворуль|штраф|камер[аы]\s+пдд|техосмотр|акциз|бензин",
    re.IGNORECASE,
)
OPERATIONAL_INCIDENT_RE = re.compile(
    r"дтп|авари|столкнул|перекрыт|пробк|затор|врезал|въехал|наезд",
    re.IGNORECASE,
)
COMMUNITY_BROADCAST_COOLDOWN_HOURS = 2
EMERGENCY_ROAD_CLOSURE_RE = re.compile(
    r"перекрыт[оаы]?|перекрыли|перекрыти[ея]|нет\s+проезда|"
    r"движение\s+(?:полностью\s+)?остановлено|ограничено\s+движение|"
    r"закрыт[оа]?\s+движение|серпантин",
    re.IGNORECASE,
)


def should_broadcast_to_community_chat(
    extra: Optional[Dict[str, Any]],
    text: str,
) -> Optional[str]:
    """Return broadcast reason for community chat ('morning_digest', 'evening_traffic', 'emergency_closure') or None."""
    meta = extra or {}
    if meta.get("is_morning_digest"):
        return "morning_digest"
    if meta.get("is_evening_traffic"):
        return "evening_traffic"
    other_digests = (
        "is_midday_traffic",
        "is_evening_digest",
        "is_fuel_digest",
        "is_weekly_digest",
        "is_weekly_hotspots",
    )
    if any(meta.get(flag) for flag in other_digests):
        return None
    if EMERGENCY_ROAD_CLOSURE_RE.search(text or ""):
        return "emergency_closure"
    return None


def compute_quiet_hours_wakeup(
    local_now: datetime.datetime,
    start_hour: int = AUTO_PUBLISH_START_HOUR,
    end_hour: int = AUTO_PUBLISH_END_HOUR,
) -> Optional[datetime.datetime]:
    """Return the next local wakeup datetime if local_now falls inside quiet hours, else None."""
    if start_hour == end_hour:
        return None
    if start_hour < end_hour:
        if local_now.hour < start_hour:
            return local_now.replace(hour=start_hour, minute=0, second=0, microsecond=0)
        if local_now.hour >= end_hour:
            return (local_now + datetime.timedelta(days=1)).replace(
                hour=start_hour, minute=0, second=0, microsecond=0
            )
        return None
    # Wrap-around window (e.g., start=22, end=7)
    if end_hour <= local_now.hour < start_hour:
        return local_now.replace(hour=start_hour, minute=0, second=0, microsecond=0)
    return None


def is_operational_incident(
    extra: Optional[Dict[str, Any]],
    source_ident: str,
    text_lower: str,
) -> bool:
    """Identify operational road incidents/accidents that expire quickly."""
    cat = str((extra or {}).get("news_category") or "").lower()
    if cat == "regional_incident":
        return True
    ident = (source_ident or "").strip().lower()
    if ident in ("irkdtp", "dtp38rus") and OPERATIONAL_INCIDENT_RE.search(text_lower or ""):
        return True
    return False
IRKUTSK_SOURCE_IDENTIFIERS = {
    "irkdtp",
    "dtp38rus",
    "admirk",
    "ircity_ru",
    "perviyirk",
    "https://ircity.ru/rss/",
    "https://www.irk.ru/news/rss.xml",
}
IRKUTSK_KEYWORDS = (
    "иркутск",
    "ирк. обл",
    "ангарск",
    "братск",
    "шелехов",
    "усолье",
    "черемхово",
    "тулун",
    "тайшет",
    "саянск",
    "нижнеудинск",
    "усть-илимск",
    "усть-кут",
    "бодайбо",
    "слюдянка",
    "байкальск",
    "свирск",
    "зима",
    "байкал",
    "приангарь",
    "ольхон",
    "листвянк",
    "хомутово",
    "смоленщин",
    "маркова",
    "мегет",
    "тельма",
    "култук",
    "байкальский тракт",
    "александровский тракт",
    "качугский тракт",
    "култукский тракт",
    "голоустненский тракт",
    "академический мост",
    "глазковский мост",
    "иннокентьевский мост",
    "ново-ленино",
    "38rus",
    "38 регион",
    "р-255",
    "р-258",
    "м-53",
    "м-55",
)


class PublisherService:
    """Service managing channel publishing, scheduling loops, and queue spacing."""

    def __init__(self, bot: Bot, settings: Optional[Settings] = None) -> None:
        self.bot: Bot = bot
        self.settings: Settings = settings or get_settings()
        self._scheduler_task: Optional[asyncio.Task] = None
        self._auto_publish_task: Optional[asyncio.Task] = None
        self._is_running: bool = False
        self._queued_retry_after: Dict[int, float] = {}
        self._queued_fail_counts: Dict[int, int] = {}
        self._last_oversized_post_id: Optional[int] = None
        self._last_community_broadcast_at: Optional[datetime.datetime] = None

    async def start(self) -> None:
        """Start background scheduler loop checking for due queued posts."""
        self._is_running = True
        self._scheduler_task = asyncio.create_task(self._scheduler_loop())
        logger.info("Publisher background scheduler started.")
        if getattr(self.settings, "AUTO_PUBLISH_ENABLED", False):
            self._auto_publish_task = asyncio.create_task(self._auto_publish_loop())
            logger.info(
                "Auto-publish scheduler enabled "
                f"(interval={self.settings.AUTO_PUBLISH_INTERVAL_MINUTES}m, "
                f"max_age={self.settings.AUTO_PUBLISH_MAX_AGE_HOURS}h)."
            )
        else:
            logger.info("Auto-publish scheduler disabled.")

    async def stop(self) -> None:
        """Stop background scheduler cleanly."""
        self._is_running = False
        for task in (self._auto_publish_task, self._scheduler_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._auto_publish_task = None
        self._scheduler_task = None
        logger.info("Publisher background scheduler stopped.")

    async def _get_last_auto_publish_time(self) -> Optional[datetime.datetime]:
        """Return published_at of the most recent auto-published post, if any."""
        async with get_db_session() as session:
            stmt = (
                select(func.max(Post.published_at))
                .where(Post.extra_data["auto_published"].astext == "true")
                .where(Post.published_at.is_not(None))
            )
            result = await session.execute(stmt)
            return result.scalar_one_or_none()

    async def _select_random_auto_publish_post(
        self, exclude_ids: Optional[set[int]] = None
    ) -> Optional[int]:
        """Pick an eligible PENDING news post with maximum priority for Irkutsk Oblast."""
        now = datetime.datetime.now(datetime.timezone.utc)
        max_age_hours = int(getattr(self.settings, "AUTO_PUBLISH_MAX_AGE_HOURS", 48) or 0)
        excluded_extra_flags = {
            "is_morning_digest",
            "is_midday_traffic",
            "is_evening_traffic",
            "is_traffic_digest",
            "is_evening_digest",
            "is_fuel_digest",
            "is_weekly_digest",
            "is_weekly_hotspots",
        }
        excluded_sources = {
            "evening_digest",
            "evening_traffic",
            "evening_retro",
            "morning_traffic",
            "midday_traffic",
            "fuel_week",
            "weekly_digest",
            "weekly_hotspots",
            "dtptest",
        }

        async with get_db_session() as session:
            stmt = select(
                Post.id, Post.extra_data, Post.source_id, Post.cleaned_text, Post.raw_text, Post.created_at
            ).where(
                Post.moderation_status == ModerationStatus.PENDING,
                Post.created_at <= now,
            )
            if max_age_hours > 0:
                stmt = stmt.where(Post.created_at >= now - datetime.timedelta(hours=max_age_hours))
            if exclude_ids:
                stmt = stmt.where(Post.id.not_in(exclude_ids))
            rows = (await session.execute(stmt)).all()
            if not rows:
                return None

            source_ids = {row.source_id for row in rows if row.source_id}
            source_identifiers: Dict[int, str] = {}
            if source_ids:
                src_rows = (
                    await session.execute(
                        select(Source.id, Source.identifier).where(Source.id.in_(source_ids))
                    )
                ).all()
                source_identifiers = {
                    sid: (identifier or "").strip().lower()
                    for sid, identifier in src_rows
                }

            last_fed_dt = (
                await session.execute(
                    select(func.max(Post.published_at))
                    .where(Post.extra_data["news_category"].astext == "federal_irkutsk")
                    .where(Post.published_at.is_not(None))
                )
            ).scalar_one_or_none()
            if last_fed_dt and last_fed_dt.tzinfo is None:
                last_fed_dt = last_fed_dt.replace(tzinfo=datetime.timezone.utc)
            allow_federal_trigger = (last_fed_dt is None) or ((now - last_fed_dt).total_seconds() >= 6 * 3600)

            incident_max_age_hours = int(getattr(self.settings, "AUTO_PUBLISH_INCIDENT_MAX_AGE_HOURS", 4) or 0)
            incident_cutoff = (
                now - datetime.timedelta(hours=incident_max_age_hours)
                if incident_max_age_hours > 0
                else None
            )
            non_local_limit = int(getattr(self.settings, "AUTO_PUBLISH_NON_LOCAL_DAILY_LIMIT", 2) or 0)
            non_local_published_today = 0
            if non_local_limit > 0:
                local_now = now.astimezone(self.settings.tz)
                today_start_utc = datetime.datetime.combine(
                    local_now.date(), datetime.time.min, tzinfo=self.settings.tz
                ).astimezone(datetime.timezone.utc)
                pub_rows = (
                    await session.execute(
                        select(Post.source_id, Post.extra_data, Post.cleaned_text, Post.raw_text)
                        .where(Post.extra_data["auto_published"].astext == "true")
                        .where(Post.published_at >= today_start_utc)
                    )
                ).all()
                pub_sids = {r.source_id for r in pub_rows if r.source_id}
                pub_idents: Dict[int, str] = {}
                if pub_sids:
                    ps_rows = (
                        await session.execute(
                            select(Source.id, Source.identifier).where(Source.id.in_(pub_sids))
                        )
                    ).all()
                    pub_idents = {sid: (ident or "").strip().lower() for sid, ident in ps_rows}
                for p_sid, p_extra, p_clean, p_raw in pub_rows:
                    p_extra = p_extra or {}
                    p_cat = str(p_extra.get("news_category") or "").lower()
                    if p_cat == "federal_irkutsk":
                        continue
                    p_ident = pub_idents.get(p_sid, "") if p_sid is not None else ""
                    p_txt = (p_clean or p_raw or "").lower()
                    p_is_irk = (
                        p_ident in IRKUTSK_SOURCE_IDENTIFIERS
                        or p_ident.startswith("ugc_")
                        or "irk" in p_ident
                        or "ircity" in p_ident
                        or any(kw in p_txt for kw in IRKUTSK_KEYWORDS)
                    )
                    if not p_is_irk:
                        non_local_published_today += 1

            candidates: List[int] = []
            irkutsk_candidates: List[int] = []
            hot_candidates: List[Tuple[int, int, float, int]] = []  # (is_irk, cluster_count, ts, post_id)
            federal_trigger_candidates: List[int] = []
            expired_incidents_skipped = 0
            for post_id, extra, source_id, cleaned_text, raw_text, created_at in rows:
                extra = extra or {}
                if any(extra.get(flag) for flag in excluded_extra_flags):
                    continue
                ident = source_identifiers.get(source_id, "")
                if ident in excluded_sources or "digest" in ident:
                    continue
                text_lower = (cleaned_text or raw_text or "").lower()
                if incident_cutoff is not None and is_operational_incident(extra, ident, text_lower):
                    post_dt = created_at
                    if post_dt is not None:
                        if post_dt.tzinfo is None:
                            post_dt = post_dt.replace(tzinfo=datetime.timezone.utc)
                        if post_dt < incident_cutoff:
                            expired_incidents_skipped += 1
                            continue
                candidates.append(post_id)
                is_irkutsk_source = (
                    ident in IRKUTSK_SOURCE_IDENTIFIERS
                    or ident.startswith("ugc_")
                    or "irk" in ident
                    or "ircity" in ident
                )
                is_irkutsk_text = any(kw in text_lower for kw in IRKUTSK_KEYWORDS)
                is_irk = is_irkutsk_source or is_irkutsk_text
                if is_irk:
                    irkutsk_candidates.append(post_id)
                if extra.get("is_hot_topic"):
                    cc = int(extra.get("cluster_count") or 2)
                    ts = created_at.timestamp() if created_at else 0.0
                    hot_candidates.append((1 if is_irk else 0, cc, ts, post_id))
                if allow_federal_trigger and (
                    extra.get("news_category") == "federal_irkutsk"
                    or bool(FEDERAL_TRIGGER_RE.search(text_lower))
                ):
                    federal_trigger_candidates.append(post_id)
            if expired_incidents_skipped:
                logger.info(
                    f"Auto-publish: skipped {expired_incidents_skipped} expired operational incident(s) "
                    f"(older than {incident_max_age_hours}h)."
                )
            if not candidates:
                return None

            media_rows = (
                await session.execute(
                    select(MediaItem.post_id, MediaItem.file_path).where(
                        MediaItem.post_id.in_(candidates)
                    )
                )
            ).all()

        media_post_ids = set()
        media_sizes: Dict[int, int] = {}
        for post_id, file_path in media_rows:
            if file_path and Path(file_path).is_file():
                media_post_ids.add(post_id)
                try:
                    media_sizes[post_id] = media_sizes.get(post_id, 0) + Path(file_path).stat().st_size
                except OSError:
                    pass

        oversized_ids = {
            post_id for post_id, total_bytes in media_sizes.items() if total_bytes > MAX_TELEGRAM_UPLOAD_BYTES
        }
        if oversized_ids:
            logger.info(f"Auto-publish: excluding oversized posts (>48 MB): {sorted(oversized_ids)}")
        candidates = [pid for pid in candidates if pid not in oversized_ids]
        irkutsk_candidates = [pid for pid in irkutsk_candidates if pid not in oversized_ids]
        if not candidates:
            return None

        # Tier 1: Hot topics confirmed by >= 2 distinct sources
        valid_hot = [item for item in hot_candidates if item[3] not in oversized_ids]
        if valid_hot:
            valid_hot.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
            chosen_hot = valid_hot[0][3]
            logger.info(
                f"Auto-publish: TIER 1 hot-topic priority selected post #{chosen_hot} "
                f"(cluster_count={valid_hot[0][1]}, irkutsk={bool(valid_hot[0][0])})."
            )
            return chosen_hot

        # Tier 2: Irkutsk Oblast + capped federal_irkutsk triggers (<= 1 per 6h)
        fed_clean = [pid for pid in federal_trigger_candidates if pid not in oversized_ids]
        tier2 = list(dict.fromkeys(irkutsk_candidates + fed_clean))
        if tier2:
            priority_pool = tier2
            logger.info(
                f"Auto-publish: TIER 2 priority pool has {len(tier2)} posts "
                f"(irkutsk={len(irkutsk_candidates)}, fed_triggers={len(fed_clean)}, total={len(candidates)})."
            )
        else:
            if non_local_limit > 0 and non_local_published_today >= non_local_limit:
                logger.info(
                    f"Auto-publish: daily non-local limit reached "
                    f"({non_local_published_today}/{non_local_limit}); skipping general pool."
                )
                return None
            priority_pool = candidates
            logger.info(
                f"Auto-publish: no Tier 2 posts available; falling back to general pool ({len(candidates)})."
            )
        with_media = [pid for pid in priority_pool if pid in media_post_ids]
        pool = with_media if with_media else priority_pool
        return random.choice(pool)

    async def _auto_publish_once(self, max_attempts: int = 3) -> bool:
        """Publish one post from the pending pool (max Irkutsk priority), retrying up to max_attempts if AI rejects a raw draft."""
        tried_ids: set[int] = set()
        for attempt in range(1, max_attempts + 1):
            post_id = await self._select_random_auto_publish_post(exclude_ids=tried_ids)
            if post_id is None:
                if attempt == 1:
                    logger.info("Auto-publish: no eligible PENDING posts in pool; skipping this cycle.")
                else:
                    logger.info(f"Auto-publish: no more eligible PENDING posts after {attempt - 1} attempt(s).")
                return False

            tried_ids.add(post_id)
            claimed = False
            try:
                async with get_db_session() as session:
                    post = (await session.execute(select(Post).where(Post.id == post_id))).scalar_one_or_none()
                    if post is None or post.moderation_status != ModerationStatus.PENDING:
                        continue
                    post.moderation_status = ModerationStatus.APPROVED_NOW
                    await session.commit()
                    claimed = True

                logger.info(f"Auto-publish: attempt {attempt}/{max_attempts}, picked post #{post_id}.")
                ok = await self.publish_post(post_id=post_id)

                async with get_db_session() as session:
                    post = (await session.execute(select(Post).where(Post.id == post_id))).scalar_one_or_none()
                    if post is None:
                        return ok
                    if ok:
                        updated_extra = dict(post.extra_data or {})
                        updated_extra["auto_published"] = True
                        updated_extra["auto_published_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                        post.extra_data = updated_extra
                        await session.commit()
                        logger.info(f"Auto-publish: post #{post_id} published successfully.")
                        return True
                    if post.moderation_status == ModerationStatus.REJECTED:
                        logger.info(
                            f"Auto-publish: post #{post_id} rejected by AI filter during lazy rewrite; "
                            f"trying next candidate ({attempt}/{max_attempts})."
                        )
                        continue
                    if post.moderation_status == ModerationStatus.APPROVED_NOW:
                        post.moderation_status = ModerationStatus.PENDING
                        await session.commit()
                        logger.warning(f"Auto-publish: failed to publish post #{post_id}; returned it to PENDING.")
                return False
            except Exception as exc:
                logger.error(f"Auto-publish error for post #{post_id}: {exc}")
                if claimed:
                    try:
                        async with get_db_session() as session:
                            post = (await session.execute(select(Post).where(Post.id == post_id))).scalar_one_or_none()
                            if post and post.moderation_status == ModerationStatus.APPROVED_NOW:
                                post.moderation_status = ModerationStatus.PENDING
                                await session.commit()
                    except Exception as revert_exc:
                        logger.warning(f"Auto-publish: could not revert post #{post_id} to PENDING: {revert_exc}")
                return False
        logger.info(f"Auto-publish: reached max_attempts={max_attempts} without publishing.")
        return False

    async def _auto_publish_loop(self) -> None:
        """Publish a random pending post every AUTO_PUBLISH_INTERVAL_MINUTES, surviving restarts."""
        interval_seconds = max(1, int(self.settings.AUTO_PUBLISH_INTERVAL_MINUTES)) * 60
        startup_grace_seconds = 20.0
        now = datetime.datetime.now(datetime.timezone.utc)
        try:
            last_published = await self._get_last_auto_publish_time()
        except Exception as exc:
            logger.warning(f"Auto-publish: could not read last auto-publish time: {exc}")
            last_published = None
        if last_published is None:
            next_run = now + datetime.timedelta(seconds=startup_grace_seconds)
        else:
            if last_published.tzinfo is None:
                last_published = last_published.replace(tzinfo=datetime.timezone.utc)
            due = last_published + datetime.timedelta(seconds=interval_seconds)
            next_run = due if due > now else now + datetime.timedelta(seconds=startup_grace_seconds)

        while self._is_running:
            try:
                while self._is_running:
                    wait_seconds = (next_run - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
                    if wait_seconds <= 0:
                        break
                    await asyncio.sleep(min(wait_seconds, 5.0))
                if not self._is_running:
                    break
                tz = self.settings.tz
                local_now = datetime.datetime.now(tz)
                start_hour = int(getattr(self.settings, "AUTO_PUBLISH_START_HOUR", AUTO_PUBLISH_START_HOUR))
                end_hour = int(getattr(self.settings, "AUTO_PUBLISH_END_HOUR", AUTO_PUBLISH_END_HOUR))
                wakeup_local = compute_quiet_hours_wakeup(local_now, start_hour=start_hour, end_hour=end_hour)
                if wakeup_local is not None:
                    next_run = wakeup_local.astimezone(datetime.timezone.utc)
                    logger.info(
                        f"Auto-publish: quiet hours ({end_hour:02d}:00-{start_hour:02d}:00); "
                        f"sleeping until {wakeup_local.strftime('%d.%m %H:%M')}."
                    )
                    continue
                await self._auto_publish_once()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"Error in auto-publish scheduler loop: {exc}")
            next_run = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=interval_seconds)
        logger.info("Auto-publish scheduler stopped.")

    async def _scheduler_loop(self) -> None:
        """Periodic loop checking for due queued posts every 20 seconds."""
        while self._is_running:
            try:
                await self.process_due_queued_posts()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"Error in publisher scheduler loop: {exc}")
            await asyncio.sleep(20)

    async def process_due_queued_posts(self) -> None:
        """Query and publish any queued posts whose publish_at timestamp has arrived."""
        now = datetime.datetime.now(datetime.timezone.utc)
        async with get_db_session() as session:
            stmt = (
                select(Post.id, Post.publish_at)
                .where(Post.moderation_status == ModerationStatus.QUEUED)
                .where(Post.publish_at <= now)
                .order_by(Post.publish_at.asc())
            )
            due_rows = (await session.execute(stmt)).all()

        now_mono = time.monotonic()
        for post_id, publish_at in due_rows:
            retry_after = self._queued_retry_after.get(post_id, 0.0)
            if now_mono < retry_after:
                continue
            logger.info(f"Publishing scheduled post #{post_id} (scheduled for {publish_at})")
            ok = await self.publish_post(post_id=post_id)
            if ok:
                self._queued_retry_after.pop(post_id, None)
                self._queued_fail_counts.pop(post_id, None)
            else:
                fails = self._queued_fail_counts.get(post_id, 0) + 1
                self._queued_fail_counts[post_id] = fails
                backoff_sec = min(30.0 * (2 ** (fails - 1)), 180.0)
                self._queued_retry_after[post_id] = time.monotonic() + backoff_sec
                logger.warning(
                    f"Scheduled post #{post_id} delivery failed (attempt {fails}); "
                    f"will retry automatically in {int(backoff_sec)}s."
                )

    async def calculate_next_queue_slot(self, session: AsyncSession) -> datetime.datetime:
        """
        Calculate the next available queue timestamp with QUEUE_INTERVAL_MINUTES spacing.
        """
        now = datetime.datetime.now(datetime.timezone.utc)
        interval = datetime.timedelta(minutes=self.settings.QUEUE_INTERVAL_MINUTES)

        stmt = (
            select(func.max(Post.publish_at))
            .where(Post.moderation_status == ModerationStatus.QUEUED)
            .where(Post.publish_at > now)
        )
        result = await session.execute(stmt)
        latest_publish_at = result.scalar_one_or_none()

        if latest_publish_at:
            return latest_publish_at + interval
        return now + interval

    async def publish_post(
        self,
        post_id: int,
        session: Optional[AsyncSession] = None,
        publish_max: Optional[bool] = None,
    ) -> bool:
        """
        Publish post to public Telegram channel (and optionally cross-post to MAX)
        with clean media and retry handling.
        """
        if session is not None:
            return await self._publish_post_internal(post_id, session, publish_max=publish_max)

        prepared = await self._ensure_post_prepared_for_publish(post_id)
        if not prepared:
            return False

        # Short session 1: load post metadata and media descriptors without holding a DB connection during network I/O
        async with get_db_session() as read_session:
            loaded = await self._load_post_payload(post_id, read_session)
        if loaded is None:
            return False
        status, raw_caption, extra, media_specs = loaded
        if status == ModerationStatus.PUBLISHED:
            logger.warning(f"Post #{post_id} is already published, skipping duplicate execution.")
            return True

        target_channel = self.settings.PUBLIC_CHANNEL_ID
        sent_message_id = await self._deliver_with_retries(
            post_id=post_id,
            target_channel=target_channel,
            raw_caption=raw_caption,
            media_specs=media_specs,
        )
        if sent_message_id is None:
            await self._send_publish_failure_alert(post_id, target_channel)
            return False

        # Optional cross-post to MAX BEFORE deleting local media files
        should_crosspost_max = (
            publish_max
            if publish_max is not None
            else bool(getattr(self.settings, "MAX_AUTO_CROSSPOST", False))
        )
        max_mid: Optional[str] = None
        keep_media_for_max_retry = False
        if should_crosspost_max and not extra.get("max_published"):
            from src.services.max_publisher import get_max_publisher_service

            max_pub = get_max_publisher_service(settings=self.settings)
            if max_pub.is_configured:
                max_mid, max_err = await max_pub.send_post(
                    raw_text=raw_caption,
                    media_specs=media_specs,
                )
                if max_err:
                    keep_media_for_max_retry = True
                    logger.warning(
                        f"MAX auto-crosspost failed for post #{post_id}: {max_err}. "
                        "Preserving local media files for manual MAX retry."
                    )

        # Short session 2: mark PUBLISHED before side effects (poll / UGC feedback / disk cleanup)
        async with get_db_session() as write_session:
            post = (await write_session.execute(select(Post).where(Post.id == post_id))).scalar_one_or_none()
            if post:
                post.moderation_status = ModerationStatus.PUBLISHED
                post.published_at = datetime.datetime.now(datetime.timezone.utc)
                post.published_message_id = sent_message_id
                if max_mid:
                    updated_extra = dict(post.extra_data or {})
                    updated_extra["max_published"] = True
                    updated_extra["max_message_id"] = max_mid
                    updated_extra["max_published_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                    post.extra_data = updated_extra
                await write_session.commit()

        await self._run_post_publish_side_effects(
            post_id, target_channel, sent_message_id, extra, raw_caption=raw_caption
        )
        logger.info(f"Post #{post_id} published successfully to {target_channel} (message #{sent_message_id})")

        if not keep_media_for_max_retry:
            from src.services.media_cleaner import delete_post_media_files
            await delete_post_media_files(post_id=post_id)
        return True

    async def publish_post_with_max(self, post_id: int) -> Tuple[bool, bool, str]:
        """Publish post to BOTH Telegram and MAX channel while local media is still on disk.

        Returns ``(telegram_ok, max_ok, max_detail)``.
        """
        if not await self._ensure_post_prepared_for_publish(post_id):
            return False, False, "Пост отклонён AI-фильтром или не найден"
        async with get_db_session() as read_session:
            loaded = await self._load_post_payload(post_id, read_session)
        if loaded is None:
            return False, False, "Пост не найден"
        status, raw_caption, extra, media_specs = loaded
        if status == ModerationStatus.PUBLISHED:
            logger.warning(f"Post #{post_id} is already published in Telegram.")
            if extra.get("max_published"):
                return True, True, "already_published"
            max_ok, max_detail = await self.publish_to_max_only(post_id=post_id)
            return True, max_ok, max_detail

        target_channel = self.settings.PUBLIC_CHANNEL_ID
        sent_message_id = await self._deliver_with_retries(
            post_id=post_id,
            target_channel=target_channel,
            raw_caption=raw_caption,
            media_specs=media_specs,
        )
        if sent_message_id is None:
            await self._send_publish_failure_alert(post_id, target_channel)
            return False, False, "Ошибка публикации в Telegram"

        # Deliver to MAX while local watermarked photos/videos are still on disk
        max_ok = False
        max_detail = ""
        max_mid: Optional[str] = None
        keep_media_for_max_retry = False
        if extra.get("max_published"):
            max_ok = True
            max_detail = "already_sent"
        else:
            from src.services.max_publisher import get_max_publisher_service

            max_pub = get_max_publisher_service(settings=self.settings)
            if not max_pub.is_configured:
                max_detail = "MAX не настроен в .env"
            else:
                max_mid, max_err = await max_pub.send_post(
                    raw_text=raw_caption,
                    media_specs=media_specs,
                )
                if max_mid:
                    max_ok = True
                    max_detail = max_mid
                else:
                    max_detail = max_err or "Ошибка отправки в MAX"
                    keep_media_for_max_retry = True
                    logger.error(
                        f"Failed to cross-post #{post_id} to MAX: {max_detail}. "
                        "Preserving local media files for retry."
                    )

        async with get_db_session() as write_session:
            post = (await write_session.execute(select(Post).where(Post.id == post_id))).scalar_one_or_none()
            if post:
                post.moderation_status = ModerationStatus.PUBLISHED
                post.published_at = datetime.datetime.now(datetime.timezone.utc)
                post.published_message_id = sent_message_id
                if max_mid:
                    updated_extra = dict(post.extra_data or {})
                    updated_extra["max_published"] = True
                    updated_extra["max_message_id"] = max_mid
                    updated_extra["max_published_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                    post.extra_data = updated_extra
                await write_session.commit()

        await self._run_post_publish_side_effects(
            post_id, target_channel, sent_message_id, extra, raw_caption=raw_caption
        )
        logger.info(
            f"Post #{post_id} published to TG ({target_channel}, msg #{sent_message_id}); "
            f"MAX status: ok={max_ok} ({max_detail})"
        )

        if not keep_media_for_max_retry:
            from src.services.media_cleaner import delete_post_media_files
            await delete_post_media_files(post_id=post_id)
        return True, max_ok, max_detail

    async def publish_to_max_only(self, post_id: int) -> Tuple[bool, str]:
        """Publish an existing post to the MAX channel without modifying Telegram moderation status.

        Returns ``(success, mid_or_error_message)``.
        """
        if not await self._ensure_post_prepared_for_publish(post_id):
            return False, "Пост отклонён AI-фильтром или не найден"
        async with get_db_session() as read_session:
            loaded = await self._load_post_payload(post_id, read_session)
        if loaded is None:
            return False, "Пост не найден"
        status, raw_caption, extra, media_specs = loaded

        if extra.get("max_published"):
            return True, "already_published"

        from src.services.max_publisher import get_max_publisher_service

        max_pub = get_max_publisher_service(settings=self.settings)
        if not max_pub.is_configured:
            return False, "MAX не настроен: заполните MAX_BOT_TOKEN и MAX_CHANNEL_ID в .env и перезапустите бота."

        max_mid, max_err = await max_pub.send_post(
            raw_text=raw_caption,
            media_specs=media_specs,
        )
        if not max_mid:
            return False, max_err or "Ошибка отправки в MAX"

        async with get_db_session() as write_session:
            post = (await write_session.execute(select(Post).where(Post.id == post_id))).scalar_one_or_none()
            if post:
                updated_extra = dict(post.extra_data or {})
                updated_extra["max_published"] = True
                updated_extra["max_message_id"] = max_mid
                updated_extra["max_published_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                post.extra_data = updated_extra
                await write_session.commit()

        logger.info(f"Post #{post_id} published to MAX channel (mid={max_mid})")

        # If this post was already published to Telegram, we can now safely clean up local media files
        if status == ModerationStatus.PUBLISHED:
            from src.services.media_cleaner import delete_post_media_files
            await delete_post_media_files(post_id=post_id)

        return True, max_mid

    async def _can_send_auto_poll(self) -> bool:
        """Return True if at least AUTO_POLL_COOLDOWN_HOURS elapsed since last auto-poll."""
        cooldown_h = int(getattr(self.settings, "AUTO_POLL_COOLDOWN_HOURS", 24) or 0)
        if cooldown_h <= 0:
            return True
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        cutoff = now_utc - datetime.timedelta(hours=cooldown_h)
        async with get_db_session() as session:
            stmt = (
                select(Post.id)
                .where(Post.extra_data["auto_poll_sent"].astext == "true")
                .where(Post.published_at >= cutoff)
                .limit(1)
            )
            recent = (await session.execute(stmt)).scalar_one_or_none()
            return recent is None

    async def _ensure_post_prepared_for_publish(self, post_id: int) -> bool:
        """Run deferred AI rewrite and watermarking for lazy-ingested posts right before publishing."""
        async with get_db_session() as session:
            post = (
                await session.execute(
                    select(Post).options(selectinload(Post.source)).where(Post.id == post_id)
                )
            ).scalar_one_or_none()
            if post is None:
                return False
            extra = dict(post.extra_data or {})
            needs_ai = bool(extra.get("needs_ai_rewrite"))
            needs_wm = bool(extra.get("needs_watermark"))
            if not needs_ai and not needs_wm:
                return True
            raw_text = post.raw_text or ""
            source_name = post.source.name if post.source else None
            original_created_at = post.created_at
            media_rows = (
                await session.execute(
                    select(MediaItem).where(MediaItem.post_id == post_id).order_by(MediaItem.order_index.asc())
                )
            ).scalars().all()
            media_info = [(mr.id, mr.file_path, mr.media_type) for mr in media_rows if mr.file_path]

        ai_data: Dict[str, Any] = {}
        new_title: Optional[str] = None
        new_cleaned: Optional[str] = None
        if needs_ai and raw_text and raw_text != "[Без текста / только медиа]":
            from src.services.ai_rewriter import get_ai_rewriter
            photo_cnt = sum(1 for _, _, mt in media_info if mt == MediaType.PHOTO)
            video_cnt = sum(1 for _, _, mt in media_info if mt == MediaType.VIDEO)
            media_parts = []
            if photo_cnt:
                media_parts.append(f"фото ({photo_cnt} шт.)")
            if video_cnt:
                media_parts.append(f"видео ({video_cnt} шт.)")
            media_summary = ", ".join(media_parts) if media_parts else "без медиа"
            logger.info(f"Lazy AI rewrite: processing post #{post_id} before publish (media={media_summary})...")
            ai_data = await get_ai_rewriter().rewrite_post(
                raw_text,
                media_summary=media_summary,
                source_name=source_name,
                original_created_at=original_created_at,
                hot_cluster_count=int(extra.get("cluster_count") or 0),
                extra_source_snippets=extra.get("cluster_snippets"),
            )
            if ai_data.get("is_rejected"):
                reason = ai_data.get("rejection_reason") or "Отклонено AI-фильтром при публикации"
                logger.info(f"Lazy AI rewrite rejected post #{post_id}: {reason}")
                async with get_db_session() as session:
                    post = (await session.execute(select(Post).where(Post.id == post_id))).scalar_one_or_none()
                    if post:
                        post.moderation_status = ModerationStatus.REJECTED
                        ed = dict(post.extra_data or {})
                        ed["rejection_reason"] = reason
                        ed["ai_metadata"] = ai_data
                        ed["needs_ai_rewrite"] = False
                        post.extra_data = ed
                        await session.commit()
                from src.services.media_cleaner import delete_post_media_files
                await delete_post_media_files(post_id=post_id)
                return False
            new_title = ai_data.get("title")
            new_cleaned = ai_data.get("cleaned_text")

        updated_sizes: Dict[int, int] = {}
        if needs_wm and media_info:
            from src.services.watermark import get_watermark_service
            wm_svc = get_watermark_service()
            photo_sem = asyncio.Semaphore(3)

            async def _wm_lazy_photo(mid_val: int, path_str: str) -> None:
                async with photo_sem:
                    try:
                        await wm_svc.apply_watermark_to_image(path_str)
                        updated_sizes[mid_val] = Path(path_str).stat().st_size
                    except Exception as wm_err:
                        logger.warning(f"Lazy watermark failed for post #{post_id} ({path_str}): {wm_err}")

            lazy_photos = [
                (mid, fpath)
                for mid, fpath, mtype in media_info
                if mtype == MediaType.PHOTO and Path(fpath).is_file()
            ]
            if lazy_photos:
                await asyncio.gather(*(_wm_lazy_photo(mid, fpath) for mid, fpath in lazy_photos))

            for mid, fpath, mtype in media_info:
                if mtype != MediaType.VIDEO or not Path(fpath).is_file():
                    continue
                try:
                    await wm_svc.apply_watermark_to_video(fpath)
                    updated_sizes[mid] = Path(fpath).stat().st_size
                except Exception as wm_err:
                    logger.warning(f"Lazy watermark failed for post #{post_id} ({fpath}): {wm_err}")

        auto_poll_payload: Optional[Dict[str, Any]] = None
        if (
            needs_ai
            and isinstance(ai_data, dict)
            and getattr(self.settings, "AUTO_POLL_ENABLED", True)
            and ai_data.get("poll_worthy")
            and ai_data.get("poll_question")
            and ai_data.get("poll_options")
            and not extra.get("include_poll")
        ):
            try:
                if await self._can_send_auto_poll():
                    auto_poll_payload = {
                        "question": ai_data["poll_question"],
                        "options": ai_data["poll_options"],
                    }
                    logger.info(f"Auto-poll scheduled for post #{post_id}: {auto_poll_payload['question']}")
            except Exception as ap_err:
                logger.warning(f"Auto-poll cooldown check failed for post #{post_id}: {ap_err}")

        cheatsheet_media: Optional[Tuple[str, int]] = None
        if (
            needs_ai
            and not media_info
            and new_cleaned
            and isinstance(ai_data, dict)
            and getattr(self.settings, "CHEATSHEET_CARDS_ENABLED", True)
            and ai_data.get("news_category") in ("federal_irkutsk", "road_changes", "municipal_roadwork")
        ):
            try:
                from src.services.infographic_card import (
                    extract_cheatsheet_bullets,
                    render_cheatsheet_card,
                )
                bullets = extract_cheatsheet_bullets(new_cleaned, max_bullets=4)
                if len(bullets) >= 2:
                    badge = (
                        "ВАЖНО ДЛЯ ВОДИТЕЛЕЙ"
                        if ai_data.get("news_category") == "federal_irkutsk"
                        else "ШПАРГАЛКА ПО ДОРОГАМ"
                    )
                    card_path = Path(self.settings.MEDIA_DIR) / f"cheatsheet_{post_id}.jpg"
                    rendered = await asyncio.to_thread(
                        render_cheatsheet_card,
                        badge,
                        new_title or "Важная новость",
                        bullets,
                        card_path,
                    )
                    if rendered and rendered.is_file():
                        cheatsheet_media = (str(rendered), rendered.stat().st_size)
                        logger.info(f"Rendered cheatsheet card for post #{post_id}: {rendered.name}")
            except Exception as cs_err:
                logger.warning(f"Failed to render cheatsheet card for post #{post_id}: {cs_err}")

        async with get_db_session() as session:
            post = (await session.execute(select(Post).where(Post.id == post_id))).scalar_one_or_none()
            if post:
                if new_title:
                    post.title = new_title
                if new_cleaned:
                    post.cleaned_text = new_cleaned
                ed = dict(post.extra_data or {})
                if needs_ai:
                    ed["ai_metadata"] = ai_data
                    ed["news_category"] = ai_data.get("news_category") if isinstance(ai_data, dict) else None
                    ed["needs_ai_rewrite"] = False
                if needs_wm:
                    ed["needs_watermark"] = False
                if auto_poll_payload:
                    ed["include_poll"] = True
                    ed["auto_poll"] = True
                    ed["poll_data"] = auto_poll_payload
                if cheatsheet_media is not None:
                    ed["has_cheatsheet_card"] = True
                    session.add(
                        MediaItem(
                            post_id=post_id,
                            media_type=MediaType.PHOTO,
                            file_path=cheatsheet_media[0],
                            file_size=cheatsheet_media[1],
                            order_index=0,
                        )
                    )
                post.extra_data = ed
                if updated_sizes:
                    mrows = (await session.execute(select(MediaItem).where(MediaItem.post_id == post_id))).scalars().all()
                    for mr in mrows:
                        if mr.id in updated_sizes:
                            mr.file_size = updated_sizes[mr.id]
                await session.commit()
        return True

    async def _load_post_payload(
        self, post_id: int, session: AsyncSession
    ) -> Optional[Tuple[ModerationStatus, str, Dict[str, Any], List[Tuple[str, MediaType]]]]:
        """Load post status, caption text, extra metadata, and media file paths."""
        post = (await session.execute(select(Post).where(Post.id == post_id))).scalar_one_or_none()
        if not post:
            logger.error(f"Cannot publish post #{post_id}: Post not found")
            return None

        media_stmt = (
            select(MediaItem)
            .where(MediaItem.post_id == post_id)
            .order_by(MediaItem.order_index.asc())
        )
        media_items = (await session.execute(media_stmt)).scalars().all()
        media_specs = [(item.file_path, item.media_type) for item in media_items if item.file_path]
        raw_caption = post.cleaned_text or post.raw_text
        extra = dict(post.extra_data or {})
        return post.moderation_status, raw_caption, extra, media_specs

    async def _deliver_with_retries(
        self,
        post_id: int,
        target_channel: str,
        raw_caption: str,
        media_specs: List[Tuple[str, MediaType]],
    ) -> Optional[int]:
        """Deliver post to Telegram with HTML fallback, FloodWait, and transient network retries."""
        self._last_oversized_post_id = None
        total_media_bytes = 0
        for file_path, _ in media_specs:
            if file_path and Path(file_path).is_file():
                try:
                    total_media_bytes += Path(file_path).stat().st_size
                except OSError:
                    pass
        if total_media_bytes > MAX_TELEGRAM_UPLOAD_BYTES:
            logger.warning(
                f"Skipping post #{post_id}: media size {total_media_bytes / (1024 * 1024):.1f} MB exceeds Telegram limit."
            )
            self._last_oversized_post_id = post_id
            return None

        channel_link = getattr(self.settings, "CHANNEL_LINK", None)
        footer_template = getattr(self.settings, "CHANNEL_POST_FOOTER", None)
        caption = append_channel_footer(raw_caption, channel_link=channel_link, footer_template=footer_template)
        formatted_caption = to_telegram_html(caption)
        clean_plain_caption = strip_all_formatting(caption)

        max_attempts = 4
        for attempt in range(1, max_attempts + 1):
            try:
                return await self._send_media_specs_to_telegram(
                    target_channel=target_channel,
                    caption=formatted_caption,
                    media_specs=media_specs,
                    parse_mode="HTML",
                )
            except TelegramRetryAfter as tra:
                logger.warning(
                    f"Telegram FloodWait on publish attempt {attempt}: sleep {tra.retry_after}s"
                )
                await asyncio.sleep(tra.retry_after + 1)
            except TelegramBadRequest as tbr:
                logger.warning(f"TelegramBadRequest when publishing with HTML: {tbr}. Retrying without formatting...")
                try:
                    return await self._send_media_specs_to_telegram(
                        target_channel=target_channel,
                        caption=clean_plain_caption,
                        media_specs=media_specs,
                        parse_mode=None,
                    )
                except Exception as plain_err:
                    logger.error(f"Failed plain fallback publish attempt {attempt}: {plain_err}")
                    if "too large" in str(plain_err).lower() or "too large" in str(tbr).lower():
                        logger.warning(f"Media too large for public channel in post #{post_id}. Publishing text-only fallback...")
                        try:
                            fallback_msg = await self.bot.send_message(
                                chat_id=target_channel,
                                text=safe_telegram_text(formatted_caption, max_length=4000),
                                parse_mode="HTML",
                                disable_web_page_preview=False,
                            )
                            return fallback_msg.message_id
                        except Exception as txt_err:
                            logger.error(f"Text-only fallback publication failed: {txt_err}")
                    if attempt == max_attempts:
                        return None
            except (TelegramNetworkError, TelegramServerError) as net_err:
                err_lower = str(net_err).lower()
                if "too large" in err_lower or "request entity too large" in err_lower:
                    logger.warning(
                        f"Skipping post #{post_id}: Telegram rejected media as too large ({net_err})."
                    )
                    self._last_oversized_post_id = post_id
                    return None
                logger.warning(f"Telegram network/server error on attempt {attempt}/{max_attempts}: {net_err}")
                if attempt < max_attempts:
                    await asyncio.sleep(2 ** attempt)
                else:
                    logger.error(f"Failed to publish post #{post_id} after {attempt} attempts due to network: {net_err}")
                    return None
            except Exception as exc:
                logger.error(f"Unexpected error publishing post #{post_id}: {exc}")
                return None

        return None

    async def _run_post_publish_side_effects(
        self,
        post_id: int,
        target_channel: str,
        sent_message_id: int,
        extra: Dict[str, Any],
        raw_caption: str = "",
    ) -> None:
        """Send optional poll and UGC subscriber feedback notification after publication."""
        if extra.get("include_poll"):
            poll_info = extra.get("poll_data") or {}
            question = poll_info.get("question", "📊 Кто, по вашему мнению, виноват в ДТП?")
            options = poll_info.get(
                "options",
                [
                    "Водитель первого авто",
                    "Водитель второго авто",
                    "Дорожные службы / гололёд",
                    "Обоюдная вина / Спорно",
                ],
            )
            try:
                await self.bot.send_poll(
                    chat_id=target_channel,
                    question=question[:300],
                    options=[str(opt)[:100] for opt in options[:10]],
                    is_anonymous=True,
                )
                logger.info(f"Attached interactive poll to post #{post_id} in {target_channel}")
                if extra.get("auto_poll"):
                    try:
                        async with get_db_session() as poll_session:
                            p_row = (await poll_session.execute(select(Post).where(Post.id == post_id))).scalar_one_or_none()
                            if p_row:
                                ped = dict(p_row.extra_data or {})
                                ped["auto_poll_sent"] = True
                                ped["auto_poll_sent_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                                p_row.extra_data = ped
                                await poll_session.commit()
                    except Exception as p_err:
                        logger.warning(f"Failed to persist auto_poll_sent flag for post #{post_id}: {p_err}")
            except Exception as poll_err:
                logger.warning(f"Failed to send poll for post #{post_id}: {poll_err}")

        if extra.get("is_ugc"):
            ugc_author = extra.get("ugc_author") or {}
            author_id = ugc_author.get("id")
            if author_id:
                channel_title = self.settings.CHANNEL_NAME or "На колёсах | Иркутская область"
                post_link = None
                try:
                    chat_info = await self.bot.get_chat(target_channel)
                    if chat_info.title:
                        channel_title = chat_info.title
                    if chat_info.username:
                        post_link = f"https://t.me/{chat_info.username}/{sent_message_id}"
                except Exception as ch_err:
                    logger.debug(f"Could not resolve Telegram chat info for {target_channel}: {ch_err}")

                if not post_link:
                    ch_str = str(target_channel)
                    if ch_str.startswith("@"):
                        post_link = f"https://t.me/{ch_str.lstrip('@')}/{sent_message_id}"
                    elif ch_str.startswith("-100"):
                        post_link = f"https://t.me/c/{ch_str[4:]}/{sent_message_id}"

                link_str = f'\n\n🔗 <a href="{post_link}">Посмотреть публикацию</a>' if post_link else ""
                ch_display = channel_title if channel_title.startswith("«") else f"«{channel_title}»"
                safe_ch_display = html.escape(ch_display)

                feedback_msg = (
                    f"🎉 <b>Ваша новость опубликована в канале {safe_ch_display}!</b>\n\n"
                    f"Редакция благодарит вас за бдительность и помощь водителям Иркутска! 🤝{link_str}"
                )
                try:
                    await self.bot.send_message(
                        chat_id=author_id,
                        text=feedback_msg,
                        parse_mode="HTML",
                        disable_web_page_preview=True,
                    )
                    logger.info(f"Notified UGC author #{author_id} of published post #{post_id}")
                except Exception as fb_err:
                    logger.warning(f"Failed to send UGC publication feedback to #{author_id}: {fb_err}")

        await self.broadcast_to_community_chat(
            post_id=post_id,
            target_channel=target_channel,
            sent_message_id=sent_message_id,
            raw_text=raw_caption,
            extra=extra,
        )

    async def broadcast_to_community_chat(
        self,
        post_id: int,
        target_channel: str,
        sent_message_id: int,
        raw_text: str,
        extra: Dict[str, Any],
    ) -> bool:
        """Selectively broadcast morning/evening digests and emergency road closures to community chat."""
        if not getattr(self.settings, "COMMUNITY_BROADCAST_ENABLED", False):
            return False
        chat_id = getattr(self.settings, "COMMUNITY_CHAT_ID", None)
        if not chat_id:
            return False
        if (extra or {}).get("community_broadcast_sent"):
            return False

        reason = should_broadcast_to_community_chat(extra, raw_text)
        if not reason:
            return False

        now_utc = datetime.datetime.now(datetime.timezone.utc)
        if reason == "emergency_closure" and self._last_community_broadcast_at is not None:
            elapsed = (now_utc - self._last_community_broadcast_at).total_seconds()
            if elapsed < COMMUNITY_BROADCAST_COOLDOWN_HOURS * 3600:
                logger.info(
                    f"Skipping community chat broadcast for emergency post #{post_id}: "
                    f"cooldown active ({int(elapsed)}s < {COMMUNITY_BROADCAST_COOLDOWN_HOURS * 3600}s)."
                )
                return False

        header_map = {
            "morning_digest": "🌅 <b>Утренняя сводка в канале</b>",
            "evening_traffic": "🚦 <b>Вечерние пробки в канале</b>",
            "emergency_closure": "🚨 <b>Срочно: ограничение / перекрытие движения</b>",
        }
        header = header_map.get(reason, "📢 <b>Обновление в канале</b>")

        plain_body = strip_all_formatting(strip_channel_footer(raw_text or "")).strip()
        teaser = plain_body[:320].rstrip()
        if len(plain_body) > 320:
            teaser += "..."

        post_link: Optional[str] = None
        ch_str = str(target_channel or "")
        if ch_str.startswith("@"):
            post_link = f"https://t.me/{ch_str.lstrip('@')}/{sent_message_id}"
        elif ch_str.startswith("-100"):
            post_link = f"https://t.me/c/{ch_str[4:]}/{sent_message_id}"
        else:
            fallback_ch = (getattr(self.settings, "CHANNEL_LINK", "") or "").strip()
            if fallback_ch:
                post_link = fallback_ch

        link_line = f'\n\n🔗 <a href="{html.escape(post_link, quote=True)}">Читать полностью в канале</a>' if post_link else ""
        msg_text = f"{header}\n\n{html.escape(teaser)}{link_line}" if teaser else f"{header}{link_line}"
        msg_text = safe_telegram_text(msg_text, max_length=1000)

        thread_id = getattr(self.settings, "COMMUNITY_CHAT_ROADS_THREAD_ID", None)
        send_kwargs: Dict[str, Any] = {
            "chat_id": int(chat_id),
            "text": msg_text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if thread_id:
            send_kwargs["message_thread_id"] = int(thread_id)

        try:
            await self.bot.send_message(**send_kwargs)
            self._last_community_broadcast_at = now_utc
            logger.info(
                f"Broadcasted post #{post_id} ({reason}) to community chat {chat_id}"
                + (f" thread {thread_id}" if thread_id else "")
            )
        except Exception as exc:
            logger.warning(f"Failed to broadcast post #{post_id} to community chat {chat_id}: {exc}")
            return False

        try:
            async with get_db_session() as write_session:
                p_row = (await write_session.execute(select(Post).where(Post.id == post_id))).scalar_one_or_none()
                if p_row:
                    updated_extra = dict(p_row.extra_data or {})
                    updated_extra["community_broadcast_sent"] = True
                    updated_extra["community_broadcast_reason"] = reason
                    updated_extra["community_broadcast_at"] = now_utc.isoformat()
                    p_row.extra_data = updated_extra
                    await write_session.commit()
        except Exception as db_err:
            logger.warning(f"Failed to persist community_broadcast_sent flag for post #{post_id}: {db_err}")

        return True

    async def _send_publish_failure_alert(self, post_id: int, target_channel: str) -> None:
        if self._last_oversized_post_id == post_id:
            self._last_oversized_post_id = None
            logger.info(f"Suppressed channel-permission alert for oversized post #{post_id}.")
            return
        from src.utils.alerts import send_system_alert

        await send_system_alert(
            bot=self.bot,
            category="Ошибка публикации в канал",
            details=f"Не удалось отправить пост #{post_id} в канал {target_channel}. Проверьте права бота и доступность канала.",
        )

    async def _publish_post_internal(
        self,
        post_id: int,
        session: AsyncSession,
        publish_max: Optional[bool] = None,
    ) -> bool:
        loaded = await self._load_post_payload(post_id, session)
        if loaded is None:
            return False
        status, raw_caption, extra, media_specs = loaded
        if status == ModerationStatus.PUBLISHED:
            logger.warning(f"Post #{post_id} is already published, skipping duplicate execution.")
            return True

        target_channel = self.settings.PUBLIC_CHANNEL_ID
        sent_message_id = await self._deliver_with_retries(
            post_id=post_id,
            target_channel=target_channel,
            raw_caption=raw_caption,
            media_specs=media_specs,
        )

        if sent_message_id:
            should_crosspost_max = (
                publish_max
                if publish_max is not None
                else bool(getattr(self.settings, "MAX_AUTO_CROSSPOST", False))
            )
            max_mid: Optional[str] = None
            keep_media_for_max_retry = False
            if should_crosspost_max and not extra.get("max_published"):
                from src.services.max_publisher import get_max_publisher_service

                max_pub = get_max_publisher_service(settings=self.settings)
                if max_pub.is_configured:
                    max_mid, max_err = await max_pub.send_post(
                        raw_text=raw_caption,
                        media_specs=media_specs,
                    )
                    if max_err:
                        keep_media_for_max_retry = True
                        logger.warning(f"MAX auto-crosspost failed for post #{post_id}: {max_err}")

            post = (await session.execute(select(Post).where(Post.id == post_id))).scalar_one_or_none()
            if post:
                post.moderation_status = ModerationStatus.PUBLISHED
                post.published_at = datetime.datetime.now(datetime.timezone.utc)
                post.published_message_id = sent_message_id
                if max_mid:
                    updated_extra = dict(post.extra_data or {})
                    updated_extra["max_published"] = True
                    updated_extra["max_message_id"] = max_mid
                    updated_extra["max_published_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                    post.extra_data = updated_extra
            await session.commit()

            await self._run_post_publish_side_effects(
                post_id, target_channel, sent_message_id, extra, raw_caption=raw_caption
            )
            logger.info(f"Post #{post_id} published successfully to {target_channel} (message #{sent_message_id})")

            if not keep_media_for_max_retry:
                from src.services.media_cleaner import delete_post_media_files
                await delete_post_media_files(post_id=post_id)
            return True

        await self._send_publish_failure_alert(post_id, target_channel)
        return False

    async def publish_update_reply(self, post_id: int, update_text: str) -> Optional[int]:
        """Publish a direct reply update message in Telegram (and mirror to MAX if post was published there)."""
        async with get_db_session() as session:
            stmt = select(Post).where(Post.id == post_id)
            post = (await session.execute(stmt)).scalar_one_or_none()
            if not post or not post.published_message_id:
                logger.error(f"Cannot publish update reply: Post #{post_id} not published yet.")
                return None

            published_msg_id = post.published_message_id
            post_extra = dict(post.extra_data or {})

        target_channel = self.settings.PUBLIC_CHANNEL_ID
        reply_text = (
            f"⚡️ <b>ОБНОВЛЕНИЕ К ПОСТУ ВЫШЕ</b>\n\n"
            f"{to_telegram_html(update_text)}\n\n"
            f"#ДТП_Иркутск #Уточнение"
        )
        safe_text = safe_telegram_text(reply_text, max_length=4000)

        sent_reply_id: Optional[int] = None
        try:
            msg = await self.bot.send_message(
                chat_id=target_channel,
                text=safe_text,
                reply_to_message_id=published_msg_id,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            logger.info(f"Published update reply #{msg.message_id} to post #{post_id} in {target_channel}")
            sent_reply_id = msg.message_id
        except TelegramBadRequest:
            try:
                plain_safe = safe_telegram_text(strip_all_formatting(reply_text), max_length=4000)
                msg = await self.bot.send_message(
                    chat_id=target_channel,
                    text=plain_safe,
                    reply_to_message_id=published_msg_id,
                    parse_mode=None,
                    disable_web_page_preview=True,
                )
                sent_reply_id = msg.message_id
            except Exception as plain_err:
                logger.error(f"Failed plain update reply: {plain_err}")
                return None
        except Exception as exc:
            logger.error(f"Error publishing update reply to post #{post_id}: {exc}")
            return None

        # Mirror update reply to MAX if the original post was published to MAX
        if sent_reply_id and post_extra.get("max_published"):
            from src.services.max_publisher import get_max_publisher_service

            max_pub = get_max_publisher_service(settings=self.settings)
            if max_pub.is_configured:
                _, max_err = await max_pub.send_update_reply(
                    update_text=update_text,
                    reply_to_mid=post_extra.get("max_message_id"),
                )
                if max_err:
                    logger.warning(f"Failed to mirror update reply for post #{post_id} to MAX: {max_err}")

        return sent_reply_id

    async def _send_to_telegram(
        self,
        target_channel: str,
        caption: str,
        media_items: List[MediaItem],
        parse_mode: Optional[str] = "HTML",
    ) -> int:
        """Send single message, photo, video, or album from MediaItem ORM rows."""
        specs = [(item.file_path, item.media_type) for item in media_items if item.file_path]
        return await self._send_media_specs_to_telegram(
            target_channel=target_channel,
            caption=caption,
            media_specs=specs,
            parse_mode=parse_mode,
        )

    async def _send_media_specs_to_telegram(
        self,
        target_channel: str,
        caption: str,
        media_specs: List[Tuple[str, MediaType]],
        parse_mode: Optional[str] = "HTML",
    ) -> int:
        """
        Send single message, photo, video, or album with strict caption length bounds.
        """
        valid_media = [(fp, mt) for fp, mt in media_specs if Path(fp).is_file()]

        if not valid_media:
            msg: Message = await self.bot.send_message(
                chat_id=target_channel,
                text=safe_telegram_text(caption, max_length=4000),
                parse_mode=parse_mode,
                disable_web_page_preview=True,
            )
            return msg.message_id

        # Strict Telegram caption length guard: max 1024 characters
        safe_caption = safe_telegram_caption(caption, max_length=TELEGRAM_CAPTION_MAX_LENGTH)

        if len(valid_media) == 1:
            fpath, mtype = valid_media[0]
            file_input = FSInputFile(fpath)

            if mtype == MediaType.VIDEO:
                msg = await self.bot.send_video(
                    chat_id=target_channel,
                    video=file_input,
                    caption=safe_caption,
                    parse_mode=parse_mode,
                )
            else:
                msg = await self.bot.send_photo(
                    chat_id=target_channel,
                    photo=file_input,
                    caption=safe_caption,
                    parse_mode=parse_mode,
                )
            return msg.message_id

        # Media Group (Album) - up to 10 items
        media_group = MediaGroupBuilder(caption=safe_caption)
        for idx, (fpath, mtype) in enumerate(valid_media[:10]):
            file_input = FSInputFile(fpath)
            if mtype == MediaType.VIDEO:
                media_group.add_video(media=file_input, parse_mode=parse_mode if idx == 0 else None)
            else:
                media_group.add_photo(media=file_input, parse_mode=parse_mode if idx == 0 else None)

        sent_messages: List[Message] = await self.bot.send_media_group(
            chat_id=target_channel,
            media=media_group.build(),
        )
        return sent_messages[0].message_id


_shared_publisher: Optional[PublisherService] = None


def get_publisher_service(bot: Bot) -> PublisherService:
    """Return shared PublisherService instance."""
    global _shared_publisher
    if _shared_publisher is None or _shared_publisher.bot != bot:
        _shared_publisher = PublisherService(bot=bot)
    return _shared_publisher
