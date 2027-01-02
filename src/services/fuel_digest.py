"""Service to generate and schedule the weekly 'Топливная неделя' fuel price review.

Fetches real-time retail fuel prices from https://fuelprice.ru/irkutsk across the 4 key
regional chains (Роснефть, КрайсНефть, БРК, ОМНИ), compares against the previous week's
saved snapshot to calculate exact deltas, and schedules/delivers the review card.
Triggered once per week (default: Wednesday 10:00) or on demand via /fuel command.
"""

from __future__ import annotations

import asyncio
import datetime
import html as html_lib
import re
import shutil
import statistics
import uuid
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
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
from src.services.fuel_cover import detect_fuel_trend, get_or_render_fuel_cover, render_fuel_index_card

FUELPRICE_IRKUTSK_URL = "https://fuelprice.ru/irkutsk"
_TARGET_CHAINS: Tuple[str, ...] = ("Роснефть", "КрайсНефть", "БРК", "ОМНИ")
_CARD_SPLIT_RE = re.compile(
    r'<div\s+class="bg-white[^"]*rounded-lg\s+shadow-md\s+p-4\s+flex\s+flex-col">',
    re.IGNORECASE,
)
_HEADER_RE = re.compile(r'<p\s+class="text-lg\s+font-semibold\s+link"[^>]*>(.*?)</p>', re.S | re.I)
_PRICE_ITEM_RE = re.compile(
    r'<span[^>]*product_name[^>]*>(.*?)</span>\s*:\s*<span[^>]*>([\d.,]+)</span>\s*₽'
    r'(?:\s*<small[^>]*>(.*?)</small>)?',
    re.S | re.I,
)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")


def _detect_chain_name(header_text: str, card_plain: str) -> Optional[str]:
    """Map a fuelprice.ru station card to one of the 4 canonical regional chains."""
    combo = f"{header_text} | {card_plain}"
    if re.search(r"роснефт|рн-карт", combo, re.IGNORECASE):
        return "Роснефть"
    if re.search(r"крайснефт", combo, re.IGNORECASE):
        return "КрайсНефть"
    if re.search(r"\bбрк\b", combo, re.IGNORECASE):
        return "БРК"
    if re.search(r"\bомни\b", combo, re.IGNORECASE):
        return "ОМНИ"
    return None


def _normalize_fuel_key(raw_product: str) -> Optional[str]:
    """Normalize fuelprice.ru product label into canonical fuel type."""
    p = raw_product.strip().lower()
    if p == "аи-92":
        return "АИ-92"
    if p == "аи-95":
        return "АИ-95"
    if p == "аи-98":
        return "АИ-98"
    if p == "аи-100":
        return "АИ-100"
    if p in ("дт", "дт2"):
        return "ДТ"
    if "газ" in p and "спбт" in p:
        return "Газ СПБТ"
    return None


def _parse_iso_date(date_str: str) -> Optional[datetime.date]:
    try:
        return datetime.date.fromisoformat(date_str.strip())
    except Exception:
        return None


def parse_fuelprice_irkutsk_html(raw_html: str) -> Dict[str, Any]:
    """Parse https://fuelprice.ru/irkutsk HTML and aggregate representative retail prices per chain."""
    cards = _CARD_SPLIT_RE.split(raw_html)[1:]
    chain_obs: Dict[str, Dict[str, List[Tuple[str, float]]]] = defaultdict(lambda: defaultdict(list))
    all_dates: List[str] = []

    for card in cards:
        header_match = _HEADER_RE.search(card)
        header_text = html_lib.unescape(_TAG_STRIP_RE.sub("", header_match.group(1))).strip() if header_match else ""
        card_plain = re.sub(r"\s+", " ", html_lib.unescape(_TAG_STRIP_RE.sub(" ", card)))
        chain = _detect_chain_name(header_text, card_plain)
        if not chain:
            continue

        for raw_prod, price_str, raw_date in _PRICE_ITEM_RE.findall(card):
            fuel_key = _normalize_fuel_key(html_lib.unescape(raw_prod))
            if not fuel_key:
                continue
            try:
                price_val = round(float(price_str.replace(",", ".")), 2)
            except ValueError:
                continue
            if price_val <= 0 or price_val > 500:
                continue
            dt_clean = (raw_date or "").strip()
            if dt_clean:
                all_dates.append(dt_clean)
            chain_obs[chain][fuel_key].append((dt_clean, price_val))

    chains_out: Dict[str, Dict[str, float]] = {}
    for chain in _TARGET_CHAINS:
        fuel_map = chain_obs.get(chain)
        if not fuel_map:
            continue
        aggregated: Dict[str, float] = {}
        for fuel_key in ("АИ-92", "АИ-95", "АИ-100", "АИ-98", "ДТ"):
            obs = fuel_map.get(fuel_key)
            if not obs:
                continue

            dated = [(d, _parse_iso_date(d), p) for d, p in obs]
            valid_dates = [dt for _, dt, _ in dated if dt is not None]
            if valid_dates:
                max_dt = max(valid_dates)
                latest_only = [p for _, dt, p in dated if dt == max_dt]
                if len(latest_only) >= 3:
                    chosen_prices = latest_only
                else:
                    recent_cutoff = max_dt - datetime.timedelta(days=3)
                    recent = [p for _, dt, p in dated if dt is not None and dt >= recent_cutoff]
                    chosen_prices = recent or latest_only
            else:
                chosen_prices = [p for _, p in obs]

            counts = Counter(chosen_prices)
            top_freq = counts.most_common(1)[0][1]
            top_candidates = [price for price, freq in counts.items() if freq == top_freq]
            representative = top_candidates[0] if len(top_candidates) == 1 else round(statistics.median(top_candidates), 2)
            aggregated[fuel_key] = representative

        if aggregated:
            chains_out[chain] = aggregated

    latest_date_str = max(all_dates) if all_dates else ""
    return {
        "source_url": FUELPRICE_IRKUTSK_URL,
        "updated_date": latest_date_str,
        "stations_parsed": len(cards),
        "chains": chains_out,
    }


async def fetch_fuelprice_irkutsk(
    url: str = FUELPRICE_IRKUTSK_URL,
    timeout: float = 20.0,
    retries: int = 2,
) -> Optional[Dict[str, Any]]:
    """Fetch and parse live retail fuel prices from https://fuelprice.ru/irkutsk."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "ru-RU,ru;q=0.9",
    }
    for attempt in range(1, retries + 1):
        try:
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
                resp = await client.get(url, headers=headers)
                if resp.status_code != 200:
                    logger.warning(f"fuelprice.ru returned HTTP {resp.status_code} on attempt {attempt}/{retries}")
                    if attempt < retries:
                        await asyncio.sleep(2.0 * attempt)
                        continue
                    return None
                snapshot = parse_fuelprice_irkutsk_html(resp.text)
                if snapshot.get("chains"):
                    logger.info(
                        f"Fetched live fuel prices from {url} (date={snapshot.get('updated_date')}, "
                        f"stations={snapshot.get('stations_parsed')}, chains={list(snapshot['chains'].keys())})"
                    )
                    return snapshot
                logger.warning(f"fuelprice.ru HTML parsed 0 chains on attempt {attempt}/{retries}")
        except Exception as exc:
            logger.warning(f"Error fetching {url} (attempt {attempt}/{retries}): {exc}")
            if attempt < retries:
                await asyncio.sleep(2.0 * attempt)
    return None


def _format_rub(value: float) -> str:
    """Format price in Russian style (e.g. 68,40 or 124)."""
    if abs(value - round(value)) < 1e-6:
        return f"{int(round(value))}"
    return f"{value:.2f}".replace(".", ",")


def compute_snapshot_trend(
    snapshot: Dict[str, Any],
    prev_snapshot: Optional[Dict[str, Any]],
) -> Optional[str]:
    """Compute exact market trend ('up', 'down', 'stable') from real week-over-week price deltas."""
    if not prev_snapshot:
        return None
    cur_chains = snapshot.get("chains") or {}
    prev_chains = prev_snapshot.get("chains") or {}
    deltas: List[float] = []
    for chain, fuels in cur_chains.items():
        prev_fuels = prev_chains.get(chain) or {}
        for fuel_key, cur_price in fuels.items():
            prev_price = prev_fuels.get(fuel_key)
            if isinstance(cur_price, (int, float)) and isinstance(prev_price, (int, float)):
                deltas.append(round(float(cur_price) - float(prev_price), 2))
    if not deltas:
        return None
    up_cnt = sum(1 for d in deltas if d > 0.01)
    down_cnt = sum(1 for d in deltas if d < -0.01)
    if up_cnt == 0 and down_cnt == 0:
        return "stable"
    if up_cnt >= down_cnt:
        return "up"
    return "down"


def format_fuel_context(
    snapshot: Optional[Dict[str, Any]],
    prev_snapshot: Optional[Dict[str, Any]] = None,
    custom_context: str = "",
) -> str:
    """Build strictly grounded factual context string for the Fuel Week LLM prompt."""
    parts: List[str] = []

    if snapshot and snapshot.get("chains"):
        chains: Dict[str, Dict[str, float]] = snapshot["chains"]
        updated_date = snapshot.get("updated_date") or "сегодня"
        prev_chains: Dict[str, Dict[str, float]] = (prev_snapshot or {}).get("chains") or {}
        prev_date = (prev_snapshot or {}).get("updated_date") or ""

        # Compute min/max across the 4 chains for key fuels
        extrema: Dict[str, Tuple[float, float]] = {}
        for fuel_key in ("АИ-92", "АИ-95", "ДТ"):
            vals = [fmap[fuel_key] for fmap in chains.values() if fuel_key in fmap]
            if len(vals) >= 2 and min(vals) != max(vals):
                extrema[fuel_key] = (min(vals), max(vals))

        header = f"АКТУАЛЬНЫЕ ДАННЫЕ С САЙТА fuelprice.ru/irkutsk (обновление на {updated_date}):"
        if prev_chains:
            header += f"\n(В скобках указана точная динамика по сравнению с прошлым выпуском от {prev_date or 'прошлой недели'}.)"
        parts.append(header)

        for chain in _TARGET_CHAINS:
            fmap = chains.get(chain)
            if not fmap:
                continue
            prev_fmap = prev_chains.get(chain) or {}
            lines = [f"\n{chain}:"]
            for fuel_key in ("АИ-92", "АИ-95", "АИ-100", "АИ-98", "ДТ"):
                if fuel_key not in fmap:
                    continue
                price = float(fmap[fuel_key])
                notes: List[str] = []
                if fuel_key in prev_fmap and isinstance(prev_fmap[fuel_key], (int, float)):
                    diff = round(price - float(prev_fmap[fuel_key]), 2)
                    if abs(diff) < 0.01:
                        notes.append("без изменений")
                    elif diff > 0:
                        notes.append(f"+{_format_rub(diff)} руб.")
                    else:
                        notes.append(f"-{_format_rub(abs(diff))} руб.")
                if fuel_key in extrema:
                    lo, hi = extrema[fuel_key]
                    if abs(price - lo) < 1e-6:
                        notes.append("самая низкая цена")
                    elif abs(price - hi) < 1e-6:
                        notes.append("самая высокая цена")
                note_str = f" ({', '.join(notes)})" if notes else ""
                lines.append(f"- {fuel_key}: {_format_rub(price)} руб.{note_str}")
            parts.append("\n".join(lines))

    if custom_context and custom_context.strip():
        parts.append(f"\nДополнительный комментарий редакции:\n{custom_context.strip()}")

    return "\n".join(parts).strip()


def _prepare_fuel_cover_file(trend: str, post_id: int, media_dir: Path) -> Optional[tuple[str, int]]:
    """Render/locate and copy the branded fuel cover image on a worker thread."""
    cover_file = get_or_render_fuel_cover(trend=trend)
    if cover_file and cover_file.is_file():
        media_dir.mkdir(parents=True, exist_ok=True)
        dest_filename = f"fuel_cover_{trend}_{post_id}_{uuid.uuid4().hex[:6]}.jpg"
        dest_path = media_dir / dest_filename
        shutil.copyfile(str(cover_file), str(dest_path))
        return str(dest_path), dest_path.stat().st_size
    return None


class FuelDigestService:
    """Service to automatically generate and schedule the weekly fuel review."""

    _MAX_WEEKLY_ATTEMPTS: int = 40
    _CATCHUP_WINDOW_MINUTES: int = 600
    _RETRY_COOLDOWN_MINUTES: int = 5

    def __init__(self, bot: Bot, settings: Optional[Settings] = None) -> None:
        self.bot: Bot = bot
        self.settings: Settings = settings or get_settings()
        self.ai_rewriter: AIRewriterService = get_ai_rewriter()
        self._task: Optional[asyncio.Task] = None
        self._is_running: bool = False
        self._last_run_week: Optional[tuple[int, int]] = None  # (year, week_num)
        self._attempts: int = 0
        self._attempt_week: Optional[tuple[int, int]] = None
        self._next_retry_at: Optional[datetime.datetime] = None
        self._pending_post_id: Optional[int] = None

    async def _init_last_run_week_from_db(self) -> None:
        """Query DB on startup to prevent duplicate weekly fuel digest runs on restart."""
        try:
            now_local = datetime.datetime.now(self.settings.tz)
            current_iso = now_local.isocalendar()
            current_week = (current_iso[0], current_iso[1])
            cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=7)

            async with get_db_session() as session:
                stmt = select(Post).where(Post.created_at >= cutoff).order_by(Post.id.desc())
                posts = (await session.execute(stmt)).scalars().all()
                for p in posts:
                    extra = p.extra_data or {}
                    if not extra.get("is_fuel_digest"):
                        continue
                    if p.created_at:
                        p_local = p.created_at.astimezone(self.settings.tz)
                        p_iso = p_local.isocalendar()
                        if (p_iso[0], p_iso[1]) == current_week:
                            if is_post_delivered(p):
                                self._last_run_week = current_week
                                logger.info(
                                    f"Fuel digest already delivered this week (post #{p.id}). Will not duplicate on restart."
                                )
                            else:
                                self._pending_post_id = p.id
                                logger.info(
                                    f"Found undelivered Fuel digest from this week (post #{p.id}). Will retry delivery."
                                )
                            break
        except Exception as exc:
            logger.warning(f"Could not check existing fuel digest in DB: {exc}")

    async def _load_previous_fuel_snapshot(self) -> Optional[Dict[str, Any]]:
        """Load the most recent saved fuelprice.ru snapshot from DB for week-over-week comparison."""
        try:
            cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=35)
            async with get_db_session() as session:
                stmt = (
                    select(Post)
                    .where(Post.created_at >= cutoff)
                    .order_by(Post.created_at.desc())
                    .limit(50)
                )
                posts = (await session.execute(stmt)).scalars().all()
                for p in posts:
                    extra = p.extra_data or {}
                    snap = extra.get("fuel_snapshot")
                    if extra.get("is_fuel_digest") and isinstance(snap, dict) and snap.get("chains"):
                        return snap
        except Exception as exc:
            logger.debug(f"Could not load previous fuel snapshot from DB: {exc}")
        return None

    async def start(self) -> None:
        """Start background scheduler for weekly fuel digest."""
        self._is_running = True
        await self._init_last_run_week_from_db()
        self._task = asyncio.create_task(self._scheduler_loop())
        target_day = getattr(self.settings, "FUEL_DIGEST_DAY_OF_WEEK", 2)  # Wednesday
        target_hour = getattr(self.settings, "FUEL_DIGEST_HOUR", 10)
        logger.info(
            f"FuelDigestService started (weekly target: day {target_day} at {target_hour:02d}:00 local time)."
        )

    async def stop(self) -> None:
        """Stop scheduler cleanly."""
        self._is_running = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("FuelDigestService stopped.")

    async def _scheduler_loop(self) -> None:
        """Check once per minute if today is target day of week and hour."""
        target_day = getattr(self.settings, "FUEL_DIGEST_DAY_OF_WEEK", 2)
        target_hour = getattr(self.settings, "FUEL_DIGEST_HOUR", 10)

        while self._is_running:
            try:
                now_local = datetime.datetime.now(self.settings.tz)
                iso = now_local.isocalendar()
                current_week = (iso[0], iso[1])

                if self._attempt_week != current_week:
                    self._attempts = 0
                    self._attempt_week = current_week
                    self._next_retry_at = None
                    self._pending_post_id = None

                if (
                    now_local.weekday() == target_day
                    and is_within_daily_window(now_local, target_hour, 0, self._CATCHUP_WINDOW_MINUTES)
                    and self._last_run_week != current_week
                    and self._attempts < self._MAX_WEEKLY_ATTEMPTS
                    and (self._next_retry_at is None or now_local >= self._next_retry_at)
                ):
                    self._attempts += 1
                    logger.info(
                        f"Target day and window active for Fuel Week. Generating review "
                        f"(attempt {self._attempts}/{self._MAX_WEEKLY_ATTEMPTS})..."
                    )
                    res = await self.create_and_send_digest(reuse_pending=True)
                    if res:
                        self._last_run_week = current_week
                        self._pending_post_id = None
                        self._next_retry_at = None
                    elif self._attempts >= self._MAX_WEEKLY_ATTEMPTS:
                        self._last_run_week = current_week
                        logger.error(
                            f"Fuel Week digest failed after {self._MAX_WEEKLY_ATTEMPTS} attempts this week; "
                            "skipping further retries."
                        )
                    else:
                        cooldown = retry_cooldown_minutes(self._attempts)
                        self._next_retry_at = now_local + datetime.timedelta(minutes=cooldown)
                        logger.warning(
                            f"Fuel Week digest delivery failed; next retry in {cooldown}m."
                        )

            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"Error in FuelDigest scheduler loop: {exc}")

            await asyncio.sleep(60)

    async def create_and_send_digest(
        self, custom_context: str = "", reuse_pending: bool = False
    ) -> Optional[int]:
        """Generate fuel review post grounded in https://fuelprice.ru/irkutsk and deliver review card."""
        try:
            from src.bot.handlers.editorial import send_editorial_card

            post_id: Optional[int] = self._pending_post_id if reuse_pending else None
            trend = "up"

            if post_id is None:
                live_snapshot = await fetch_fuelprice_irkutsk()
                prev_snapshot = await self._load_previous_fuel_snapshot() if live_snapshot else None
                grounded_context = format_fuel_context(
                    snapshot=live_snapshot,
                    prev_snapshot=prev_snapshot,
                    custom_context=custom_context,
                )

                digest_text = await self.ai_rewriter.generate_fuel_digest(fuel_context=grounded_context)
                trend = compute_snapshot_trend(live_snapshot, prev_snapshot) if live_snapshot else None
                if not trend:
                    trend = detect_fuel_trend(digest_text)

                async with get_db_session() as session:
                    source_id_str = "fuel_week"
                    stmt = select(Source).where(Source.identifier == source_id_str)
                    source_row = (await session.execute(stmt)).scalar_one_or_none()

                    if not source_row:
                        source_row = Source(
                            name="Топливная неделя «На колёсах»",
                            identifier=source_id_str,
                            source_type=SourceType.TELEGRAM_CHANNEL,
                        )
                        session.add(source_row)
                        await session.flush()

                    extra_payload: Dict[str, Any] = {
                        "is_fuel_digest": True,
                        "fuel_trend": trend,
                        "fuel_source_url": FUELPRICE_IRKUTSK_URL,
                        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    }
                    if live_snapshot and live_snapshot.get("chains"):
                        extra_payload["fuel_snapshot"] = live_snapshot

                    new_post = Post(
                        source_id=source_row.id,
                        source_url=FUELPRICE_IRKUTSK_URL,
                        raw_text=digest_text,
                        title="⛽ Топливная неделя | Цены на АЗС Иркутской области",
                        cleaned_text=digest_text,
                        moderation_status=ModerationStatus.PENDING,
                        extra_data=extra_payload,
                    )
                    session.add(new_post)
                    await session.flush()
                    post_id = new_post.id

                    if live_snapshot and live_snapshot.get("chains"):
                        idx_path = Path(self.settings.MEDIA_DIR) / f"fuel_index_{trend}_{post_id}_{uuid.uuid4().hex[:6]}.jpg"
                        try:
                            rendered_idx = await asyncio.to_thread(
                                render_fuel_index_card,
                                live_snapshot,
                                prev_snapshot,
                                trend,
                                idx_path,
                            )
                            cover_res = (str(rendered_idx), rendered_idx.stat().st_size) if rendered_idx.is_file() else None
                        except Exception as idx_err:
                            logger.warning(f"Fuel index card render failed, falling back to cover: {idx_err}")
                            cover_res = await asyncio.to_thread(
                                _prepare_fuel_cover_file,
                                trend,
                                post_id,
                                Path(self.settings.MEDIA_DIR),
                            )
                    else:
                        cover_res = await asyncio.to_thread(
                            _prepare_fuel_cover_file,
                            trend,
                            post_id,
                            Path(self.settings.MEDIA_DIR),
                        )
                    if cover_res is not None:
                        dest_path_str, file_size = cover_res
                        media_item = MediaItem(
                            post_id=post_id,
                            media_type=MediaType.PHOTO,
                            file_path=dest_path_str,
                            file_size=file_size,
                            order_index=0,
                        )
                        session.add(media_item)

                    await session.commit()

                if reuse_pending:
                    self._pending_post_id = post_id
                logger.info(
                    f"Fuel Digest #{post_id} (trend={trend}, live_data={bool(live_snapshot)}) "
                    "generated with branded cover. Delivering to editorial group..."
                )
            else:
                logger.info(f"Retrying delivery for existing Fuel Digest #{post_id}...")

            if getattr(self.settings, "FUEL_DIGEST_AUTO_PUBLISH", True):
                from src.services.publisher import get_publisher_service
                publisher = get_publisher_service(bot=self.bot)
                published = await publisher.publish_post(post_id=post_id)
                if published:
                    if reuse_pending:
                        self._pending_post_id = None
                    logger.info(f"Fuel Digest #{post_id} auto-published directly to public channel.")
                    return post_id
                logger.error(f"Failed to auto-publish Fuel Digest #{post_id}.")
                return None

            if not getattr(self.settings, "EDITORIAL_NEWS_NOTIFICATIONS_ENABLED", True):
                logger.info(f"Editorial notifications disabled. Fuel Digest #{post_id} stays PENDING.")
                return None
            review_msg_id = await send_editorial_card(bot=self.bot, post_id=post_id)
            if review_msg_id:
                if reuse_pending:
                    self._pending_post_id = None
                return post_id
            logger.error(f"Failed to deliver Fuel Digest #{post_id} to editorial group.")
            return None

        except Exception as exc:
            logger.error(f"Failed to generate and send fuel digest: {exc}")
            return None
