"""Autonomous Telegram post metrics collector & weekly owner DM analytics report.

- Every 6 hours, polls published posts via Telethon (`views`, `forwards`, `reactions`)
  and saves them into `Post.extra_data["tg_metrics"]`.
- Every Sunday at `ANALYTICS_REPORT_HOUR` (default 20:00 local time), sends a concise
  «Отчёт главреда» exclusively to `settings.OWNER_CHAT_ID` in private DM.
"""

from __future__ import annotations

import asyncio
import datetime
import html as html_lib
from collections import defaultdict
from typing import Any, Callable, Dict, List, Optional, Tuple

from aiogram import Bot
from aiogram.enums import ParseMode
from loguru import logger
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from src.config import Settings, get_settings
from src.database.models import ModerationStatus, Post
from src.database.session import get_db_session
from src.utils.schedule_window import is_within_daily_window

_CATEGORY_LABELS_RU: Dict[str, str] = {
    "regional_incident": "ДТП и инциденты",
    "municipal_roadwork": "Дорожные работы",
    "eyewitness_complaint": "Народный контроль",
    "road_curiosity": "Автоюмор / курьёзы",
    "federal_irkutsk": "Федералка для Иркутска",
    "federal_auto_news": "Федеральные новости",
    "car_release": "Новинки автопрома",
    "unknown": "Без категории",
}


def _count_reactions(msg: Any) -> int:
    """Safely sum total reaction counts from a Telethon Message object."""
    reactions = getattr(msg, "reactions", None)
    if not reactions:
        return 0
    results = getattr(reactions, "results", None) or []
    total = 0
    for rc in results:
        total += int(getattr(rc, "count", 0) or 0)
    return total


def _virality_score(views: int, forwards: int, reactions: int) -> float:
    return forwards * 3.0 + reactions * 1.0 + views / 100.0


def _smart_truncate(text: str, max_len: int = 58) -> str:
    """Truncate text cleanly on a word boundary with ellipsis."""
    clean = " ".join((text or "").split()).strip()
    if len(clean) <= max_len:
        return clean
    cut = clean[: max_len - 1].rsplit(" ", 1)[0].rstrip(",;:-—")
    if len(cut) < max_len // 2:
        cut = clean[: max_len - 1].rstrip()
    return cut + "…"


def _clean_source_name(name: str, max_len: int = 32) -> str:
    """Shorten noisy Telegram channel names (strip trailing '| subtitle')."""
    raw = (name or "Неизвестный источник").strip()
    if "|" in raw and len(raw) > max_len:
        raw = raw.split("|", 1)[0].strip()
    return _smart_truncate(raw, max_len=max_len)


def _fmt_int(n: int) -> str:
    return f"{n:,}".replace(",", " ")


def _plural_ru(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not (12 <= n % 100 <= 14):
        return few
    return many


def build_weekly_report_html(posts: List[Any], period_days: int = 7) -> str:
    """Build a clear, plain-Russian HTML summary of the channel's week."""
    total_posts = len(posts)
    if total_posts == 0:
        return (
            f"📊 <b>Итоги канала за {period_days} дн.</b>\n\n"
            "За этот период опубликованных постов не найдено."
        )

    total_views = 0
    total_forwards = 0
    total_reactions = 0
    measured_count = 0

    hot_count = 0
    poll_count = 0
    card_count = 0

    scored_posts: List[Tuple[float, int, int, int, str, int]] = []
    # category -> {"views": int, "forwards": int, "reactions": int, "count": int}
    cat_stats: Dict[str, Dict[str, int]] = defaultdict(
        lambda: {"views": 0, "forwards": 0, "reactions": 0, "count": 0}
    )
    src_stats: Dict[str, Dict[str, int]] = defaultdict(
        lambda: {"views": 0, "forwards": 0, "reactions": 0, "count": 0}
    )

    for p in posts:
        ed = getattr(p, "extra_data", None) or {}
        metrics = ed.get("tg_metrics") or {}
        views = int(metrics.get("views") or 0)
        forwards = int(metrics.get("forwards") or 0)
        reactions = int(metrics.get("reactions") or 0)
        has_metrics = bool(metrics)

        if has_metrics:
            measured_count += 1
            total_views += views
            total_forwards += forwards
            total_reactions += reactions

        if ed.get("is_hot_topic"):
            hot_count += 1
        if ed.get("auto_poll_sent") or ed.get("include_poll"):
            poll_count += 1
        if ed.get("has_cheatsheet_card") or ed.get("is_weekly_hotspots"):
            card_count += 1

        score = _virality_score(views, forwards, reactions)
        raw_title = (
            getattr(p, "title", None)
            or getattr(p, "raw_text", None)
            or f"Пост #{getattr(p, 'id', 0)}"
        ).strip()
        title_clean = html_lib.escape(_smart_truncate(raw_title.splitlines()[0], max_len=58))
        pid = int(getattr(p, "id", 0) or 0)
        scored_posts.append((score, views, forwards, reactions, title_clean, pid))

        if has_metrics:
            cat = str(ed.get("news_category") or "unknown")
            cs = cat_stats[cat]
            cs["views"] += views
            cs["forwards"] += forwards
            cs["reactions"] += reactions
            cs["count"] += 1

            src_obj = getattr(p, "source", None)
            src_name = getattr(src_obj, "name", None) if src_obj else None
            src_label = _clean_source_name(src_name or "Неизвестный источник")
            ss = src_stats[src_label]
            ss["views"] += views
            ss["forwards"] += forwards
            ss["reactions"] += reactions
            ss["count"] += 1

    avg_views = (total_views / measured_count) if measured_count else 0.0
    avg_views_round = round(avg_views)
    posts_per_day = max(1, round(total_posts / max(1, period_days)))

    lines = [
        f"📊 <b>Итоги канала за {period_days} дн.</b>",
        "",
        "<b>Главное в цифрах:</b>",
        f"• Вышло постов: <b>{total_posts}</b> (~{posts_per_day} в день)",
        f"• Просмотры: <b>{_fmt_int(total_views)}</b> (в среднем <b>{avg_views_round}</b> на пост)",
        f"• Репосты: <b>{total_forwards}</b>  ·  Реакции: <b>{total_reactions}</b>",
    ]
    if hot_count or poll_count or card_count:
        lines.append(
            f"• Авто-фичи: горячих тем — <b>{hot_count}</b>, "
            f"опросов — <b>{poll_count}</b>, карточек — <b>{card_count}</b>"
        )
    else:
        lines.append("• Новые авто-фичи (горячие темы, опросы, карточки) только запущены и скоро появятся в сводке.")

    # Top-5 posts (clean word-boundary titles, hide zero forwards/reactions)
    scored_posts.sort(key=lambda x: (x[0], x[1]), reverse=True)
    top5 = [x for x in scored_posts[:5] if x[1] > 0 or x[2] > 0 or x[3] > 0]
    if top5:
        lines.extend(["", "🏆 <b>Топ-5 постов недели:</b>"])
        for idx, (_, v, f, r, title_clean, pid) in enumerate(top5, 1):
            parts = [f"{v} просм."]
            if f > 0:
                parts.append(f"{f} {_plural_ru(f, 'репост', 'репоста', 'репостов')}")
            if r > 0:
                parts.append(f"{r} {_plural_ru(r, 'реакция', 'реакции', 'реакций')}")
            lines.append(f"{idx}. {title_clean} (#{pid}) — {', '.join(parts)}")

    # Categories breakdown (plain avg views + forwards, no mysterious decimals)
    best_cat_label: Optional[str] = None
    if cat_stats:
        ranked_cats = sorted(
            cat_stats.items(),
            key=lambda kv: (kv[1]["forwards"] * 3 + kv[1]["views"] / max(1, kv[1]["count"]), kv[1]["count"]),
            reverse=True,
        )
        best_cat_label = _CATEGORY_LABELS_RU.get(ranked_cats[0][0], ranked_cats[0][0])
        lines.extend(["", "📂 <b>По темам (вышло / как читали):</b>"])
        for cat, st in ranked_cats[:6]:
            label = _CATEGORY_LABELS_RU.get(cat, cat)
            c_avg = round(st["views"] / st["count"]) if st["count"] else 0
            extra_f = f", {st['forwards']} реп." if st["forwards"] > 0 else ""
            lines.append(f"• {html_lib.escape(label)} — {st['count']} шт. (в ср. {c_avg} просм.{extra_f})")

    # Top sources by volume + avg views
    if src_stats:
        ranked_srcs = sorted(
            src_stats.items(),
            key=lambda kv: (kv[1]["count"], kv[1]["views"]),
            reverse=True,
        )
        lines.extend(["", "📡 <b>Главные источники недели:</b>"])
        for src, st in ranked_srcs[:5]:
            s_avg = round(st["views"] / st["count"]) if st["count"] else 0
            extra_f = f", {st['forwards']} реп." if st["forwards"] > 0 else ""
            lines.append(f"• {html_lib.escape(src)} — {st['count']} шт. (в ср. {s_avg} просм.{extra_f})")

        # Flag weak sources ONLY when sample size >= 5 and avg views < 70% of channel average
        weak_srcs = [
            (src, st)
            for src, st in src_stats.items()
            if st["count"] >= 5 and avg_views > 0 and (st["views"] / st["count"]) < avg_views * 0.7
        ]
        if weak_srcs:
            weak_srcs.sort(key=lambda kv: kv[1]["views"] / kv[1]["count"])
            lines.extend(["", "⚠️ <b>Читают хуже среднего (от 5 постов):</b>"])
            for src, st in weak_srcs[:3]:
                s_avg = round(st["views"] / st["count"])
                lines.append(f"• {html_lib.escape(src)} — {st['count']} шт. (в ср. {s_avg} просм.)")

    if measured_count == 0:
        lines.extend([
            "",
            "<i>Метрики просмотров и репостов подтягиваются автоматически каждые 6 часов.</i>",
        ])
    elif best_cat_label:
        lines.extend([
            "",
            f"💡 <b>Вывод:</b> лучше всего за неделю заходила тема «{html_lib.escape(best_cat_label)}». "
            f"Темп канала — около {posts_per_day} постов в день.",
        ])

    return "\n".join(lines)


class AnalyticsReportService:
    """Periodically collects Telegram post metrics and sends weekly DM report to the owner."""

    _METRICS_INTERVAL_SECONDS = 6 * 3600
    _CATCHUP_WINDOW_MINUTES = 180

    def __init__(
        self,
        bot: Bot,
        telethon_client_getter: Optional[Callable[[], Any]] = None,
        settings: Optional[Settings] = None,
    ) -> None:
        self.bot: Bot = bot
        self.settings: Settings = settings or get_settings()
        self._get_telethon_client = telethon_client_getter
        self._metrics_task: Optional[asyncio.Task] = None
        self._report_task: Optional[asyncio.Task] = None
        self._is_running: bool = False
        self._last_report_week: Optional[tuple[int, int]] = None

    async def start(self) -> None:
        self._is_running = True
        self._metrics_task = asyncio.create_task(self._metrics_loop())
        self._report_task = asyncio.create_task(self._report_loop())
        day = int(getattr(self.settings, "ANALYTICS_REPORT_DAY_OF_WEEK", 6))
        hour = int(getattr(self.settings, "ANALYTICS_REPORT_HOUR", 20))
        owner_id = getattr(self.settings, "OWNER_CHAT_ID", None)
        logger.info(
            f"AnalyticsReportService started (metrics every 6h; weekly DM report weekday {day} at {hour:02d}:00; "
            f"OWNER_CHAT_ID={'set' if owner_id else 'not configured'})."
        )

    async def stop(self) -> None:
        self._is_running = False
        for task in (self._metrics_task, self._report_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        logger.info("AnalyticsReportService stopped.")

    async def collect_recent_metrics(self, lookback_days: int = 10) -> int:
        """Fetch views, forwards, and reactions for recently published posts via Telethon."""
        if not self._get_telethon_client:
            return 0
        client = self._get_telethon_client()
        if not client:
            return 0
        try:
            is_conn = client.is_connected()
            if not is_conn or not await client.is_user_authorized():
                logger.debug("AnalyticsReportService: Telethon client not ready; skipping metrics poll.")
                return 0
        except Exception:
            return 0

        cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=lookback_days)
        async with get_db_session() as session:
            stmt = (
                select(Post.id, Post.published_message_id)
                .where(Post.moderation_status == ModerationStatus.PUBLISHED)
                .where(Post.published_at >= cutoff)
                .where(Post.published_message_id.is_not(None))
                .order_by(Post.published_at.desc())
                .limit(200)
            )
            rows = (await session.execute(stmt)).all()

        if not rows:
            return 0

        target_raw = str(self.settings.PUBLIC_CHANNEL_ID).strip()
        target = int(target_raw) if (target_raw.startswith("-") or target_raw.isdigit()) else target_raw
        try:
            entity = await client.get_entity(target)
        except Exception as exc:
            logger.warning(f"AnalyticsReportService: could not resolve public channel {target_raw}: {exc}")
            return 0

        msg_to_post: Dict[int, int] = {int(mid): pid for pid, mid in rows if mid}
        msg_ids = list(msg_to_post.keys())
        collected: Dict[int, Dict[str, Any]] = {}
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

        for i in range(0, len(msg_ids), 50):
            batch = msg_ids[i : i + 50]
            try:
                messages = await client.get_messages(entity, ids=batch)
                if not isinstance(messages, list):
                    messages = [messages]
                for m in messages:
                    if m is None:
                        continue
                    mid = getattr(m, "id", None)
                    if mid is None or int(mid) not in msg_to_post:
                        continue
                    pid = msg_to_post[int(mid)]
                    collected[pid] = {
                        "views": int(getattr(m, "views", 0) or 0),
                        "forwards": int(getattr(m, "forwards", 0) or 0),
                        "reactions": _count_reactions(m),
                        "collected_at": now_iso,
                    }
            except Exception as batch_err:
                logger.warning(f"AnalyticsReportService: batch fetch failed: {batch_err}")

        if not collected:
            return 0

        async with get_db_session() as session:
            posts = (
                await session.execute(select(Post).where(Post.id.in_(list(collected.keys()))))
            ).scalars().all()
            for p in posts:
                m_data = collected.get(p.id)
                if m_data:
                    ed = dict(p.extra_data or {})
                    ed["tg_metrics"] = m_data
                    p.extra_data = ed
            await session.commit()

        logger.info(f"AnalyticsReportService: updated Telegram metrics for {len(collected)} published posts.")
        return len(collected)

    async def send_weekly_report_to_owner(self, target_chat_id: Optional[int] = None, period_days: int = 7) -> bool:
        """Build weekly analytics report and send exclusively to owner's private DM."""
        owner_id = target_chat_id or getattr(self.settings, "OWNER_CHAT_ID", None)
        if not owner_id:
            logger.info("AnalyticsReportService: OWNER_CHAT_ID not configured; skipping private weekly report.")
            return False

        cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=period_days)
        async with get_db_session() as session:
            stmt = (
                select(Post)
                .options(selectinload(Post.source))
                .where(Post.moderation_status == ModerationStatus.PUBLISHED)
                .where(Post.published_at >= cutoff)
                .order_by(Post.published_at.desc())
            )
            posts = list((await session.execute(stmt)).scalars().all())

        report_html = build_weekly_report_html(posts, period_days=period_days)
        try:
            await self.bot.send_message(
                chat_id=int(owner_id),
                text=report_html,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            logger.info(f"AnalyticsReportService: weekly report sent to owner DM ({owner_id}).")
            return True
        except Exception as exc:
            logger.error(f"AnalyticsReportService: failed to send report to owner DM ({owner_id}): {exc}")
            return False

    async def _metrics_loop(self) -> None:
        # Initial short wait so Telethon has time to connect after startup
        await asyncio.sleep(90)
        while self._is_running:
            try:
                await self.collect_recent_metrics()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"AnalyticsReportService metrics loop error: {exc}")
            await asyncio.sleep(self._METRICS_INTERVAL_SECONDS)

    async def _report_loop(self) -> None:
        day = int(getattr(self.settings, "ANALYTICS_REPORT_DAY_OF_WEEK", 6))
        hour = int(getattr(self.settings, "ANALYTICS_REPORT_HOUR", 20))
        while self._is_running:
            try:
                now_local = datetime.datetime.now(self.settings.tz)
                iso = now_local.isocalendar()
                current_week = (iso[0], iso[1])
                if (
                    now_local.weekday() == day
                    and is_within_daily_window(now_local, hour, 0, self._CATCHUP_WINDOW_MINUTES)
                    and self._last_report_week != current_week
                ):
                    await self.collect_recent_metrics(lookback_days=8)
                    ok = await self.send_weekly_report_to_owner()
                    if ok or not getattr(self.settings, "OWNER_CHAT_ID", None):
                        self._last_report_week = current_week
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"AnalyticsReportService report loop error: {exc}")
            await asyncio.sleep(60)
