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
            svc.settings = SimpleNamespace(MEDIA_DIR=Path(tmpdir), tz=datetime.timezone.utc)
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
        self.assertEqual(
            timeline,
            ["db_enter", "db_exit", "tg_send", "db_enter", "db_exit", "media_del_12"],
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


if __name__ == "__main__":
    unittest.main()
