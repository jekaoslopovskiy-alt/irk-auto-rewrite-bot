"""Unit tests for Stage 2: community chat highway summaries & selective broadcast."""

from __future__ import annotations

import datetime
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from src.bot.formatting import get_telegram_text_len
from src.services.chat_highways import (
    HIGHWAYS_BLOCK_HEADER,
    append_highways_block_safely,
    build_highways_block,
    is_highway_factual_report,
)
from src.services.publisher import (
    COMMUNITY_BROADCAST_COOLDOWN_HOURS,
    PublisherService,
    should_broadcast_to_community_chat,
)


class TestHighwayReportFilter(unittest.TestCase):
    def test_accepts_factual_highway_reports(self) -> None:
        self.assertTrue(
            is_highway_factual_report("Култукский тракт, на перевале гололёд, посыпают песком.")
        )
        self.assertTrue(
            is_highway_factual_report("Байкальский тракт в сторону Листвянки чистый, едем свободно.")
        )
        self.assertTrue(
            is_highway_factual_report("Р-255 у Шелехова фуры встали из-за ДТП, большая пробка.")
        )
        self.assertTrue(
            is_highway_factual_report("Александровский тракт: после 15 км работает грейдер, снег.")
        )

    def test_rejects_questions_ads_and_city_chatter(self) -> None:
        self.assertFalse(is_highway_factual_report("Как дорога на Култук?"))
        self.assertFalse(is_highway_factual_report("Кто ехал по Байкальскому тракту, как там?"))
        self.assertFalse(is_highway_factual_report("Подскажите что на трассе в Листвянку"))
        self.assertFalse(is_highway_factual_report("Отогрев авто на Култукском тракте +79991234567"))
        self.assertFalse(is_highway_factual_report("Авто под заказ из Кореи https://t.me/spam"))
        self.assertFalse(is_highway_factual_report("В центре Иркутска на Ленина пробка"))
        self.assertFalse(is_highway_factual_report("Култук ок"))


class TestAppendHighwaysBlockSafely(unittest.TestCase):
    def test_inserts_before_three_link_footer(self) -> None:
        digest = (
            "🌅 <b>Утро в Иркутске</b>\n"
            "Пробки 4 балла.\n\n"
            '🚗 <a href="https://t.me/ch">На колёсах</a> | '
            '💬 <a href="https://t.me/chat">Чат водителей</a> | '
            '📩 <a href="https://t.me/bot">Прислать новость</a>'
        )
        block = (
            f"{HIGHWAYS_BLOCK_HEADER}\n"
            "• <b>Култукский тракт:</b> гололёд на перевале (06:40)\n"
            "• <b>Байкальский тракт:</b> чисто, сухо (07:05)"
        )
        res = append_highways_block_safely(digest, block, max_length=900)
        self.assertIn(HIGHWAYS_BLOCK_HEADER, res)
        self.assertLess(res.index(HIGHWAYS_BLOCK_HEADER), res.index("Чат водителей"))
        self.assertLessEqual(get_telegram_text_len(res), 900)

    def test_shrinks_or_skips_when_near_limit(self) -> None:
        body = "А" * 820
        block = (
            f"{HIGHWAYS_BLOCK_HEADER}\n"
            "• <b>Култукский тракт:</b> на перевале сильный гололёд (06:40)\n"
            "• <b>Байкальский тракт:</b> дорога чистая и сухая (07:05)"
        )
        res = append_highways_block_safely(body, block, max_length=900)
        self.assertLessEqual(get_telegram_text_len(res), 900)
        self.assertEqual(res.count("• "), 0)  # skipped completely when header+1 bullet exceeds cap

        medium_body = "Б" * 790
        res_med = append_highways_block_safely(medium_body, block, max_length=900)
        self.assertLessEqual(get_telegram_text_len(res_med), 900)
        self.assertIn(HIGHWAYS_BLOCK_HEADER, res_med)
        self.assertEqual(res_med.count("• "), 1)


class TestBuildHighwaysBlock(unittest.IsolatedAsyncioTestCase):
    async def test_returns_none_without_chat_id(self) -> None:
        cfg = SimpleNamespace(COMMUNITY_CHAT_ID=None, tz=datetime.timezone.utc)
        res = await build_highways_block(ai_rewriter=MagicMock(), settings=cfg)
        self.assertIsNone(res)

    async def test_returns_none_when_no_reports(self) -> None:
        cfg = SimpleNamespace(COMMUNITY_CHAT_ID=-1000000000001, tz=datetime.timezone.utc)
        rewriter = MagicMock()
        rewriter.summarize_chat_highways = AsyncMock()
        with patch("src.services.chat_highways.fetch_recent_highway_reports", new=AsyncMock(return_value=[])):
            res = await build_highways_block(ai_rewriter=rewriter, settings=cfg)
        self.assertIsNone(res)
        rewriter.summarize_chat_highways.assert_not_awaited()

    async def test_returns_none_when_llm_returns_none(self) -> None:
        cfg = SimpleNamespace(COMMUNITY_CHAT_ID=-1000000000001, tz=datetime.timezone.utc)
        rewriter = MagicMock()
        rewriter.summarize_chat_highways = AsyncMock(return_value=None)
        reports = [("07:10", "Култукский тракт, гололёд на перевале")]
        with patch("src.services.chat_highways.fetch_recent_highway_reports", new=AsyncMock(return_value=reports)):
            res = await build_highways_block(ai_rewriter=rewriter, settings=cfg)
        self.assertIsNone(res)

    async def test_formats_block_with_summary(self) -> None:
        cfg = SimpleNamespace(COMMUNITY_CHAT_ID=-1000000000001, tz=datetime.timezone.utc)
        rewriter = MagicMock()
        rewriter.summarize_chat_highways = AsyncMock(
            return_value="• <b>Култукский тракт:</b> гололёд на перевале (07:10)"
        )
        reports = [("07:10", "Култукский тракт, гололёд на перевале")]
        with patch("src.services.chat_highways.fetch_recent_highway_reports", new=AsyncMock(return_value=reports)):
            res = await build_highways_block(ai_rewriter=rewriter, settings=cfg)
        self.assertEqual(
            res,
            f"{HIGHWAYS_BLOCK_HEADER}\n• <b>Култукский тракт:</b> гололёд на перевале (07:10)",
        )


class TestCommunityBroadcast(unittest.IsolatedAsyncioTestCase):
    def test_should_broadcast_filter(self) -> None:
        self.assertEqual(
            should_broadcast_to_community_chat({"is_morning_digest": True}, "Доброе утро"),
            "morning_digest",
        )
        self.assertEqual(
            should_broadcast_to_community_chat({"is_evening_traffic": True}, "Вечерние пробки"),
            "evening_traffic",
        )
        self.assertEqual(
            should_broadcast_to_community_chat({}, "Движение на Култукском тракте перекрыто для фур"),
            "emergency_closure",
        )
        self.assertIsNone(should_broadcast_to_community_chat({"is_midday_traffic": True}, "Обед, пробки 3"))
        self.assertIsNone(should_broadcast_to_community_chat({"is_fuel_digest": True}, "Цены на АЗС"))
        self.assertIsNone(should_broadcast_to_community_chat({"is_weekly_digest": True}, "Итоги недели"))
        self.assertIsNone(should_broadcast_to_community_chat({}, "На Байкальском тракте открыли новый светофор"))

    async def test_broadcast_respects_disabled_flag(self) -> None:
        bot = MagicMock()
        bot.send_message = AsyncMock()
        cfg = SimpleNamespace(
            COMMUNITY_BROADCAST_ENABLED=False,
            COMMUNITY_CHAT_ID=-1000000000001,
            COMMUNITY_CHAT_ROADS_THREAD_ID=31470,
        )
        svc = PublisherService(bot=bot, settings=cfg)
        ok = await svc.broadcast_to_community_chat(
            post_id=1,
            target_channel="@NaKolesax38",
            sent_message_id=10,
            raw_text="Утренний дайджест",
            extra={"is_morning_digest": True},
        )
        self.assertFalse(ok)
        bot.send_message.assert_not_awaited()

    async def test_broadcast_sends_to_thread_and_enforces_cooldown(self) -> None:
        bot = MagicMock()
        bot.send_message = AsyncMock()
        cfg = SimpleNamespace(
            COMMUNITY_BROADCAST_ENABLED=True,
            COMMUNITY_CHAT_ID=-1000000000001,
            COMMUNITY_CHAT_ROADS_THREAD_ID=31470,
            CHANNEL_LINK="https://t.me/NaKolesax38",
        )
        svc = PublisherService(bot=bot, settings=cfg)

        mock_session = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_session.execute = AsyncMock(return_value=mock_result)

        mock_cm = AsyncMock()
        mock_cm.__aenter__.return_value = mock_session
        mock_cm.__aexit__.return_value = False

        with patch("src.services.publisher.get_db_session", return_value=mock_cm):
            ok_first = await svc.broadcast_to_community_chat(
                post_id=101,
                target_channel="@NaKolesax38",
                sent_message_id=55,
                raw_text="Трасса Р-258 перекрыта из-за снегопада.",
                extra={},
            )
            ok_second = await svc.broadcast_to_community_chat(
                post_id=102,
                target_channel="@NaKolesax38",
                sent_message_id=56,
                raw_text="Нет проезда через серпантин на Култуке.",
                extra={},
            )

        self.assertTrue(ok_first)
        self.assertFalse(ok_second)
        self.assertEqual(bot.send_message.await_count, 1)
        kwargs = bot.send_message.await_args.kwargs
        self.assertEqual(kwargs["chat_id"], -1000000000001)
        self.assertEqual(kwargs["message_thread_id"], 31470)
        self.assertIn("https://t.me/NaKolesax38/55", kwargs["text"])

        # After cooldown expires, emergency closure broadcasts again
        svc._last_community_broadcast_at = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
            hours=COMMUNITY_BROADCAST_COOLDOWN_HOURS + 1
        )
        with patch("src.services.publisher.get_db_session", return_value=mock_cm):
            ok_third = await svc.broadcast_to_community_chat(
                post_id=103,
                target_channel="@NaKolesax38",
                sent_message_id=57,
                raw_text="Нет проезда через серпантин на Култуке.",
                extra={},
            )
        self.assertTrue(ok_third)
        self.assertEqual(bot.send_message.await_count, 2)

    async def test_broadcast_handles_send_error_gracefully(self) -> None:
        bot = MagicMock()
        bot.send_message = AsyncMock(side_effect=RuntimeError("Telegram unavailable"))
        cfg = SimpleNamespace(
            COMMUNITY_BROADCAST_ENABLED=True,
            COMMUNITY_CHAT_ID=-1000000000001,
            COMMUNITY_CHAT_ROADS_THREAD_ID=31470,
            CHANNEL_LINK="https://t.me/NaKolesax38",
        )
        svc = PublisherService(bot=bot, settings=cfg)
        ok = await svc.broadcast_to_community_chat(
            post_id=200,
            target_channel="@NaKolesax38",
            sent_message_id=70,
            raw_text="Утренняя сводка",
            extra={"is_morning_digest": True},
        )
        self.assertFalse(ok)
        self.assertIsNone(svc._last_community_broadcast_at)


if __name__ == "__main__":
    unittest.main()
