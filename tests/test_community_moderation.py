"""Unit tests for Stage 3: TG community chat moderation, promo-nickname checker, flood guard, and paid slots."""

from __future__ import annotations

import datetime
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from src.bot.handlers.community_chat import _process_community_message
from src.services.tg_chat_moderation import (
    CommunityPaidAdsService,
    FloodGuard,
    check_message_for_ads_or_spam,
    check_promo_nickname,
    compute_next_slot_time,
    normalize_obfuscated_text,
    should_pin_campaign_post,
)


class TestAdDetector(unittest.TestCase):
    def test_blocks_competitor_and_hard_spam(self) -> None:
        self.assertTrue(check_message_for_ads_or_spam("Смотри в ДТП 38").is_violation)
        self.assertEqual(check_message_for_ads_or_spam("Казино 1win фриспины").category, "hard_spam")
        self.assertEqual(check_message_for_ads_or_spam("Осаго без осмотра за 5 минут").category, "hard_spam")
        self.assertTrue(check_message_for_ads_or_spam("К\u200bазино слоты").is_violation)

    def test_blocks_external_invites_and_allows_own_links(self) -> None:
        self.assertEqual(
            check_message_for_ads_or_spam("Заходи в наш чат https://t.me/some_other_chat").category,
            "invite_link",
        )
        allowed = (
            "https://t.me/NaKolesax38",
            "https://t.me/+C0izx3yKnPEzYjUy",
            "https://t.me/NovieLydu_bot",
        )
        self.assertFalse(
            check_message_for_ads_or_spam("Смотри сводку в https://t.me/NaKolesax38", allowed_links=allowed).is_violation
        )
        self.assertFalse(
            check_message_for_ads_or_spam("Отправил видео в https://t.me/NovieLydu_bot", allowed_links=allowed).is_violation
        )
        self.assertFalse(
            check_message_for_ads_or_spam("Зови друга: https://t.me/+C0izx3yKnPEzYjUy", allowed_links=allowed).is_violation
        )

    def test_blocks_commercial_ads_and_allows_regular_driver_chat(self) -> None:
        self.assertEqual(
            check_message_for_ads_or_spam("Отогрев авто 24/7, запуск в мороз, +79991234567").category,
            "commercial_ad",
        )
        self.assertEqual(
            check_message_for_ads_or_spam("Автомобили под заказ из Кореи и Японии, наш прайс в ЛС").category,
            "commercial_ad",
        )
        self.assertFalse(
            check_message_for_ads_or_spam("Как дорога на Култукском тракте сегодня?").is_violation
        )
        self.assertFalse(
            check_message_for_ads_or_spam("На Байкальском тракте чисто, сухо, едем спокойно").is_violation
        )

    def test_homoglyph_normalization(self) -> None:
        norm = normalize_obfuscated_text("кaзино\u200b 1win")
        self.assertIn("казино", norm)


class TestNicknameChecker(unittest.TestCase):
    def test_flags_promo_nicknames(self) -> None:
        self.assertTrue(check_promo_nickname("Виталя 38.... ОТОГРЕВ АВТО", "", "").is_violation)
        self.assertTrue(check_promo_nickname("Михаил/Автомобили под заказ из Азии🚘", "", "").is_violation)
        self.assertTrue(check_promo_nickname("Эвакуатор", "+79021234567", "").is_violation)
        self.assertTrue(check_promo_nickname("Сергей", "", "auto_iz_kitaya_38").is_violation)

    def test_allows_regular_names(self) -> None:
        self.assertFalse(check_promo_nickname("Алексей", "Петров", "alex38").is_violation)
        self.assertFalse(check_promo_nickname("Мария", None, "maria_irk").is_violation)


class TestFloodGuard(unittest.TestCase):
    def test_rate_limit(self) -> None:
        guard = FloodGuard()
        for i in range(6):
            res = guard.check_flood(-1001, 42, f"msg {i}", now=100.0 + i)
            self.assertFalse(res.is_violation)
        res_7 = guard.check_flood(-1001, 42, "msg 7", now=106.0)
        self.assertTrue(res_7.is_violation)
        self.assertEqual(res_7.matched_rule, "rate_limit")

    def test_exact_and_fuzzy_duplicates(self) -> None:
        guard = FloodGuard()
        guard.check_flood(-1001, 7, "Кто едет сейчас по трассе в Ангарск", now=10.0)
        guard.check_flood(-1001, 7, "Кто едет сейчас по трассе в Ангарск!", now=30.0)
        dup = guard.check_flood(-1001, 7, "Кто едет сейчас по трассе в Ангарск?", now=50.0)
        self.assertTrue(dup.is_violation)
        self.assertIn(dup.matched_rule, {"duplicate_text", "fuzzy_duplicate"})

    def test_caps_and_repeated_chars(self) -> None:
        guard = FloodGuard()
        caps = guard.check_flood(-1001, 9, "ОЧЕНЬ ГРОМКОЕ СООБЩЕНИЕ ВЕСЬ ТЕКСТ КАПСОМ БЕЗ ОСТАНОВКИ СЕЙЧАС", now=1.0)
        self.assertEqual(caps.matched_rule, "caps_flood")
        rep = guard.check_flood(-1001, 9, "аааааааааааааааааааа", now=2.0)
        self.assertEqual(rep.matched_rule, "repeated_chars")


class TestPaidSlots(unittest.IsolatedAsyncioTestCase):
    def test_compute_next_slot_time_enforces_daytime_window(self) -> None:
        irk_tz = datetime.timezone(datetime.timedelta(hours=8))
        night_local = datetime.datetime(2027, 1, 2, 23, 30, tzinfo=irk_tz)
        res_night = compute_next_slot_time(night_local, interval_hours=0.0, day_start_hour=10, day_end_hour=20, tz=irk_tz)
        self.assertEqual(res_night.astimezone(irk_tz).hour, 10)
        self.assertEqual(res_night.astimezone(irk_tz).day, 3)

        early_local = datetime.datetime(2027, 1, 2, 6, 15, tzinfo=irk_tz)
        res_early = compute_next_slot_time(early_local, interval_hours=0.0, day_start_hour=10, day_end_hour=20, tz=irk_tz)
        self.assertEqual(res_early.astimezone(irk_tz).hour, 10)
        self.assertEqual(res_early.astimezone(irk_tz).day, 2)

        day_local = datetime.datetime(2027, 1, 2, 14, 0, tzinfo=irk_tz)
        res_day = compute_next_slot_time(day_local, interval_hours=0.0, day_start_hour=10, day_end_hour=20, tz=irk_tz)
        self.assertEqual(res_day.astimezone(irk_tz).hour, 14)

    def test_should_pin_campaign_post(self) -> None:
        self.assertTrue(should_pin_campaign_post(24, 1, 0, 1, 1))
        self.assertFalse(should_pin_campaign_post(24, 1, 1, 1, 1))
        self.assertTrue(should_pin_campaign_post(24, 2, 0, 12, 1))
        self.assertFalse(should_pin_campaign_post(24, 2, 1, 12, 2))
        self.assertTrue(should_pin_campaign_post(24, 2, 1, 12, 7))

    async def test_failed_send_preserves_posts_sent_and_schedules_retry(self) -> None:
        bot = MagicMock()
        bot.send_message = AsyncMock(side_effect=RuntimeError("network error"))
        cfg = SimpleNamespace(
            COMMUNITY_PAID_AD_DAY_START_HOUR=10,
            COMMUNITY_PAID_AD_DAY_END_HOUR=20,
            tz=datetime.timezone(datetime.timedelta(hours=8)),
        )
        now = datetime.datetime(2027, 1, 2, 6, 0, tzinfo=datetime.timezone.utc)
        camp = SimpleNamespace(
            id=1,
            chat_id=-1000000000001,
            thread_id=None,
            text="Реклама",
            posts_sent=0,
            total_posts=1,
            pin_hours=0,
            pin_count=0,
            pins_used=0,
            next_publish_at=now,
            active_pin_message_id=None,
            unpin_at=None,
            is_active=True,
        )

        mock_session = AsyncMock()
        mock_scalars = MagicMock()
        mock_scalars.all.return_value = [camp]
        mock_result = MagicMock()
        mock_result.scalars.return_value = mock_scalars
        mock_session.execute = AsyncMock(return_value=mock_result)

        mock_cm = AsyncMock()
        mock_cm.__aenter__.return_value = mock_session
        mock_cm.__aexit__.return_value = False

        svc = CommunityPaidAdsService(bot=bot, settings=cfg)
        with patch("src.services.tg_chat_moderation.paid_slots.get_db_session", return_value=mock_cm):
            processed = await svc.process_due_campaigns(now_utc=now)

        self.assertEqual(processed, 0)
        self.assertEqual(camp.posts_sent, 0)
        self.assertTrue(camp.is_active)
        self.assertEqual(camp.next_publish_at, now + datetime.timedelta(minutes=30))


class TestCommunityHandler(unittest.IsolatedAsyncioTestCase):
    def _make_message(self, text: str, first_name: str = "Иван", username: str = "ivan38") -> MagicMock:
        msg = MagicMock()
        msg.chat.id = -1000000000001
        msg.message_id = 123
        msg.message_thread_id = 31470
        msg.text = text
        msg.caption = None
        msg.photo = None
        msg.video = None
        msg.sticker = None
        msg.animation = None
        msg.document = None
        msg.from_user = SimpleNamespace(
            id=555,
            is_bot=False,
            first_name=first_name,
            last_name="",
            username=username,
        )
        msg.delete = AsyncMock()
        msg.bot = MagicMock()
        msg.bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=999))
        msg.bot.restrict_chat_member = AsyncMock()
        return msg

    async def test_dry_run_does_not_delete_and_reports_to_editorial(self) -> None:
        msg = self._make_message("Отогрев авто 24/7 +79991234567")
        cfg = SimpleNamespace(
            COMMUNITY_CHAT_ID=-1000000000001,
            EDITORIAL_CHAT_ID=-1001,
            CHANNEL_LINK="https://t.me/NaKolesax38",
            COMMUNITY_CHAT_LINK="https://t.me/+C0izx3yKnPEzYjUy",
            SUGGEST_BOT_LINK="https://t.me/NovieLydu_bot",
            COMMUNITY_MODERATION_ENABLED=True,
            COMMUNITY_MODERATION_DRY_RUN=True,
            COMMUNITY_AD_CONTACT="@apapore",
            COMMUNITY_FLOOD_MAX_MESSAGES=6,
            COMMUNITY_FLOOD_WINDOW_SECONDS=15,
            COMMUNITY_DUPLICATE_LIMIT=3,
            COMMUNITY_DUPLICATE_WINDOW_SECONDS=120,
            COMMUNITY_WARN_MUTE_THRESHOLD=3,
            COMMUNITY_MUTE_HOURS=24,
        )
        with (
            patch("src.bot.handlers.community_chat.get_settings", return_value=cfg),
            patch("src.bot.handlers.community_chat._is_chat_admin", new=AsyncMock(return_value=False)),
            patch("src.bot.handlers.community_chat._is_whitelisted_partner", new=AsyncMock(return_value=False)),
            patch("src.bot.handlers.community_chat._record_moderation_event", new=AsyncMock(return_value=1)),
            patch("src.bot.handlers.community_chat.record_chat_message", new=AsyncMock()) as rec_mock,
        ):
            await _process_community_message(msg, is_edit=False)

        msg.delete.assert_not_awaited()
        msg.bot.send_message.assert_awaited_once()
        self.assertIn("DRY-RUN", msg.bot.send_message.await_args.kwargs["text"])
        rec_mock.assert_awaited_once()

    async def test_live_mode_deletes_and_skips_highway_buffer(self) -> None:
        msg = self._make_message("Отогрев авто 24/7 +79991234567")
        cfg = SimpleNamespace(
            COMMUNITY_CHAT_ID=-1000000000001,
            EDITORIAL_CHAT_ID=-1001,
            CHANNEL_LINK="https://t.me/NaKolesax38",
            COMMUNITY_CHAT_LINK="https://t.me/+C0izx3yKnPEzYjUy",
            SUGGEST_BOT_LINK="https://t.me/NovieLydu_bot",
            COMMUNITY_MODERATION_ENABLED=True,
            COMMUNITY_MODERATION_DRY_RUN=False,
            COMMUNITY_AD_CONTACT="@apapore",
            COMMUNITY_FLOOD_MAX_MESSAGES=6,
            COMMUNITY_FLOOD_WINDOW_SECONDS=15,
            COMMUNITY_DUPLICATE_LIMIT=3,
            COMMUNITY_DUPLICATE_WINDOW_SECONDS=120,
            COMMUNITY_WARN_MUTE_THRESHOLD=3,
            COMMUNITY_MUTE_HOURS=24,
        )
        with (
            patch("src.bot.handlers.community_chat.get_settings", return_value=cfg),
            patch("src.bot.handlers.community_chat._is_chat_admin", new=AsyncMock(return_value=False)),
            patch("src.bot.handlers.community_chat._is_whitelisted_partner", new=AsyncMock(return_value=False)),
            patch("src.bot.handlers.community_chat._record_moderation_event", new=AsyncMock(return_value=1)),
            patch("src.bot.handlers.community_chat._delete_later", new=AsyncMock()),
            patch("src.bot.handlers.community_chat.record_chat_message", new=AsyncMock()) as rec_mock,
        ):
            await _process_community_message(msg, is_edit=False)

        msg.delete.assert_awaited_once()
        rec_mock.assert_not_awaited()

    async def test_whitelisted_partner_bypasses_moderation(self) -> None:
        msg = self._make_message("Отогрев авто 24/7 +79991234567", first_name="Виталя ОТОГРЕВ АВТО")
        cfg = SimpleNamespace(
            COMMUNITY_CHAT_ID=-1000000000001,
            EDITORIAL_CHAT_ID=-1001,
            COMMUNITY_MODERATION_ENABLED=True,
            COMMUNITY_MODERATION_DRY_RUN=False,
        )
        with (
            patch("src.bot.handlers.community_chat.get_settings", return_value=cfg),
            patch("src.bot.handlers.community_chat._is_chat_admin", new=AsyncMock(return_value=False)),
            patch("src.bot.handlers.community_chat._is_whitelisted_partner", new=AsyncMock(return_value=True)),
            patch("src.bot.handlers.community_chat.record_chat_message", new=AsyncMock()) as rec_mock,
        ):
            await _process_community_message(msg, is_edit=False)

        msg.delete.assert_not_awaited()
        rec_mock.assert_awaited_once()

    def test_build_ad_violation_notice_includes_tariffs_and_button(self) -> None:
        from src.bot.handlers.community_chat import build_ad_violation_notice

        text_ad, kb_ad = build_ad_violation_notice(
            safe_user="@spammer",
            reason="коммерческая реклама",
            category="commercial_ad",
            ad_contact="@apapore",
            muted=True,
            mute_hours=24,
        )
        self.assertIn("600 ₽", text_ad)
        self.assertIn("1 000 ₽", text_ad)
        self.assertIn("4 000 ₽", text_ad)
        self.assertIn("@apapore", text_ad)
        self.assertIn("24 ч", text_ad)
        self.assertIsNotNone(kb_ad)
        btn = kb_ad.inline_keyboard[0][0]
        self.assertEqual(btn.url, "https://t.me/apapore")

        text_flood, kb_flood = build_ad_violation_notice(
            safe_user="@flooder",
            reason="слишком частые сообщения",
            category="flood",
            ad_contact="@apapore",
        )
        self.assertNotIn("600 ₽", text_flood)
        self.assertIsNone(kb_flood)

    async def test_dispatch_news_pack_silent_when_editorial_news_disabled(self) -> None:
        import datetime
        from src.services.listener import IngestionService

        svc = object.__new__(IngestionService)
        svc.bot = SimpleNamespace(send_message=AsyncMock())
        svc.settings = SimpleNamespace(
            EDITORIAL_CHAT_ID=-1001,
            EDITORIAL_NEWS_NOTIFICATIONS_ENABLED=False,
            CHANNEL_POLL_INTERVAL_MINUTES=60,
            tz=datetime.timezone.utc,
        )
        now = datetime.datetime.now(datetime.timezone.utc)
        with (
            patch("src.bot.handlers.editorial._send_safe_message", new=AsyncMock()) as send_msg,
            patch("src.bot.handlers.editorial.send_editorial_card", new=AsyncMock()) as send_card,
        ):
            await svc._dispatch_news_pack([101, 102], now - datetime.timedelta(minutes=60), now)

        send_msg.assert_not_awaited()
        send_card.assert_not_awaited()

    async def test_morning_digest_auto_publishes_without_editorial_notice_when_disabled(self) -> None:
        from src.services.morning_digest import MorningDigestService

        svc = object.__new__(MorningDigestService)
        svc.bot = SimpleNamespace()
        svc.settings = SimpleNamespace(
            PUBLIC_CHANNEL_ID="-1002",
            EDITORIAL_CHAT_ID=-1001,
            CHANNEL_NAME="На колёсах",
            MORNING_DIGEST_AUTO_PUBLISH=True,
            EDITORIAL_NEWS_NOTIFICATIONS_ENABLED=False,
            MAX_AUTO_CROSSPOST=False,
        )
        fake_publisher = SimpleNamespace(publish_post=AsyncMock(return_value=True))
        with (
            patch("src.services.morning_digest.get_publisher_service", return_value=fake_publisher),
            patch("src.bot.handlers.editorial._send_safe_message", new=AsyncMock()) as send_msg,
            patch("src.bot.handlers.editorial.send_editorial_card", new=AsyncMock()) as send_card,
        ):
            result = await svc._deliver_morning_digest(post_id=77, verified_count=5)

        self.assertEqual(result, 77)
        fake_publisher.publish_post.assert_awaited_once_with(post_id=77)
        send_msg.assert_not_awaited()
        send_card.assert_not_awaited()

    async def test_fetch_yandex_traffic_parses_xml_via_defusedxml(self) -> None:
        from src.services.morning_digest import MorningDigestService

        sample_xml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            "<info><traffic><region>"
            "<level>6</level>"
            '<hint lang="ru">Движение плотное</hint>'
            "<icon>yellow</icon>"
            "<time>08:30</time>"
            "</region></traffic></info>"
        )
        fake_resp = SimpleNamespace(status_code=200, text=sample_xml)
        fake_client = AsyncMock()
        fake_client.get = AsyncMock(return_value=fake_resp)
        fake_cm = AsyncMock()
        fake_cm.__aenter__ = AsyncMock(return_value=fake_client)
        fake_cm.__aexit__ = AsyncMock(return_value=None)

        with patch("httpx.AsyncClient", return_value=fake_cm):
            data = await MorningDigestService.fetch_yandex_traffic(region_id=63, retries=1)

        self.assertTrue(data["is_live"])
        self.assertEqual(data["level"], 6)
        self.assertEqual(data["hint"], "Движение плотное")
        self.assertEqual(data["icon"], "yellow")

    async def test_additional_moderation_chat_ids_deletes_ads_and_ignores_other_chats(self) -> None:
        msg_shelekhov = self._make_message("Отогрев авто 24/7 выезд +79991234567", username="ad_user")
        msg_shelekhov.from_user.id = 9001
        msg_shelekhov.chat = SimpleNamespace(id=-1000000000002, title="На колёсах | Шелехов")

        msg_other = self._make_message("Отогрев авто 24/7 выезд +79991234567", username="other_user")
        msg_other.from_user.id = 9002
        msg_other.chat = SimpleNamespace(id=-1009999999999, title="Чужой чат")

        cfg = SimpleNamespace(
            COMMUNITY_CHAT_ID=-1000000000001,
            COMMUNITY_MODERATION_CHAT_IDS=[-1000000000002, -1000000000003],
            EDITORIAL_CHAT_ID=-1001,
            CHANNEL_LINK="",
            COMMUNITY_CHAT_LINK="",
            SUGGEST_BOT_LINK="",
            COMMUNITY_MODERATION_ENABLED=True,
            COMMUNITY_MODERATION_DRY_RUN=False,
            COMMUNITY_AD_CONTACT="@apapore",
            COMMUNITY_FLOOD_MAX_MESSAGES=6,
            COMMUNITY_FLOOD_WINDOW_SECONDS=15,
            COMMUNITY_DUPLICATE_LIMIT=3,
            COMMUNITY_DUPLICATE_WINDOW_SECONDS=120,
            COMMUNITY_WARN_MUTE_THRESHOLD=3,
            COMMUNITY_MUTE_HOURS=24,
        )
        with (
            patch("src.bot.handlers.community_chat.get_settings", return_value=cfg),
            patch("src.bot.handlers.community_chat._is_chat_admin", new=AsyncMock(return_value=False)),
            patch("src.bot.handlers.community_chat._is_whitelisted_partner", new=AsyncMock(return_value=False)),
            patch("src.bot.handlers.community_chat._record_moderation_event", new=AsyncMock(return_value=1)),
            patch("src.bot.handlers.community_chat.record_chat_message", new=AsyncMock()),
        ):
            await _process_community_message(msg_shelekhov, is_edit=False)
            await _process_community_message(msg_other, is_edit=False)

        msg_shelekhov.delete.assert_awaited_once()
        msg_other.delete.assert_not_awaited()
        editorial_calls = [
            c for c in msg_shelekhov.bot.send_message.await_args_list
            if c.kwargs.get("chat_id") == -1001
        ]
        self.assertEqual(len(editorial_calls), 1)
        self.assertIn("На колёсах | Шелехов", editorial_calls[0].kwargs["text"])


if __name__ == "__main__":
    unittest.main()
