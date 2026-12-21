import contextlib
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy.dialects import postgresql

from src.bot.handlers import editorial, ugc
from src.database.models import ModerationStatus


class _FakeExecuteResult:
    def __init__(self, first_val=None, scalar_val=None, one_val=None, all_vals=None):
        self._first = first_val
        self._scalar = scalar_val
        self._one = one_val
        self._all = all_vals or []

    def first(self):
        return self._first

    def scalar_one_or_none(self):
        return self._scalar

    def one(self):
        return self._one

    def all(self):
        return self._all

    def scalars(self):
        return self


class TestHandlers(unittest.IsolatedAsyncioTestCase):
    async def test_atomic_double_publish_prevention(self) -> None:
        # First call succeeds (UPDATE ... RETURNING returns source_url); second call gets None (already APPROVED_NOW)
        session1 = AsyncMock()
        session1.execute.return_value = _FakeExecuteResult(first_val=("https://t.me/irkdtp/1",))

        session2 = AsyncMock()
        session2.execute.side_effect = [
            _FakeExecuteResult(first_val=None),  # conditional UPDATE matched 0 rows
            _FakeExecuteResult(scalar_val=ModerationStatus.APPROVED_NOW),  # status lookup
        ]

        sessions = [session1, session2]

        @contextlib.asynccontextmanager
        async def fake_db_session():
            yield sessions.pop(0)

        fake_publisher = AsyncMock()
        fake_publisher.publish_post = AsyncMock(return_value=True)
        fake_publisher.publish_post_with_max = AsyncMock(return_value=(True, True, "mid_1"))

        def make_callback():
            cb = AsyncMock()
            cb.data = "pub:now:55"
            cb.from_user = SimpleNamespace(id=1, username="ed", first_name="Ed")
            cb.message = AsyncMock()
            return cb

        with patch.object(editorial, "get_db_session", fake_db_session), patch.object(
            editorial, "get_publisher_service", return_value=fake_publisher
        ), patch.object(editorial, "_is_editor_authorized", return_value=True), patch.object(
            editorial.settings, "MAX_AUTO_CROSSPOST", True
        ):
            cb1 = make_callback()
            cb2 = make_callback()
            await editorial.handle_publish_now(cb1, AsyncMock())
            await editorial.handle_publish_now(cb2, AsyncMock())

        fake_publisher.publish_post_with_max.assert_awaited_once_with(post_id=55)
        cb2.answer.assert_awaited()
        ans_text = cb2.answer.call_args.kwargs.get("text") or (
            cb2.answer.call_args.args[0] if cb2.answer.call_args.args else ""
        )
        self.assertIn("APPROVED_NOW", ans_text)

    async def test_editorial_stats_single_query_and_escaped_title(self) -> None:
        captured_stmts = []
        session = AsyncMock()

        async def fake_execute(stmt):
            captured_stmts.append(stmt)
            return _FakeExecuteResult(
                one_val=SimpleNamespace(
                    today_total=12,
                    today_pub=5,
                    today_queued=2,
                    today_rej=3,
                    today_pending=2,
                    all_time_total=500,
                    all_time_pub=120,
                )
            )

        session.execute = fake_execute

        @contextlib.asynccontextmanager
        async def fake_db_session():
            yield session

        msg = AsyncMock()
        msg.chat = SimpleNamespace(id=-100123456)
        bot = AsyncMock()

        with patch.object(editorial, "get_db_session", fake_db_session), patch.object(
            editorial, "_send_safe_message", new_callable=AsyncMock
        ) as mock_send, patch.object(
            editorial.settings, "CHANNEL_NAME", "Тест <Авто> & Дороги"
        ):
            await editorial.handle_editorial_stats(msg, bot)

        self.assertEqual(len(captured_stmts), 1)
        compiled = str(captured_stmts[0].compile(dialect=postgresql.dialect()))
        self.assertIn("FILTER (WHERE", compiled)
        sent_text = mock_send.call_args.kwargs["text"]
        self.assertIn("&lt;АВТО&gt; &amp; ДОРОГИ", sent_text)
        self.assertIn("<code>12</code>", sent_text)

    async def test_manual_weekly_digest_handler(self) -> None:
        read_session = AsyncMock()
        read_session.execute.return_value = _FakeExecuteResult(all_vals=[("ДТП на тракте", "текст")])

        write_session = AsyncMock()
        write_session.execute.return_value = _FakeExecuteResult(scalar_val=SimpleNamespace(id=9))
        write_session.add = MagicMock()

        def set_post_id():
            # Ensure Post.id is populated on commit
            for call in write_session.add.call_args_list:
                obj = call.args[0]
                if hasattr(obj, "moderation_status"):
                    obj.id = 777

        write_session.commit = AsyncMock(side_effect=set_post_id)

        sessions = [read_session, write_session]

        @contextlib.asynccontextmanager
        async def fake_db_session():
            yield sessions.pop(0)

        fake_ai = AsyncMock()
        fake_ai.generate_weekly_digest = AsyncMock(return_value="<b>Еженедельный дайджест</b>")

        msg = AsyncMock()
        msg.from_user = SimpleNamespace(id=1)
        bot = AsyncMock()

        with patch.object(editorial, "get_db_session", fake_db_session), patch.object(
            editorial, "get_ai_rewriter", return_value=fake_ai
        ), patch.object(
            editorial, "send_editorial_card", new_callable=AsyncMock, return_value=999
        ) as mock_card, patch.object(
            editorial, "_is_editor_authorized", return_value=True
        ):
            await editorial.handle_manual_weekly_digest(msg, bot)

        fake_ai.generate_weekly_digest.assert_awaited_once()
        mock_card.assert_awaited_once_with(bot=bot, post_id=777)

    async def test_reject_closes_db_before_media_cleanup(self) -> None:
        events = []

        @contextlib.asynccontextmanager
        async def fake_db_session():
            events.append("db_enter")
            session = AsyncMock()
            post = SimpleNamespace(moderation_status=None, source_url="https://t.me/a/1", extra_data={})
            session.execute.return_value = _FakeExecuteResult(scalar_val=post)
            try:
                yield session
            finally:
                events.append("db_exit")

        async def fake_delete(post_id: int):
            events.append(f"delete_{post_id}")
            return 1

        cb = AsyncMock()
        cb.data = "pub:reject:88"
        cb.from_user = SimpleNamespace(id=1, username="ed", first_name="Ed")
        cb.message = AsyncMock()

        with patch.object(editorial, "get_db_session", fake_db_session), patch(
            "src.services.media_cleaner.delete_post_media_files", side_effect=fake_delete
        ), patch.object(editorial, "_is_editor_authorized", return_value=True):
            await editorial.handle_reject(cb)

        self.assertEqual(events, ["db_enter", "db_exit", "delete_88"])

    async def test_ugc_category_choice_malformed_data_and_media_only_pass(self) -> None:
        cb = AsyncMock()
        cb.data = "ugc:cat"  # missing 3rd part
        cb.message = AsyncMock()
        state = AsyncMock()
        await ugc.handle_category_choice(cb, state)
        state.update_data.assert_awaited()
        self.assertEqual(state.update_data.call_args.kwargs["chosen_category"], "other")

        # Media-only submission with category selected should NOT fail require_auto_topic
        timeline = []

        @contextlib.asynccontextmanager
        async def fake_db_session():
            timeline.append("db_enter")
            session = AsyncMock()
            session.execute.return_value = _FakeExecuteResult(scalar_val=SimpleNamespace(id=3))
            session.add = MagicMock()

            def on_flush():
                for call in session.add.call_args_list:
                    obj = call.args[0]
                    if hasattr(obj, "moderation_status"):
                        obj.id = 321

            session.flush = AsyncMock(side_effect=on_flush)
            try:
                yield session
            finally:
                timeline.append("db_exit")

        async def fake_dedup(*args, **kwargs):
            timeline.append("dedup")
            return False, None, 0.0, "Unique"

        async def fake_wm(*args, **kwargs):
            timeline.append("watermark")
            return args[0]

        fake_msg = AsyncMock()
        fake_msg.from_user = SimpleNamespace(id=555, username="driver", full_name="Ivan")
        fake_msg.text = None
        fake_msg.caption = None
        fake_msg.photo = [SimpleNamespace(file_id="fid_1")]
        fake_msg.video = None
        fake_msg.document = None

        fake_bot = AsyncMock()
        fake_bot.get_file = AsyncMock(return_value=SimpleNamespace(file_path="photos/1.jpg"))

        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmpdir:
            async def fake_download(file_path, destination):
                Path(destination).write_bytes(b"fakejpeg")

            fake_bot.download_file = AsyncMock(side_effect=fake_download)

            with patch.object(ugc, "media_dir", Path(tmpdir)), patch.object(
                ugc, "get_db_session", fake_db_session
            ), patch.object(
                ugc.deduplicator, "find_duplicate", side_effect=fake_dedup
            ), patch.object(
                ugc.watermark_service, "apply_watermark_to_image", side_effect=fake_wm
            ), patch(
                "src.bot.handlers.ugc.compute_image_signature_async",
                new_callable=AsyncMock,
                return_value={"kind": "photo", "dhash": "a" * 16},
            ), patch.object(
                ugc, "send_editorial_card", new_callable=AsyncMock, return_value=10
            ):
                await ugc._process_user_submission([fake_msg], fake_bot, category_code="pothole", state=AsyncMock())

        # Verify watermark ran strictly AFTER session 1 exited and BEFORE session 2 entered
        self.assertEqual(
            timeline,
            ["db_enter", "dedup", "db_exit", "watermark", "db_enter", "db_exit"],
        )

    async def test_editorial_rejected_command(self) -> None:
        import datetime

        # 1. Unauthorized user is blocked
        unauth_msg = AsyncMock()
        unauth_msg.from_user = SimpleNamespace(id=999999)
        with patch.object(editorial, "_is_editor_authorized", return_value=False):
            await editorial.handle_rejected_news(unauth_msg, AsyncMock())
        unauth_msg.reply.assert_awaited_once()

        # 2. Authorized user gets formatted list with AI & stop-filter explanations
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        post_stop = SimpleNamespace(
            id=1241,
            created_at=now_utc,
            raw_text="Новогодняя <ёлка> & праздник в городе",
            source_url="https://t.me/admirk/100",
            extra_data={"rejection_reason": "Не относится к автотематике"},
        )
        post_ai = SimpleNamespace(
            id=1245,
            created_at=now_utc,
            raw_text="Встреча & мероприятие без связи с дорогами",
            source_url="https://t.me/ircity_ru/200",
            extra_data={
                "rejection_reason": "Общественное мероприятие, не связано с дорогой",
                "ai_metadata": {"is_relevant": False},
            },
        )
        session = AsyncMock()
        session.execute.return_value = _FakeExecuteResult(
            all_vals=[
                (post_ai, "ircity_ru", "ИрСити"),
                (post_stop, "admirk", "Администрация"),
            ]
        )

        @contextlib.asynccontextmanager
        async def fake_db():
            yield session

        auth_msg = AsyncMock()
        auth_msg.from_user = SimpleNamespace(id=1)
        auth_msg.chat = SimpleNamespace(id=-100123456)
        auth_msg.text = "/rejected 5"
        bot = AsyncMock()

        with patch.object(editorial, "_is_editor_authorized", return_value=True), patch.object(
            editorial, "get_db_session", fake_db
        ), patch.object(editorial, "_send_safe_message", new_callable=AsyncMock) as mock_send:
            await editorial.handle_rejected_news(auth_msg, bot)

        mock_send.assert_awaited_once()
        sent = mock_send.call_args.kwargs["text"]
        self.assertIn("#1245", sent)
        self.assertIn("🤖 AI-фильтр", sent)
        self.assertIn("#1241", sent)
        self.assertIn("🛡 Стоп-фильтр", sent)
        self.assertIn("&lt;ёлка&gt; &amp; праздник", sent)
        self.assertIn("https://t.me/admirk/100", sent)

    async def test_editorial_max_buttons_and_status_command(self) -> None:
        from src.bot.keyboards import get_editorial_keyboard

        # Pending keyboard exposes primary TG+MAX publish button and MAX-only button
        kb = get_editorial_keyboard(post_id=10, source_url="https://t.me/test/1")
        cb_data = [btn.callback_data for row in kb.inline_keyboard for btn in row if btn.callback_data]
        self.assertIn("pub:now:10", cb_data)
        self.assertIn("pub:max:10", cb_data)

        # Once sent to MAX, keyboard switches to "✅ Отправлено в MAX"
        kb_sent = get_editorial_keyboard(post_id=10, sent_to_max=True)
        cb_texts = [btn.text for row in kb_sent.inline_keyboard for btn in row]
        self.assertIn("✅ Отправлено в MAX", cb_texts)

        # pub:both calls publish_post_with_max and updates archived keyboard
        session_both = AsyncMock()
        session_both.execute.return_value = _FakeExecuteResult(first_val=("https://t.me/src/1",))

        @contextlib.asynccontextmanager
        async def fake_db_both():
            yield session_both

        fake_pub = AsyncMock()
        fake_pub.publish_post_with_max = AsyncMock(return_value=(True, True, "mid_123"))
        fake_pub.publish_to_max_only = AsyncMock(return_value=(True, "mid_456"))

        cb_both = AsyncMock()
        cb_both.data = "pub:both:99"
        cb_both.from_user = SimpleNamespace(id=1, username="ed", first_name="Ed")
        cb_both.message = AsyncMock()

        with patch.object(editorial, "get_db_session", fake_db_both), patch.object(
            editorial, "get_publisher_service", return_value=fake_pub
        ), patch.object(editorial, "_is_editor_authorized", return_value=True):
            await editorial.handle_publish_both(cb_both, AsyncMock())

        fake_pub.publish_post_with_max.assert_awaited_once_with(post_id=99)
        cb_both.message.edit_reply_markup.assert_awaited_once()
        archived_markup = cb_both.message.edit_reply_markup.call_args.kwargs["reply_markup"]
        self.assertIn("В TG и MAX", archived_markup.inline_keyboard[0][0].text)

        # pub:max sends only to MAX and refreshes card with sent_to_max=True
        session_max = AsyncMock()
        session_max.execute.return_value = _FakeExecuteResult(
            scalar_val=SimpleNamespace(source_url="https://t.me/src/1", extra_data={"include_poll": False})
        )

        @contextlib.asynccontextmanager
        async def fake_db_max():
            yield session_max

        cb_max = AsyncMock()
        cb_max.data = "pub:max:99"
        cb_max.from_user = SimpleNamespace(id=1, username="ed", first_name="Ed")
        cb_max.message = AsyncMock()

        with patch.object(editorial, "get_db_session", fake_db_max), patch.object(
            editorial, "get_publisher_service", return_value=fake_pub
        ), patch.object(editorial, "_is_editor_authorized", return_value=True):
            await editorial.handle_publish_max_only(cb_max, AsyncMock())

        fake_pub.publish_to_max_only.assert_awaited_once_with(post_id=99)
        refreshed_markup = cb_max.message.edit_reply_markup.call_args.kwargs["reply_markup"]
        refreshed_texts = [btn.text for row in refreshed_markup.inline_keyboard for btn in row]
        self.assertIn("✅ Отправлено в MAX", refreshed_texts)

        # /max_status reports config status
        msg = AsyncMock()
        msg.from_user = SimpleNamespace(id=1)
        msg.chat = SimpleNamespace(id=-100123)
        fake_max_svc = SimpleNamespace(
            token="",
            channel_id="",
            base_url="https://platform-api.max.ru",
            is_configured=False,
        )
        with patch.object(editorial, "_is_editor_authorized", return_value=True), patch(
            "src.services.max_publisher.get_max_publisher_service", return_value=fake_max_svc
        ), patch.object(editorial, "_send_safe_message", new_callable=AsyncMock) as mock_send:
            await editorial.handle_max_status(msg, AsyncMock())

        self.assertIn("СТАТУС ПОДКЛЮЧЕНИЯ К КАНАЛУ MAX", mock_send.call_args.kwargs["text"])


if __name__ == "__main__":
    unittest.main()
