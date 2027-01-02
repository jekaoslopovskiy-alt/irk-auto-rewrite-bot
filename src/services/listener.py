"""Ingestion Service for regional channels and RSS feeds.

Combines:
1. Telethon userbot listener with resilient reconnect, album buffering, and FloodWait handling.
2. RSS news feed polling with bounded memory cache and keyword filtering.
3. Non-blocking image processing (perceptual hashing & watermark overlays).
4. Automatic deduplication and AI rewriting.
"""

from __future__ import annotations

import asyncio
from collections import deque
import datetime
import os
from pathlib import Path
import re
import time
from typing import Any, Callable, Coroutine, Dict, List, Optional, Set
import uuid
from urllib.parse import urlparse
import feedparser
import httpx
from loguru import logger
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from telethon import TelegramClient, events
from telethon.errors import FloodWaitError
from telethon.network import ConnectionTcpMTProxyRandomizedIntermediate
from telethon.sessions import StringSession
from telethon.tl.types import MessageMediaDocument, MessageMediaPhoto

from src.config import Settings, get_settings
from src.database.models import (
    MediaItem,
    MediaType,
    ModerationStatus,
    Post,
    Source,
    SourceType,
)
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




async def _record_hot_cluster_hit(
    session: Any,
    parent_post_id: int,
    source_identifier: str,
    source_name: str,
    raw_text: str,
    max_age_hours: int = 6,
) -> bool:
    """Increment hot-topic cluster metadata on parent post when a distinct source reports the same event."""
    if not parent_post_id or not source_identifier:
        return False
    parent = (
        await session.execute(
            select(Post).options(selectinload(Post.source)).where(Post.id == parent_post_id)
        )
    ).scalar_one_or_none()
    if parent is None:
        return False

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    if parent.created_at is not None:
        p_dt = parent.created_at
        if p_dt.tzinfo is None:
            p_dt = p_dt.replace(tzinfo=datetime.timezone.utc)
        if (now_utc - p_dt).total_seconds() > max_age_hours * 3600:
            return False

    parent_src_ident = (parent.source.identifier if parent.source else "") or ""
    parent_src_name = (parent.source.name if parent.source else parent_src_ident) or ""
    inc_ident = source_identifier.strip().lower()
    if inc_ident == parent_src_ident.strip().lower():
        return False

    ed = dict(parent.extra_data or {})
    cluster_sources: List[str] = list(ed.get("cluster_sources") or [])
    if parent_src_ident and parent_src_ident.strip().lower() not in [s.lower() for s in cluster_sources]:
        cluster_sources.insert(0, parent_src_ident)
    if inc_ident in [s.lower() for s in cluster_sources]:
        return False
    cluster_sources.append(source_identifier)

    cluster_names: List[str] = list(ed.get("cluster_source_names") or [])
    if parent_src_name and parent_src_name not in cluster_names:
        cluster_names.insert(0, parent_src_name)
    if source_name and source_name not in cluster_names:
        cluster_names.append(source_name)

    snippets: List[str] = list(ed.get("cluster_snippets") or [])
    snip = (raw_text or "").strip()[:300]
    if snip and snip != "[Без текста / только медиа]" and snip not in snippets and len(snippets) < 3:
        snippets.append(snip)

    ed["cluster_sources"] = cluster_sources
    ed["cluster_source_names"] = cluster_names
    ed["cluster_count"] = len(cluster_sources)
    ed["cluster_snippets"] = snippets
    if len(cluster_sources) >= 2:
        ed["is_hot_topic"] = True
        if not ed.get("hot_detected_at"):
            ed["hot_detected_at"] = now_utc.isoformat()

    parent.extra_data = ed
    logger.info(
        f"Hot-topic cluster updated for post #{parent_post_id}: "
        f"{ed['cluster_count']} distinct sources ({cluster_sources}), is_hot_topic={ed.get('is_hot_topic')}"
    )
    return True


class IngestionService:
    """Ingests reports from monitored Telegram channels and regional RSS feeds."""

    def __init__(
        self,
        on_post_ready_callback: Optional[Callable[[int], Coroutine[None, None, None]]] = None,
        bot: Optional[object] = None,
        settings: Optional[Settings] = None,
    ) -> None:
        self.settings: Settings = settings or get_settings()
        self.ai_rewriter: AIRewriterService = get_ai_rewriter()
        self.deduplicator: DeduplicationService = get_deduplication_service()
        self.watermark_service: WatermarkService = get_watermark_service()
        self.on_post_ready: Optional[Callable[[int], Coroutine[None, None, None]]] = on_post_ready_callback
        self.bot: Optional[object] = bot

        # Initialize media storage directory
        self.media_dir: Path = Path(self.settings.MEDIA_DIR)
        self.media_dir.mkdir(parents=True, exist_ok=True)

        # Telethon client initialization (with optional MTProto or HTTP/SOCKS proxy)
        session = StringSession(self.settings.TELEGRAM_SESSION_STRING or "")
        client_kwargs: Dict[str, Any] = {
            "api_id": self.settings.TELEGRAM_API_ID,
            "api_hash": self.settings.TELEGRAM_API_HASH,
        }
        mtproto_raw = (getattr(self.settings, "TELEGRAM_MTPROTO_PROXY", None) or "").strip()
        proxy_raw = (getattr(self.settings, "TELEGRAM_PROXY", None) or "").strip()

        if mtproto_raw:
            parts = mtproto_raw.split(":", 2)
            if len(parts) == 3 and parts[1].isdigit():
                mt_host, mt_port, mt_secret = parts[0].strip(), int(parts[1]), parts[2].strip()
                client_kwargs["connection"] = ConnectionTcpMTProxyRandomizedIntermediate
                client_kwargs["proxy"] = (mt_host, mt_port, mt_secret)
                logger.info(f"Configuring Telethon client via MTProto proxy: {mt_host}:{mt_port}")
            else:
                logger.warning(f"Invalid TELEGRAM_MTPROTO_PROXY format (expected host:port:secret): {mtproto_raw}")
        elif proxy_raw:
            parsed = urlparse(proxy_raw)
            scheme = (parsed.scheme or "").lower()
            if scheme in {"socks5", "socks5h"}:
                proto = "socks5"
            elif scheme in {"socks4", "socks4a"}:
                proto = "socks4"
            elif scheme in {"http", "https"}:
                proto = "http"
            else:
                proto = ""

            if proto and parsed.hostname and parsed.port:
                proxy_alive = False
                try:
                    import socket
                    with socket.create_connection((parsed.hostname, parsed.port), timeout=1.0):
                        proxy_alive = True
                except Exception:
                    proxy_alive = False

                if proxy_alive:
                    client_kwargs["proxy"] = {
                        "proxy_type": proto,
                        "addr": parsed.hostname,
                        "port": parsed.port,
                        "rdns": True,
                        "username": parsed.username,
                        "password": parsed.password,
                    }
                    logger.info(f"Configuring Telethon client via {proto} proxy: {parsed.hostname}:{parsed.port}")
                else:
                    logger.warning(
                        f"Configured TELEGRAM_PROXY {proxy_raw} is unreachable (port closed). "
                        f"Falling back to DIRECT connection for Telethon."
                    )
            else:
                logger.warning(f"Unsupported or incomplete TELEGRAM_PROXY URL for Telethon: {proxy_raw}")

        self.client: TelegramClient = TelegramClient(session, **client_kwargs)

        # In-memory album buffer: grouped_id -> list of telethon events
        self._album_buffer: Dict[int, List[events.NewMessage.Event]] = {}
        self._album_timers: Dict[int, asyncio.TimerHandle] = {}
        self._is_running: bool = False

        # Background tasks
        self._telethon_task: Optional[asyncio.Task] = None
        self._channel_poller_task: Optional[asyncio.Task] = None
        self._rss_task: Optional[asyncio.Task] = None
        self._http_client: Optional[httpx.AsyncClient] = None

        # Bounded RSS cache (prevents memory leak over long uptime)
        self._seen_rss_links: Set[str] = set()
        self._seen_rss_queue: deque[str] = deque(maxlen=2000)

        # 15-minute channel news pack poller state
        self._last_poll_time: Optional[datetime.datetime] = None
        self._channel_last_seen_ids: Dict[str, int] = {}

        # Concurrency semaphore for processing batches & lock to serialize dedup checks
        self._ai_semaphore: asyncio.Semaphore = asyncio.Semaphore(3)
        self._dedup_lock: asyncio.Lock = asyncio.Lock()
        self._poll_lock: asyncio.Lock = asyncio.Lock()
        self._entity_cache: Dict[str, Any] = {}
        self._failed_channel_until: Dict[str, float] = {}
        self._rss_fail_counts: Dict[str, int] = {}

        global _shared_ingestion_service
        _shared_ingestion_service = self

    async def start(self) -> None:
        """Start Telethon userbot listener, channel poller, and RSS polling loop."""
        self._is_running = True
        logger.info("Starting Telethon Ingestion Service...")

        self._telethon_task = asyncio.create_task(self._run_telethon())
        self._channel_poller_task = asyncio.create_task(self._run_channel_history_poller())

        if self.settings.RSS_FEEDS:
            self._rss_task = asyncio.create_task(self._run_rss_poller())

    async def stop(self) -> None:
        """Stop ingestion service, cancel tasks, and release connections cleanly."""
        self._is_running = False

        # Cancel album timers
        for timer in self._album_timers.values():
            timer.cancel()
        self._album_timers.clear()
        self._album_buffer.clear()

        # Cancel background tasks
        for task in (self._telethon_task, self._channel_poller_task, self._rss_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        # Close HTTP client
        if self._http_client and not self._http_client.is_closed:
            await self._http_client.aclose()

        # Disconnect Telethon
        if self.client.is_connected():
            await self.client.disconnect()

        logger.info("Ingestion service stopped.")

    async def _run_telethon(self) -> None:
        """Resilient runner for Telethon client with reconnect and FloodWait handling."""
        while self._is_running:
            try:
                logger.info("Connecting Telethon client...")
                await self.client.connect()

                if not await self.client.is_user_authorized():
                    if self.settings.TELEGRAM_PHONE:
                        logger.warning(
                            f"Telethon not authorized. Requesting login code for {self.settings.TELEGRAM_PHONE}..."
                        )
                        await self.client.send_code_request(self.settings.TELEGRAM_PHONE)
                        logger.warning("Please sign in or provide a pre-authorized TELEGRAM_SESSION_STRING in .env.")
                    else:
                        logger.error("Telethon session unauthorized and no phone provided.")

                    if self.bot:
                        from src.utils.alerts import send_system_alert
                        await send_system_alert(
                            self.bot,
                            "Telethon: Требуется авторизация",
                            "Сессия Telethon не авторизована. Требуется ввести код или обновить TELEGRAM_SESSION_STRING в .env.",
                        )
                    return

                logger.info("Telethon connected and authorized successfully!")

                # Safely resolve valid monitored channels
                monitored_ids: Set[int] = set()
                monitored_names: Set[str] = set()
                raw_channels = self.settings.MONITORED_CHANNELS
                if isinstance(raw_channels, str):
                    channel_list = [ch.strip() for ch in raw_channels.split(",") if ch.strip()]
                else:
                    channel_list = [str(ch).strip() for ch in raw_channels if str(ch).strip()]

                for ch in channel_list:
                    clean_name = re.sub(r"^(https?://)?t\.me/", "", ch, flags=re.IGNORECASE).strip().lstrip("@")
                    monitored_names.add(clean_name.lower())
                    try:
                        target = int(clean_name) if (clean_name.startswith("-") or clean_name.isdigit()) else clean_name
                        entity = await self.client.get_entity(target)
                        entity_id = getattr(entity, "id", None)
                        if entity_id:
                            monitored_ids.add(entity_id)
                            logger.info(f"Monitored channel resolved: '{clean_name}' -> ID {entity_id}")
                    except Exception as res_err:
                        logger.warning(f"Could not resolve channel '{clean_name}': {res_err}. Will match by username if available.")

                logger.info(
                    f"Telethon connected to {len(monitored_names)} channel names / {len(monitored_ids)} resolved IDs. "
                    f"News monitoring runs as a periodic {getattr(self.settings, 'CHANNEL_POLL_INTERVAL_MINUTES', 15)}-minute pack."
                )

                await self.client.run_until_disconnected()

            except FloodWaitError as fwe:
                logger.warning(f"Telegram FloodWait encountered in Telethon. Sleeping for {fwe.seconds + 5}s...")
                await asyncio.sleep(fwe.seconds + 5)
            except (ConnectionError, OSError) as conn_err:
                logger.warning(f"Telethon connection dropped: {conn_err}. Reconnecting in 10s...")
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"Unexpected Telethon error: {exc}. Retrying in 15s...")
                await asyncio.sleep(15)

    @staticmethod
    def _to_utc(dt: Optional[datetime.datetime]) -> Optional[datetime.datetime]:
        """Normalize datetime to timezone-aware UTC."""
        if dt is None:
            return None
        if dt.tzinfo is None:
            return dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc)

    async def _run_channel_history_poller(self) -> None:
        """Periodically poll monitored channels for recent posts (every 15 minutes)."""
        poll_interval_mins = getattr(self.settings, "CHANNEL_POLL_INTERVAL_MINUTES", 15)
        poll_interval_secs = max(60, poll_interval_mins * 60)
        logger.info(
            f"Channel news pack poller initialized: interval={poll_interval_mins}m ({poll_interval_secs}s)."
        )

        # Initial wait (10s) to allow Telethon connection to authenticate
        await asyncio.sleep(10)

        while self._is_running:
            loop_start = asyncio.get_running_loop().time()
            try:
                if self.client.is_connected() and await self.client.is_user_authorized():
                    logger.info(f"Executing {poll_interval_mins}-minute channel poll to collect news pack...")
                    await asyncio.wait_for(self.poll_and_dispatch_news_pack(), timeout=600.0)
                else:
                    logger.debug("Telethon client not yet connected/authorized, skipping periodic poll.")
            except asyncio.TimeoutError:
                logger.warning("Channel poll cycle timed out after 600s (likely network/VPN drop); will retry next cycle.")
            except asyncio.CancelledError:
                break
            except Exception as poll_err:
                logger.error(f"Error in channel poller loop: {poll_err}")

            elapsed = asyncio.get_running_loop().time() - loop_start
            remaining_sleep = max(30.0, poll_interval_secs - elapsed)
            logger.info(
                f"Poll cycle completed in {round(elapsed, 1)}s. Next poll in {round(remaining_sleep / 60, 1)}m."
            )

            try:
                await asyncio.sleep(remaining_sleep)
            except asyncio.CancelledError:
                break

    async def poll_and_dispatch_news_pack(self) -> int:
        """
        Check monitored channels for new posts published within the last 15 minutes,
        form a combined news pack, and simultaneously deliver all collected posts to the Editorial Group.
        """
        async with self._poll_lock:
            now_utc = datetime.datetime.now(datetime.timezone.utc)
            poll_interval_mins = getattr(self.settings, "CHANNEL_POLL_INTERVAL_MINUTES", 15)

            # Calculate time window: from last poll time (or now - 15 mins) up to now
            if self._last_poll_time is None:
                period_start = now_utc - datetime.timedelta(minutes=poll_interval_mins)
            else:
                period_start = self._last_poll_time

            raw_channels = self.settings.MONITORED_CHANNELS
            if isinstance(raw_channels, str):
                channel_list = [ch.strip() for ch in raw_channels.split(",") if ch.strip()]
            else:
                channel_list = [str(ch).strip() for ch in raw_channels if str(ch).strip()]

            if not channel_list:
                self._last_poll_time = now_utc
                logger.debug("No monitored channels configured for polling.")
                return 0

            logger.info(
                f"Scanning channels for posts between {period_start.strftime('%H:%M:%S UTC')} "
                f"and {now_utc.strftime('%H:%M:%S UTC')} ({poll_interval_mins} min window)..."
            )

            all_collected_batches: List[List[Any]] = []
            now_mono = time.monotonic()
            consecutive_net_errors = 0
            aborted_due_to_network = False
            channel_fetch_timeout = 25.0

            is_connected_fn = getattr(self.client, "is_connected", None)

            for ch in channel_list:
                if callable(is_connected_fn) and not asyncio.iscoroutinefunction(is_connected_fn):
                    if not is_connected_fn():
                        aborted_due_to_network = True
                        logger.warning("Telethon client disconnected mid-poll; aborting channel scan early.")
                        break

                clean_name = re.sub(r"^(https?://)?t\.me/", "", ch, flags=re.IGNORECASE).strip().lstrip("@")
                if now_mono < self._failed_channel_until.get(clean_name, 0.0):
                    logger.debug(f"Channel '{clean_name}' is in negative-cache backoff, skipping poll.")
                    continue

                target = int(clean_name) if (clean_name.startswith("-") or clean_name.isdigit()) else clean_name
                try:
                    entity = self._entity_cache.get(clean_name)
                    if entity is None:
                        entity = await asyncio.wait_for(
                            self.client.get_entity(target),
                            timeout=channel_fetch_timeout,
                        )
                        self._entity_cache[clean_name] = entity
                    # Fetch recent messages (up to 40)
                    messages = await asyncio.wait_for(
                        self.client.get_messages(entity, limit=40),
                        timeout=channel_fetch_timeout,
                    )
                    consecutive_net_errors = 0
                    if not messages:
                        continue

                    max_id = max((getattr(m, "id", 0) for m in messages), default=0)
                    last_seen = self._channel_last_seen_ids.get(clean_name)

                    if last_seen is None:
                        # Initial run: collect messages within the last 15-minute window
                        window_msgs = [
                            m for m in messages
                            if self._to_utc(getattr(m, "date", None)) and self._to_utc(m.date) >= period_start
                        ]
                        self._channel_last_seen_ids[clean_name] = max_id
                    else:
                        # Subsequent runs: collect all new messages since last check
                        window_msgs = [
                            m for m in messages
                            if getattr(m, "id", 0) > last_seen
                        ]
                        if max_id > last_seen:
                            self._channel_last_seen_ids[clean_name] = max_id

                    if not window_msgs:
                        logger.debug(f"Channel '{clean_name}': 0 new posts (last_seen_id={self._channel_last_seen_ids.get(clean_name)}).")
                        continue

                    max_per_ch = int(getattr(self.settings, "CHANNEL_POLL_MAX_NEW_PER_CHANNEL", 0) or 0)
                    if max_per_ch > 0 and len(window_msgs) > max_per_ch:
                        window_msgs = sorted(window_msgs, key=lambda m: getattr(m, "id", 0), reverse=True)[:max_per_ch]
                        window_msgs.sort(key=lambda m: getattr(m, "id", 0))
                        logger.info(
                            f"Channel '{clean_name}': capped new messages to latest {max_per_ch} for this cycle."
                        )

                    logger.info(
                        f"Channel '{clean_name}': found {len(window_msgs)} new messages to ingest."
                    )

                    # Group album items within this channel
                    channel_batches = self._group_messages_into_batches(window_msgs)
                    all_collected_batches.extend(channel_batches)

                except FloodWaitError as fwe:
                    logger.warning(f"FloodWait while polling '{clean_name}': sleeping {fwe.seconds}s...")
                    await asyncio.sleep(fwe.seconds)
                except (asyncio.TimeoutError, ConnectionError, OSError) as net_err:
                    consecutive_net_errors += 1
                    logger.warning(
                        f"Transient network/timeout polling '{clean_name}' ({type(net_err).__name__}: {net_err}); "
                        f"not penalizing channel (net errors={consecutive_net_errors})."
                    )
                    if consecutive_net_errors >= 2:
                        aborted_due_to_network = True
                        logger.warning(
                            "Multiple consecutive network errors while polling channels (VPN/network down); "
                            "aborting remaining scan until connection recovers."
                        )
                        break
                except Exception as err:
                    err_str = str(err).lower()
                    err_type = type(err).__name__.lower()
                    is_unresolvable = (
                        isinstance(err, ValueError)
                        or "no user has" in err_str
                        or "usernameinvalid" in err_type
                        or "usernamenotoccupied" in err_type
                    )
                    if is_unresolvable:
                        self._failed_channel_until[clean_name] = time.monotonic() + 7200.0
                        logger.warning(
                            f"Channel '{clean_name}' is unresolvable ({err}); pausing checks for 2h."
                        )
                    else:
                        self._entity_cache.pop(clean_name, None)
                        self._failed_channel_until[clean_name] = time.monotonic() + 900.0
                        logger.warning(f"Failed to poll channel '{clean_name}' (cooldown 15m): {err}")

            if not aborted_due_to_network:
                self._last_poll_time = now_utc

            if not all_collected_batches:
                logger.info(f"Channel check finished: 0 new posts found across all channels in the last {poll_interval_mins}m.")
                return 0

            logger.info(f"Processing {len(all_collected_batches)} news items concurrently (max 3 workers) for the {poll_interval_mins}-minute pack...")

            # Process batches concurrently with concurrency limit
            async def _process_batch_safe(batch: List[Any]) -> Optional[int]:
                async with self._ai_semaphore:
                    return await self._process_single_or_album(items=batch, notify_immediate=False)

            results = await asyncio.gather(
                *[_process_batch_safe(b) for b in all_collected_batches],
                return_exceptions=True,
            )

            pack_post_ids: List[int] = []
            for r in results:
                if isinstance(r, Exception):
                    logger.error(f"Error processing news pack batch item: {r}")
                elif r:
                    pack_post_ids.append(r)

            if not pack_post_ids:
                logger.info(f"{poll_interval_mins}-minute news pack: all fetched items were duplicates or filtered out. Nothing to dispatch.")
                return 0

            # Simultaneously deliver the entire pack of news to the Editorial Group
            logger.info(f"Dispatching news pack of {len(pack_post_ids)} posts to Editorial Group...")
            await self._dispatch_news_pack(
                post_ids=pack_post_ids,
                period_start=period_start,
                period_end=now_utc,
            )
            return len(pack_post_ids)

    @staticmethod
    def _group_messages_into_batches(messages: List[Any]) -> List[List[Any]]:
        """Group Telethon messages by grouped_id (albums) preserving chronological order."""
        sorted_msgs = sorted(messages, key=lambda m: getattr(m, "id", 0))

        grouped_batches: List[List[Any]] = []
        seen_grouped_ids: Dict[int, List[Any]] = {}

        for msg in sorted_msgs:
            gid = getattr(msg, "grouped_id", None)
            if gid:
                if gid not in seen_grouped_ids:
                    batch = []
                    seen_grouped_ids[gid] = batch
                    grouped_batches.append(batch)
                seen_grouped_ids[gid].append(msg)
            else:
                grouped_batches.append([msg])

        return grouped_batches

    async def _dispatch_news_pack(
        self,
        post_ids: List[int],
        period_start: datetime.datetime,
        period_end: datetime.datetime,
    ) -> None:
        """Simultaneously send all collected posts from the 15-minute batch to the Editorial Group."""
        if not self.bot or not post_ids:
            return
        if not getattr(self.settings, "EDITORIAL_NEWS_NOTIFICATIONS_ENABLED", True):
            logger.info(
                f"EDITORIAL_NEWS_NOTIFICATIONS_ENABLED=False: skipping editorial news pack ({len(post_ids)} post(s) stay PENDING for auto-publish)."
            )
            return

        start_str = period_start.astimezone(self.settings.tz).strftime("%H:%M")
        end_str = period_end.astimezone(self.settings.tz).strftime("%H:%M")

        header_text = (
            f"📦 <b>Пак новостей за последние {int(getattr(self.settings, 'CHANNEL_POLL_INTERVAL_MINUTES', 15))} мин.</b>\n\n"
            f"⏱ Интервал: <b>{start_str} — {end_str}</b>\n"
            f"📥 Отобрано материалов: <b>{len(post_ids)}</b>\n\n"
            f"<i>Ниже направлены карточки модерации для каждого материала:</i>"
        )

        try:
            from src.bot.handlers.editorial import _send_safe_message
            await _send_safe_message(
                bot=self.bot,
                chat_id=self.settings.EDITORIAL_CHAT_ID,
                text=header_text,
            )
        except Exception as header_err:
            logger.error(f"Error sending news pack header: {header_err}")

        # Send review cards for each post in the pack in rapid succession
        for pid in post_ids:
            try:
                from src.bot.handlers.editorial import send_editorial_card
                await send_editorial_card(bot=self.bot, post_id=pid)
                await asyncio.sleep(0.4)
            except Exception as card_err:
                logger.error(f"Error sending card for post #{pid} in news pack: {card_err}")

    @staticmethod
    def _extract_msg(item: Any) -> Any:
        """Safely extract Telethon Message from either Event or Message object."""
        msg_attr = getattr(item, "message", None)
        if msg_attr is not None and not isinstance(msg_attr, str):
            return msg_attr
        return item

    async def _process_single_or_album(
        self,
        items: Optional[List[Any]] = None,
        events_list: Optional[List[Any]] = None,
        notify_immediate: bool = True,
    ) -> Optional[int]:
        """Extract media, check deduplication, apply AI rewrite, and persist post."""
        raw_items = items or events_list or []
        if not raw_items:
            return None

        messages = [self._extract_msg(it) for it in raw_items]
        primary_msg = messages[0]

        source_url: Optional[str] = None
        sender = None
        try:
            sender = await primary_msg.get_chat()
        except Exception:
            sender = getattr(primary_msg, "chat", None)

        chat_username = getattr(sender, "username", None)
        if chat_username and primary_msg.id:
            source_url = f"https://t.me/{chat_username}/{primary_msg.id}"
        elif primary_msg.chat_id:
            cid_str = str(primary_msg.chat_id)
            internal_id = cid_str[4:] if cid_str.startswith("-100") else str(abs(primary_msg.chat_id))
            source_url = f"https://t.me/c/{internal_id}/{primary_msg.id}"

        # Fast pre-check: if this exact post URL is already in DB, skip duplicate processing
        if source_url:
            async with get_db_session() as pre_session:
                existing = await pre_session.execute(
                    select(Post.id).where(Post.source_url == source_url).limit(1)
                )
                if existing.scalars().first() is not None:
                    logger.debug(f"Post {source_url} already exists in database. Skipping duplicate processing.")
                    return None

        raw_text = ""
        for msg in messages:
            txt = getattr(msg, "message", None) or getattr(msg, "text", None) or ""
            if isinstance(txt, str) and txt.strip():
                raw_text += ("\n" if raw_text else "") + txt.strip()

        downloaded_media: List[Dict[str, Any]] = []
        media_hashes: List[str] = []
        media_signatures: List[Dict[str, Any]] = []

        for idx, msg in enumerate(messages):
            if not msg.media:
                continue

            file_ext = ".jpg"
            media_type = MediaType.PHOTO
            if isinstance(msg.media, MessageMediaDocument):
                doc_size = int(getattr(msg.media.document, "size", 0) or 0)
                if doc_size > 50 * 1024 * 1024:
                    logger.warning(
                        f"Skipping oversized media attachment ({doc_size / (1024 * 1024):.1f} MB > 50 MB limit)."
                    )
                    continue
                mime = getattr(msg.media.document, "mime_type", "")
                if "video" in mime:
                    file_ext = ".mp4"
                    media_type = MediaType.VIDEO
                else:
                    file_ext = ".bin"
                    media_type = MediaType.DOCUMENT
            elif isinstance(msg.media, MessageMediaPhoto):
                file_ext = ".jpg"
                media_type = MediaType.PHOTO

            filename = f"{uuid.uuid4().hex}{file_ext}"
            file_path = self.media_dir / filename

            try:
                downloaded_path = await msg.download_media(file=str(file_path))
                if downloaded_path:
                    phash: Optional[str] = None
                    if media_type == MediaType.PHOTO:
                        sig = await compute_image_signature_async(downloaded_path)
                        if sig:
                            phash = sig.get("dhash")
                            media_signatures.append(sig)
                            if phash:
                                media_hashes.append(phash)
                    elif media_type == MediaType.VIDEO:
                        sig = await compute_video_signature_async(downloaded_path)
                        if sig:
                            phash = sig.get("primary_hash")
                            media_signatures.append(sig)
                            if phash:
                                media_hashes.append(phash)

                    file_size = os.path.getsize(downloaded_path) if os.path.exists(downloaded_path) else 0
                    downloaded_media.append({
                        "file_path": str(downloaded_path),
                        "media_type": media_type,
                        "perceptual_hash": phash,
                        "order_index": idx,
                        "file_size": file_size,
                    })
            except Exception as dl_err:
                logger.error(f"Failed to download media item: {dl_err}")

        if not raw_text and not downloaded_media:
            return None

        # Content Filtering: Level 1 (Rule-based pre-filter BEFORE dedup, AI, and watermarking)
        filter_rejected = False
        rejection_reason = None
        if self.settings.FILTER_ADS_ENABLED:
            is_clean, clean_reason = ContentFilter.check_is_clean(
                text=raw_text,
                has_media=bool(downloaded_media),
                min_length_no_media=self.settings.FILTER_MIN_TEXT_LENGTH,
            )
            if not is_clean:
                filter_rejected = True
                rejection_reason = clean_reason
                logger.info(f"ContentFilter rejected post: {clean_reason}")

        source_identifier = chat_username or (f"chat_{primary_msg.chat_id}" if primary_msg.chat_id else "unknown")
        source_name = getattr(sender, "title", None) or source_identifier
        text_fp = compute_text_fingerprint(raw_text)

        # Atomic deduplication check + initial Post reservation under _dedup_lock
        # prevents race conditions when multiple channels in the same pack post identical content.
        post_id: int
        status: ModerationStatus
        is_dup = False
        dup_id = None
        score = 0.0
        reason = None

        async with self._dedup_lock:
            async with get_db_session() as session:
                if filter_rejected:
                    status = ModerationStatus.REJECTED
                else:
                    is_dup, dup_id, score, reason = await self.deduplicator.find_duplicate(
                        session=session,
                        raw_text=raw_text,
                        media_hashes=media_hashes,
                        media_signatures=media_signatures,
                    )
                    status = ModerationStatus.DUPLICATE if is_dup else ModerationStatus.PENDING
                    if is_dup:
                        logger.info(f"Skipping AI rewrite & watermarking for duplicate post (matches ID {dup_id}, {reason})")
                        if dup_id is not None:
                            await _record_hot_cluster_hit(
                                session=session,
                                parent_post_id=dup_id,
                                source_identifier=source_identifier,
                                source_name=source_name,
                                raw_text=raw_text,
                            )

                stmt = select(Source).where(Source.identifier == source_identifier)
                source_row = (await session.execute(stmt)).scalar_one_or_none()
                source_id = source_row.id if source_row else None

                if not source_id:
                    new_src = Source(
                        name=source_name,
                        identifier=source_identifier,
                        source_type=SourceType.TELEGRAM_CHANNEL,
                    )
                    session.add(new_src)
                    await session.flush()
                    source_id = new_src.id

                new_post = Post(
                    source_id=source_id,
                    source_url=source_url,
                    raw_text=raw_text or "[Без текста / только медиа]",
                    title=None,
                    cleaned_text=raw_text,
                    moderation_status=status,
                    text_fingerprint=text_fp,
                    duplicate_of_id=dup_id,
                    similarity_score=score,
                    extra_data={
                        "deduplication_reason": reason,
                        "rejection_reason": rejection_reason,
                        "media_signatures": media_signatures,
                    },
                )
                session.add(new_post)
                await session.flush()

                for item in downloaded_media:
                    media_record = MediaItem(
                        post_id=new_post.id,
                        media_type=item["media_type"],
                        file_path=item["file_path"],
                        perceptual_hash=item["perceptual_hash"],
                        order_index=item["order_index"],
                        file_size=item["file_size"],
                    )
                    session.add(media_record)

                await session.commit()
                post_id = new_post.id

        if status in (ModerationStatus.REJECTED, ModerationStatus.DUPLICATE):
            logger.info(f"Ingested post #{post_id} status={status}. Source={source_identifier}")
            from src.services.media_cleaner import delete_post_media_files
            await delete_post_media_files(post_id=post_id)
            return None

        # Lazy mode: defer LLM rewrite and AI watermark cleaning until publish time
        if getattr(self.settings, "LAZY_AI_REWRITE", False):
            async with get_db_session() as session:
                post_row = (await session.execute(select(Post).where(Post.id == post_id))).scalar_one_or_none()
                if post_row:
                    ed = dict(post_row.extra_data or {})
                    ed["needs_ai_rewrite"] = bool(raw_text)
                    ed["needs_watermark"] = bool(downloaded_media)
                    post_row.extra_data = ed
                    await session.commit()
            logger.info(f"Ingested raw post #{post_id} (lazy AI rewrite enabled). Source={source_identifier}")
            if notify_immediate and self.on_post_ready:
                try:
                    await self.on_post_ready(post_id)
                except Exception as notify_err:
                    logger.error(f"Error executing on_post_ready callback for post #{post_id}: {notify_err}")
            return post_id

        # Passed ContentFilter & Deduplication -> run AI rewrite first
        ai_data: Dict[str, Any] = {}
        cleaned_text: Optional[str] = None
        title: Optional[str] = None

        if raw_text:
            photo_cnt = sum(1 for item in downloaded_media if item.get("media_type") == MediaType.PHOTO)
            video_cnt = sum(1 for item in downloaded_media if item.get("media_type") == MediaType.VIDEO)
            media_parts = []
            if photo_cnt:
                media_parts.append(f"фото ({photo_cnt} шт.)")
            if video_cnt:
                media_parts.append(f"видео ({video_cnt} шт.)")
            media_summary = ", ".join(media_parts) if media_parts else "без медиа"
            ai_data = await self.ai_rewriter.rewrite_post(
                raw_text,
                media_summary=media_summary,
                source_name=source_name,
                original_created_at=getattr(primary_msg, "date", None),
            )
            if ai_data.get("is_rejected"):
                status = ModerationStatus.REJECTED
                rejection_reason = ai_data.get("rejection_reason") or "Отклонено AI-фильтром"
                logger.info(f"AI Filter rejected post: {rejection_reason}")
                async with get_db_session() as session:
                    post_row = (await session.execute(select(Post).where(Post.id == post_id))).scalar_one_or_none()
                    if post_row:
                        post_row.moderation_status = ModerationStatus.REJECTED
                        ed = dict(post_row.extra_data or {})
                        ed["rejection_reason"] = rejection_reason
                        ed["ai_metadata"] = ai_data
                        post_row.extra_data = ed
                        await session.commit()
                logger.info(f"Ingested post #{post_id} status={status}. Source={source_identifier}")
                from src.services.media_cleaner import delete_post_media_files
                await delete_post_media_files(post_id=post_id)
                return None

            cleaned_text = ai_data.get("cleaned_text")
            title = ai_data.get("title")

        # Post is accepted (PENDING) -> apply watermark cleaning & branding ONLY now
        photo_sem = asyncio.Semaphore(3)

        async def _wm_photo(media_item: Dict[str, Any]) -> None:
            fpath = media_item["file_path"]
            async with photo_sem:
                try:
                    await self.watermark_service.apply_watermark_to_image(fpath)
                    media_item["file_size"] = os.path.getsize(fpath) if os.path.exists(fpath) else media_item["file_size"]
                except Exception as wm_err:
                    logger.warning(f"Watermark processing failed for {fpath}: {wm_err}")

        photo_items = [it for it in downloaded_media if it.get("media_type") == MediaType.PHOTO]
        if photo_items:
            await asyncio.gather(*(_wm_photo(it) for it in photo_items))

        for item in downloaded_media:
            if item.get("media_type") != MediaType.VIDEO:
                continue
            fpath = item["file_path"]
            try:
                await self.watermark_service.apply_watermark_to_video(fpath)
                item["file_size"] = os.path.getsize(fpath) if os.path.exists(fpath) else item["file_size"]
            except Exception as wm_err:
                logger.warning(f"Watermark processing failed for {fpath}: {wm_err}")

        async with get_db_session() as session:
            post_row = (await session.execute(select(Post).where(Post.id == post_id))).scalar_one_or_none()
            if post_row:
                post_row.title = title
                post_row.cleaned_text = cleaned_text or raw_text
                ed = dict(post_row.extra_data or {})
                ed["ai_metadata"] = ai_data
                ed["news_category"] = ai_data.get("news_category") if isinstance(ai_data, dict) else None
                post_row.extra_data = ed

                media_rows = (
                    await session.execute(select(MediaItem).where(MediaItem.post_id == post_id))
                ).scalars().all()
                size_by_idx = {it["order_index"]: it["file_size"] for it in downloaded_media}
                for mr in media_rows:
                    if mr.order_index in size_by_idx:
                        mr.file_size = size_by_idx[mr.order_index]
                await session.commit()

        logger.info(f"Ingested post #{post_id} status={status}. Source={source_identifier}")

        if notify_immediate and self.on_post_ready:
            try:
                await self.on_post_ready(post_id)
            except Exception as notify_err:
                logger.error(f"Error executing on_post_ready callback for post #{post_id}: {notify_err}")

        return post_id

    async def _run_rss_poller(self) -> None:
        """Periodically poll regional news RSS feeds."""
        logger.info(f"Starting RSS poller for {len(self.settings.RSS_FEEDS)} feeds...")

        # Pre-seed seen RSS links strictly from RSS_FEED sources to prevent duplicate ingestion after restart
        try:
            async with get_db_session() as session:
                stmt = (
                    select(Post.source_url)
                    .join(Source, Post.source_id == Source.id)
                    .where(Source.source_type == SourceType.RSS_FEED)
                    .where(Post.source_url.isnot(None))
                    .order_by(Post.created_at.desc())
                    .limit(2000)
                )
                existing_links = (await session.execute(stmt)).scalars().all()
                for l in reversed(existing_links):
                    if l and l not in self._seen_rss_links:
                        self._seen_rss_links.add(l)
                        self._seen_rss_queue.append(l)
                logger.info(f"Loaded {len(self._seen_rss_links)} previously seen RSS links from database.")
        except Exception as seed_err:
            logger.warning(f"Could not seed RSS links from database: {seed_err}")

        http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=15.0),
            follow_redirects=True,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            },
            limits=httpx.Limits(max_keepalive_connections=5, max_connections=10),
        )
        self._http_client = http_client

        rss_sem = asyncio.Semaphore(4)

        async def _fetch_feed(url: str) -> tuple[str, Optional[httpx.Response], Optional[BaseException]]:
            async with rss_sem:
                try:
                    return url, await http_client.get(url), None
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    return url, None, exc

        auto_keywords = ("дтп", "авария", "пробк", "тракт", "мост", "гибдд", "дорог", "транспорт")

        while self._is_running:
            feed_urls = list(self.settings.RSS_FEEDS)
            try:
                fetch_results = await asyncio.gather(*(_fetch_feed(u) for u in feed_urls))
            except asyncio.CancelledError:
                return

            for feed_url, resp, rss_err in fetch_results:
                if rss_err is not None:
                    fail_cnt = self._rss_fail_counts.get(feed_url, 0) + 1
                    self._rss_fail_counts[feed_url] = fail_cnt
                    if fail_cnt == 1 or fail_cnt % 10 == 0:
                        logger.warning(
                            f"Error fetching RSS feed {feed_url} (failures: {fail_cnt}): {type(rss_err).__name__}: {rss_err}"
                        )
                    else:
                        logger.debug(f"RSS feed retry error ({fail_cnt}) for {feed_url}: {type(rss_err).__name__}")
                    continue

                if resp is None or resp.status_code != 200:
                    code = resp.status_code if resp is not None else "no-response"
                    fail_cnt = self._rss_fail_counts.get(feed_url, 0) + 1
                    self._rss_fail_counts[feed_url] = fail_cnt
                    if fail_cnt == 1 or fail_cnt % 10 == 0:
                        logger.warning(f"RSS feed {feed_url} returned HTTP {code} (failures: {fail_cnt})")
                    continue

                try:
                    self._rss_fail_counts[feed_url] = 0
                    feed = await asyncio.to_thread(feedparser.parse, resp.text)
                    for entry in feed.entries[:10]:
                        link = entry.get("link")
                        if not link or link in self._seen_rss_links:
                            continue

                        # Add to bounded memory set
                        if len(self._seen_rss_links) >= 2000 and self._seen_rss_queue:
                            oldest_link = self._seen_rss_queue.popleft()
                            self._seen_rss_links.discard(oldest_link)
                        self._seen_rss_links.add(link)
                        self._seen_rss_queue.append(link)

                        title = entry.get("title", "")
                        summary = entry.get("summary", "")
                        raw_content = f"{title}\n\n{summary}".strip()

                        # Auto-filter for Irkutsk traffic/auto keywords
                        if not any(kw in raw_content.lower() for kw in auto_keywords):
                            continue

                        await self._process_rss_entry(feed_url, link, title, raw_content)

                except asyncio.CancelledError:
                    return
                except Exception as rss_err:
                    fail_cnt = self._rss_fail_counts.get(feed_url, 0) + 1
                    self._rss_fail_counts[feed_url] = fail_cnt
                    if fail_cnt == 1 or fail_cnt % 10 == 0:
                        logger.warning(
                            f"Error parsing RSS feed {feed_url} (failures: {fail_cnt}): {type(rss_err).__name__}: {rss_err}"
                        )
                    else:
                        logger.debug(f"RSS feed parse error ({fail_cnt}) for {feed_url}: {type(rss_err).__name__}")

            await asyncio.sleep(300)

    async def _process_rss_entry(self, feed_url: str, link: str, title: str, content: str) -> None:
        """Process and ingest a filtered automotive RSS news article."""
        if self.settings.FILTER_ADS_ENABLED:
            is_clean, clean_reason = ContentFilter.check_is_clean(content, has_media=False)
            if not is_clean:
                logger.info(f"RSS item rejected by ContentFilter: {clean_reason}")
                return

        # Step 1: check URL and deduplication under short lock + short DB session
        async with self._dedup_lock:
            async with get_db_session() as session:
                stmt_url = select(Post.id).where(Post.source_url == link)
                existing_post_id = (await session.execute(stmt_url)).scalar_one_or_none()
                if existing_post_id:
                    logger.info(f"RSS article already exists in DB (post #{existing_post_id}), skipping: {link}")
                    self._seen_rss_links.add(link)
                    return

                is_dup, dup_id, score, reason = await self.deduplicator.find_duplicate(
                    session=session,
                    raw_text=content,
                    media_hashes=[],
                )
                if is_dup:
                    if dup_id is not None:
                        await _record_hot_cluster_hit(
                            session=session,
                            parent_post_id=dup_id,
                            source_identifier=feed_url,
                            source_name=feed_url,
                            raw_text=content,
                        )
                        await session.commit()
                    return

        # Step 2: run LLM rewrite OUTSIDE _dedup_lock and OUTSIDE DB session
        ai_data = await self.ai_rewriter.rewrite_post(
            content,
            media_summary="без медиа",
            source_name=feed_url,
        )
        if ai_data.get("is_rejected"):
            logger.info(f"RSS item rejected by AI filter: {ai_data.get('rejection_reason')}")
            return

        # Step 3: re-check URL & persist in a short transaction
        async with self._dedup_lock:
            async with get_db_session() as session:
                stmt_url = select(Post.id).where(Post.source_url == link)
                existing_post_id = (await session.execute(stmt_url)).scalar_one_or_none()
                if existing_post_id:
                    return

                source_identifier = feed_url
                stmt = select(Source).where(Source.identifier == source_identifier)
                source_row = (await session.execute(stmt)).scalar_one_or_none()
                if not source_row:
                    source_row = Source(
                        name=feed_url,
                        identifier=source_identifier,
                        source_type=SourceType.RSS_FEED,
                    )
                    session.add(source_row)
                    await session.flush()
                source_id = source_row.id

                new_post = Post(
                    source_id=source_id,
                    source_url=link,
                    raw_text=content,
                    title=ai_data.get("title") or title,
                    cleaned_text=ai_data.get("cleaned_text") or content,
                    moderation_status=ModerationStatus.PENDING,
                    text_fingerprint=compute_text_fingerprint(content),
                    extra_data={"feed_url": feed_url, "ai_metadata": ai_data},
                )
                session.add(new_post)
                await session.commit()
                post_id = new_post.id

        logger.info(f"Ingested RSS post #{post_id} from {feed_url}")
        if self.on_post_ready:
            await self.on_post_ready(post_id)


_shared_ingestion_service: Optional[IngestionService] = None


def get_ingestion_service() -> Optional[IngestionService]:
    """Return shared IngestionService instance."""
    return _shared_ingestion_service
