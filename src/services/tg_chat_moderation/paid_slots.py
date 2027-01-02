"""Paid ad slots scheduler for Telegram community chat (auto-publish, auto-pin/unpin, stats)."""

from __future__ import annotations

import asyncio
import datetime
from dataclasses import dataclass
from typing import Optional

from aiogram import Bot
from loguru import logger
from sqlalchemy import func, select

from src.config import Settings, get_settings
from src.database.models import ChatPaidCampaign
from src.database.session import get_db_session


@dataclass(frozen=True, slots=True)
class PaidAdTariff:
    """Tariff specification for paid ad placements in the community chat."""

    code: str
    title: str
    price_rub: int
    total_posts: int
    pin_hours: int
    pin_count: int
    duration_days: int


TG_PAID_AD_TARIFFS: dict[str, PaidAdTariff] = {
    "single": PaidAdTariff(
        code="single",
        title="Обычный пост",
        price_rub=600,
        total_posts=1,
        pin_hours=0,
        pin_count=0,
        duration_days=1,
    ),
    "pin24": PaidAdTariff(
        code="pin24",
        title="Закреп 24 часа",
        price_rub=1000,
        total_posts=1,
        pin_hours=24,
        pin_count=1,
        duration_days=1,
    ),
    "pin48": PaidAdTariff(
        code="pin48",
        title="Закреп 48 часов",
        price_rub=1500,
        total_posts=1,
        pin_hours=48,
        pin_count=1,
        duration_days=2,
    ),
    "pack12": PaidAdTariff(
        code="pack12",
        title="Месячный пакет (12 постов)",
        price_rub=4000,
        total_posts=12,
        pin_hours=0,
        pin_count=0,
        duration_days=30,
    ),
    "pack12_pin2": PaidAdTariff(
        code="pack12_pin2",
        title="Месячный пакет + 2 закрепа",
        price_rub=5000,
        total_posts=12,
        pin_hours=24,
        pin_count=2,
        duration_days=30,
    ),
}


def compute_next_slot_time(
    base_dt: datetime.datetime,
    interval_hours: float = 60.0,
    day_start_hour: int = 10,
    day_end_hour: int = 20,
    tz: Optional[datetime.tzinfo] = None,
) -> datetime.datetime:
    """Compute the next UTC publish datetime whose local time sits strictly inside [day_start_hour, day_end_hour)."""
    target_tz = tz or datetime.timezone(datetime.timedelta(hours=8))
    utc_base = base_dt if base_dt.tzinfo else base_dt.replace(tzinfo=datetime.timezone.utc)
    candidate_local = (utc_base + datetime.timedelta(hours=interval_hours)).astimezone(target_tz)

    if candidate_local.hour < day_start_hour:
        candidate_local = candidate_local.replace(hour=day_start_hour, minute=0, second=0, microsecond=0)
    elif candidate_local.hour >= day_end_hour:
        candidate_local = (candidate_local + datetime.timedelta(days=1)).replace(
            hour=day_start_hour, minute=0, second=0, microsecond=0
        )

    return candidate_local.astimezone(datetime.timezone.utc)


def should_pin_campaign_post(
    pin_hours: int,
    pin_count: int,
    pins_used: int,
    total_posts: int,
    next_post_index: int,
) -> bool:
    """Return True if the 1-based next_post_index should be pinned."""
    if pin_hours <= 0 or pin_count <= 0 or pins_used >= pin_count:
        return False
    if pin_count == 1:
        return next_post_index == 1
    midpoint = max(2, total_posts // 2 + 1)
    return next_post_index in (1, midpoint)


class CommunityPaidAdsService:
    """Background service handling paid ad slots, auto-pin, and auto-unpin in COMMUNITY_CHAT_ID."""

    def __init__(self, bot: Bot, settings: Optional[Settings] = None) -> None:
        self.bot: Bot = bot
        self.settings: Settings = settings or get_settings()
        self._task: Optional[asyncio.Task] = None
        self._is_running: bool = False

    async def start(self) -> None:
        self._is_running = True
        self._task = asyncio.create_task(self._scheduler_loop())
        logger.info("CommunityPaidAdsService started.")

    async def stop(self) -> None:
        self._is_running = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None
        logger.info("CommunityPaidAdsService stopped.")

    async def _scheduler_loop(self) -> None:
        while self._is_running:
            try:
                await self.process_due_campaigns()
                await self.process_due_unpins()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"Error in CommunityPaidAdsService loop: {exc}")
            await asyncio.sleep(60)

    async def create_campaign(
        self,
        chat_id: int,
        tariff_code: str,
        text: str,
        created_by: Optional[int] = None,
        thread_id: Optional[int] = None,
    ) -> ChatPaidCampaign:
        """Persist a new paid ad campaign scheduled inside the daytime publishing window."""
        code = (tariff_code or "").strip().lower()
        tariff = TG_PAID_AD_TARIFFS.get(code)
        if not tariff:
            raise ValueError(f"Unknown tariff code: {tariff_code}")

        now_utc = datetime.datetime.now(datetime.timezone.utc)
        start_h = int(getattr(self.settings, "COMMUNITY_PAID_AD_DAY_START_HOUR", 10))
        end_h = int(getattr(self.settings, "COMMUNITY_PAID_AD_DAY_END_HOUR", 20))
        first_slot = compute_next_slot_time(
            now_utc,
            interval_hours=0.0,
            day_start_hour=start_h,
            day_end_hour=end_h,
            tz=self.settings.tz,
        )

        async with get_db_session() as session:
            campaign = ChatPaidCampaign(
                chat_id=int(chat_id),
                thread_id=int(thread_id) if thread_id else None,
                tariff_code=tariff.code,
                price_rub=tariff.price_rub,
                text=text.strip(),
                total_posts=tariff.total_posts,
                posts_sent=0,
                pin_hours=tariff.pin_hours,
                pin_count=tariff.pin_count,
                pins_used=0,
                next_publish_at=first_slot,
                is_active=True,
                created_by=created_by,
            )
            session.add(campaign)
            await session.commit()
            await session.refresh(campaign)
            return campaign

    async def process_due_campaigns(self, now_utc: Optional[datetime.datetime] = None) -> int:
        """Publish all active paid ad campaigns due at or before now_utc."""
        now = now_utc or datetime.datetime.now(datetime.timezone.utc)
        start_h = int(getattr(self.settings, "COMMUNITY_PAID_AD_DAY_START_HOUR", 10))
        end_h = int(getattr(self.settings, "COMMUNITY_PAID_AD_DAY_END_HOUR", 20))
        processed = 0

        async with get_db_session() as session:
            stmt = (
                select(ChatPaidCampaign)
                .where(ChatPaidCampaign.is_active.is_(True))
                .where(ChatPaidCampaign.next_publish_at.is_not(None))
                .where(ChatPaidCampaign.next_publish_at <= now)
                .order_by(ChatPaidCampaign.next_publish_at.asc())
            )
            campaigns = (await session.execute(stmt)).scalars().all()

            for camp in campaigns:
                next_index = camp.posts_sent + 1
                do_pin = should_pin_campaign_post(
                    camp.pin_hours,
                    camp.pin_count,
                    camp.pins_used,
                    camp.total_posts,
                    next_index,
                )
                send_kwargs: dict = {
                    "chat_id": int(camp.chat_id),
                    "text": camp.text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                }
                if camp.thread_id:
                    send_kwargs["message_thread_id"] = int(camp.thread_id)

                try:
                    sent = await self.bot.send_message(**send_kwargs)
                except Exception as exc:
                    camp.next_publish_at = now + datetime.timedelta(minutes=30)
                    logger.warning(
                        f"Paid ad campaign #{camp.id} send failed (retry in 30m, posts_sent preserved={camp.posts_sent}): {exc}"
                    )
                    continue

                processed += 1
                camp.posts_sent = next_index
                if do_pin and getattr(sent, "message_id", None):
                    try:
                        await self.bot.pin_chat_message(
                            chat_id=int(camp.chat_id),
                            message_id=int(sent.message_id),
                            disable_notification=False,
                        )
                        camp.active_pin_message_id = int(sent.message_id)
                        camp.unpin_at = now + datetime.timedelta(hours=int(camp.pin_hours))
                        camp.pins_used += 1
                    except Exception as pin_err:
                        logger.warning(f"Paid ad campaign #{camp.id} pin failed: {pin_err}")

                if camp.posts_sent >= camp.total_posts:
                    camp.is_active = False
                    camp.next_publish_at = None
                else:
                    camp.next_publish_at = compute_next_slot_time(
                        now,
                        interval_hours=60.0,
                        day_start_hour=start_h,
                        day_end_hour=end_h,
                        tz=self.settings.tz,
                    )

            await session.commit()

        return processed

    async def process_due_unpins(self, now_utc: Optional[datetime.datetime] = None) -> int:
        """Unpin expired paid ad messages."""
        now = now_utc or datetime.datetime.now(datetime.timezone.utc)
        unpinned = 0

        async with get_db_session() as session:
            stmt = (
                select(ChatPaidCampaign)
                .where(ChatPaidCampaign.active_pin_message_id.is_not(None))
                .where(ChatPaidCampaign.unpin_at.is_not(None))
                .where(ChatPaidCampaign.unpin_at <= now)
            )
            campaigns = (await session.execute(stmt)).scalars().all()

            for camp in campaigns:
                pin_msg_id = camp.active_pin_message_id
                if pin_msg_id is None:
                    camp.unpin_at = None
                    continue
                try:
                    await self.bot.unpin_chat_message(
                        chat_id=int(camp.chat_id),
                        message_id=int(pin_msg_id),
                    )
                    unpinned += 1
                except Exception as exc:
                    logger.warning(f"Paid ad campaign #{camp.id} unpin failed: {exc}")
                finally:
                    camp.active_pin_message_id = None
                    camp.unpin_at = None

            await session.commit()

        return unpinned

    async def get_stats_text(self, chat_id: int, days: int = 7) -> str:
        """Build a concise HTML revenue and active-campaigns report."""
        cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=max(1, days))
        async with get_db_session() as session:
            total_rev = (
                await session.execute(
                    select(func.coalesce(func.sum(ChatPaidCampaign.price_rub), 0))
                    .where(ChatPaidCampaign.chat_id == int(chat_id))
                    .where(ChatPaidCampaign.created_at >= cutoff)
                )
            ).scalar_one()
            total_count = (
                await session.execute(
                    select(func.count(ChatPaidCampaign.id))
                    .where(ChatPaidCampaign.chat_id == int(chat_id))
                    .where(ChatPaidCampaign.created_at >= cutoff)
                )
            ).scalar_one()
            active_count = (
                await session.execute(
                    select(func.count(ChatPaidCampaign.id))
                    .where(ChatPaidCampaign.chat_id == int(chat_id))
                    .where(ChatPaidCampaign.is_active.is_(True))
                )
            ).scalar_one()

        rev_str = f"{int(total_rev):,}".replace(",", " ")
        return (
            f"💰 <b>Статистика рекламы в чате ({days} дн.)</b>\n"
            f"• Кампаний создано: <b>{int(total_count)}</b>\n"
            f"• Активных сейчас: <b>{int(active_count)}</b>\n"
            f"• Выручка: <b>{rev_str} ₽</b>"
        )

    async def get_active_campaigns(self, chat_id: int, limit: int = 5) -> list[ChatPaidCampaign]:
        """Return currently active paid ad campaigns for the given chat."""
        async with get_db_session() as session:
            stmt = (
                select(ChatPaidCampaign)
                .where(ChatPaidCampaign.chat_id == int(chat_id))
                .where(ChatPaidCampaign.is_active.is_(True))
                .order_by(ChatPaidCampaign.id.desc())
                .limit(max(1, limit))
            )
            return list((await session.execute(stmt)).scalars().all())

    async def cancel_campaign(self, chat_id: int, campaign_id: int) -> bool:
        """Stop an active paid ad campaign; returns True if it was active and cancelled."""
        async with get_db_session() as session:
            stmt = (
                select(ChatPaidCampaign)
                .where(ChatPaidCampaign.chat_id == int(chat_id))
                .where(ChatPaidCampaign.id == int(campaign_id))
                .where(ChatPaidCampaign.is_active.is_(True))
            )
            camp = (await session.execute(stmt)).scalar_one_or_none()
            if camp is None:
                return False
            camp.is_active = False
            await session.commit()
            return True
