import datetime
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from src.bot.formatting import (
    append_channel_footer,
    get_channel_post_footer,
    strip_channel_footer,
)
from src.services.ai_rewriter import AIRewriterService
from src.services.prompts import get_default_midday_traffic_text
from src.services.publisher import (
    compute_quiet_hours_wakeup,
    is_operational_incident,
)


class TestStage1Footer(unittest.TestCase):
    def test_legacy_footer_when_chat_and_suggest_empty(self) -> None:
        fake_settings = SimpleNamespace(
            CHANNEL_LINK="https://t.me/NaKolesax38",
            CHANNEL_POST_FOOTER=None,
            COMMUNITY_CHAT_LINK="",
            SUGGEST_BOT_LINK="",
        )
        with patch("src.config.get_settings", return_value=fake_settings):
            footer = get_channel_post_footer()
        self.assertEqual(
            footer,
            '🚗 <a href="https://t.me/NaKolesax38">На колёсах</a> | <a href="https://t.me/NaKolesax38">Подписаться</a>',
        )

    def test_three_link_footer_and_strip_and_dedup(self) -> None:
        fake_settings = SimpleNamespace(
            CHANNEL_LINK="https://t.me/NaKolesax38",
            CHANNEL_POST_FOOTER=None,
            COMMUNITY_CHAT_LINK="https://t.me/+C0izx3yKnPEzYjUy",
            SUGGEST_BOT_LINK="https://t.me/NovieLydu_bot",
        )
        with patch("src.config.get_settings", return_value=fake_settings):
            post = append_channel_footer("<b>ДТП на Академическом мосту</b>")
            self.assertIn("https://t.me/NaKolesax38", post)
            self.assertIn("https://t.me/+C0izx3yKnPEzYjUy", post)
            self.assertIn("https://t.me/NovieLydu_bot", post)
            self.assertIn("Чат водителей", post)
            self.assertIn("Прислать новость", post)

            # Calling twice must not duplicate footer
            post_twice = append_channel_footer(post)
            self.assertEqual(post_twice.count("Чат водителей"), 1)

        stripped = strip_channel_footer(post)
        self.assertEqual(stripped, "<b>ДТП на Академическом мосту</b>")


class TestStage1RewriterGuards(unittest.TestCase):
    def setUp(self) -> None:
        self.rewriter = AIRewriterService.__new__(AIRewriterService)
        self.rewriter.settings = SimpleNamespace(tz=datetime.timezone(datetime.timedelta(hours=8)))

    def test_detects_headline_body_direction_contradiction(self) -> None:
        raw = "Авария на Академическом мосту в сторону центра."
        draft = (
            "🚨 <b>ДТП на Академическом мосту в сторону центра</b>\n\n"
            "Авария произошла на Академическом мосту — в направлении из центра."
        )
        issues = self.rewriter._audit_draft_post(raw, draft)
        self.assertTrue(any("Противоречие направления" in msg for msg in issues))

    def test_no_false_positive_when_directions_match(self) -> None:
        raw = "Авария на Академическом мосту в сторону центра."
        draft = (
            "🚨 <b>ДТП на Академическом мосту в сторону центра</b>\n\n"
            "Движение затруднено в сторону центра."
        )
        issues = self.rewriter._audit_draft_post(raw, draft)
        self.assertFalse(any("Противоречие направления" in msg for msg in issues))

    def test_no_false_positive_when_source_mentions_both_directions(self) -> None:
        raw = "ДТП в сторону центра, пробка также собралась из центра."
        draft = (
            "🚨 <b>ДТП в сторону центра</b>\n\n"
            "Затор образовался и из центра."
        )
        issues = self.rewriter._audit_draft_post(raw, draft)
        self.assertFalse(any("Противоречие направления" in msg for msg in issues))

    def test_detects_awkward_past_weather_phrasing(self) -> None:
        raw = "Трамваи в Иркутске встали из-за снегопада."
        draft = "Трамваи встали. Снег в Иркутске зимой был действительно аномальный."
        issues = self.rewriter._audit_draft_post(raw, draft)
        self.assertTrue(any("Неверное время для текущей погоды" in msg for msg in issues))


class TestStage1PublisherHelpers(unittest.TestCase):
    def test_compute_quiet_hours_wakeup(self) -> None:
        tz = datetime.timezone(datetime.timedelta(hours=8))
        # Before start hour (03:15 -> today 07:00)
        early = datetime.datetime(2027, 1, 2, 3, 15, tzinfo=tz)
        self.assertEqual(
            compute_quiet_hours_wakeup(early, start_hour=7, end_hour=22),
            datetime.datetime(2027, 1, 2, 7, 0, tzinfo=tz),
        )
        # During active day (14:00 -> None)
        day = datetime.datetime(2027, 1, 2, 14, 0, tzinfo=tz)
        self.assertIsNone(compute_quiet_hours_wakeup(day, start_hour=7, end_hour=22))
        # At/after end hour (22:30 -> tomorrow 07:00)
        late = datetime.datetime(2027, 1, 2, 22, 30, tzinfo=tz)
        self.assertEqual(
            compute_quiet_hours_wakeup(late, start_hour=7, end_hour=22),
            datetime.datetime(2027, 1, 3, 7, 0, tzinfo=tz),
        )

    def test_is_operational_incident(self) -> None:
        self.assertTrue(is_operational_incident({"news_category": "regional_incident"}, "other", "текст"))
        self.assertTrue(is_operational_incident({}, "dtp38rus", "дтп на лермонтова"))
        self.assertFalse(is_operational_incident({"news_category": "car_release"}, "other", "новый volvo ex50"))
        self.assertFalse(is_operational_incident({}, "admirk", "режим работы трамваев"))


class TestStage1MiddayDigest(unittest.TestCase):
    def test_default_midday_traffic_header(self) -> None:
        text = get_default_midday_traffic_text("02.01.2027", traffic_summary="2 из 10 баллов")
        self.assertTrue(text.startswith("☀️ <b>ОБЕД НА ДОРОГАХ | ИРКУТСК — 02.01.2027</b>"))
        self.assertIn("2 из 10 баллов", text)


if __name__ == "__main__":
    unittest.main()
