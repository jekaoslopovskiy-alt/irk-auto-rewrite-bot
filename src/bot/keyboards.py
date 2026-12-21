from typing import Optional
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder


def get_editorial_keyboard(
    post_id: int,
    source_url: Optional[str] = None,
    include_poll: bool = False,
    sent_to_max: bool = False,
) -> InlineKeyboardMarkup:
    """
    Construct the editorial review inline keyboard with action buttons:
    - Publish Now (Telegram) & Schedule / Delay menu (+15m, +30m, +1h, +2h)
    - Cross-post to Telegram + MAX or send directly to MAX channel
    - AI Retitle (new punchy headline)
    - AI Rewrite (rephrase while maintaining word count and facts)
    - Interactive Poll toggle ("Кто виноват?")
    - Edit Text manually
    - Append details
    - Reject
    - Source Link
    """
    builder = InlineKeyboardBuilder()

    # Primary Actions (Publishes to Telegram + MAX together when MAX_AUTO_CROSSPOST is enabled)
    builder.row(
        InlineKeyboardButton(
            text="🚀 Опубликовать (TG + MAX)",
            callback_data=f"pub:now:{post_id}",
        ),
        InlineKeyboardButton(
            text="⏱ Отложить...",
            callback_data=f"pub:delay_menu:{post_id}",
        ),
    )

    # Secondary MAX-only status / quick action
    if sent_to_max:
        builder.row(
            InlineKeyboardButton(
                text="✅ Отправлено в MAX",
                callback_data="pub:noop",
            ),
        )
    else:
        builder.row(
            InlineKeyboardButton(
                text="📣 Только в MAX",
                callback_data=f"pub:max:{post_id}",
            ),
        )

    # AI Quick Actions
    builder.row(
        InlineKeyboardButton(
            text="🔄 Заголовок",
            callback_data=f"pub:retitle:{post_id}",
        ),
        InlineKeyboardButton(
            text="✍️ Переписать",
            callback_data=f"pub:rewrite:{post_id}",
        ),
    )

    # Interactive Poll Toggle
    poll_status = "✅ Опрос включен" if include_poll else "📊 Добавить опрос"
    builder.row(
        InlineKeyboardButton(
            text=poll_status,
            callback_data=f"pub:poll:{post_id}",
        )
    )

    # Editing & Appending
    builder.row(
        InlineKeyboardButton(
            text="✏️ Редактировать",
            callback_data=f"pub:edit:{post_id}",
        ),
        InlineKeyboardButton(
            text="➕ Дополнить",
            callback_data=f"pub:append:{post_id}",
        ),
    )

    # Reject button
    builder.row(
        InlineKeyboardButton(
            text="❌ Отклонить",
            callback_data=f"pub:reject:{post_id}",
        ),
    )

    # Source attribution button
    if source_url and source_url.startswith("http"):
        builder.row(
            InlineKeyboardButton(
                text="🔗 Первоисточник",
                url=source_url,
            )
        )

    return builder.as_markup()


def get_poll_review_keyboard(post_id: int) -> InlineKeyboardMarkup:
    """Keyboard for reviewing, approving or regenerating an interactive poll."""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="✅ Утвердить опрос",
            callback_data=f"pub:poll_confirm:{post_id}",
        ),
    )
    builder.row(
        InlineKeyboardButton(
            text="🔄 Другой вопрос",
            callback_data=f"pub:poll_regen:{post_id}",
        ),
        InlineKeyboardButton(
            text="❌ Отмена",
            callback_data=f"pub:poll_dismiss:{post_id}",
        ),
    )
    return builder.as_markup()


def get_delay_keyboard(post_id: int) -> InlineKeyboardMarkup:
    """Submenu for quick scheduled delay options."""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="⏱ +15 минут", callback_data=f"pub:delay:{post_id}:15"),
        InlineKeyboardButton(text="⏱ +30 минут", callback_data=f"pub:delay:{post_id}:30"),
    )
    builder.row(
        InlineKeyboardButton(text="⏱ +1 час", callback_data=f"pub:delay:{post_id}:60"),
        InlineKeyboardButton(text="⏱ +2 часа", callback_data=f"pub:delay:{post_id}:120"),
    )
    builder.row(
        InlineKeyboardButton(text="🔙 Назад", callback_data=f"pub:delay_cancel:{post_id}"),
    )
    return builder.as_markup()


def get_rejection_reasons_keyboard(post_id: int) -> InlineKeyboardMarkup:
    """Submenu for polite UGC rejection feedback."""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="⚠️ Уже опубликовано / дубль",
            callback_data=f"pub:rej_reason:{post_id}:dup",
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="❓ Мало деталей / нет фото",
            callback_data=f"pub:rej_reason:{post_id}:nodetails",
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="🚫 Не по теме дорог / спам",
            callback_data=f"pub:rej_reason:{post_id}:offtopic",
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="❌ Отклонить молча",
            callback_data=f"pub:rej_reason:{post_id}:silent",
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="🔙 Назад",
            callback_data=f"pub:rej_cancel:{post_id}",
        )
    )
    return builder.as_markup()


def get_archived_keyboard(
    status_text: str,
    source_url: Optional[str] = None,
    post_id: Optional[int] = None,
    can_append: bool = False,
    show_send_max: bool = False,
) -> InlineKeyboardMarkup:
    """Return static archived indicator keyboard with optional MAX cross-post, append, and source buttons."""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text=status_text,
            callback_data="pub:noop",
        )
    )
    if show_send_max and post_id:
        builder.row(
            InlineKeyboardButton(
                text="📣 Отправить в MAX",
                callback_data=f"pub:max_after:{post_id}",
            )
        )
    if can_append and post_id:
        builder.row(
            InlineKeyboardButton(
                text="➕ Дополнить этот пост в канале",
                callback_data=f"pub:append:{post_id}",
            )
        )
    if source_url and source_url.startswith("http"):
        builder.row(
            InlineKeyboardButton(
                text="🔗 Первоисточник",
                url=source_url,
            )
        )
    return builder.as_markup()
