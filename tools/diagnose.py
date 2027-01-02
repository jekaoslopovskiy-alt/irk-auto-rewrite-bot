"""Comprehensive diagnostic script for Irkutsk Auto News Bot environment."""

import argparse
import asyncio
import os
import socket
import sys
from pathlib import Path
from urllib.parse import urlparse

# Add project root to sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def check_mark(success: bool) -> str:
    return " [ OK ] " if success else " [FAIL] "


def _is_proxy_reachable(url: str, timeout: float = 1.0) -> bool:
    try:
        parsed = urlparse(url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (1080 if "socks" in (parsed.scheme or "") else 8080)
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


async def main(local_only: bool = False) -> int:
    print("=" * 65)
    print("   ДИАГНОСТИКА СИСТЕМЫ И ОКРУЖЕНИЯ: БОТ «НА КОЛЁСАХ»")
    print("=" * 65)
    print()

    # 1. Python & Modules
    print("[1/6] Проверка библиотек Python...")
    modules = [
        ("aiogram", "aiogram 3.x"),
        ("telethon", "Telethon (userbot)"),
        ("asyncpg", "asyncpg (PostgreSQL driver)"),
        ("sqlalchemy", "SQLAlchemy 2.x"),
        ("redis.asyncio", "redis-py"),
        ("cv2", "OpenCV"),
        ("PIL", "Pillow (обработка картинок)"),
        ("pydantic", "Pydantic V2"),
        ("openai", "OpenAI / DeepSeek SDK"),
        ("feedparser", "FeedParser (RSS)"),
        ("loguru", "Loguru"),
    ]
    all_modules_ok = True
    for mod_name, label in modules:
        try:
            __import__(mod_name)
            print(f"  {check_mark(True)} {label}")
        except Exception as e:
            all_modules_ok = False
            print(f"  {check_mark(False)} {label}: {e}")

    # 2. Database (PostgreSQL)
    print("\n[2/6] Проверка подключения к PostgreSQL...")
    from src.config import get_settings
    settings = get_settings()

    db_ok = False
    try:
        import asyncpg
        conn = await asyncpg.connect(
            user=settings.POSTGRES_USER,
            password=settings.POSTGRES_PASSWORD,
            database=settings.POSTGRES_DB,
            host=settings.POSTGRES_HOST,
            port=settings.POSTGRES_PORT,
            timeout=5.0,
        )
        tables = await conn.fetch("SELECT table_name FROM information_schema.tables WHERE table_schema='public'")
        table_names = [t["table_name"] for t in tables]
        status_rows = await conn.fetch("SELECT moderation_status, count(*) FROM posts GROUP BY 1 ORDER BY 2 DESC")
        index_cnt = await conn.fetchval("SELECT count(*) FROM pg_indexes WHERE schemaname='public'")
        await conn.close()
        print(f"  {check_mark(True)} PostgreSQL доступен на порту {settings.POSTGRES_PORT} (индексов: {index_cnt})")
        print(f"       Таблицы в БД: {', '.join(table_names) if table_names else 'нет таблиц'}")
        if status_rows:
            summary = ", ".join(f"{r[0]}={r[1]}" for r in status_rows)
            print(f"       Посты по статусам: {summary}")
        db_ok = True
    except Exception as e:
        print(f"  {check_mark(False)} Ошибка подключения к PostgreSQL: {e}")
        print("       (Если служба ещё не запущена, это нормально)")

    # 3. Redis & Local Media Disk Check
    print("\n[3/6] Проверка Redis и папки ./media...")
    redis_ok = False
    try:
        from redis.asyncio import Redis
        try:
            r = Redis.from_url(settings.REDIS_URL, protocol=2, socket_timeout=3.0)
            pong = await r.ping()
        except Exception:
            r = Redis.from_url(settings.REDIS_URL, socket_timeout=3.0)
            pong = await r.ping()
        info = await r.info("memory") if pong else {}
        mem_human = info.get("used_memory_human", "?")
        await r.aclose()
        if pong:
            print(f"  {check_mark(True)} Redis отвечает на пинг (память: {mem_human})")
            redis_ok = True
        else:
            print(f"  {check_mark(False)} Redis не вернул PONG")
    except Exception as e:
        print(f"  {check_mark(False)} Ошибка подключения к Redis: {e}")
        print("       (Если служба ещё не запущена, это нормально)")

    media_dir = Path(settings.MEDIA_DIR)
    if media_dir.exists():
        files = [f for f in media_dir.iterdir() if f.is_file()]
        total_mb = sum(f.stat().st_size for f in files) / (1024 * 1024)
        print(f"  {check_mark(True)} Папка медиа: {len(files)} файл(ов), {total_mb:.2f} МБ")
    else:
        print(f"  {check_mark(True)} Папка медиа ({media_dir}) отсутствует/пуста")

    if local_only:
        print("\n[4-6] Внешние API проверки (Telegram / Telethon / LLM) пропущены (--local).")
        print("\n" + "=" * 65)
        print("   ЛОКАЛЬНАЯ ДИАГНОСТИКА ЗАВЕРШЕНА")
        print("=" * 65)
        return 0 if (all_modules_ok and db_ok and redis_ok) else 1

    # 4. Telegram Bot API
    print("\n[4/6] Проверка Telegram Bot API (токен @BotFather)...")
    try:
        from aiogram import Bot
        from aiogram.client.session.aiohttp import AiohttpSession

        proxy_url = (settings.TELEGRAM_PROXY or "").strip() or None
        if proxy_url and _is_proxy_reachable(proxy_url):
            session = AiohttpSession(proxy=proxy_url, timeout=15)
        else:
            session = AiohttpSession(timeout=15)
        bot = Bot(token=settings.BOT_TOKEN, session=session)
        try:
            me = await bot.get_me()
            print(f"  {check_mark(True)} Бот авторизован: @{me.username} ({me.full_name}, ID: {me.id})")
        finally:
            await bot.session.close()
    except Exception as e:
        print(f"  {check_mark(False)} Ошибка токена Telegram Bot: {e}")

    # 5. Telethon Session
    print("\n[5/6] Проверка сессии Telethon (граббер постов)...")
    try:
        from telethon import TelegramClient
        from telethon.sessions import StringSession
        client = TelegramClient(StringSession(settings.TELEGRAM_SESSION_STRING), settings.TELEGRAM_API_ID, settings.TELEGRAM_API_HASH)
        await client.connect()
        if await client.is_user_authorized():
            user = await client.get_me()
            print(f"  {check_mark(True)} Telethon авторизован: {user.first_name} (@{user.username}, ID: {user.id})")
        else:
            print(f"  {check_mark(False)} Telethon не авторизован (нужен код подтверждения)")
        await client.disconnect()
    except Exception as e:
        print(f"  {check_mark(False)} Ошибка сессии Telethon: {e}")

    # 6. DeepSeek / AI
    print("\n[6/6] Проверка AI рерайтера (DeepSeek API)...")
    ai_client = None
    try:
        import openai
        ai_client = openai.AsyncOpenAI(api_key=settings.OPENAI_API_KEY, base_url=settings.OPENAI_BASE_URL, timeout=10.0)
        await ai_client.chat.completions.create(
            model=settings.OPENAI_MODEL,
            messages=[{"role": "user", "content": "Тест связи"}],
            max_tokens=10,
        )
        print(f"  {check_mark(True)} AI отвечает штатно (модель: {settings.OPENAI_MODEL})")
    except Exception as e:
        print(f"  {check_mark(False)} Ошибка AI API: {e}")
    finally:
        if ai_client is not None:
            await ai_client.close()

    print("\n" + "=" * 65)
    print("   ДИАГНОСТИКА ЗАВЕРШЕНА")
    print("=" * 65)
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="System diagnostics for Irkutsk Auto Bot")
    parser.add_argument("--local", action="store_true", help="Run only offline local checks (skip external APIs)")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(local_only=args.local)))
