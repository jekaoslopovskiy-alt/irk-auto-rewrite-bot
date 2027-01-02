"""Promo-nickname detector for Telegram community chat members."""

from __future__ import annotations

import re
from typing import Optional

from src.services.tg_chat_moderation.ad_detector import (
    ModerationDecision,
    normalize_obfuscated_text,
)

_PROMO_NICK_PATTERNS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"отогрев"), "nick_warming", "реклама отогрева авто в имени"),
    (re.compile(r"авто(?:мобил[ией])?\s+под\s+заказ|под\s+заказ\s+из"), "nick_auto_import", "реклама авто под заказ в имени"),
    (re.compile(r"авто\s+из\s+(?:кита|япон|коре|ази)"), "nick_auto_import_country", "реклама привоза авто в имени"),
    (re.compile(r"эвакуатор"), "nick_tow_truck", "реклама эвакуатора в имени"),
    (re.compile(r"автоподбор"), "nick_car_selection", "реклама автоподбора в имени"),
    (re.compile(r"выкуп\s+авто|срочный\s+выкуп"), "nick_buyout", "реклама выкупа авто в имени"),
    (re.compile(r"шиномонтаж|детейлинг|автосервис|запчаст"), "nick_service", "реклама автоуслуг в имени"),
    (re.compile(r"\bосаго\b|страховани"), "nick_insurance", "реклама страхования в имени"),
    (re.compile(r"(?:\+7|8)\s*[\-\(\s]*9\d{2}[\-\)\s]*\d{3}"), "nick_phone", "номер телефона в имени"),
    (re.compile(r"t\.me/|telegram\.me/"), "nick_tg_link", "ссылка в имени"),
    (re.compile(r"(?:auto|avto)[_\-\s]*(?:iz|pod[_\-\s]*zakaz)"), "nick_auto_import_translit", "реклама авто под заказ в нике"),
    (re.compile(r"otogrev|evakuator|avtopodbor|vykup[_\-\s]*avto"), "nick_service_translit", "реклама автоуслуг в нике"),
)


def check_promo_nickname(
    first_name: Optional[str],
    last_name: Optional[str],
    username: Optional[str] = None,
) -> ModerationDecision:
    """Detect commercial showcase/promo display names and usernames."""
    combined = " ".join(part.strip() for part in (first_name or "", last_name or "") if part and part.strip())
    raw_all = f"{combined} {username or ''}".strip()
    if not raw_all:
        return ModerationDecision(is_violation=False)

    normalized = normalize_obfuscated_text(raw_all)
    for pattern, rule_name, reason in _PROMO_NICK_PATTERNS:
        if pattern.search(normalized):
            return ModerationDecision(
                is_violation=True,
                category="promo_nickname",
                reason=reason,
                matched_rule=rule_name,
                score=4,
            )

    return ModerationDecision(is_violation=False)
