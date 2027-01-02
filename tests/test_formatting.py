import re
import unittest

from src.bot.formatting import (
    close_unclosed_tags,
    format_editorial_card,
    format_poll_preview,
    get_telegram_text_len,
    safe_telegram_caption,
    safe_telegram_text,
    strip_all_formatting,
    to_telegram_html,
)


class TestFormatting(unittest.TestCase):
    def test_get_telegram_text_len_entities_and_emoji(self) -> None:
        text = "<b>A &amp; B</b> 🚗"
        # Visible text: "A & B 🚗" -> 6 BMP chars + 2 UTF-16 units for emoji = 8
        self.assertEqual(get_telegram_text_len(text), 8)
        self.assertEqual(get_telegram_text_len("<i>&lt;10&gt; &quot;ok&quot;</i>"), 9)

    def test_close_unclosed_tags_strips_half_cut_and_stray(self) -> None:
        self.assertEqual(close_unclosed_tags("<b>Привет <a href='https://t.me/"), "<b>Привет </b>")
        self.assertEqual(close_unclosed_tags("<i>Текст &amp"), "<i>Текст </i>")
        self.assertEqual(close_unclosed_tags("</b>Просто текст<b>жирный"), "Просто текст<b>жирный</b>")
        self.assertEqual(
            close_unclosed_tags("<tg-spoiler>секрет"),
            "<tg-spoiler>секрет</tg-spoiler>",
        )
        self.assertEqual(close_unclosed_tags("<b><i>вложено</b>"), "<b><i>вложено</i></b>")

    def test_to_telegram_html_normalizes_and_escapes(self) -> None:
        raw = (
            "<p><strong>Внимание!</strong><br/>Пробка > 5 км & авария < 2 полосы.</p>"
            "**Срочно** [ссылка](https://example.com/a?x=1*2) *мусор*"
        )
        res = to_telegram_html(raw)
        self.assertIn("<b>Внимание!</b>", res)
        self.assertIn("&gt;", res)
        self.assertIn("&amp;", res)
        self.assertIn("&lt;", res)
        self.assertIn("<b>Срочно</b>", res)
        self.assertIn('<a href="https://example.com/a?x=1*2">ссылка</a>', res)
        # No stray asterisks outside URL attributes
        text_no_tags = re.sub(r"<[^>]+>", "", res)
        self.assertNotIn("*", text_no_tags)
        self.assertNotIn("<p", res)
        self.assertNotIn("<br", res)

    def test_to_telegram_html_closes_unbalanced_llm_tags(self) -> None:
        res = to_telegram_html("<b>Заголовок без закрытия\n</b>лишний")
        self.assertEqual(res, "<b>Заголовок без закрытия\n</b>лишний")
        res2 = to_telegram_html("<b>Только открытие")
        self.assertEqual(res2, "<b>Только открытие</b>")

    def test_safe_telegram_text_html_aware_and_emoji_bounds(self) -> None:
        text = "<b>" + ("🚗 " * 30) + "</b>"
        out = safe_telegram_text(text, max_length=40)
        self.assertLessEqual(get_telegram_text_len(out), 40)
        self.assertTrue(out.endswith("..."))
        self.assertIn("</b>", out)
        # Does not leave half-cut tags
        self.assertNotRegex(out, r"<[^>]*$")

    def test_safe_telegram_caption_preserves_footer_and_valid_html(self) -> None:
        footer = '\n\n🚗 <a href="https://t.me/+test">На колёсах</a> | <a href="https://t.me/+test">Подписаться</a>'
        body = "<b>Заголовок &amp; детали</b> " + ("ДТП на трассе Иркутск-Ангарск. " * 40)
        caption = body + footer
        res = safe_telegram_caption(caption, max_length=1024)
        self.assertLessEqual(get_telegram_text_len(res), 1024)
        self.assertTrue(res.endswith(footer))
        self.assertIn("</b>", res)
        self.assertNotIn("<b<", res)

    def test_safe_telegram_caption_mid_tag_binary_search(self) -> None:
        body = '<b>' + ('<a href="https://example.com/very/long/url/segment">слово</a> ' * 25) + '</b>'
        res = safe_telegram_caption(body, max_length=120)
        self.assertLessEqual(get_telegram_text_len(res), 120)
        # Ensure all <a> and <b> tags are properly balanced
        self.assertEqual(res.count("<a "), res.count("</a>"))
        self.assertEqual(res.count("<b>"), res.count("</b>"))

    def test_format_editorial_card_escapes_metadata_and_truncates_safely(self) -> None:
        long_body = "<b>" + ("Очень длинный текст новости & события <важно>. " * 110) + "</b>"
        card = format_editorial_card(
            post_id=42,
            content=long_body,
            is_ugc=True,
            ugc_author={
                "is_complaint": True,
                "category_title": "Ямы & <люки>",
                "username": "user_<test>",
            },
            status_text="Статус <ok> & проверка",
            editor_action="Редактор <admin>",
        )
        self.assertIn("Ямы &amp; &lt;люки&gt;", card)
        self.assertIn("@user_&lt;test&gt;", card)
        self.assertIn("Редактор &lt;admin&gt;", card)
        self.assertIn("Статус &lt;ok&gt; &amp; проверка", card)
        self.assertLessEqual(get_telegram_text_len(card), 4096)
        self.assertIn("текст сокращён", card)
        self.assertEqual(card.count("<b>"), card.count("</b>"))

    def test_format_poll_preview_escapes_html(self) -> None:
        preview = format_poll_preview(
            post_id=7,
            question="Кто виноват <1> & <2>?",
            options=["Водитель <A>", "Дорога & гололёд"],
        )
        self.assertIn("Кто виноват &lt;1&gt; &amp; &lt;2&gt;?", preview)
        self.assertIn("Водитель &lt;A&gt;", preview)
        self.assertIn("Дорога &amp; гололёд", preview)

    def test_strip_all_formatting_unescapes_entities(self) -> None:
        self.assertEqual(strip_all_formatting("<b>ДТП &amp; пробка</b>"), "ДТП & пробка")

    def test_max_footer_replaces_telegram_footer_and_normalizes_html(self) -> None:
        from src.bot.formatting import append_max_channel_footer, strip_channel_footer, to_max_html

        tg_post = (
            "<b>Пробка на Байкальской</b>\n"
            "<tg-spoiler>скрыто</tg-spoiler> <blockquote>цитата</blockquote>\n\n"
            '🚗 <a href="https://t.me/+oldtg">На колёсах</a> | <a href="https://t.me/+oldtg">Подписаться</a>'
        )
        stripped = strip_channel_footer(tg_post)
        self.assertNotIn("t.me/+oldtg", stripped)
        self.assertIn("Пробка на Байкальской", stripped)

        with_max = append_max_channel_footer(
            tg_post,
            channel_link="https://max.ru/nakolesah38",
            footer_template='🚗 <a href="{link}">На колёсах</a> | <a href="{link}">Подписаться в MAX</a>',
        )
        self.assertNotIn("t.me/+oldtg", with_max)
        self.assertIn("https://max.ru/nakolesah38", with_max)
        self.assertIn("Подписаться в MAX", with_max)

        max_html = to_max_html(with_max, max_length=4000)
        self.assertNotIn("<tg-spoiler>", max_html)
        self.assertNotIn("<blockquote>", max_html)
        self.assertIn("<i>цитата</i>", max_html)
        self.assertIn("<b>Пробка на Байкальской</b>", max_html)

        # Without link, renders clean non-broken footer
        no_link = append_max_channel_footer("Новость дня", channel_link="", footer_template="")
        self.assertNotIn('href=""', no_link)
        self.assertIn("Подписаться в MAX", no_link)


if __name__ == "__main__":
    unittest.main()
