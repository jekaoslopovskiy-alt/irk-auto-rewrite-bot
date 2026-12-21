"""Offline performance, memory, and event-loop latency audit for Irkutsk Auto Bot.

Run under PYTHONASYNCIODEBUG=1:
    python tools/profile_audit.py
"""

from __future__ import annotations

import asyncio
import cProfile
import ctypes
from ctypes import wintypes
import datetime
import io
import os
import pstats
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Ensure asyncio slow-callback threshold is tight during audit
os.environ.setdefault("PYTHONASYNCIODEBUG", "1")


def _get_rss_mb() -> float:
    """Measure current Windows process WorkingSetSize in MB."""
    try:
        class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        psapi = ctypes.windll.psapi
        psapi.GetProcessMemoryInfo.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(PROCESS_MEMORY_COUNTERS),
            wintypes.DWORD,
        ]
        pmc = PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(pmc)
        psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb)
        return pmc.WorkingSetSize / (1024 * 1024)
    except Exception:
        return 0.0


def _build_synthetic_posts(count: int = 200):
    streets = [
        "ул. Байкальская",
        "плотина ГЭС",
        "Академический мост",
        "Маратовское кольцо",
        "ул. Лермонтова",
        "ул. Трактовая",
        "Глазковский мост",
        "Култукский тракт",
        "объездная Ново-Ленино",
        "ул. Советская",
    ]
    events = [
        "столкнулись два легковых автомобиля",
        "образовался плотный затор в сторону центра",
        "коммунальная техника очищает проезжую часть от снега",
        "не работает светофор на пересечении",
        "введено временное ограничение движения",
    ]
    records = []
    for i in range(count):
        st = streets[i % len(streets)]
        ev = events[i % len(events)]
        raw = f"В Иркутске на участке {st} ({i} км): {ev}. Очевидцы сообщают о снижении скорости потока."
        title = f"ДТП и обстановка: {st}"
        cleaned = f"<b>{title}</b>\n\n{raw}\n\n#Дороги38 #НаКолёсах38"
        records.append((1000 + i, None, raw, title, cleaned))
    return records


async def main() -> int:
    from src.bot.formatting import format_editorial_card, safe_telegram_caption, to_telegram_html
    from src.services.content_filter import ContentFilter
    from src.services.deduplication import (
        _extract_text_features,
        _score_text_candidates_sync,
        calculate_hamming_distance,
    )
    from src.services.morning_card import render_morning_card

    print("=" * 68)
    print("  PERFORMANCE, MEMORY & ASYNCIO AUDIT: IRK AUTO BOT")
    print("=" * 68)

    # 1. Verify sklearn is NOT loaded
    sklearn_loaded = "sklearn" in sys.modules
    print(f"[1/6] Heavy sklearn loaded? {sklearn_loaded} (expected: False)")
    if sklearn_loaded:
        print("  [FAIL] sklearn was unexpectedly imported!")
        return 1

    # 2. Event loop stall check during async dedup over 200 posts
    loop = asyncio.get_running_loop()
    loop.slow_callback_duration = 0.05  # 50 ms threshold
    posts = _build_synthetic_posts(200)
    incoming = "На участке Култукский тракт произошло столкновение двух машин, движение замедлено."

    _extract_text_features.cache_clear()
    tracemalloc.start()

    # Cold cache benchmark (includes to_thread offloading)
    t_loop_before = loop.time()
    t0 = time.perf_counter()
    await asyncio.to_thread(_score_text_candidates_sync, incoming, None, posts, 0.68)
    cold_ms = (time.perf_counter() - t0) * 1000
    loop_wall_ms = (loop.time() - t_loop_before) * 1000

    # Measure direct event loop lag while to_thread executes
    lag_samples = []

    async def _ticker():
        for _ in range(10):
            s0 = time.perf_counter()
            await asyncio.sleep(0.005)
            lag_samples.append((time.perf_counter() - s0 - 0.005) * 1000)

    ticker_task = asyncio.create_task(_ticker())
    await asyncio.to_thread(_score_text_candidates_sync, incoming, None, posts, 0.68)
    await ticker_task
    max_lag_ms = max(lag_samples) if lag_samples else 0.0

    # Warm cache benchmark (single-thread cProfile)
    pr = cProfile.Profile()
    pr.enable()
    t0 = time.perf_counter()
    _score_text_candidates_sync(incoming, None, posts, 0.68)
    warm_ms = (time.perf_counter() - t0) * 1000
    pr.disable()

    print(f"[2/6] Deduplication (200 posts / ~400 pairs):")
    print(f"      Cold cache (off-loop): {cold_ms:.2f} ms (loop wall: {loop_wall_ms:.2f} ms, max loop lag: {max_lag_ms:.2f} ms)")
    print(f"      Warm cache (exact TF-IDF + overlap): {warm_ms:.2f} ms")

    # 3. Hamming 10k ops
    h1, h2 = "a1b2c3d4e5f60718", "a1b2c3d4e5f60719"
    t0 = time.perf_counter()
    for _ in range(10000):
        calculate_hamming_distance(h1, h2)
    ham_ms = (time.perf_counter() - t0) * 1000
    print(f"[3/6] calculate_hamming_distance x10,000: {ham_ms:.2f} ms")

    # 4. ContentFilter 1k ops
    sample_filter = "На плотине ГЭС сильный гололёд и пробка 5 км, столкнулись Тойота и Хёндэ"
    t0 = time.perf_counter()
    for _ in range(1000):
        ContentFilter.check_is_clean(sample_filter, has_media=False)
    flt_ms = (time.perf_counter() - t0) * 1000
    print(f"[4/6] ContentFilter.check_is_clean x1,000: {flt_ms:.2f} ms")

    # 5. Formatting 1k ops
    sample_fmt = "**Внимание!** ДТП на ул. Байкальской & плотине ГЭС 🚗 <br/> Подробности далее."
    t0 = time.perf_counter()
    for _ in range(1000):
        h = to_telegram_html(sample_fmt)
        safe_telegram_caption(h, max_length=1024)
        format_editorial_card(101, h, is_ugc=True, ugc_author={"username": "irk_driver"})
    fmt_ms = (time.perf_counter() - t0) * 1000
    print(f"[5/6] Formatting pipeline x1,000: {fmt_ms:.2f} ms")

    # 6. Morning card rendering into temp dir
    with tempfile.TemporaryDirectory() as tmpdir:
        out_card = Path(tmpdir) / "card.jpg"
        weather = {
            "sunrise": "08:24",
            "sunset": "17:09",
            "range_str": "-10° ... -4°",
            "morning": {"temp": "-9°", "desc": "пасмурно", "code": 3},
            "day": {"temp": "-4°", "desc": "снег", "code": 71},
            "evening": {"temp": "-7°", "desc": "малооблачно", "code": 1},
            "wind": {"speed": "3–6 м/с", "dir": "СЗ"},
            "road_hint": "Снежный накат, местами гололедица",
        }
        traffic = {"level": 6, "hint": "Местами затруднения", "time": "07:00"}
        t0 = time.perf_counter()
        render_morning_card(
            weather_data=weather,
            traffic_info=traffic,
            style="dark",
            output_path=out_card,
            now_local=datetime.datetime(2026, 11, 25, 7, 0),
        )
        card_ms = (time.perf_counter() - t0) * 1000
    print(f"[6/6] render_morning_card (900x1200): {card_ms:.2f} ms")

    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    rss_mb = _get_rss_mb()

    print("\n--- Memory Summary ---")
    print(f"  tracemalloc peak: {peak_bytes / (1024 * 1024):.2f} MB")
    print(f"  Process WorkingSet RSS: {rss_mb:.1f} MB")

    sio = io.StringIO()
    ps = pstats.Stats(pr, stream=sio).sort_stats("cumulative")
    ps.print_stats(12)
    print("\n--- cProfile Top 12 Cumulative (warm dedup) ---")
    print(sio.getvalue())
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
