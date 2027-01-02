"""Text formatting, escaping, and editorial card presentation helpers.

Ensures Telegram character limits and entity parsing rules are strictly respected
without dropping or failing on special characters, eliminating ugly raw asterisks.
"""

from __future__ import annotations

import html
import re
from typing import Any, Dict, Optional
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardMarkup, Message
from loguru import logger

# Maximum lengths allowed by Telegram API
TELEGRAM_MESSAGE_MAX_LENGTH = 4096
TELEGRAM_CAPTION_MAX_LENGTH = 1024
# Maximum message text length allowed by MAX Bot API
MAX_MESSAGE_MAX_LENGTH = 4000

_ALLOWED_TAG_PATTERN = re.compile(
    r"(</?(?:b|i|u|s|code|pre|a|tg-spoiler|blockquote)(?:\s+[^>]*)?>)",
    re.IGNORECASE,
)

_HTML_TAG_STRIP_RE = re.compile(r"</?[a-zA-Z][a-zA-Z0-9-]*(?:\s+[^>]*)?>")
_TRAILING_INCOMPLETE_TAG_RE = re.compile(r"<[^>]*$")
_TRAILING_INCOMPLETE_ENTITY_RE = re.compile(r"&[a-zA-Z0-9#]*$")


def strip_asterisks(text: str) -> str:
    """Remove double asterisks and stray asterisks from text."""
    if not text:
        return ""
    return text.replace("**", "").replace("*", "")


_UNCERTAIN_VAL_PATTERN = re.compile(
    r"(?:уточня[ею]тся|выясня[ею]тся|устанавлива[ею]тся|неизвестн[оыае]*|нет\s+данных|"
    r"не\s+сообщается|нет\s+информации|информация\s+отсутствует|информация\s+уточняется|"
    r"обстоятельства\s+выясняются|требует(?:ся)?\s+обновления|не\s+установлен[оыа]?|"
    r"не\s+указан[оыа]?|проверя[ею]тся)",
    re.IGNORECASE,
)

_METADATA_MARKER_PATTERN = re.compile(
    r"(?:место|участник|проезд|движени|срок|участок|обстановк|локаци|машин|автомобил|транспорт|пострадавш|перекрыти|полос|время)",
    re.IGNORECASE,
)


def strip_uncertain_markers(text: str) -> str:
    """
    Remove template attribute lines (Место:, Участники:, Проезд:, etc.)
    if the value is missing or indicates uncertain information ('уточняются', 'обстоятельства выясняются').
    Preserves factual lines and normal narrative sentences.
    """
    if not text:
        return ""

    lines = text.split("\n")
    cleaned_lines = []

    for line in lines:
        clean = re.sub(r"<[^>]+>", "", line).strip()
        if ":" in clean:
            prefix, val = clean.split(":", 1)
            # Only process if prefix is a short label (metadata bullet)
            if len(prefix.strip()) < 40 and _METADATA_MARKER_PATTERN.search(prefix):
                val_clean = val.strip()
                if not val_clean or _UNCERTAIN_VAL_PATTERN.search(val_clean):
                    # Omit this uncertain template item completely
                    continue
        cleaned_lines.append(line)

    res = "\n".join(cleaned_lines)
    # Clean up consecutive blank lines left after removing lines
    res = re.sub(r"\n{3,}", "\n\n", res)
    return res.strip()


def _strip_incomplete_trailing_html(snippet: str) -> str:
    """Remove any half-cut trailing HTML tag or HTML entity left by slicing."""
    if not snippet:
        return ""
    cleaned = _TRAILING_INCOMPLETE_TAG_RE.sub("", snippet)
    cleaned = _TRAILING_INCOMPLETE_ENTITY_RE.sub("", cleaned)
    return cleaned


def strip_all_formatting(text: str) -> str:
    """Strip all HTML tags and asterisks to produce clean plain text."""
    if not text:
        return ""
    clean = strip_uncertain_markers(text)
    clean = _HTML_TAG_STRIP_RE.sub("", clean)
    clean = clean.replace("**", "").replace("*", "")
    return html.unescape(clean).strip()


def to_telegram_html(text: str) -> str:
    """
    Convert markdown-like text (especially **bold**) to valid Telegram HTML,
    strictly eliminating any literal '**' asterisks.
    Preserves valid Telegram HTML tags (<b>, <i>, <code>, <a>, etc.)
    and safely escapes raw '<', '>', '&' outside of valid tags.
    """
    if not text:
        return ""

    s = strip_uncertain_markers(text.strip())

    # 0. Normalize unsupported HTML tags often produced by LLMs/RSS feeds
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.IGNORECASE)
    s = re.sub(r"<(/?)strong(?:\s+[^>]*)?>", r"<\1b>", s, flags=re.IGNORECASE)
    s = re.sub(r"<(/?)em(?:\s+[^>]*)?>", r"<\1i>", s, flags=re.IGNORECASE)
    s = re.sub(r"<p(?:\s+[^>]*)?>", "", s, flags=re.IGNORECASE)
    s = re.sub(r"</p>", "\n", s, flags=re.IGNORECASE)

    # 1. Convert markdown links [text](url) to <a href="url">text</a> first
    #    so URLs are protected inside tag attributes
    s = re.sub(r"\[([^\]]+)\]\((https?://[^\s\)]+)\)", r'<a href="\2">\1</a>', s)

    # 2. Convert markdown bold **text** to <b>text</b> outside existing HTML tags
    parts_pre = _ALLOWED_TAG_PATTERN.split(s)
    bolded_parts = []
    for part in parts_pre:
        if _ALLOWED_TAG_PATTERN.fullmatch(part):
            bolded_parts.append(part)
        else:
            bolded_parts.append(re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", part, flags=re.DOTALL))
    s = "".join(bolded_parts)

    # 3. Split by valid HTML tags, strip stray asterisks and escape text ONLY outside tags
    parts = _ALLOWED_TAG_PATTERN.split(s)
    escaped_parts = []
    for part in parts:
        if _ALLOWED_TAG_PATTERN.fullmatch(part):
            # Valid HTML tag, keep as-is (preserves '*' inside href URLs)
            escaped_parts.append(part)
        else:
            p = part.replace("**", "").replace("*", "")
            p = re.sub(r"&(?!amp;|lt;|gt;|quot;|#\d+;|#x[0-9a-fA-F]+;)", "&amp;", p)
            p = p.replace("<", "&lt;").replace(">", "&gt;")
            escaped_parts.append(p)

    return close_unclosed_tags("".join(escaped_parts)).strip()


def safe_telegram_text(text: str, max_length: int = TELEGRAM_MESSAGE_MAX_LENGTH) -> str:
    """Ensure message text fits Telegram UTF-16 character limits without breaking HTML tags or entities."""
    if not text:
        return ""
    if max_length <= 3:
        return text[:max_length]
    if len(text) * 2 <= max_length or get_telegram_text_len(text) <= max_length:
        return text

    avail = max(1, max_length - 3)
    low, high = 0, len(text)
    best_idx = 0
    while low <= high:
        mid = (low + high) // 2
        candidate = close_unclosed_tags(_strip_incomplete_trailing_html(text[:mid]))
        if get_telegram_text_len(candidate) <= avail:
            best_idx = mid
            low = mid + 1
        else:
            high = mid - 1

    rough_cut = _strip_incomplete_trailing_html(text[:best_idx])
    min_acceptable_len = int(avail * 0.6)
    last_space = rough_cut.rfind(" ")
    if last_space > 0:
        space_cand = _strip_incomplete_trailing_html(rough_cut[:last_space])
        if get_telegram_text_len(close_unclosed_tags(space_cand)) >= min_acceptable_len:
            cut_body = space_cand.rstrip()
        else:
            cut_body = rough_cut.rstrip()
    else:
        cut_body = rough_cut.rstrip()

    cut_body = close_unclosed_tags(_strip_incomplete_trailing_html(cut_body))
    return f"{cut_body}..."


def get_channel_post_footer(
    channel_link: Optional[str] = None,
    footer_template: Optional[str] = None,
    chat_link: Optional[str] = None,
    suggest_link: Optional[str] = None,
) -> str:
    """Generate standardized post footer with channel, community chat, and suggestion bot links."""
    try:
        from src.config import get_settings
        settings = get_settings()
        link = (channel_link or getattr(settings, "CHANNEL_LINK", "") or "https://t.me/+suDvkGpjBQwzN2Ey").strip()
        tpl = footer_template or getattr(settings, "CHANNEL_POST_FOOTER", None)
        resolved_chat = (chat_link if chat_link is not None else getattr(settings, "COMMUNITY_CHAT_LINK", "") or "").strip()
        resolved_suggest = (suggest_link if suggest_link is not None else getattr(settings, "SUGGEST_BOT_LINK", "") or "").strip()
        if tpl:
            try:
                return tpl.format(
                    link=link,
                    channel_link=link,
                    chat_link=resolved_chat,
                    suggest_link=resolved_suggest,
                )
            except Exception:
                pass
        if resolved_chat or resolved_suggest:
            parts = [f'🚗 <a href="{link}">На колёсах</a>']
            if resolved_chat:
                parts.append(f'💬 <a href="{resolved_chat}">Чат водителей</a>')
            if resolved_suggest:
                parts.append(f'📩 <a href="{resolved_suggest}">Прислать новость</a>')
            return " | ".join(parts)
        return f'🚗 <a href="{link}">На колёсах</a> | <a href="{link}">Подписаться</a>'
    except Exception:
        fallback_link = channel_link or "https://t.me/+suDvkGpjBQwzN2Ey"
        resolved_chat = (chat_link or "").strip()
        resolved_suggest = (suggest_link or "").strip()
        if resolved_chat or resolved_suggest:
            parts = [f'🚗 <a href="{fallback_link}">На колёсах</a>']
            if resolved_chat:
                parts.append(f'💬 <a href="{resolved_chat}">Чат водителей</a>')
            if resolved_suggest:
                parts.append(f'📩 <a href="{resolved_suggest}">Прислать новость</a>')
            return " | ".join(parts)
        return f'🚗 <a href="{fallback_link}">На колёсах</a> | <a href="{fallback_link}">Подписаться</a>'


def append_channel_footer(
    text: str,
    channel_link: Optional[str] = None,
    footer_template: Optional[str] = None,
    chat_link: Optional[str] = None,
    suggest_link: Optional[str] = None,
) -> str:
    """
    Ensure text ends with the standardized channel footer separated by a blank line.
    Prevents duplicate footers if already present.
    """
    if not text or not text.strip():
        return ""

    s = text.strip()

    # Check if footer or subscription/community links are already present in the tail of the message
    tail = s[-300:]
    if re.search(r"Подписаться|Чат водителей|Прислать новость", tail, re.IGNORECASE):
        return s

    footer = get_channel_post_footer(
        channel_link=channel_link,
        footer_template=footer_template,
        chat_link=chat_link,
        suggest_link=suggest_link,
    )
    return f"{s}\n\n{footer}"


_TRAILING_FOOTER_PATTERN = re.compile(
    r"(?:\n\s*)*"
    r"(?:🚗\s*)?"
    r"(?:<a\s+href=[^>]+>.*?</a>|[^|\n]+)\s*\|\s*"
    r"(?:[^\n]*(?:Подписаться|Чат водителей|Прислать новость)[^\n]*)"
    r"[\s.]*$",
    re.IGNORECASE | re.DOTALL,
)


def strip_channel_footer(text: str) -> str:
    """Remove trailing Telegram/MAX subscription footer line if present."""
    if not text:
        return ""
    return _TRAILING_FOOTER_PATTERN.sub("", text.strip()).rstrip()


def get_max_channel_post_footer(
    channel_link: Optional[str] = None,
    footer_template: Optional[str] = None,
) -> str:
    """Generate standardized post footer tailored for the MAX channel."""
    link = (channel_link or "").strip()
    tpl = footer_template
    if not link or tpl is None:
        try:
            from src.config import get_settings

            settings = get_settings()
            if not link:
                link = (getattr(settings, "MAX_CHANNEL_LINK", "") or "").strip()
            if tpl is None:
                tpl = getattr(settings, "MAX_POST_FOOTER", None)
        except Exception:
            pass

    if link:
        if tpl:
            try:
                return tpl.format(link=link, channel_link=link)
            except Exception:
                pass
        return f'🚗 <a href="{html.escape(link, quote=True)}">На колёсах</a> | <a href="{html.escape(link, quote=True)}">Подписаться в MAX</a>'

    # No MAX channel link configured yet: render clean text footer without broken <a href="">
    return "🚗 <b>На колёсах</b> | Подписаться в MAX"


def append_max_channel_footer(
    text: str,
    channel_link: Optional[str] = None,
    footer_template: Optional[str] = None,
) -> str:
    """Replace any Telegram footer with the dedicated MAX channel footer."""
    if not text or not text.strip():
        return ""
    body = strip_channel_footer(text)
    footer = get_max_channel_post_footer(
        channel_link=channel_link,
        footer_template=footer_template,
    )
    if not footer:
        return body
    return f"{body}\n\n{footer}"


def to_max_html(text: str, max_length: int = MAX_MESSAGE_MAX_LENGTH) -> str:
    """Convert post text into MAX-compatible HTML within MAX's 4000-character limit."""
    if not text:
        return ""
    # Start from Telegram-normalized HTML and replace Telegram-only tags unsupported by MAX
    s = to_telegram_html(text)
    s = re.sub(r"</?tg-spoiler(?:\s+[^>]*)?>", "", s, flags=re.IGNORECASE)
    s = re.sub(r"<blockquote(?:\s+[^>]*)?>", "<i>", s, flags=re.IGNORECASE)
    s = re.sub(r"</blockquote>", "</i>", s, flags=re.IGNORECASE)
    # Remove any empty href links
    s = re.sub(r'<a\s+href=["\']\s*["\']>(.*?)</a>', r"\1", s, flags=re.IGNORECASE | re.DOTALL)
    s = close_unclosed_tags(s).strip()
    if len(s) <= max_length:
        return s
    # Trim safely keeping markup balanced (MAX counts characters including markup)
    avail = max(50, max_length - 3)
    low, high = 0, len(s)
    best = 0
    while low <= high:
        mid = (low + high) // 2
        cand = close_unclosed_tags(_strip_incomplete_trailing_html(s[:mid]))
        if len(cand) <= avail:
            best = mid
            low = mid + 1
        else:
            high = mid - 1
    cut = close_unclosed_tags(_strip_incomplete_trailing_html(s[:best])).rstrip()
    return f"{cut}..."


def get_telegram_text_len(text: str) -> int:
    """Calculate the length of text in UTF-16 code units as counted by Telegram after entities/HTML parsing."""
    if not text:
        return 0
    plain = html.unescape(_HTML_TAG_STRIP_RE.sub("", text))
    return len(plain.encode("utf-16-le")) // 2


def close_unclosed_tags(html_snippet: str) -> str:
    """Strip incomplete trailing HTML, drop stray closing tags, and close unclosed tags."""
    if not html_snippet:
        return ""
    cleaned = _strip_incomplete_trailing_html(html_snippet)
    tag_re = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9-]*)(?:\s+[^>]*)?>")
    out: list[str] = []
    stack: list[str] = []
    last_pos = 0

    for m in tag_re.finditer(cleaned):
        out.append(cleaned[last_pos : m.start()])
        last_pos = m.end()
        is_close = bool(m.group(1))
        tag_name = m.group(2).lower()
        if tag_name in ("br", "hr", "img"):
            out.append(m.group(0))
            continue
        if not is_close:
            stack.append(tag_name)
            out.append(m.group(0))
        else:
            if tag_name in stack:
                while stack and stack[-1] != tag_name:
                    inner = stack.pop()
                    out.append(f"</{inner}>")
                stack.pop()
                out.append(m.group(0))
            # Drop stray closing tags that have no matching open tag on the stack

    out.append(cleaned[last_pos:])
    for tag_name in reversed(stack):
        out.append(f"</{tag_name}>")
    return "".join(out)


def safe_telegram_caption(caption: str, max_length: int = TELEGRAM_CAPTION_MAX_LENGTH) -> str:
    """Ensure media caption fits Telegram character limits (1024 UTF-16 code units) without cutting off HTML tags or footers."""
    if not caption:
        return ""

    # Telegram checks character limit (1024) AFTER entity/HTML parsing in UTF-16 units.
    # Therefore, measure parsed visible text, never the raw HTML markup.
    if get_telegram_text_len(caption) <= max_length:
        return caption

    # Check if caption ends with channel footer (supports 2 or 3 links)
    footer_pattern = re.compile(
        r"(\n\n(?:🚗\s*)?<a\s+href=[^>]+>.*?</a>(?:\s*\|\s*(?:💬\s*|📩\s*)?<a\s+href=[^>]+>.*?</a>)+[\s.]*)$",
        re.IGNORECASE | re.DOTALL,
    )
    footer_match = footer_pattern.search(caption)
    if footer_match:
        footer_str = footer_match.group(1)
        body = caption[: footer_match.start()].rstrip()
        footer_len = get_telegram_text_len(footer_str)
        avail_len = max(50, max_length - footer_len - 3)
    else:
        footer_str = ""
        body = caption.rstrip()
        avail_len = max(50, max_length - 3)

    if get_telegram_text_len(body) <= avail_len:
        return f"{close_unclosed_tags(body)}{footer_str}"

    # Binary search for max character index in body that stays <= avail_len
    low, high = 0, len(body)
    best_idx = 0
    while low <= high:
        mid = (low + high) // 2
        candidate = close_unclosed_tags(_strip_incomplete_trailing_html(body[:mid]))
        if get_telegram_text_len(candidate) <= avail_len:
            best_idx = mid
            low = mid + 1
        else:
            high = mid - 1

    rough_cut = _strip_incomplete_trailing_html(body[:best_idx])
    min_acceptable_len = int(avail_len * 0.6)

    # Prefer cutting on clean sentence endings (. ! ? \n)
    cut_point = -1
    for m in re.finditer(r"([.!?])(?:\s+|\n|$)", rough_cut):
        end_pos = m.end(1)
        cand = _strip_incomplete_trailing_html(rough_cut[:end_pos])
        if get_telegram_text_len(close_unclosed_tags(cand)) >= min_acceptable_len:
            cut_point = end_pos

    if cut_point != -1:
        cut_body = _strip_incomplete_trailing_html(rough_cut[:cut_point]).rstrip()
        needs_ellipsis = False
    else:
        last_space = rough_cut.rfind(" ")
        if last_space > 0:
            space_cand = _strip_incomplete_trailing_html(rough_cut[:last_space])
            if get_telegram_text_len(close_unclosed_tags(space_cand)) >= min_acceptable_len:
                cut_body = space_cand.rstrip()
            else:
                cut_body = rough_cut.rstrip()
        else:
            cut_body = rough_cut.rstrip()
        needs_ellipsis = True

    cut_body = close_unclosed_tags(_strip_incomplete_trailing_html(cut_body))
    ellipsis = "..." if needs_ellipsis else ""
    return f"{cut_body}{ellipsis}{footer_str}"


def format_editorial_card(
    post_id: int,
    content: str,
    is_ugc: bool = False,
    ugc_author: Optional[Dict[str, Any]] = None,
    status_text: str = "Ожидает модерации",
    editor_action: Optional[str] = None,
) -> str:
    """
    Unified builder for staff review cards in the private editorial supergroup.
    Uses clean HTML formatting without raw asterisks.
    """
    ugc_badge = ""
    header_title = f"📋 <b>ЗАЯВКА НА ПУБЛИКАЦИЮ #{post_id}</b>"
    if is_ugc and ugc_author:
        is_complaint = ugc_author.get("is_complaint", False)
        category_name = ugc_author.get("category_title") or ugc_author.get("category")
        is_anon = ugc_author.get("is_anonymous", False)
        username = ugc_author.get("username")
        author_id = ugc_author.get("id")

        if is_complaint:
            header_title = f"📮 <b>НАРОДНЫЙ КОНТРОЛЬ | ЖАЛОБА #{post_id}</b>"

        badge_parts = []
        if category_name:
            badge_parts.append(f"🏷 <b>Категория:</b> {html.escape(str(category_name))}")

        if is_anon:
            badge_parts.append("👤 <b>Отправитель:</b> 🕶 Анонимно")
        else:
            author_tag = (
                f"@{html.escape(str(username))}"
                if username
                else f"ID: {html.escape(str(author_id))}"
            )
            badge_parts.append(f"👤 <b>От очевидца:</b> {author_tag}")

        ugc_badge = "\n".join(badge_parts) + "\n"

    editor_line = f"<i>({html.escape(str(editor_action))})</i>\n" if editor_action else ""
    safe_status = html.escape(str(status_text))
    cleaned_content = to_telegram_html(append_channel_footer(content.strip()))

    # Build card template without content to calculate available visible length
    template_without_content = (
        f"{header_title}\n"
        f"{ugc_badge}"
        f"{editor_line}"
        f"━━━━━━━━━━━━━━━━━━━\n\n"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"🔍 <i>Статус:</i> {safe_status}"
    )
    card_template_overhead = get_telegram_text_len(template_without_content)

    # Telegram message text max length is 4096 UTF-16 units; keep safe margin under 3950
    max_content_len = max(300, 3950 - card_template_overhead)
    trunc_notice = "\n\n<i>...текст сокращён (превышен лимит Telegram)</i>"
    if get_telegram_text_len(cleaned_content) > max_content_len:
        allowed = max(100, max_content_len - get_telegram_text_len(trunc_notice))
        safe_body = safe_telegram_text(cleaned_content, max_length=allowed)
        if safe_body.endswith("..."):
            safe_body = close_unclosed_tags(_strip_incomplete_trailing_html(safe_body[:-3].rstrip()))
        cleaned_content = safe_body + trunc_notice

    card_text = (
        f"{header_title}\n"
        f"{ugc_badge}"
        f"{editor_line}"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"{cleaned_content}\n"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"🔍 <i>Статус:</i> {safe_status}"
    )
    return card_text


def format_poll_preview(post_id: int, question: str, options: list[str]) -> str:
    """Format an interactive poll preview for editorial staff verification."""
    options_lines = "\n".join(
        f"{idx + 1}⃣ {html.escape(str(opt))}" for idx, opt in enumerate(options)
    )
    return (
        f"📊 <b>СОГЛАСОВАНИЕ ОПРОСА К ПОСТУ #{post_id}</b>\n\n"
        f"❓ <b>Вопрос:</b>\n{html.escape(str(question))}\n\n"
        f"<b>Варианты ответа:</b>\n{options_lines}\n\n"
        f"<i>Утвердите опрос перед публикацией или сгенерируйте другой:</i>"
    )


async def edit_safe_card_message(
    bot: Bot,
    chat_id: int,
    message_id: int,
    has_caption: bool,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> bool:
    """
    Safely edit either caption or text of a control card with HTML fallback.
    """
    html_text = to_telegram_html(text)
    plain_text = strip_all_formatting(text)

    if has_caption:
        caption_safe = safe_telegram_caption(html_text, max_length=TELEGRAM_CAPTION_MAX_LENGTH)
        try:
            await bot.edit_message_caption(
                chat_id=chat_id,
                message_id=message_id,
                caption=caption_safe,
                reply_markup=reply_markup,
                parse_mode="HTML",
            )
            return True
        except TelegramBadRequest as tbr:
            logger.warning(f"HTML edit caption failed ({tbr}), retrying clean plain: {message_id}")
            try:
                await bot.edit_message_caption(
                    chat_id=chat_id,
                    message_id=message_id,
                    caption=safe_telegram_caption(plain_text, max_length=TELEGRAM_CAPTION_MAX_LENGTH),
                    reply_markup=reply_markup,
                    parse_mode=None,
                )
                return True
            except Exception as exc:
                logger.error(f"Failed plain edit caption #{message_id}: {exc}")
                return False
        except Exception as exc:
            logger.error(f"Unexpected error in edit_message_caption #{message_id}: {exc}")
            return False
    else:
        text_safe = safe_telegram_text(html_text, max_length=4000)
        try:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text_safe,
                reply_markup=reply_markup,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            return True
        except TelegramBadRequest as tbr:
            logger.warning(f"HTML edit text failed ({tbr}), retrying clean plain: {message_id}")
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=safe_telegram_text(plain_text, max_length=4000),
                    reply_markup=reply_markup,
                    parse_mode=None,
                    disable_web_page_preview=True,
                )
                return True
            except Exception as exc:
                logger.error(f"Failed plain edit text #{message_id}: {exc}")
                return False
        except Exception as exc:
            logger.error(f"Unexpected error in edit_message_text #{message_id}: {exc}")
            return False

