"""Ad, spam, competitor, and obfuscation detector for Telegram community chat."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff\xad]+")
_WHITESPACE_RE = re.compile(r"\s+")

_CIRCLED_MAP: dict[int, str] = {}
for _i in range(26):
    _CIRCLED_MAP[ord("ⓐ") + _i] = chr(ord("a") + _i)
    _CIRCLED_MAP[ord("Ⓐ") + _i] = chr(ord("a") + _i)
    _CIRCLED_MAP[0x1F150 + _i] = chr(ord("a") + _i)
    _CIRCLED_MAP[0x1F170 + _i] = chr(ord("a") + _i)

_LATIN_TO_CYRILLIC = str.maketrans(
    {
        "a": "а",
        "b": "в",
        "c": "с",
        "e": "е",
        "h": "н",
        "k": "к",
        "m": "м",
        "o": "о",
        "p": "р",
        "t": "т",
        "x": "х",
        "y": "у",
        "3": "з",
        "0": "о",
    }
)

_MIXED_WORD_RE = re.compile(r"[a-zа-яё0-9]+", re.IGNORECASE)
_CYRILLIC_RE = re.compile(r"[а-яё]", re.IGNORECASE)
_LATIN_RE = re.compile(r"[a-z]", re.IGNORECASE)

_DEFAULT_SAFE_LINK_KEYS: frozenset[str] = frozenset(
    {
        "nakolesax38",
        "novielydu_bot",
        "+c0izx3yknpezyjuy",
        "apapore",
    }
)

_MESSENGER_INVITE_RE = re.compile(
    r"(?i)(?:https?://)?(?:t\.me|telegram\.me|max\.ru|vk\.me|wa\.me|chat\.whatsapp\.com|clck\.ru|bit\.ly|tinyurl\.com|goo\.su)/([^\s<>\"'\)\]]+)"
)
_PHONE_RE = re.compile(r"(?<!\d)(?:\+7|8|7)[\s\-\(\)]*\d{3}[\s\-\(\)]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}(?!\d)")

_COMPETITOR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<!\w)[дd][тt][пp][\s_\-./]*38(?!\d)", re.IGNORECASE),
    re.compile(r"(?<!\w)дтп[\s_\-./]*тридцать[\s_\-]*восемь(?!\w)", re.IGNORECASE),
)

_HARD_SPAM_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:казино|casino|1win|melbet|1xbet|pin[\s\-]?up|mostbet|фриспин|слоты)\b"), "casino"),
    (re.compile(r"\b(?:ставки\s+на\s+спорт|договорн(?:ые|ой)\s+матч|прогнозы\s+на\s+спорт)\b"), "betting"),
    (re.compile(r"\b(?:крипт[аоы]|арбитраж\s+трафика|p2p[\s\-]?связк|пассивн(?:ый|ого)\s+доход|сигнал[ыа]\s+на\s+фьючерс)\b"), "crypto_spam"),
    (re.compile(r"\b(?:заработок\s+(?:от|в)\s+\d+|доход\s+от\s+\d+|подработка\s+в\s+телеграм)\b"), "easy_money"),
    (re.compile(r"\b(?:права\s+без\s+экзамен|водительское\s+удостоверение\s+без|купить\s+права|справка\s+гибдд\s+без)\b"), "fake_docs"),
    (re.compile(r"\b(?:осаго\s+без\s+осмотра|диагностическая\s+карта\s+онлайн|техосмотр\s+без\s+заезда)\b"), "fake_osago"),
    (re.compile(r"\b(?:закладк[иа]\s+(?:в\s+городе|опт|клад|магнит|тайник|работа|курьер|тг|телеграм)|кладмен|закладчик\w*|мефедрон|шишки\s+опт|бот\s+автопродаж)\b"), "drugs"),
    (re.compile(r"\b(?:раскрутка\s+(?:счета|канала|группы)|накрутка\s+подписчиков)\b"), "boosting"),
)

_COMMERCIAL_SIGNALS: tuple[tuple[re.Pattern[str], int, str], ...] = (
    (re.compile(r"\b(?:оказываем\s+услуги|наши\s+услуги|автоподбор\s+под\s+ключ|срочный\s+выкуп|выкуп\s+авто\s+дорого|эвакуатор\s+(?:круглосуточно|24/7)|ремонт\s+под\s+ключ|детейлинг\s+центр|официальный\s+дилер)\b"), 3, "коммерческий сервис"),
    (re.compile(r"\b(?:авто(?:мобили)?\s+под\s+заказ|под\s+заказ\s+из\s+(?:азии|японии|кореи|китая)|доставка\s+авто\s+из)\b"), 3, "авто под заказ"),
    (re.compile(r"\b(?:отогрев\s+авто(?:мобилей)?|прикур\w*\s+авто|запуск\s+в\s+мороз)\b"), 3, "отогрев авто"),
    (re.compile(r"\b(?:оптом|в\s+рассрочку|работаем\s+24/7|работаем\s+без\s+выходных|наш\s+прайс|прайс[\s\-]?лист|скидка\s+по\s+промокоду|промокод|гарантия\s+от\s+сервиса|доставка\s+по\s+всей\s+рф)\b"), 2, "коммерческий шаблон"),
    (re.compile(r"\b(?:подписывай(?:ся|тесь)\s+на\s+(?:канал|чат)|переходи(?:те)?\s+по\s+ссылке|ссылка\s+в\s+(?:профиле|описании|био)|подробнее\s+в\s+нашем\s+(?:тг|канале|боте))\b"), 2, "промо-призыв"),
    (re.compile(r"\b(?:продам|продаю|продажа|распродажа|в\s+наличии|услуги|звоните|пишите\s+в\s+(?:лс|личку|ватсап|whatsapp))\b"), 1, "коммерческое предложение"),
    (re.compile(r"(?:\d[\d\s]{1,9}\s*(?:₽|руб\.?|р\.|usdt|\$|€))"), 1, "цена/валюта"),
    (re.compile(r"(?:🔥|💥|💰|💸|✅|👇|👉|📲|💎){3,}"), 1, "рекламные эмодзи"),
)


@dataclass(slots=True)
class ModerationDecision:
    """Result of a single moderation check."""

    is_violation: bool
    category: str = ""
    reason: str = ""
    matched_rule: str = ""
    score: int = 0


def _fold_mixed_word(match: re.Match[str]) -> str:
    word = match.group(0)
    if _CYRILLIC_RE.search(word) and _LATIN_RE.search(word):
        return word.translate(_LATIN_TO_CYRILLIC)
    return word


def normalize_obfuscated_text(text: str) -> str:
    """Remove zero-width chars, fold homoglyphs inside mixed words, and lowercase."""
    if not text:
        return ""
    cleaned = _ZERO_WIDTH_RE.sub("", text)
    cleaned = cleaned.translate(_CIRCLED_MAP)
    cleaned = unicodedata.normalize("NFKC", cleaned)
    cleaned = cleaned.lower()
    cleaned = _MIXED_WORD_RE.sub(_fold_mixed_word, cleaned)
    return _WHITESPACE_RE.sub(" ", cleaned).strip()


def _build_safe_link_set(allowed_links: Iterable[str]) -> set[str]:
    safe = set(_DEFAULT_SAFE_LINK_KEYS)
    for raw in allowed_links:
        val = (raw or "").strip().lower()
        if not val:
            continue
        val = re.sub(r"^https?://(?:t\.me|telegram\.me)/", "", val)
        val = val.lstrip("@").split("?")[0].strip("/")
        if val:
            safe.add(val)
    return safe


def check_message_for_ads_or_spam(
    text: str,
    allowed_links: Iterable[str] = (),
) -> ModerationDecision:
    """Check a chat message for competitors, hard spam, external invites, and commercial ads."""
    raw = (text or "").strip()
    if not raw:
        return ModerationDecision(is_violation=False)

    normalized = normalize_obfuscated_text(raw)

    # 1. Competitor channels
    for pattern in _COMPETITOR_PATTERNS:
        if pattern.search(raw) or pattern.search(normalized):
            return ModerationDecision(
                is_violation=True,
                category="competitor",
                reason="упоминание стороннего канала-конкурента",
                matched_rule="competitor_channel",
                score=5,
            )

    # 2. Hard spam
    for pattern, rule_name in _HARD_SPAM_PATTERNS:
        if pattern.search(normalized):
            return ModerationDecision(
                is_violation=True,
                category="hard_spam",
                reason="запрещённый спам / мошенничество",
                matched_rule=rule_name,
                score=5,
            )

    # 3. External messenger invite links (excluding own channel/chat/suggest bot)
    safe_links = _build_safe_link_set(allowed_links)
    for match in _MESSENGER_INVITE_RE.finditer(raw):
        tail = match.group(1).lower().split("?")[0].strip("/")
        head = tail.split("/")[0]
        if tail not in safe_links and head not in safe_links:
            return ModerationDecision(
                is_violation=True,
                category="invite_link",
                reason="сторонняя ссылка-приглашение",
                matched_rule="external_invite_link",
                score=4,
            )

    # 4. Commercial ad scoring
    score = 0
    matched_reasons: list[str] = []
    for pattern, weight, label in _COMMERCIAL_SIGNALS:
        if pattern.search(normalized):
            score += weight
            if label not in matched_reasons:
                matched_reasons.append(label)

    if _PHONE_RE.search(raw):
        if score >= 1:
            score += 2
            matched_reasons.append("телефон + предложение")

    if score >= 3:
        return ModerationDecision(
            is_violation=True,
            category="commercial_ad",
            reason="коммерческая реклама (" + ", ".join(matched_reasons[:3]) + ")",
            matched_rule="commercial_score",
            score=score,
        )

    return ModerationDecision(is_violation=False, score=score)
