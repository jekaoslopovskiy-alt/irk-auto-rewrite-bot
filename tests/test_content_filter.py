import unittest

from src.services.content_filter import ContentFilter


class TestContentFilter(unittest.TestCase):
    def test_yo_normalization_matches_auto_topics(self) -> None:
        cases = [
            "На перекрёстке сильный гололёд, машины заносит",
            "Водитель за рулём Хёндэ устроил курьёз на парковке",
            "Новый Аурус Сенат заметили в центре города",
            "Aurus Senat прибыл на выставку",
        ]
        for txt in cases:
            with self.subTest(txt=txt):
                ok, reason = ContentFilter.check_is_clean(txt, has_media=False)
                self.assertTrue(ok, f"Expected pass for {txt!r}, got reason={reason!r}")

    def test_false_positives_fixed(self) -> None:
        legit_posts = [
            "Штраф за выезд на встречку составил 30 тыс. руб. по решению суда в Иркутске",
            "Инвестиции в ремонт дорог Иркутской области выросли в 2026 году",
            "Акция ГИБДД «Внимание, пешеход!» стартовала на улицах Иркутска",
            "Скидка на оплату штрафа ПДД сохраняется при своевременном погашении",
            "На сайте drom.ru вышел подробный обзор кроссовера, читать далее в материале",
        ]
        for txt in legit_posts:
            with self.subTest(txt=txt):
                ok, reason = ContentFilter.check_is_clean(txt, has_media=False)
                self.assertTrue(ok, f"Expected legit post to pass: {txt!r}, rejected: {reason!r}")

    def test_real_ads_and_spam_still_rejected(self) -> None:
        spam_posts = [
            "Срочный выкуп авто в любом состоянии в Иркутске, деньги сразу",
            "Вакансия водитель категории В, зарплата от 120 тыс. руб. в месяц",
            "Инвестиции под 30% годовых без риска, высокий пассивный доход на авто",
            "Скидка 20% на курсы английского языка для всех жителей города",
            "Звоните: +7 900 123-45-67, доставка автозапчастей со скидкой",
            "Обычная новость про выставку картин и концерт в центре города",
            "Жесть!",
        ]
        for txt in spam_posts:
            with self.subTest(txt=txt):
                ok, _ = ContentFilter.check_is_clean(txt, has_media=False)
                self.assertFalse(ok, f"Expected spam/offtopic to be rejected: {txt!r}")

    def test_witness_phone_number_not_flagged_as_ad(self) -> None:
        txt = "Ищу свидетелей и запись регистратора момента ДТП на плотине ГЭС, звоните 89001234567"
        ok, reason = ContentFilter.check_is_clean(txt, has_media=False)
        self.assertTrue(ok, f"Witness request should pass, got: {reason!r}")


if __name__ == "__main__":
    unittest.main()
