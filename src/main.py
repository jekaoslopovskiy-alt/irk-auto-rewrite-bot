"""Main entrypoint for the Irkutsk Auto News Moderation Pipeline Bot.

Coordinates:
- Telegram Bot polling (aiogram 3.x) with Redis or Memory FSM storage.
- Ingestion pipelines (Telethon Userbot + Regional RSS Feeds).
- Publisher Service with automated queue dispatcher.
- Morning and Evening Traffic Briefing schedulers.
- Graceful shutdown of all services, connections, and database engines.
"""

from __future__ import annotations

import asyncio
import datetime
import html
import logging
import os

# Cap native math/CV thread pools early to reduce virtual memory overhead on 4-core hosts
os.environ.setdefault("OMP_NUM_THREADS", "2")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "2")
os.environ.setdefault("MKL_NUM_THREADS", "2")
os.environ.setdefault("NUMEXPR_NUM_THREADS", "2")

import signal
import sys
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramNetworkError
from aiogram.fsm.storage.base import BaseStorage
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.types import BotCommand, BotCommandScopeAllPrivateChats, BotCommandScopeChat
from loguru import logger
from redis.asyncio import Redis

from src.bot.handlers import (
    community_admin_router,
    community_chat_router,
    editorial_router,
    ugc_router,
)
from src.bot.handlers.editorial import send_editorial_card
from src.config import Settings, get_settings
from src.database.session import engine
from src.services.ai_rewriter import get_ai_rewriter
from src.services.evening_digest import EveningDigestService
from src.services.analytics_report import AnalyticsReportService
from src.services.fuel_digest import FuelDigestService
from src.services.weekly_hotspots import WeeklyHotspotsService
from src.services.listener import IngestionService
from src.services.media_cleaner import MediaCleanerService
from src.services.midday_digest import MiddayDigestService
from src.services.morning_digest import MorningDigestService
from src.services.publisher import PublisherService, get_publisher_service

settings: Settings = get_settings()

# Configure structured logging
logger.remove()
logger.add(
    sys.stdout,
    level=settings.LOG_LEVEL,
    format="<green>{time:YYYY-MM-DD HH:mm:ss}</green> | <level>{level: <8}</level> | <cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - <level>{message}</level>",
)
try:
    from pathlib import Path
    Path("logs").mkdir(parents=True, exist_ok=True)
    logger.add(
        "logs/bot.log",
        level=settings.LOG_LEVEL,
        rotation="20 MB",
        retention="7 days",
        encoding="utf-8",
        format="{time:YYYY-MM-DD HH:mm:ss} | {level: <8} | {name}:{function}:{line} - {message}",
    )
except Exception:
    pass


class _InterceptStdLoggingHandler(logging.Handler):
    """Forward selected stdlib logging records (e.g., aiogram polling status/errors) into loguru."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            level: Any = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno
        frame, depth = sys._getframe(6), 6
        while frame and frame.f_code.co_filename == logging.__file__:
            frame = frame.f_back
            depth += 1
        logger.opt(depth=depth, exception=record.exc_info).log(level, record.getMessage())


def _configure_aiogram_logging() -> None:
    """Route aiogram dispatcher & event errors into loguru so polling issues appear in logs/bot.log."""
    handler = _InterceptStdLoggingHandler()
    for logger_name, level in (("aiogram.dispatcher", logging.INFO), ("aiogram.event", logging.WARNING)):
        std_logger = logging.getLogger(logger_name)
        std_logger.handlers = [handler]
        std_logger.setLevel(level)
        std_logger.propagate = False


_configure_aiogram_logging()


async def _init_redis_storage(
    url: str, retries: int = 3, state_ttl: int = 3600, data_ttl: int = 3600
) -> tuple[BaseStorage, Optional[Redis]]:
    """Initialize Redis FSM storage with retry backoff and explicit TTL expiration."""
    for attempt in range(1, retries + 1):
        client: Optional[Redis] = None
        try:
            # Use protocol=2 (RESP2) for compatibility with Windows Redis 3.x/5.x
            try:
                client = Redis.from_url(url, protocol=2)
                await asyncio.wait_for(client.ping(), timeout=3.0)
            except Exception:
                client = Redis.from_url(url)
                await asyncio.wait_for(client.ping(), timeout=3.0)

            storage = RedisStorage(redis=client, state_ttl=state_ttl, data_ttl=data_ttl)
            logger.info(f"Connected to Redis storage (state_ttl={state_ttl}s, data_ttl={data_ttl}s)")
            return storage, client
        except Exception as redis_err:
            logger.warning(
                f"Redis connection attempt {attempt}/{retries} failed ({redis_err})."
            )
            if client:
                try:
                    await client.aclose()
                except Exception:
                    pass
            if attempt < retries:
                await asyncio.sleep(2 ** (attempt - 1))

    logger.warning("All Redis connection attempts failed. Falling back to in-memory FSM storage.")
    return MemoryStorage(), None


async def _setup_bot_metadata(bot: Bot) -> None:
    """Register bot description (shown in empty chat before /start), short description, and command menu."""
    channel_name = settings.CHANNEL_NAME or "На колёсах | Иркутская область"
    description = (
        f"🚗 Официальный бот канала «{channel_name}»\n\n"
        f"Здесь вы можете быстро предложить новость или отправить обращение:\n"
        f"• 🚨 ДТП, пробки, дорожные работы и перекрытия\n"
        f"• ❄️ Гололёд, неубранный снег и опасная колея\n"
        f"• 🕳 Ямы на дорогах, открытые люки и провалы асфальта\n"
        f"• 🚦 Неработающие светофоры, сбитые знаки\n"
        f"• 🚌 Жалобы на общественный транспорт\n"
        f"• 📹 Видео с видеорегистраторов, автоновости и курьёзы\n\n"
        f"Нажмите «Запустить» ниже, чтобы предложить новость!"
    )
    short_description = (
        f"Бот канала «{channel_name}». Присылайте ДТП, ямы, гололёд, автоновости и видео с регистраторов!"
    )
    private_commands = [
        BotCommand(command="start", description="Главное меню / Предложить новость"),
        BotCommand(command="help", description="Как предложить новость"),
        BotCommand(command="cancel", description="Отменить текущий ввод"),
    ]

    try:
        await bot.set_my_description(description=description)
        logger.info("Telegram Bot description registered successfully.")
    except Exception as exc:
        logger.warning(f"Failed to set bot description: {exc}")

    try:
        await bot.set_my_short_description(short_description=short_description)
        logger.info("Telegram Bot short description registered successfully.")
    except Exception as exc:
        logger.warning(f"Failed to set bot short description: {exc}")

    try:
        await bot.set_my_commands(commands=private_commands, scope=BotCommandScopeAllPrivateChats())
        logger.info("Telegram Bot private scope commands menu registered successfully.")
    except Exception as exc:
        logger.warning(f"Failed to set bot private commands: {exc}")

    try:
        ed_chat_id = int(settings.EDITORIAL_CHAT_ID)
        ed_commands = [
            BotCommand(command="help", description="Список команд редакции"),
            BotCommand(command="check_now", description="Опросить каналы сейчас"),
            BotCommand(command="stats", description="Статистика работы за сегодня"),
            BotCommand(command="traffic_morning", description="Сводка утренних пробок"),
            BotCommand(command="traffic_midday", description="Обеденные пробки (13:00)"),
            BotCommand(command="traffic_evening", description="Вечерний час пик"),
            BotCommand(command="evening_digest", description="Вечерние итоги дня"),
            BotCommand(command="fuel", description="Сводка цен на топливо"),
            BotCommand(command="weekly", description="Воскресный автодайджест"),
            BotCommand(command="rejected", description="Отклонённые фильтром новости"),
            BotCommand(command="max_status", description="Статус подключения канала MAX"),
            BotCommand(command="owner_report", description="Отчёт за 7 дней (в личку)"),
        ]
        await bot.set_my_commands(commands=ed_commands, scope=BotCommandScopeChat(chat_id=ed_chat_id))
        logger.info("Telegram Bot editorial scope commands menu registered successfully.")
    except Exception as exc:
        logger.warning(f"Failed to set bot editorial commands: {exc}")


async def _notify_editorial_startup(bot: Bot) -> None:
    """Send startup notification message to the Editorial staff chat."""
    now_str = datetime.datetime.now(settings.tz).strftime("%d.%m.%Y %H:%M:%S")
    channel_name = html.escape(settings.CHANNEL_NAME or "На колёсах | Иркутская область")
    text = (
        "🟢 <b>Бот запущен и работает</b>\n\n"
        f"🕒 <b>Время запуска:</b> <code>{now_str}</code>\n"
        f"📢 <b>Канал:</b> «{channel_name}»\n"
        "⚙️ <b>Статус:</b> Приём предложенных новостей, мониторинг каналов и автопостинг активны."
    )
    try:
        await bot.send_message(
            chat_id=settings.EDITORIAL_CHAT_ID,
            text=text,
            parse_mode=ParseMode.HTML,
        )
        logger.info("Startup notification sent to editorial chat.")
    except Exception as exc:
        try:
            plain_text = (
                "🟢 Бот запущен и работает\n\n"
                f"Время запуска: {now_str}\n"
                f"Канал: {settings.CHANNEL_NAME}\n"
                "Статус: Все системы активны."
            )
            await bot.send_message(
                chat_id=settings.EDITORIAL_CHAT_ID,
                text=plain_text,
                parse_mode=None,
            )
            logger.info("Startup notification sent to editorial chat (fallback plain text).")
        except Exception as fallback_exc:
            logger.warning(
                f"Failed to send startup notification to editorial chat: {exc} (fallback: {fallback_exc})"
            )


async def _notify_editorial_shutdown(bot: Bot) -> None:
    """Send shutdown notification message to the Editorial staff chat."""
    now_str = datetime.datetime.now(settings.tz).strftime("%d.%m.%Y %H:%M:%S")
    channel_name = html.escape(settings.CHANNEL_NAME or "На колёсах | Иркутская область")
    text = (
        "🔴 <b>Бот выключен</b>\n\n"
        f"🕒 <b>Время остановки:</b> <code>{now_str}</code>\n"
        f"📢 <b>Канал:</b> «{channel_name}»\n"
        "⏸ <b>Статус:</b> Работа бота остановлена. Обработка новостей и автопостинг приостановлены."
    )
    try:
        await bot.send_message(
            chat_id=settings.EDITORIAL_CHAT_ID,
            text=text,
            parse_mode=ParseMode.HTML,
        )
        logger.info("Shutdown notification sent to editorial chat.")
    except Exception as exc:
        try:
            plain_text = (
                "🔴 Бот выключен\n\n"
                f"Время остановки: {now_str}\n"
                f"Канал: {settings.CHANNEL_NAME}\n"
                "Статус: Работа бота остановлена."
            )
            await bot.send_message(
                chat_id=settings.EDITORIAL_CHAT_ID,
                text=plain_text,
                parse_mode=None,
            )
            logger.info("Shutdown notification sent to editorial chat (fallback plain text).")
        except Exception as fallback_exc:
            logger.warning(
                f"Failed to send shutdown notification to editorial chat: {exc} (fallback: {fallback_exc})"
            )


def _is_proxy_available(url: str, timeout: float = 1.0) -> bool:
    """Check if the configured proxy host and port are listening."""
    try:
        import socket
        parsed = urlparse(url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (1080 if "socks" in (parsed.scheme or "") else 8080)
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


class _ResilientAiohttpSession(AiohttpSession):
    """AiohttpSession that caps getUpdates long-poll wait and safely rotates sessions on network/VPN flaps.

    Never calls ``session.close()`` while another concurrent request (such as ``getUpdates``
    long-polling) is still using the same ``ClientSession``. Closing an aiohttp connector with
    active connection waiters cancels them with ``asyncio.CancelledError`` (a ``BaseException``),
    which escapes aiogram's ``except Exception`` retry loop and terminates polling.
    Instead, failed sessions are detached immediately so new requests open fresh sockets/DNS,
    and retired sessions are closed only once their last in-flight request completes.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._inflight_sessions: dict[Any, int] = {}
        self._retired_sessions: set[Any] = set()

    def retire_current_session(self) -> None:
        """Detach the active aiohttp ClientSession so new requests create fresh sockets/DNS."""
        current = self._session
        if current is not None:
            self._session = None
            self._retired_sessions.add(current)

    async def _close_retired_if_idle(self, session: Any) -> None:
        if session in self._retired_sessions and self._inflight_sessions.get(session, 0) <= 0:
            self._retired_sessions.discard(session)
            self._inflight_sessions.pop(session, None)
            if not getattr(session, "closed", True):
                try:
                    await session.close()
                except Exception:
                    pass

    async def close(self) -> None:
        """Close the active session and any retired sessions (used during shutdown)."""
        await super().close()
        retired = list(self._retired_sessions)
        self._retired_sessions.clear()
        self._inflight_sessions.clear()
        for session in retired:
            if not getattr(session, "closed", True):
                try:
                    await session.close()
                except Exception:
                    pass

    async def make_request(
        self,
        bot: Bot,
        method: Any,
        timeout: Optional[int] = None,
    ) -> Any:
        effective_timeout = timeout
        if getattr(method, "__api_method__", None) == "getUpdates":
            poll_wait = getattr(method, "timeout", None)
            poll_cap = (int(poll_wait) if poll_wait is not None else 15) + 15
            base_timeout = int(self.timeout) if timeout is None else int(timeout)
            effective_timeout = min(base_timeout, poll_cap)

        active_session = await self.create_session()
        self._inflight_sessions[active_session] = self._inflight_sessions.get(active_session, 0) + 1
        try:
            return await super().make_request(bot, method, timeout=effective_timeout)
        except TelegramNetworkError:
            # Detach stale keepalive sockets and DNS cache without cancelling concurrent requests.
            if self._session is active_session:
                self._session = None
            self._retired_sessions.add(active_session)
            raise
        finally:
            remaining = self._inflight_sessions.get(active_session, 1) - 1
            if remaining <= 0:
                self._inflight_sessions.pop(active_session, None)
            else:
                self._inflight_sessions[active_session] = remaining
            await self._close_retired_if_idle(active_session)


async def _run_polling_supervisor(
    dp: Dispatcher,
    bot: Bot,
    stop_event: asyncio.Event,
    *,
    polling_timeout: int = 15,
    initial_restart_delay: float = 3.0,
    max_restart_delay: float = 30.0,
) -> None:
    """Supervise aiogram polling and automatically restart it if it exits without a stop signal."""
    stop_waiter = asyncio.create_task(stop_event.wait())
    restart_delay = initial_restart_delay

    try:
        while not stop_event.is_set():
            poll_started_at = time.monotonic()
            polling_task = asyncio.create_task(
                dp.start_polling(
                    bot,
                    polling_timeout=polling_timeout,
                    allowed_updates=dp.resolve_used_update_types(),
                    handle_signals=False,
                    close_bot_session=False,
                )
            )

            done, _ = await asyncio.wait(
                [polling_task, stop_waiter],
                return_when=asyncio.FIRST_COMPLETED,
            )

            if stop_waiter in done:
                try:
                    await dp.stop_polling()
                except Exception:
                    pass
                if not polling_task.done():
                    polling_task.cancel()
                    await asyncio.gather(polling_task, return_exceptions=True)
                break

            # polling_task ended unexpectedly while stop_event was NOT set
            if time.monotonic() - poll_started_at >= 60.0:
                restart_delay = initial_restart_delay

            if polling_task.cancelled():
                logger.error(
                    "Telegram polling task was cancelled unexpectedly (no shutdown signal). "
                    f"Restarting polling in {restart_delay:.1f}s..."
                )
            else:
                poll_exc = polling_task.exception()
                if poll_exc is not None:
                    logger.opt(exception=poll_exc).error(
                        f"Telegram polling task crashed unexpectedly ({type(poll_exc).__name__}: {poll_exc}). "
                        f"Restarting polling in {restart_delay:.1f}s..."
                    )
                else:
                    logger.error(
                        "Telegram polling task exited unexpectedly without error (no shutdown signal). "
                        f"Restarting polling in {restart_delay:.1f}s..."
                    )

            if hasattr(bot.session, "retire_current_session"):
                try:
                    bot.session.retire_current_session()
                except Exception:
                    pass

            try:
                await asyncio.wait_for(stop_event.wait(), timeout=restart_delay)
            except asyncio.TimeoutError:
                pass
            restart_delay = min(restart_delay * 1.5, max_restart_delay)
    finally:
        if not stop_waiter.done():
            stop_waiter.cancel()
            await asyncio.gather(stop_waiter, return_exceptions=True)


class _SingleInstanceLock:
    """Prevent multiple simultaneous polling instances of this bot via OS file lock."""

    _LOCK_SIZE = 1
    _PID_OFFSET = 16

    def __init__(self, lock_path: Optional[Path] = None) -> None:
        self.lock_path: Path = lock_path or (Path("logs") / "bot.instance.lock")
        self._fd: Optional[int] = None
        self.owner_pid: Optional[int] = None

    def acquire(self) -> bool:
        """Acquire a non-blocking exclusive lock; returns False if another instance holds it."""
        if self._fd is not None:
            return True

        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR)
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, self._LOCK_SIZE)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.owner_pid = self._read_owner_pid(fd)
            os.close(fd)
            return False

        self._write_owner_pid(fd, os.getpid())
        self._fd = fd
        self.owner_pid = os.getpid()
        return True

    def _read_owner_pid(self, fd: int) -> Optional[int]:
        try:
            os.lseek(fd, self._PID_OFFSET, os.SEEK_SET)
            raw = os.read(fd, 32).decode("ascii", errors="ignore").strip()
            return int(raw) if raw.isdigit() else None
        except OSError:
            return None

    def _write_owner_pid(self, fd: int, pid: int) -> None:
        try:
            os.lseek(fd, self._PID_OFFSET, os.SEEK_SET)
            os.write(fd, f"{pid:<16}".encode("ascii"))
        except OSError:
            pass

    def release(self) -> None:
        """Release the OS lock and close the file descriptor cleanly."""
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, self._LOCK_SIZE)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass


async def main() -> int:
    instance_lock = _SingleInstanceLock()
    if not instance_lock.acquire():
        pid_info = f" (PID {instance_lock.owner_pid})" if instance_lock.owner_pid else ""
        logger.warning(
            f"Another Telegram bot instance{pid_info} is already running "
            f"(lock: {instance_lock.lock_path}). Exiting cleanly to prevent TelegramConflictError."
        )
        return 0

    logger.info("Initializing Irkutsk Auto News Moderation Pipeline...")
    is_running: bool = False
    exit_code: int = 0

    # 1. Setup Redis FSM storage with fallback and TTL
    storage, redis_client = await _init_redis_storage(
        url=settings.REDIS_URL,
        retries=3,
        state_ttl=3600,
        data_ttl=3600,
    )

    # 2. Setup Bot & Dispatcher
    proxy_url = (settings.TELEGRAM_PROXY or "").strip() or None
    bot_kwargs: dict = {
        "token": settings.BOT_TOKEN,
        "default": DefaultBotProperties(parse_mode=ParseMode.HTML),
    }
    if proxy_url:
        if _is_proxy_available(proxy_url):
            parsed_proxy = urlparse(proxy_url)
            safe_proxy_label = (
                f"{parsed_proxy.scheme}://{parsed_proxy.hostname}:{parsed_proxy.port}"
                if parsed_proxy.hostname
                else proxy_url
            )
            logger.info(f"Configuring Telegram Bot API session via proxy: {safe_proxy_label}")
            bot_kwargs["session"] = _ResilientAiohttpSession(proxy=proxy_url, timeout=180)
        else:
            logger.warning(
                f"Configured TELEGRAM_PROXY '{proxy_url}' is unreachable (port closed). "
                f"Falling back to DIRECT Telegram Bot API connection."
            )
            bot_kwargs["session"] = _ResilientAiohttpSession(timeout=180)
    else:
        bot_kwargs["session"] = _ResilientAiohttpSession(timeout=180)

    bot: Bot = Bot(**bot_kwargs)
    await _setup_bot_metadata(bot)
    dp: Dispatcher = Dispatcher(storage=storage)
    dp.include_router(editorial_router)
    dp.include_router(ugc_router)
    dp.include_router(community_admin_router)
    dp.include_router(community_chat_router)

    # 3. Setup Publisher & Scheduler Service
    publisher: PublisherService = get_publisher_service(bot=bot)
    await publisher.start()

    # 4. Setup Daily Morning Traffic Digest Service (07:30 local time)
    morning_digest: MorningDigestService = MorningDigestService(bot=bot)
    await morning_digest.start()

    # 4.1 Setup Daily Midday Traffic Digest Service (13:00 local time)
    midday_digest: MiddayDigestService = MiddayDigestService(bot=bot)
    await midday_digest.start()

    # 5. Setup Daily Evening Traffic & Retrospective Service (17:40 & 21:00 local time)
    evening_digest: EveningDigestService = EveningDigestService(bot=bot)
    await evening_digest.start()

    # 6. Setup Weekly Fuel Digest Service (Wednesday 10:00)
    fuel_digest: FuelDigestService = FuelDigestService(bot=bot)
    await fuel_digest.start()

    # 6.1 Setup Media Storage Cleaner Service (auto-sweeps stale & orphan media every 12h/48h)
    media_cleaner: MediaCleanerService = MediaCleanerService()
    await media_cleaner.start()

    # 7. Callback to forward newly ingested reports into the Editorial Staff Group
    async def on_post_ingested(post_id: int) -> None:
        if not getattr(settings, "EDITORIAL_NEWS_NOTIFICATIONS_ENABLED", True):
            logger.info(
                f"EDITORIAL_NEWS_NOTIFICATIONS_ENABLED=False: skipping editorial card for post #{post_id} (stays PENDING for auto-publish)."
            )
            return
        logger.info(f"Delivering draft card for post #{post_id} to Editorial Group {settings.EDITORIAL_CHAT_ID}...")
        await send_editorial_card(bot=bot, post_id=post_id)

    # 7. Setup Telethon & RSS Ingestion Service
    ingestion: IngestionService = IngestionService(on_post_ready_callback=on_post_ingested, bot=bot)
    await ingestion.start()

    # 7.1 Setup Weekly Top-5 Accident Hotspots Infographic Service (Friday 18:00 local time)
    weekly_hotspots: WeeklyHotspotsService = WeeklyHotspotsService(bot=bot)
    await weekly_hotspots.start()

    # 7.2 Setup Autonomous Metrics Collector & Private Owner DM Analytics Report (Sunday 20:00)
    analytics_report: AnalyticsReportService = AnalyticsReportService(
        bot=bot,
        telethon_client_getter=lambda: ingestion.client,
    )
    await analytics_report.start()

    # 8. Mark pipeline ready and notify editorial staff
    is_running = True
    await _notify_editorial_startup(bot)

    # 9. Graceful Shutdown Handlers
    stop_event: asyncio.Event = asyncio.Event()

    def signal_handler(*args) -> None:
        logger.info("Shutdown signal received. Initiating graceful stop...")
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, signal_handler)
        except (NotImplementedError, AttributeError):
            try:
                signal.signal(sig, signal_handler)
            except Exception:
                pass

    try:
        logger.info("Starting Telegram Bot Polling...")
        await _run_polling_supervisor(dp=dp, bot=bot, stop_event=stop_event, polling_timeout=15)
    except Exception as exc:
        exit_code = 1
        logger.opt(exception=exc).error(f"Fatal error in main execution loop: {exc}")
    finally:
        logger.info("Cleaning up pipeline services...")
        if is_running:
            try:
                await asyncio.wait_for(_notify_editorial_shutdown(bot), timeout=5.0)
            except Exception as e:
                logger.warning(f"Error sending shutdown notification: {e}")
        try:
            await asyncio.wait_for(ingestion.stop(), timeout=5.0)
        except Exception as e:
            logger.warning(f"Error stopping ingestion: {e}")

        try:
            await asyncio.wait_for(media_cleaner.stop(), timeout=5.0)
        except Exception as e:
            logger.warning(f"Error stopping media cleaner: {e}")

        try:
            await asyncio.wait_for(analytics_report.stop(), timeout=5.0)
        except Exception as e:
            logger.warning(f"Error stopping analytics report: {e}")

        try:
            await asyncio.wait_for(weekly_hotspots.stop(), timeout=5.0)
        except Exception as e:
            logger.warning(f"Error stopping weekly hotspots: {e}")

        try:
            await asyncio.wait_for(fuel_digest.stop(), timeout=5.0)
        except Exception as e:
            logger.warning(f"Error stopping fuel digest: {e}")

        try:
            await asyncio.wait_for(evening_digest.stop(), timeout=5.0)
        except Exception as e:
            logger.warning(f"Error stopping evening digest: {e}")

        try:
            await asyncio.wait_for(midday_digest.stop(), timeout=5.0)
        except Exception as e:
            logger.warning(f"Error stopping midday digest: {e}")

        try:
            await asyncio.wait_for(morning_digest.stop(), timeout=5.0)
        except Exception as e:
            logger.warning(f"Error stopping morning digest: {e}")

        try:
            await asyncio.wait_for(publisher.stop(), timeout=5.0)
        except Exception as e:
            logger.warning(f"Error stopping publisher: {e}")

        try:
            ai_rewriter = get_ai_rewriter()
            await asyncio.wait_for(ai_rewriter.close(), timeout=5.0)
        except Exception as e:
            logger.warning(f"Error closing AI rewriter client: {e}")

        try:
            from src.services.watermark import get_watermark_service
            watermark_svc = get_watermark_service()
            await asyncio.wait_for(watermark_svc.close(), timeout=5.0)
        except Exception as e:
            logger.warning(f"Error closing Watermark service client: {e}")

        try:
            from src.services.deduplication import get_deduplication_service
            dedup_svc = get_deduplication_service()
            await asyncio.wait_for(dedup_svc.close(), timeout=5.0)
        except Exception as e:
            logger.warning(f"Error closing Deduplication service client: {e}")

        try:
            from src.services.max_publisher import get_max_publisher_service
            max_pub = get_max_publisher_service()
            await asyncio.wait_for(max_pub.close(), timeout=5.0)
        except Exception as e:
            logger.warning(f"Error closing MAX publisher client: {e}")

        try:
            await asyncio.wait_for(bot.session.close(), timeout=5.0)
        except Exception as e:
            logger.warning(f"Error closing bot session: {e}")

        if redis_client:
            try:
                await asyncio.wait_for(redis_client.aclose(), timeout=3.0)
                logger.info("Redis client connection closed.")
            except Exception as e:
                logger.warning(f"Error closing Redis client: {e}")

        try:
            await asyncio.wait_for(engine.dispose(), timeout=5.0)
            logger.info("Database engine disposed.")
        except Exception as e:
            logger.warning(f"Error disposing database engine: {e}")

        logger.info("Pipeline stopped cleanly.")
        instance_lock.release()
    return exit_code


if __name__ == "__main__":
    code = 0
    try:
        code = asyncio.run(main()) or 0
    except (KeyboardInterrupt, SystemExit) as exc:
        logger.info("Process terminated.")
        if isinstance(exc, SystemExit) and isinstance(exc.code, int):
            code = exc.code
    except Exception as exc:
        logger.opt(exception=exc).critical(f"Unhandled top-level exception: {exc}")
        code = 1
    if code != 0:
        sys.exit(code)
