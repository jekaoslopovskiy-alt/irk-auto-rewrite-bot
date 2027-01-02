"""Service for buffering anonymized community chat messages and building highway summaries.

Filters real factual road-condition reports from Irkutsk regional highways,
excludes unanswered questions and commercial spam, and embeds a concise block
into morning and evening digests within Telegram's character limits.
"""

from __future__ import annotations

import datetime
import re
import time
from typing import List, Optional, Tuple

from loguru import logger
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from src.bot.formatting import _TRAILING_FOOTER_PATTERN, get_telegram_text_len
from src.config import Settings, get_settings
from src.database.models import CommunityChatMessage
from src.database.session import get_db_session
from src.services.ai_rewriter import AIRewriterService, get_ai_rewriter

HIGHWAYS_BLOCK_HEADER = "🛣 <b>Трассы Приангарья (из нашего чата):</b>"
_CLEANUP_INTERVAL_SECONDS = 3600.0
_last_cleanup_monotonic: float = 0.0

HIGHWAY_REGEX = re.compile(
    r"култук|байкальск|слюдянк|ангарск|шелехов|александровск|листвянк|"
    r"качугск|голоустненск|зим[аыеу]|зиминск|саянск|тулун|усол[ье]|черемхов|"
    r"улан[\s\-]?удэ|р[\s\-]?255|р[\s\-]?258|м[\s\-]?53|м[\s\-]?55|"
    r"трасс|перевал|серпантин|моты|чистые\s+ключи|выдрино|манзурк|"
    r"хомутов|смоленщин|ольхон|баянда|еланц|тайшет|братск|усть[\s\-]?орд",
    re.IGNORECASE,
)

FACTUAL_ROAD_CONDITION_REGEX = re.compile(
    r"чист|посып|голол[её]д|скользк|каток|накат|коле[яи]|туман|метел|"
    r"пург|снег|занос|пробк|затор|перекрыт|перекрыл|фур[аы]|встали|стоят|"
    r"дтп|авари|кювет|улетел|едет|едем|проехал|свободн|сух[оа]|мокр|"
    r"ограничени|дпс|гаи|экипаж|пост|ям[аы]|ремонт|грейдер|кдм",
    re.IGNORECASE,
)

QUESTION_ONLY_REGEX = re.compile(
    r"как\s+(?:сейчас\s+)?дорог|как\s+(?:сейчас\s+)?трасс|кто\s+ехал|"
    r"кто\s+едет|подскажите|что\s+на\s+трасс|есть\s+кто",
    re.IGNORECASE,
)

AD_SPAM_REGEX = re.compile(
    r"https?://|t\.me/|(?:\+7|8)[\s\-()]?\d{3}|отогрев|"
    r"эвакуатор\s+недорого|авто\s+под\s+заказ|под\s+заказ\s+из|"
    r"продам|куплю|прайс|скидк",
    re.IGNORECASE,
)


def is_highway_factual_report(text: str) -> bool:
    """Return True if text looks like a factual road-condition report about a regional highway."""
    cleaned = (text or "").strip()
    if len(cleaned) < 10:
        return False
    if AD_SPAM_REGEX.search(cleaned):
        return False
    if not HIGHWAY_REGEX.search(cleaned):
        return False
    if not FACTUAL_ROAD_CONDITION_REGEX.search(cleaned):
        return False
    if cleaned.endswith("?") or QUESTION_ONLY_REGEX.search(cleaned):
        return False
    return True


async def cleanup_old_chat_messages(ttl_hours: int = 24) -> int:
    """Delete anonymized chat buffer rows older than ttl_hours."""
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=max(1, ttl_hours))
    try:
        async with get_db_session() as session:
            stmt = delete(CommunityChatMessage).where(CommunityChatMessage.created_at < cutoff)
            result = await session.execute(stmt)
            await session.commit()
            return int(getattr(result, "rowcount", 0) or 0)
    except Exception as exc:
        logger.warning(f"Failed to cleanup old community chat messages: {exc}")
        return 0


async def record_chat_message(
    chat_id: int,
    message_id: int,
    thread_id: Optional[int],
    text: str,
    created_at: Optional[datetime.datetime] = None,
) -> bool:
    """Persist an anonymized community chat message (no PII) with throttled 24h TTL cleanup."""
    global _last_cleanup_monotonic

    cleaned = (text or "").strip()
    if len(cleaned) < 8:
        return False

    ts = created_at or datetime.datetime.now(datetime.timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=datetime.timezone.utc)

    values = {
        "chat_id": int(chat_id),
        "message_id": int(message_id),
        "thread_id": int(thread_id) if thread_id is not None else None,
        "text": cleaned[:2000],
        "created_at": ts,
    }

    try:
        async with get_db_session() as session:
            stmt = (
                pg_insert(CommunityChatMessage)
                .values(**values)
                .on_conflict_do_nothing(constraint="uq_community_chat_msg")
            )
            await session.execute(stmt)
            await session.commit()
    except Exception as exc:
        logger.warning(f"Failed to record community chat message #{message_id}: {exc}")
        return False

    now_mono = time.monotonic()
    if now_mono - _last_cleanup_monotonic >= _CLEANUP_INTERVAL_SECONDS:
        _last_cleanup_monotonic = now_mono
        await cleanup_old_chat_messages(ttl_hours=24)

    return True


async def fetch_recent_highway_reports(
    chat_id: int,
    hours: int = 10,
    limit: int = 80,
    tz: Optional[datetime.tzinfo] = None,
) -> List[Tuple[str, str]]:
    """Fetch recent factual highway reports as (HH:MM, text) tuples."""
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=max(1, hours))
    target_tz = tz or get_settings().tz

    try:
        async with get_db_session() as session:
            stmt = (
                select(CommunityChatMessage.text, CommunityChatMessage.created_at)
                .where(CommunityChatMessage.chat_id == int(chat_id))
                .where(CommunityChatMessage.created_at >= cutoff)
                .order_by(CommunityChatMessage.created_at.desc())
                .limit(limit)
            )
            rows = (await session.execute(stmt)).all()
    except Exception as exc:
        logger.warning(f"Failed to fetch recent community chat highway reports: {exc}")
        return []

    reports: List[Tuple[str, str]] = []
    for raw_text, created_at in rows:
        if not is_highway_factual_report(raw_text):
            continue
        dt = created_at
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        time_label = dt.astimezone(target_tz).strftime("%H:%M")
        reports.append((time_label, raw_text.strip()))
        if len(reports) >= 25:
            break

    return reports


async def build_highways_block(
    ai_rewriter: Optional[AIRewriterService] = None,
    settings: Optional[Settings] = None,
    hours: int = 10,
    max_bullets: int = 3,
) -> Optional[str]:
    """Build formatted 'Трассы Приангарья' HTML block from recent chat reports, or None if empty."""
    cfg = settings or get_settings()
    chat_id = getattr(cfg, "COMMUNITY_CHAT_ID", None)
    if not chat_id:
        return None

    reports = await fetch_recent_highway_reports(
        chat_id=int(chat_id),
        hours=hours,
        tz=cfg.tz,
    )
    if not reports:
        return None

    rewriter = ai_rewriter or get_ai_rewriter()
    summary = await rewriter.summarize_chat_highways(reports=reports, max_bullets=max_bullets)
    if not summary:
        return None

    return f"{HIGHWAYS_BLOCK_HEADER}\n{summary}"


def append_highways_block_safely(
    digest_text: str,
    highways_block: Optional[str],
    max_length: int,
) -> str:
    """Insert highways_block before any trailing footer without exceeding max_length UTF-16 units."""
    if not digest_text or not highways_block:
        return digest_text

    footer_match = _TRAILING_FOOTER_PATTERN.search(digest_text)
    if footer_match:
        body = digest_text[: footer_match.start()].rstrip()
        footer = footer_match.group(0)
        if not footer.startswith("\n\n"):
            footer = "\n\n" + footer.lstrip("\n")
    else:
        body = digest_text.rstrip()
        footer = ""

    lines = [line for line in highways_block.splitlines() if line.strip()]
    if len(lines) < 2:
        return digest_text

    header = lines[0]
    bullets = lines[1:]

    for keep in range(len(bullets), 0, -1):
        block = "\n".join([header] + bullets[:keep])
        candidate = f"{body}\n\n{block}{footer}"
        if get_telegram_text_len(candidate) <= max_length:
            return candidate

    return digest_text
