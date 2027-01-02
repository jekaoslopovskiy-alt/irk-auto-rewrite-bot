import json
import asyncio
import contextlib
import datetime
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import openai

from src.database.models import MediaType, ModerationStatus
from src.services.ai_rewriter import AIRewriterService
from src.services.evening_digest import EveningDigestService
from src.services.fuel_digest import FuelDigestService
from src.services.listener import IngestionService
from src.services.media_cleaner import MediaCleanerService, delete_post_media_files
from src.services.midday_digest import MiddayDigestService
from src.services.morning_digest import MorningDigestService
from src.services.publisher import PublisherService
from src.services.video_watermark import VideoWatermarkCleaner
from src.services.watermark import WatermarkService


class _FakeResult:
    def __init__(self, items=None, scalar=None):
        self._items = items or []
        self._scalar = scalar

    def scalars(self):
        return self

    def all(self):
        return self._items

    def scalar_one_or_none(self):
        return self._scalar


class TestServices(unittest.IsolatedAsyncioTestCase):
    async def test_evening_digest_retry_cap_and_reuse_pending(self) -> None:
        svc = EveningDigestService(bot=AsyncMock())
        svc.ai_rewriter = AsyncMock()
        svc.ai_rewriter.generate_evening_traffic = AsyncMock(return_value="<b>Пробки</b>")
        svc.ai_rewriter.generate_evening_digest = AsyncMock(return_value="<b>Итоги</b>")

        created_posts = []

        @contextlib.asynccontextmanager
        async def fake_db():
            session = AsyncMock()
            session.execute.return_value = _FakeResult(scalar=SimpleNamespace(id=1))
            session.add = MagicMock()

            def on_commit():
                for c in session.add.call_args_list:
                    obj = c.args[0]
                    if hasattr(obj, "moderation_status"):
                        obj.id = 100 + len(created_posts)
                        created_posts.append(obj.id)

            session.commit = AsyncMock(side_effect=on_commit)
            yield session

        with patch("src.services.evening_digest.get_db_session", fake_db), patch(
            "src.services.morning_digest.MorningDigestService.fetch_yandex_traffic",
            new_callable=AsyncMock,
            return_value={"level": 5, "summary": "5 из 10 баллов"},
        ), patch(
            "src.bot.handlers.editorial.send_editorial_card",
            new_callable=AsyncMock,
            return_value=None,  # simulate Telegram delivery failure
        ):
            # 1st attempt generates + inserts 1 DB row, delivery fails
            r1 = await svc.create_and_send_evening_traffic(reuse_pending=True)
            # 2nd & 3rd attempts reuse pending_post_id -> NO duplicate DB row or LLM call!
            r2 = await svc.create_and_send_evening_traffic(reuse_pending=True)
            r3 = await svc.create_and_send_evening_traffic(reuse_pending=True)

        self.assertIsNone(r1)
        self.assertIsNone(r2)
        self.assertIsNone(r3)
        self.assertEqual(len(created_posts), 1)
        svc.ai_rewriter.generate_evening_traffic.assert_awaited_once()

    async def test_evening_scheduler_loop_retries_across_hour_boundary_and_caps(self) -> None:
        svc = EveningDigestService(bot=AsyncMock())
        svc.settings = SimpleNamespace(
            tz=datetime.timezone(datetime.timedelta(hours=8)),
            TRAFFIC_EVENING_HOUR=17,
            TRAFFIC_EVENING_MINUTE=40,
            EVENING_RETRO_HOUR=21,
            EVENING_RETRO_MINUTE=0,
        )
        # Fail during 17:40..18:05 (crossing hour boundary), then succeed at ~18:10
        svc.create_and_send_evening_traffic = AsyncMock(side_effect=[None, None, None, None, 505])
        svc._is_running = True

        fake_now = datetime.datetime(2026, 11, 25, 17, 41, tzinfo=svc.settings.tz)

        class FakeDateTime(datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                return fake_now

        sleep_calls = 0

        async def fake_sleep(_secs):
            nonlocal sleep_calls, fake_now
            sleep_calls += 1
            fake_now = fake_now + datetime.timedelta(minutes=6)
            if sleep_calls >= 8:
                svc._is_running = False

        with patch("src.services.evening_digest.datetime.datetime", FakeDateTime), patch(
            "src.services.evening_digest.asyncio.sleep", side_effect=fake_sleep
        ):
            await svc._scheduler_loop()

        self.assertEqual(svc.create_and_send_evening_traffic.await_count, 5)
        self.assertEqual(svc._last_traffic_run_date, datetime.date(2026, 11, 25))

        # Also verify hard daily attempt cap stops retries even while still inside window
        svc_capped = EveningDigestService(bot=AsyncMock())
        svc_capped._MAX_DAILY_ATTEMPTS = 4
        svc_capped.settings = svc.settings
        svc_capped.create_and_send_evening_traffic = AsyncMock(return_value=None)
        svc_capped._is_running = True
        fake_now = datetime.datetime(2026, 11, 25, 17, 41, tzinfo=svc.settings.tz)
        sleep_calls = 0

        async def fake_sleep_capped(_secs):
            nonlocal sleep_calls, fake_now
            sleep_calls += 1
            fake_now = fake_now + datetime.timedelta(minutes=6)
            if sleep_calls >= 8:
                svc_capped._is_running = False

        with patch("src.services.evening_digest.datetime.datetime", FakeDateTime), patch(
            "src.services.evening_digest.asyncio.sleep", side_effect=fake_sleep_capped
        ):
            await svc_capped._scheduler_loop()

        self.assertEqual(svc_capped.create_and_send_evening_traffic.await_count, 4)
        self.assertEqual(svc_capped._last_traffic_run_date, datetime.date(2026, 11, 25))

    async def test_schedule_window_and_morning_undelivered_recovery(self) -> None:
        from src.utils.schedule_window import (
            is_post_delivered,
            is_within_daily_window,
            retry_cooldown_minutes,
        )

        tz = datetime.timezone(datetime.timedelta(hours=8))
        self.assertFalse(is_within_daily_window(datetime.datetime(2026, 12, 5, 7, 29, tzinfo=tz), 7, 30, 180))
        self.assertTrue(is_within_daily_window(datetime.datetime(2026, 12, 5, 7, 30, tzinfo=tz), 7, 30, 180))
        self.assertTrue(is_within_daily_window(datetime.datetime(2026, 12, 5, 10, 15, tzinfo=tz), 7, 30, 180))
        self.assertFalse(is_within_daily_window(datetime.datetime(2026, 12, 5, 10, 31, tzinfo=tz), 7, 30, 180))

        self.assertEqual(retry_cooldown_minutes(1), 2)
        self.assertEqual(retry_cooldown_minutes(2), 3)
        self.assertEqual(retry_cooldown_minutes(3), 5)
        self.assertEqual(retry_cooldown_minutes(10), 5)

        undelivered = SimpleNamespace(
            id=901,
            moderation_status=ModerationStatus.PENDING,
            published_message_id=None,
            review_message_id=None,
            extra_data={"is_morning_digest": True},
        )
        delivered_review = SimpleNamespace(
            id=902,
            moderation_status=ModerationStatus.PENDING,
            published_message_id=None,
            review_message_id=77,
            extra_data={"is_morning_digest": True},
        )
        self.assertFalse(is_post_delivered(undelivered))
        self.assertTrue(is_post_delivered(delivered_review))

        svc = MorningDigestService(bot=AsyncMock())
        svc.settings = SimpleNamespace(tz=tz)

        @contextlib.asynccontextmanager
        async def fake_db():
            session = AsyncMock()
            session.execute.return_value = _FakeResult(items=[undelivered])
            yield session

        with patch("src.services.morning_digest.get_db_session", fake_db):
            await svc._init_last_run_date_from_db()

        self.assertIsNone(svc._last_run_date)
        self.assertEqual(svc._pending_post_id, 901)

    async def test_listener_network_timeout_aborts_without_penalizing_channels(self) -> None:
        svc = IngestionService.__new__(IngestionService)
        svc.settings = SimpleNamespace(
            CHANNEL_POLL_INTERVAL_MINUTES=15,
            MONITORED_CHANNELS=["chan1", "chan2", "chan3"],
            RSS_FEEDS=[],
        )
        svc._poll_lock = asyncio.Lock()
        initial_poll_time = datetime.datetime(2026, 12, 5, 3, 0, tzinfo=datetime.timezone.utc)
        svc._last_poll_time = initial_poll_time
        svc._entity_cache = {}
        svc._failed_channel_until = {}
        svc._channel_last_seen_ids = {}
        svc._ai_semaphore = asyncio.Semaphore(3)
        svc.client = AsyncMock()
        svc.client.is_connected = MagicMock(return_value=True)
        svc.client.get_entity = AsyncMock(side_effect=asyncio.TimeoutError("VPN down"))
        svc.bot = None

        count = await svc.poll_and_dispatch_news_pack()
        self.assertEqual(count, 0)
        # Aborted after 2 consecutive network errors (did not hit chan3)
        self.assertEqual(svc.client.get_entity.await_count, 2)
        # Must NOT penalize channels into negative cache on network outage
        self.assertEqual(svc._failed_channel_until, {})
        # Must NOT advance _last_poll_time when aborted due to network outage
        self.assertEqual(svc._last_poll_time, initial_poll_time)

    async def test_publisher_queued_post_backoff_and_recovery(self) -> None:
        pub = PublisherService(bot=AsyncMock())
        due_row = (42, datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=1))

        @contextlib.asynccontextmanager
        async def fake_db():
            session = AsyncMock()
            res = MagicMock()
            res.all.return_value = [due_row]
            session.execute.return_value = res
            yield session

        pub.publish_post = AsyncMock(return_value=False)
        with patch("src.services.publisher.get_db_session", fake_db):
            await pub.process_due_queued_posts()
            # Immediate second tick should be skipped due to backoff
            await pub.process_due_queued_posts()

        self.assertEqual(pub.publish_post.await_count, 1)
        self.assertIn(42, pub._queued_retry_after)
        self.assertEqual(pub._queued_fail_counts[42], 1)

        # Once backoff expires and VPN recovers, publish succeeds and clears backoff state
        pub._queued_retry_after[42] = time.monotonic() - 1.0
        pub.publish_post = AsyncMock(return_value=True)
        with patch("src.services.publisher.get_db_session", fake_db):
            await pub.process_due_queued_posts()

        pub.publish_post.assert_awaited_once_with(post_id=42)
        self.assertNotIn(42, pub._queued_retry_after)
        self.assertNotIn(42, pub._queued_fail_counts)

    async def test_fuel_digest_persists_fuel_trend_in_jsonb_on_insert(self) -> None:
        svc = FuelDigestService(bot=AsyncMock())
        svc.ai_rewriter = AsyncMock()
        svc.ai_rewriter.generate_fuel_digest = AsyncMock(
            return_value="На этот раз цены на бензин подешевели на 50 копеек."
        )
        added_posts = []

        @contextlib.asynccontextmanager
        async def fake_db():
            session = AsyncMock()
            session.execute.return_value = _FakeResult(scalar=SimpleNamespace(id=2))
            session.add = MagicMock()

            def on_flush():
                for c in session.add.call_args_list:
                    obj = c.args[0]
                    if hasattr(obj, "moderation_status"):
                        obj.id = 808
                        added_posts.append(obj)

            session.flush = AsyncMock(side_effect=on_flush)
            yield session

        with tempfile.TemporaryDirectory() as tmpdir:
            svc.settings = SimpleNamespace(
                MEDIA_DIR=Path(tmpdir),
                tz=datetime.timezone.utc,
                FUEL_DIGEST_AUTO_PUBLISH=False,
            )
            with patch("src.services.fuel_digest.get_db_session", fake_db), patch(
                "src.services.fuel_digest.fetch_fuelprice_irkutsk",
                new_callable=AsyncMock,
                return_value=None,
            ), patch(
                "src.services.fuel_digest._prepare_fuel_cover_file", return_value=None
            ), patch(
                "src.bot.handlers.editorial.send_editorial_card",
                new_callable=AsyncMock,
                return_value=42,
            ):
                post_id = await svc.create_and_send_digest()

        self.assertEqual(post_id, 808)
        self.assertEqual(len(added_posts), 1)
        # fuel_trend MUST be present directly at Post construction time
        self.assertEqual(added_posts[0].extra_data.get("fuel_trend"), "down")
        self.assertTrue(added_posts[0].extra_data.get("is_fuel_digest"))

    async def test_fuelprice_irkutsk_parser_deltas_and_morning_0730_default(self) -> None:
        from src.config import Settings
        from src.services.fuel_digest import (
            compute_snapshot_trend,
            format_fuel_context,
            parse_fuelprice_irkutsk_html,
        )

        # Verify morning digest default schedule is 07:30
        s = Settings()
        self.assertEqual((s.TRAFFIC_MORNING_HOUR, s.TRAFFIC_MORNING_MINUTE), (7, 30))

        sample_html = """
        <div class="bg-white dark:bg-gray-800 rounded-lg shadow-md p-4 flex flex-col">
            <header><p class="text-lg font-semibold link">Роснефть №67463</p></header>
            <ul>
                <li class="mb-2"><span class="product_name">Аи-92</span> : <span>68.4</span> ₽ <small>2026-11-27</small></li>
                <li class="mb-2"><span class="product_name">Аи-95</span> : <span>72.1</span> ₽ <small>2026-11-27</small></li>
                <li class="mb-2"><span class="product_name">Аи-100</span> : <span>99.5</span> ₽ <small>2026-11-27</small></li>
                <li class="mb-2"><span class="product_name">ДТ2</span> : <span>89.2</span> ₽ <small>2026-11-27</small></li>
            </ul>
        </div>
        <div class="bg-white dark:bg-gray-800 rounded-lg shadow-md p-4 flex flex-col">
            <header><p class="text-lg font-semibold link">КрайсНефть №031</p></header>
            <ul>
                <li class="mb-2"><span class="product_name">Аи-92</span> : <span>70.7</span> ₽ <small>2026-11-27</small></li>
                <li class="mb-2"><span class="product_name">Аи-95</span> : <span>74.4</span> ₽ <small>2026-11-27</small></li>
                <li class="mb-2"><span class="product_name">Аи-98</span> : <span>124</span> ₽ <small>2026-11-27</small></li>
                <li class="mb-2"><span class="product_name">ДТ</span> : <span>97.7</span> ₽ <small>2026-11-27</small></li>
            </ul>
        </div>
        <div class="bg-white dark:bg-gray-800 rounded-lg shadow-md p-4 flex flex-col">
            <header><p class="text-lg font-semibold link">БРК №8</p></header>
            <ul>
                <li class="mb-2"><span class="product_name">Аи-92</span> : <span>70.7</span> ₽ <small>2026-11-27</small></li>
                <li class="mb-2"><span class="product_name">ДТ</span> : <span>87.7</span> ₽ <small>2026-11-27</small></li>
            </ul>
        </div>
        <div class="bg-white dark:bg-gray-800 rounded-lg shadow-md p-4 flex flex-col">
            <header><p class="text-lg font-semibold link">ОМНИ №27</p></header>
            <ul>
                <li class="mb-2"><span class="product_name">Аи-92</span> : <span>70.7</span> ₽ <small>2026-11-27</small></li>
                <li class="mb-2"><span class="product_name">ДТ</span> : <span>91.9</span> ₽ <small>2026-11-27</small></li>
            </ul>
        </div>
        """
        snap = parse_fuelprice_irkutsk_html(sample_html)
        self.assertEqual(snap["updated_date"], "2026-11-27")
        self.assertEqual(snap["chains"]["Роснефть"]["АИ-92"], 68.4)
        self.assertEqual(snap["chains"]["Роснефть"]["ДТ"], 89.2)
        self.assertEqual(snap["chains"]["КрайсНефть"]["АИ-98"], 124.0)
        self.assertEqual(snap["chains"]["БРК"]["ДТ"], 87.7)
        self.assertEqual(snap["chains"]["ОМНИ"]["ДТ"], 91.9)

        prev_snap = {
            "updated_date": "2026-11-20",
            "chains": {
                "Роснефть": {"АИ-92": 68.0, "АИ-95": 72.1, "ДТ": 89.2},
            },
        }
        self.assertEqual(compute_snapshot_trend(snap, prev_snap), "up")
        ctx = format_fuel_context(snap, prev_snap)
        self.assertIn("fuelprice.ru/irkutsk", ctx)
        self.assertIn("+0,40 руб.", ctx)
        self.assertIn("без изменений", ctx)
        self.assertIn("самая низкая цена", ctx)
        self.assertIn("самая высокая цена", ctx)

    async def test_morning_and_midday_reuse_pending_on_retry(self) -> None:
        m_svc = MorningDigestService(bot=AsyncMock())
        m_svc._pending_post_id = 333
        m_svc._pending_verified_count = 4
        with patch.object(m_svc, "_deliver_morning_digest", new_callable=AsyncMock, return_value=333) as m_deliv:
            res = await m_svc.create_and_send_digest(reuse_pending=True)
        self.assertEqual(res, 333)
        m_deliv.assert_awaited_once_with(333, 4)
        self.assertIsNone(m_svc._pending_post_id)

        mid_svc = MiddayDigestService(bot=AsyncMock())
        mid_svc._pending_post_id = 444
        with patch.object(mid_svc, "_deliver_midday_post", new_callable=AsyncMock, return_value=444) as mid_deliv:
            res2 = await mid_svc.create_and_send_midday_traffic(reuse_pending=True)
        self.assertEqual(res2, 444)
        mid_deliv.assert_awaited_once_with(444)
        self.assertIsNone(mid_svc._pending_post_id)

    async def test_watermark_ai_error_returns_none_and_close_cleans_clients(self) -> None:
        wm = WatermarkService.__new__(WatermarkService)
        wm.settings = SimpleNamespace(OPENAI_MODEL="m")
        wm._ai_client = AsyncMock()
        wm._http_client = AsyncMock()
        wm._http_client.is_closed = False
        wm._video_semaphore = asyncio.Semaphore(1)

        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tf:
            tmp_path = Path(tf.name)
        try:
            from PIL import Image
            Image.new("RGB", (64, 64), (100, 100, 100)).save(tmp_path)
            wm._ai_client.chat.completions.create = AsyncMock(side_effect=RuntimeError("API down"))
            boxes, text_boxes, corner = await wm.detect_photo_watermarks_and_layout_ai(str(tmp_path))
            self.assertIsNone(boxes)
            self.assertEqual(text_boxes, [])
            self.assertIsNone(corner)
        finally:
            tmp_path.unlink(missing_ok=True)

        ai_client = wm._ai_client
        http_client = wm._http_client
        await wm.close()
        ai_client.close.assert_awaited_once()
        http_client.aclose.assert_awaited_once()
        self.assertIsNone(wm._ai_client)
        self.assertIsNone(wm._http_client)

    async def test_video_cleaner_temporal_fallback_when_ai_errors(self) -> None:
        import numpy as np

        cleaner = VideoWatermarkCleaner(
            ai_client=AsyncMock(),
            ai_model="m",
            find_ffmpeg_fn=lambda: "ffmpeg",
            find_ffprobe_fn=lambda: None,
            get_dimensions_fn=lambda _: (128, 128),
            create_badge_fn=lambda w, h, t, c: (MagicMock(), 0, 0),
            get_badge_dims_fn=lambda w, h, t: (20, 20),
            select_corner_fn=lambda *a, **kw: "bottom-right",
        )
        fake_frames = [(i, np.zeros((128, 128, 3), dtype=np.uint8)) for i in range(6)]

        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tf:
            vpath = Path(tf.name)
        try:
            vpath.write_bytes(b"00")
            fake_proc = AsyncMock()
            fake_proc.communicate = AsyncMock(return_value=(b"", b""))
            fake_proc.returncode = 0

            with patch.object(
                cleaner, "probe_video", return_value={"width": 128, "height": 128, "fps": 25.0, "rotation": 0}
            ), patch.object(cleaner, "sample_frames", return_value=fake_frames), patch.object(
                cleaner, "_detect_frame_watermarks_ai", new_callable=AsyncMock, side_effect=RuntimeError("vision fail")
            ), patch.object(
                cleaner, "_conservative_temporal_fallback", return_value=[]
            ) as mock_fallback, patch(
                "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=fake_proc
            ):
                await cleaner.process_video(str(vpath), clean_foreign=True)

            mock_fallback.assert_called_once()
        finally:
            vpath.unlink(missing_ok=True)

    async def test_media_cleaner_retries_permission_error_and_cleans_orphans(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            mdir = Path(tmpdir)
            f_del = mdir / "post_1.jpg"
            f_del.write_bytes(b"abc")
            f_zero = mdir / "zero.jpg"
            f_zero.write_bytes(b"")
            f_tmp = mdir / "test_debug.jpg"
            f_tmp.write_bytes(b"123")
            f_active = mdir / "active.jpg"
            f_active.write_bytes(b"keep")

            @contextlib.asynccontextmanager
            async def fake_db_delete():
                session = AsyncMock()
                session.execute.return_value = _FakeResult(items=[str(f_del)])
                yield session

            orig_unlink = Path.unlink
            attempts = {"cnt": 0}

            def flaky_unlink(self_path, missing_ok=False):
                if self_path == f_del and attempts["cnt"] == 0:
                    attempts["cnt"] += 1
                    raise PermissionError("locked")
                return orig_unlink(self_path, missing_ok=missing_ok)

            with patch("src.services.media_cleaner.get_db_session", fake_db_delete), patch.object(
                Path, "unlink", flaky_unlink
            ):
                deleted = await delete_post_media_files(1)
            self.assertEqual(deleted, 1)
            self.assertFalse(f_del.exists())

            # Test run_cleanup preserves active file while deleting zero-byte & temp files
            mc = MediaCleanerService(settings=SimpleNamespace(MEDIA_DIR=mdir, MEDIA_CLEANUP_TTL_HOURS=48, MEDIA_CLEANUP_INTERVAL_HOURS=12))

            sessions = [
                _FakeResult(items=[]),
                _FakeResult(items=[]),
                _FakeResult(items=[str(f_active)]),
            ]

            @contextlib.asynccontextmanager
            async def fake_db_cleanup():
                session = AsyncMock()
                session.execute.return_value = sessions.pop(0)
                yield session

            with patch("src.services.media_cleaner.get_db_session", fake_db_cleanup):
                stats = await mc.run_cleanup()

            self.assertEqual(stats["temp_debug_files_deleted"], 2)
            self.assertTrue(f_active.exists())
            self.assertFalse(f_zero.exists())
            self.assertFalse(f_tmp.exists())

    async def test_listener_negative_cache_and_chat_url(self) -> None:
        svc = IngestionService.__new__(IngestionService)
        svc.settings = SimpleNamespace(
            CHANNEL_POLL_INTERVAL_MINUTES=15,
            MONITORED_CHANNELS=["DTPTEST"],
            RSS_FEEDS=[],
        )
        svc._poll_lock = asyncio.Lock()
        svc._last_poll_time = None
        svc._entity_cache = {}
        svc._failed_channel_until = {}
        svc._channel_last_seen_ids = {}
        svc._ai_semaphore = asyncio.Semaphore(3)
        svc.client = AsyncMock()
        svc.client.get_entity = AsyncMock(side_effect=ValueError('No user has "dtptest" as username'))
        svc.bot = None

        c1 = await svc.poll_and_dispatch_news_pack()
        c2 = await svc.poll_and_dispatch_news_pack()
        self.assertEqual(c1, 0)
        self.assertEqual(c2, 0)
        # Second poll must NOT hit get_entity because of negative cache
        svc.client.get_entity.assert_awaited_once()
        self.assertGreater(svc._failed_channel_until["DTPTEST"], time.monotonic())

        # Empty channel list returns 0 (not None)
        svc.settings.MONITORED_CHANNELS = []
        self.assertEqual(await svc.poll_and_dispatch_news_pack(), 0)

    async def test_ai_rewriter_retry_and_poll_json_extraction(self) -> None:
        ai = AIRewriterService.__new__(AIRewriterService)
        ai.settings = SimpleNamespace(
            OPENAI_MODEL="deepseek-chat",
            GEMINI_MODEL="",
            LLM_MAX_RETRIES=2,
            CHANNEL_LINK="https://t.me/+test",
            TIMEZONE="Asia/Irkutsk",
            tz=datetime.timezone(datetime.timedelta(hours=8)),
        )
        ai.api_key = "sk-test"
        ai.base_url = "https://api.deepseek.com/v1"
        ai._concurrency_semaphore = asyncio.Semaphore(3)
        ai.client = AsyncMock()

        ok_resp = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content='```json\n{"question": "Как трафик?", "options": ["Плотно", "Свободно"]}\n```'
                    )
                )
            ]
        )
        ai.client.chat.completions.create = AsyncMock(
            side_effect=[
                openai.APITimeoutError(request=MagicMock()),
                ok_resp,
            ]
        )

        with patch("src.services.ai_rewriter.asyncio.sleep", new_callable=AsyncMock):
            poll = await ai.generate_poll_for_post("Пробка на Байкальской")

        self.assertEqual(poll["question"], "Как трафик?")
        self.assertEqual(poll["options"], ["Плотно", "Свободно"])
        self.assertEqual(ai.client.chat.completions.create.await_count, 2)

    async def test_publisher_releases_session_before_telegram_send(self) -> None:
        timeline = []
        pub = PublisherService(bot=AsyncMock())
        pub.settings = SimpleNamespace(
            PUBLIC_CHANNEL_ID="@test_chan",
            CHANNEL_LINK="https://t.me/+test",
            CHANNEL_POST_FOOTER=None,
            CHANNEL_NAME="Test",
        )

        @contextlib.asynccontextmanager
        async def fake_db():
            timeline.append("db_enter")
            session = AsyncMock()
            post = SimpleNamespace(
                id=12,
                moderation_status=ModerationStatus.APPROVED_NOW,
                cleaned_text="<b>Тест</b>",
                raw_text="Тест",
                extra_data={},
                published_at=None,
                published_message_id=None,
            )
            session.execute.side_effect = [
                _FakeResult(scalar=post),
                _FakeResult(items=[]),
            ]
            try:
                yield session
            finally:
                timeline.append("db_exit")

        async def fake_send(*args, **kwargs):
            timeline.append("tg_send")
            return 777

        async def fake_delete(post_id: int):
            timeline.append(f"media_del_{post_id}")
            return 0

        with patch("src.services.publisher.get_db_session", fake_db), patch.object(
            pub, "_deliver_with_retries", side_effect=fake_send
        ), patch("src.services.media_cleaner.delete_post_media_files", side_effect=fake_delete):
            ok = await pub.publish_post(post_id=12)

        self.assertTrue(ok)
        # _ensure_post_prepared_for_publish and _load_post_payload each open and close
        # a short DB session before Telegram network I/O; no DB session is held during tg_send.
        self.assertEqual(
            timeline,
            [
                "db_enter",
                "db_exit",
                "db_enter",
                "db_exit",
                "tg_send",
                "db_enter",
                "db_exit",
                "media_del_12",
            ],
        )


class SingleInstanceLockTests(unittest.TestCase):
    def test_lock_prevents_second_acquire_and_releases_cleanly(self):
        from src.main import _SingleInstanceLock

        with tempfile.TemporaryDirectory() as tmpdir:
            lock_path = Path(tmpdir) / "bot.instance.lock"
            lock1 = _SingleInstanceLock(lock_path=lock_path)
            lock2 = _SingleInstanceLock(lock_path=lock_path)

            self.assertTrue(lock1.acquire())
            try:
                self.assertFalse(lock2.acquire())
                self.assertEqual(lock2.owner_pid, lock1.owner_pid)
            finally:
                lock1.release()

            self.assertTrue(lock2.acquire())
            lock2.release()


class ResilientSessionTests(unittest.TestCase):
    def test_get_updates_caps_timeout_and_rotates_idle_session_on_network_error(self):
        from aiogram.client.session.aiohttp import AiohttpSession
        from aiogram.exceptions import TelegramNetworkError
        from aiogram.methods import GetUpdates, SendMessage
        from src.main import _ResilientAiohttpSession

        async def run():
            session = _ResilientAiohttpSession(timeout=180)
            seen_timeouts = []
            created_sessions = []

            class FakeClientSession:
                def __init__(self):
                    self.closed = False
                    self.close_calls = 0

                async def close(self):
                    self.close_calls += 1
                    self.closed = True

            async def fake_create_session():
                if session._session is None or session._session.closed:
                    s = FakeClientSession()
                    created_sessions.append(s)
                    session._session = s
                return session._session

            async def fake_make_request(self_arg, bot, method, timeout=None):
                seen_timeouts.append((method.__api_method__, timeout))
                if method.__api_method__ == "sendMessage":
                    raise TelegramNetworkError(method=method, message="VPN route changed")
                return []

            with patch.object(session, "create_session", side_effect=fake_create_session):
                with patch.object(AiohttpSession, "make_request", fake_make_request):
                    bot = MagicMock()
                    await session.make_request(bot, GetUpdates(timeout=15), timeout=195)
                    await session.make_request(bot, GetUpdates(timeout=15), timeout=None)
                    with self.assertRaises(TelegramNetworkError):
                        await session.make_request(bot, SendMessage(chat_id=1, text="x"), timeout=None)
                    # After solo request fails, old session is detached & closed; next call allocates a new one
                    self.assertIsNone(session._session)
                    self.assertEqual(created_sessions[0].close_calls, 1)
                    await session.make_request(bot, GetUpdates(timeout=15), timeout=None)
                    self.assertEqual(len(created_sessions), 2)
                    self.assertIs(session._session, created_sessions[1])

            self.assertEqual(
                seen_timeouts,
                [("getUpdates", 30), ("getUpdates", 30), ("sendMessage", None), ("getUpdates", 30)],
            )

        asyncio.run(run())

    def test_concurrent_network_error_does_not_close_inflight_session(self):
        from aiogram.client.session.aiohttp import AiohttpSession
        from aiogram.exceptions import TelegramNetworkError
        from aiogram.methods import GetUpdates, SendMessage
        from src.main import _ResilientAiohttpSession

        async def run():
            session = _ResilientAiohttpSession(timeout=180)
            created_sessions = []
            poll_entered = asyncio.Event()
            release_poll = asyncio.Event()

            class FakeClientSession:
                def __init__(self):
                    self.closed = False
                    self.close_calls = 0

                async def close(self):
                    self.close_calls += 1
                    self.closed = True

            async def fake_create_session():
                if session._session is None or session._session.closed:
                    s = FakeClientSession()
                    created_sessions.append(s)
                    session._session = s
                return session._session

            async def fake_make_request(self_arg, bot, method, timeout=None):
                if method.__api_method__ == "getUpdates":
                    poll_entered.set()
                    await release_poll.wait()
                    return []
                if method.__api_method__ == "sendMessage":
                    raise TelegramNetworkError(method=method, message="ClientConnectorError")
                return []

            with patch.object(session, "create_session", side_effect=fake_create_session):
                with patch.object(AiohttpSession, "make_request", fake_make_request):
                    bot = MagicMock()
                    poll_task = asyncio.create_task(
                        session.make_request(bot, GetUpdates(timeout=15), timeout=195)
                    )
                    await poll_entered.wait()
                    s1 = created_sessions[0]

                    # Concurrent sendMessage fails while getUpdates is in-flight on s1
                    with self.assertRaises(TelegramNetworkError):
                        await session.make_request(bot, SendMessage(chat_id=1, text="x"), timeout=None)

                    # s1 MUST be detached for new requests, but NOT closed while poll_task is still using it!
                    self.assertIsNone(session._session)
                    self.assertEqual(s1.close_calls, 0)
                    self.assertFalse(s1.closed)

                    # A fresh request immediately gets a brand-new session s2
                    s2 = await session.create_session()
                    self.assertIsNot(s2, s1)

                    # Once getUpdates finishes, retired s1 is now closed cleanly
                    release_poll.set()
                    self.assertEqual(await poll_task, [])
                    self.assertEqual(s1.close_calls, 1)
                    self.assertTrue(s1.closed)
                    self.assertEqual(s2.close_calls, 0)

        asyncio.run(run())

    def test_polling_supervisor_restarts_after_unexpected_cancellation_or_crash(self):
        from src.main import _run_polling_supervisor

        async def run():
            stop_event = asyncio.Event()
            attempts = 0
            retire_calls = 0

            async def fake_start_polling(bot, **kwargs):
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise asyncio.CancelledError()
                if attempts == 2:
                    raise RuntimeError("transient fatal polling error")
                # Third attempt stays alive until stop_event is set
                stop_event.set()
                await asyncio.sleep(10)

            dp = MagicMock()
            dp.resolve_used_update_types.return_value = ["message", "callback_query"]
            dp.start_polling = fake_start_polling
            dp.stop_polling = AsyncMock()

            bot = MagicMock()

            def fake_retire():
                nonlocal retire_calls
                retire_calls += 1

            bot.session = SimpleNamespace(retire_current_session=fake_retire)

            await _run_polling_supervisor(
                dp=dp,
                bot=bot,
                stop_event=stop_event,
                polling_timeout=15,
                initial_restart_delay=0.01,
                max_restart_delay=0.05,
            )

            self.assertEqual(attempts, 3)
            self.assertEqual(retire_calls, 2)
            dp.stop_polling.assert_awaited_once()

        asyncio.run(run())


class MaxPublisherTests(unittest.IsolatedAsyncioTestCase):
    async def test_max_unconfigured_returns_friendly_error(self) -> None:
        from src.services.max_publisher import MaxPublisherService

        svc = MaxPublisherService(
            settings=SimpleNamespace(
                MAX_BOT_TOKEN="",
                MAX_CHANNEL_ID="",
                MAX_API_BASE_URL="https://platform-api.max.ru",
                MAX_CHANNEL_LINK="",
                MAX_POST_FOOTER=None,
            )
        )
        self.assertFalse(svc.is_configured)
        mid, err = await svc.send_post("Новость")
        self.assertIsNone(mid)
        self.assertIn("MAX_BOT_TOKEN", err or "")

    async def test_max_upload_and_attachment_not_ready_retry(self) -> None:
        from src.services.max_publisher import MaxPublisherService

        svc = MaxPublisherService(
            settings=SimpleNamespace(
                MAX_BOT_TOKEN="max_secret_tok",
                MAX_CHANNEL_ID="-987654321",
                MAX_API_BASE_URL="https://platform-api.max.ru",
                MAX_CHANNEL_LINK="https://max.ru/nakolesah38",
                MAX_POST_FOOTER='🚗 <a href="{link}">На колёсах</a> | <a href="{link}">Подписаться в MAX</a>',
            )
        )
        svc._NOT_READY_DELAYS = (0.001, 0.001)
        svc._VIDEO_READY_POLL_DELAYS = (0.001,)

        with tempfile.TemporaryDirectory() as tmpdir:
            img_path = Path(tmpdir) / "photo.jpg"
            vid_path = Path(tmpdir) / "clip.mp4"
            img_path.write_bytes(b"fakejpg")
            vid_path.write_bytes(b"fakevideo")

            posted_payloads = []
            cdn_headers_seen = []
            video_ready_checks = {"n": 0}
            msg_calls = {"n": 0}

            def make_resp(status_code: int, json_data=None, text: str = ""):
                r = MagicMock()
                r.status_code = status_code
                r.text = text or (str(json_data) if json_data else "")
                r.headers = {}
                r.json = MagicMock(return_value=json_data)
                return r

            async def fake_post(url, **kwargs):
                if url.endswith("/uploads"):
                    if kwargs.get("params", {}).get("type") == "image":
                        return make_resp(200, {"url": "https://upload.max.ru/img1"})
                    return make_resp(200, {"url": "https://upload.max.ru/vid1", "token": "vid_tok_step1"})
                if url == "https://upload.max.ru/img1":
                    cdn_headers_seen.append(kwargs.get("headers"))
                    return make_resp(200, {"photos": {"hash1": {"token": "img_tok_step2"}}})
                if url == "https://upload.max.ru/vid1":
                    cdn_headers_seen.append(kwargs.get("headers"))
                    r = make_resp(200, None, "<retval>1</retval>")
                    r.json.side_effect = ValueError("not json")
                    return r
                if url.endswith("/messages"):
                    posted_payloads.append(kwargs["json"])
                    msg_calls["n"] += 1
                    if msg_calls["n"] == 1:
                        return make_resp(
                            400,
                            {"code": "attachment.not.ready"},
                            '{"code":"attachment.not.ready","message":"errors.process.attachment.file.not.processed"}',
                        )
                    return make_resp(200, {"message": {"body": {"mid": "mid_max_777"}}})
                raise AssertionError(f"Unexpected URL: {url}")

            async def fake_get(url, **kwargs):
                if "/videos/vid_tok_step1" in url:
                    video_ready_checks["n"] += 1
                    return make_resp(200, {"token": "vid_tok_step1", "duration": 5000, "urls": {"mp4_720": "https://cdn/v.mp4"}})
                raise AssertionError(f"Unexpected GET URL: {url}")

            fake_client = AsyncMock()
            fake_client.is_closed = False
            fake_client.post = AsyncMock(side_effect=fake_post)
            fake_client.get = AsyncMock(side_effect=fake_get)
            svc._client = fake_client

            mid, err = await svc.send_post(
                raw_text='<b>ДТП на мосту</b>\n\n🚗 <a href="https://t.me/+tg">На колёсах</a> | <a href="https://t.me/+tg">Подписаться</a>',
                media_specs=[(str(img_path), MediaType.PHOTO), (str(vid_path), MediaType.VIDEO)],
            )

        self.assertIsNone(err)
        self.assertEqual(mid, "mid_max_777")
        self.assertEqual(msg_calls["n"], 2)
        self.assertEqual(video_ready_checks["n"], 1)
        # Bot token Authorization header must NOT be sent to external CDN upload URLs
        self.assertEqual(cdn_headers_seen, [None, None])
        sent = posted_payloads[-1]
        self.assertEqual(sent["format"], "html")
        self.assertIn("https://max.ru/nakolesah38", sent["text"])
        self.assertNotIn("t.me/+tg", sent["text"])
        self.assertEqual(
            sent["attachments"],
            [
                {"type": "image", "payload": {"token": "img_tok_step2"}},
                {"type": "video", "payload": {"token": "vid_tok_step1"}},
            ],
        )




class EditorialPipelineTests(unittest.IsolatedAsyncioTestCase):
    def _make_rewriter(self) -> AIRewriterService:
        ai = AIRewriterService.__new__(AIRewriterService)
        ai.settings = SimpleNamespace(
            OPENAI_MODEL="deepseek-v4.1-flash",
            GEMINI_MODEL="",
            LLM_MAX_RETRIES=1,
            STRICT_AI_REWRITE=True,
            CHANNEL_LINK="https://t.me/+test",
            TIMEZONE="Asia/Irkutsk",
            tz=datetime.timezone(datetime.timedelta(hours=8)),
        )
        ai.api_key = "test-key"
        ai.base_url = "https://api.example.com/v1"
        ai._concurrency_semaphore = asyncio.Semaphore(3)
        ai.client = AsyncMock()
        return ai

    async def test_two_step_rewrite_passes_context_and_dynamic_temperature(self) -> None:
        ai = self._make_rewriter()
        classify_json = (
            '{"is_relevant": true, "is_ad_or_spam": false, "rejection_reason": null, '
            '"news_category": "regional_incident", "is_short_caption": true, '
            '"title_hint": "🚨 ДТП у ТЦ «Версаль»", "location": "ТЦ «Версаль» (ул. Академическая)", '
            '"vehicles": null, "traffic_status": null, "facts": ["ДТП возле ТЦ «Версаль»"], '
            '"suggested_poll": {"question": "Стоит ли сейчас проезд?", "options": ["Да", "Нет"]}}'
        )
        writer_html = (
            "🚨 <b>ДТП возле ТЦ «Версаль»</b>\n\n"
            "Очевидцы сняли аварию у «Версаля» на Академической.\n\n"
            "#ДТП38"
        )
        ai.client.chat.completions.create = AsyncMock(
            side_effect=[
                SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=classify_json))]),
                SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=writer_html))]),
            ]
        )

        res = await ai.rewrite_post(
            "#дтп Версаль @irkdtp",
            media_summary="видео (1 шт.)",
            source_name="ДТП 38RUS",
            original_created_at=datetime.datetime(2026, 12, 29, 4, 0, tzinfo=datetime.timezone.utc),
        )

        self.assertFalse(res["is_rejected"])
        self.assertEqual(res["news_category"], "regional_incident")
        self.assertIn("ТЦ «Версаль»", res["cleaned_text"])
        self.assertEqual(ai.client.chat.completions.create.await_count, 2)

        step1_kwargs = ai.client.chat.completions.create.call_args_list[0].kwargs
        step2_kwargs = ai.client.chat.completions.create.call_args_list[1].kwargs
        self.assertEqual(step1_kwargs["temperature"], 0.1)
        self.assertEqual(step2_kwargs["temperature"], 0.45)
        self.assertIn("видео (1 шт.)", step1_kwargs["messages"][1]["content"])
        self.assertIn("ДТП 38RUS", step2_kwargs["messages"][1]["content"])
        self.assertIn("РЕЖИМ КОРОТКОЙ ПОДПИСИ", step2_kwargs["messages"][1]["content"])

    async def test_step1_rejection_skips_writer_call(self) -> None:
        ai = self._make_rewriter()
        reject_json = '{"is_relevant": false, "is_ad_or_spam": true, "rejection_reason": "Реклама"}'
        ai.client.chat.completions.create = AsyncMock(
            return_value=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=reject_json))])
        )

        res = await ai.rewrite_post("Продам гараж срочно")
        self.assertTrue(res["is_rejected"])
        self.assertEqual(res["rejection_reason"], "Реклама")
        self.assertEqual(ai.client.chat.completions.create.await_count, 1)

    async def test_editorial_linter_detects_defects_and_triggers_repair(self) -> None:
        ai = self._make_rewriter()
        issues = ai._audit_draft_post(
            "#дтп Версаль",
            "<b>ДТП на ул. Версаль</b>\n\nНа ул. Кайской Профсоюзной и на Иркутск-2 произошло дорожно-транспортное происшествие. Подробности уточняются. Водителям рекомендуется соблюдать осторожность. "
            + ("очень длинное описание события " * 14),
            is_short_caption=True,
        )
        self.assertTrue(any("Версаль" in i for i in issues))
        self.assertTrue(any("Иркутске-2" in i for i in issues))
        self.assertTrue(any("уточняются" in i for i in issues))
        self.assertTrue(any("раздут" in i for i in issues))

        classify_json = (
            '{"is_relevant": true, "is_ad_or_spam": false, "news_category": "regional_incident", '
            '"is_short_caption": true, "facts": ["ДТП у ТЦ Версаль"]}'
        )
        bad_draft = "<b>ДТП на улице Версаль</b>\n\nПодробности уточняются."
        fixed_draft = "🚨 <b>ДТП возле ТЦ «Версаль»</b>\n\nОчевидцы сняли аварию у входа.\n\n#ДТП38"
        ai.client.chat.completions.create = AsyncMock(
            side_effect=[
                SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=classify_json))]),
                SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=bad_draft))]),
                SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=fixed_draft))]),
            ]
        )
        res = await ai.rewrite_post("#дтп Версаль", media_summary="видео (1 шт.)")
        self.assertEqual(ai.client.chat.completions.create.await_count, 3)
        self.assertIn("ТЦ «Версаль»", res["cleaned_text"])
        self.assertNotIn("Подробности уточняются", res["cleaned_text"])

    async def test_honest_traffic_digest_includes_real_incidents_only(self) -> None:
        ai = self._make_rewriter()
        ai.client.chat.completions.create = AsyncMock(
            return_value=SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="<b>Обед</b>\n\n5 из 10 баллов.\n\n#ОбедИркутск #Пробки38"))]
            )
        )
        await ai.generate_midday_traffic(
            incidents_summary="- ДТП на Байкальской",
            traffic_info={"level": 5, "hint": "Умеренно"},
        )
        prompt_sent = ai.client.chat.completions.create.call_args.kwargs["messages"][0]["content"]
        self.assertIn("ДТП на Байкальской", prompt_sent)
        self.assertIn("5 из 10 баллов", prompt_sent)
        self.assertIn("ЗАПРЕЩЕНО выдумывать", prompt_sent)


if __name__ == "__main__":
    unittest.main()


class AutonomousGrowthTests(unittest.IsolatedAsyncioTestCase):
    """Tests for autonomous hot-topic clustering, federal_irkutsk, auto-polls, infographics & analytics."""

    async def test_record_hot_cluster_hit_distinct_and_duplicate_source(self):
        from src.services.listener import _record_hot_cluster_hit

        parent_src = SimpleNamespace(identifier="irkdtp", name="Иркутск ДТП")
        parent = SimpleNamespace(
            id=101,
            source=parent_src,
            created_at=datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=20),
            extra_data={},
        )
        fake_result = MagicMock()
        fake_result.scalar_one_or_none.return_value = parent
        session = MagicMock()
        session.execute = AsyncMock(return_value=fake_result)

        # Same source as parent -> ignored
        same = await _record_hot_cluster_hit(session, 101, "irkdtp", "Иркутск ДТП", "Дубль от того же канала")
        self.assertFalse(same)
        self.assertFalse(parent.extra_data.get("is_hot_topic", False))

        # Distinct source -> becomes hot topic with cluster_count == 2
        ok = await _record_hot_cluster_hit(session, 101, "ircity_ru", "IrCity", "Второе сообщение про крупное ДТП на мосту")
        self.assertTrue(ok)
        self.assertTrue(parent.extra_data.get("is_hot_topic"))
        self.assertEqual(parent.extra_data.get("cluster_count"), 2)
        self.assertIn("ircity_ru", parent.extra_data.get("cluster_sources"))
        self.assertEqual(len(parent.extra_data.get("cluster_snippets")), 1)

        # Repeated hit from ircity_ru -> ignored
        dup_src = await _record_hot_cluster_hit(session, 101, "ircity_ru", "IrCity", "Повтор от IrCity")
        self.assertFalse(dup_src)
        self.assertEqual(parent.extra_data.get("cluster_count"), 2)

    async def test_federal_irkutsk_prompt_and_poll_fatality_veto(self):
        from src.services.prompts import CATEGORY_WRITER_PROMPTS, CLASSIFY_POST_SYSTEM_PROMPT
        from src.services.ai_rewriter import AIRewriterService

        self.assertIn("federal_irkutsk", CATEGORY_WRITER_PROMPTS)
        self.assertIn("federal_irkutsk", CLASSIFY_POST_SYSTEM_PROMPT)
        self.assertIn("poll_worthy", CLASSIFY_POST_SYSTEM_PROMPT)

        svc = AIRewriterService()
        svc.api_key = "test-key"
        svc.client = MagicMock()

        # Case 1: debatable law -> poll_worthy=True preserved
        classify_json = json.dumps({
            "is_relevant": True,
            "is_ad_or_spam": False,
            "news_category": "federal_irkutsk",
            "is_short_caption": False,
            "title_hint": "Новые ставки утильсбора",
            "facts": ["Ставки выросли на 20%"],
            "poll_worthy": True,
            "poll_question": "Поддерживаете ли повышение утильсбора?",
            "poll_options": ["Да", "Нет", "Нужны льготы для Сибири"],
        }, ensure_ascii=False)
        writer_html = "🚗 <b>Утильсбор вырос на 20%</b>\n\nНовые ставки затронут импорт авто.\n#АвтоНовости #Иркутск"

        mock_resp_1 = MagicMock()
        mock_resp_1.choices = [MagicMock(message=MagicMock(content=classify_json))]
        mock_resp_2 = MagicMock()
        mock_resp_2.choices = [MagicMock(message=MagicMock(content=writer_html))]
        svc.client.chat.completions.create = AsyncMock(side_effect=[mock_resp_1, mock_resp_2])

        res_ok = await svc.rewrite_post(
            "Утильсбор вырос на 20% с 1 числа.",
            hot_cluster_count=3,
            extra_source_snippets=["Подтверждение от второго источника"],
        )
        self.assertEqual(res_ok["news_category"], "federal_irkutsk")
        self.assertTrue(res_ok["poll_worthy"])
        self.assertEqual(len(res_ok["poll_options"]), 3)

        # Case 2: fatality mentioned -> deterministic veto forces poll_worthy=False
        mock_resp_1_tragic = MagicMock()
        mock_resp_1_tragic.choices = [MagicMock(message=MagicMock(content=json.dumps({
            "is_relevant": True,
            "is_ad_or_spam": False,
            "news_category": "regional_incident",
            "facts": ["В ДТП погиб водитель"],
            "poll_worthy": True,
            "poll_question": "Кто виноват?",
            "poll_options": ["Первый", "Второй", "Обоюдка"],
        }, ensure_ascii=False)))]
        mock_resp_2_tragic = MagicMock()
        mock_resp_2_tragic.choices = [MagicMock(message=MagicMock(content="🚨 <b>В ДТП на трассе погиб водитель</b>\n#ДТП38"))]
        svc.client.chat.completions.create = AsyncMock(side_effect=[mock_resp_1_tragic, mock_resp_2_tragic])

        res_veto = await svc.rewrite_post("Смертельное ДТП: погиб водитель седана.")
        self.assertFalse(res_veto["poll_worthy"])
        self.assertIsNone(res_veto["poll_options"])

    def test_hotspots_extraction_and_infographic_cards(self):
        import tempfile
        from pathlib import Path
        from src.services.weekly_hotspots import extract_irkutsk_hotspots
        from src.services.infographic_card import (
            extract_cheatsheet_bullets,
            render_cheatsheet_card,
            render_hotspots_card,
        )
        from src.services.fuel_cover import render_fuel_index_card

        sample_posts = [
            "ДТП на Академическом мосту, собралась пробка в сторону центра.",
            "Авария снова на Академическом мосту — столкнулись две машины.",
            "На Байкальском тракте гололёд и ДТП на 12 км.",
            "Столкновение на Байкальском тракте возле поворота.",
            "На ул. Лермонтова затор из-за аварии.",
            "Продаю гараж недорого.",  # not a road incident
        ]
        top_locs, total_inc = extract_irkutsk_hotspots(sample_posts, top_n=5)
        self.assertEqual(total_inc, 5)
        loc_map = dict(top_locs)
        self.assertEqual(loc_map.get("Академический мост"), 2)
        self.assertEqual(loc_map.get("Байкальский тракт"), 2)
        self.assertEqual(loc_map.get("ул. Лермонтова"), 1)

        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            hs_path = render_hotspots_card(top_locs, "22.12–29.12", total_inc, td / "hotspots.jpg")
            self.assertTrue(hs_path.is_file())
            self.assertGreater(hs_path.stat().st_size, 5000)

            bullets = extract_cheatsheet_bullets(
                "🚗 <b>Новые штрафы за камеры</b>\n"
                "С 1 числа штрафы за выезд на встречную полосу вырастут.\n"
                "Скидка при быстрой оплате составит 25% вместо 50%.\n"
                "Что думаете о новых правилах?\n#АвтоНовости #Иркутск"
            )
            self.assertGreaterEqual(len(bullets), 2)
            cs_path = render_cheatsheet_card("ВАЖНО ДЛЯ ВОДИТЕЛЕЙ", "Новые штрафы с 1 числа", bullets, td / "cs.jpg")
            self.assertIsNotNone(cs_path)
            self.assertTrue(cs_path.is_file())
            self.assertGreater(cs_path.stat().st_size, 5000)

            snap = {
                "updated_date": "2026-12-29",
                "chains": {
                    "Роснефть": {"АИ-92": 60.0, "АИ-95": 64.0, "ДТ": 72.0},
                    "ОМНИ": {"АИ-92": 61.0, "АИ-95": 65.0, "ДТ": 73.0},
                },
            }
            prev = {
                "updated_date": "2026-12-22",
                "chains": {
                    "Роснефть": {"АИ-92": 59.5, "АИ-95": 64.0, "ДТ": 72.5},
                    "ОМНИ": {"АИ-92": 60.5, "АИ-95": 65.0, "ДТ": 73.5},
                },
            }
            fi_path = render_fuel_index_card(snap, prev, "up", td / "fuel_idx.jpg")
            self.assertTrue(fi_path.is_file())
            self.assertGreater(fi_path.stat().st_size, 5000)

    def test_weekly_report_html_ranking(self):
        from src.services.analytics_report import build_weekly_report_html

        p1 = SimpleNamespace(
            id=1,
            title="Топовый пост про утильсбор",
            raw_text="...",
            source=SimpleNamespace(name="IrCity"),
            extra_data={
                "news_category": "federal_irkutsk",
                "auto_poll_sent": True,
                "tg_metrics": {"views": 5000, "forwards": 40, "reactions": 80},
            },
        )
        p2 = SimpleNamespace(
            id=2,
            title="Обычное ДТП",
            raw_text="...",
            source=SimpleNamespace(name="Иркутск ДТП"),
            extra_data={
                "news_category": "regional_incident",
                "is_hot_topic": True,
                "tg_metrics": {"views": 1200, "forwards": 5, "reactions": 10},
            },
        )
        report = build_weekly_report_html([p1, p2], period_days=7)
        self.assertIn("Итоги канала за 7 дн.", report)
        self.assertNotIn("ср. индекс", report)
        self.assertNotIn("Слабый отклик", report)
        self.assertIn("Топовый пост про утильсбор", report)
        self.assertIn("5000 просм., 40 репостов, 80 реакций", report)
        self.assertIn("Федералка для Иркутска", report)
        self.assertIn("IrCity", report)
        self.assertIn("горячих тем — <b>1</b>", report)
        self.assertIn("опросов — <b>1</b>", report)
        self.assertLess(report.index("Топовый пост про утильсбор"), report.index("Обычное ДТП"))


class WatermarkUpgradeTests(unittest.TestCase):
    """Tests for upgraded photo & video watermark engines."""

    def test_photo_exif_orientation_skip_guard_and_sleek_badge(self):
        from PIL import Image
        from src.services.watermark import WatermarkService

        svc = WatermarkService()
        # Sleek badge sizing check on 1080x1920 vertical image
        bw, bh = svc._get_badge_dimensions(1080, 1920)
        self.assertLessEqual(bw, 170)
        self.assertEqual(bw, bh)

        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            # Pre-branded card skip guard
            card_path = td / "hotspots_demo.jpg"
            Image.new("RGB", (400, 300), (20, 30, 50)).save(card_path, "JPEG")
            orig_mtime = card_path.stat().st_mtime_ns
            ret = svc.apply_watermark_sync(str(card_path))
            self.assertEqual(ret, str(card_path))
            self.assertEqual(card_path.stat().st_mtime_ns, orig_mtime)

            # EXIF Orientation=6 (stored 400x200 rotated -> should become portrait 200x400)
            exif_path = td / "exif_rot.jpg"
            im = Image.new("RGB", (400, 200), (90, 110, 130))
            exif = im.getexif()
            exif[274] = 6
            im.save(exif_path, "JPEG", exif=exif)
            out_path = td / "exif_out.jpg"
            svc.apply_watermark_sync(str(exif_path), output_path=str(out_path))
            with Image.open(out_path) as res:
                self.assertEqual(res.size, (200, 400))

    def test_spatial_inpaint_photo_removes_stroke_cleanly(self):
        import numpy as np
        from src.services.watermark import WatermarkService

        roi = np.full((80, 120, 3), 60, dtype=np.uint8)
        mask = np.zeros((80, 120), dtype=np.uint8)
        # Bright synthetic watermark bar
        roi[30:40, 20:100] = 240
        mask[29:41, 19:101] = 255
        cleaned = WatermarkService._spatial_inpaint_photo(roi, mask)
        self.assertEqual(cleaned.shape, roi.shape)
        self.assertEqual(cleaned.dtype, np.uint8)
        self.assertLess(float(np.mean(cleaned[30:40, 20:100])), 100.0)

    def test_video_audio_encode_args_and_multiframe_corner_vote(self):
        import numpy as np
        from src.services.video_watermark import VideoWatermarkCleaner

        self.assertEqual(
            VideoWatermarkCleaner._audio_encode_args({"has_audio": True, "audio_codec": "aac"}),
            ["-c:a", "copy"],
        )
        self.assertEqual(
            VideoWatermarkCleaner._audio_encode_args({"has_audio": True, "audio_codec": "opus"}),
            ["-c:a", "aac", "-b:a", "128k"],
        )
        self.assertEqual(
            VideoWatermarkCleaner._audio_encode_args({"has_audio": True, "audio_codec": "vorbis"}),
            ["-c:a", "aac", "-b:a", "128k"],
        )

        # Majority vote across 5 frames prefers top-left when bottom-right is noisy on 4/5 frames
        calls = {"i": 0}
        def fake_select(frame, badge_w, badge_h):
            calls["i"] += 1
            return "bottom-right" if calls["i"] == 1 else "top-left"

        cleaner = VideoWatermarkCleaner(
            ai_client=None,
            ai_model="test",
            find_ffmpeg_fn=lambda: None,
            find_ffprobe_fn=lambda: None,
            get_dimensions_fn=lambda p: (640, 360),
            create_badge_fn=lambda w, h, t, c: (None, 0, 0),
            get_badge_dims_fn=lambda w, h, t: (80, 80),
            select_corner_fn=fake_select,
        )
        sampled = [(i, np.zeros((360, 640, 3), dtype=np.uint8)) for i in range(6)]
        chosen = cleaner._select_video_badge_corner(sampled, [], 640, 360)
        self.assertEqual(chosen, "top-left")
        self.assertEqual(calls["i"], 5)


class PerformanceOptimizationTests(unittest.TestCase):
    """Tests for dependency-free perceptual hashing and lean dependencies."""

    def test_pure_dhash_and_phash_match_and_discriminate(self):
        import io
        import numpy as np
        from PIL import Image
        from src.services.deduplication import (
            _dhash_hex,
            _phash_hex,
            calculate_hamming_distance,
        )

        # Realistic multi-frequency photo-like image A vs completely different image B
        yy, xx = np.mgrid[0:256, 0:256]
        arr_a = np.full((256, 256, 3), 40, dtype=np.uint8)
        arr_a[20:140, 20:120] = [220, 80, 60]
        arr_a[90:230, 100:240] = [50, 180, 210]
        arr_a[150:210, 30:110] = [240, 230, 90]
        arr_a[0:25, :] = [180, 190, 200]
        arr_b = np.stack(
            [
                (((np.sin(xx / 9.0) * 127) + 128).astype(np.uint8)),
                (((np.cos(yy / 11.0) * 127) + 128).astype(np.uint8)),
                ((((xx ^ yy) * 7) % 256).astype(np.uint8)),
            ],
            axis=-1,
        )
        img_a = Image.fromarray(arr_a)
        img_b = Image.fromarray(arr_b)

        buf = io.BytesIO()
        img_a.save(buf, format="JPEG", quality=60)
        buf.seek(0)
        img_a_recomp = Image.open(buf).convert("RGB")

        dh_a = _dhash_hex(img_a)
        ph_a = _phash_hex(img_a)
        dh_a2 = _dhash_hex(img_a_recomp)
        ph_a2 = _phash_hex(img_a_recomp)
        dh_b = _dhash_hex(img_b)
        ph_b = _phash_hex(img_b)

        for h in (dh_a, ph_a, dh_a2, ph_a2, dh_b, ph_b):
            self.assertEqual(len(h), 16)
            int(h, 16)

        self.assertEqual(calculate_hamming_distance(dh_a, dh_a), 0)
        self.assertEqual(calculate_hamming_distance(ph_a, ph_a), 0)
        self.assertLessEqual(calculate_hamming_distance(dh_a, dh_a2), 6)
        self.assertLessEqual(calculate_hamming_distance(ph_a, ph_a2), 6)
        self.assertGreaterEqual(calculate_hamming_distance(dh_a, dh_b), 12)
        self.assertGreaterEqual(calculate_hamming_distance(ph_a, ph_b), 12)

    def test_deduplication_has_no_imagehash_import(self):
        import src.services.deduplication as dedup

        self.assertNotIn("imagehash", dedup.__dict__)
        src_text = (Path(__file__).resolve().parents[1] / "src" / "services" / "deduplication.py").read_text(encoding="utf-8")
        self.assertNotIn("import imagehash", src_text)

    def test_requirements_removed_heavy_unused_packages(self):
        req_text = (Path(__file__).resolve().parents[1] / "requirements.txt").read_text(encoding="utf-8").lower()
        self.assertNotIn("imagehash", req_text)
        self.assertNotIn("scikit-learn", req_text)

    def test_phash_excludes_dc_for_brightness_shifted_cards(self):
        import io
        import numpy as np
        from PIL import Image
        from src.services.deduplication import _phash_hex, calculate_hamming_distance

        # Uniform dark infographic-style card with simple header & bright blocks
        arr = np.full((256, 256, 3), 24, dtype=np.uint8)
        arr[0:48, :] = [45, 70, 110]
        arr[72:118, 24:232] = [200, 210, 225]
        arr[140:182, 24:180] = [180, 90, 60]
        card = Image.fromarray(arr)

        # Shift overall brightness + recompress with JPEG
        arr_bright = np.clip(arr.astype(np.int16) + 28, 0, 255).astype(np.uint8)
        buf = io.BytesIO()
        Image.fromarray(arr_bright).save(buf, format="JPEG", quality=65)
        buf.seek(0)
        card_shifted = Image.open(buf).convert("RGB")

        ph_orig = _phash_hex(card)
        ph_shifted = _phash_hex(card_shifted)
        self.assertEqual(len(ph_orig), 16)
        self.assertEqual(len(ph_shifted), 16)
        self.assertLessEqual(calculate_hamming_distance(ph_orig, ph_shifted), 6)
