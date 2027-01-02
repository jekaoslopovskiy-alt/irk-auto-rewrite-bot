"""Shared scheduling window, adaptive retry backoff, and delivery-state helpers for digests."""

from __future__ import annotations

import datetime
from typing import Any

from src.database.models import ModerationStatus


def is_within_daily_window(
    now_local: datetime.datetime,
    target_hour: int,
    target_minute: int,
    window_minutes: int,
) -> bool:
    """Return True if ``now_local`` is within ``[target_hour:target_minute, +window_minutes]`` today."""
    target_dt = now_local.replace(
        hour=target_hour,
        minute=target_minute,
        second=0,
        microsecond=0,
    )
    window_end = target_dt + datetime.timedelta(minutes=max(1, window_minutes))
    return target_dt <= now_local <= window_end


def retry_cooldown_minutes(attempt_number: int) -> int:
    """Return adaptive cooldown in minutes after a failed digest delivery attempt.

    Starts fast (2m -> 3m -> 5m...) so digests recover quickly once VPN connectivity
    returns, while avoiding tight retry loops during prolonged outages.
    """
    if attempt_number <= 1:
        return 2
    if attempt_number == 2:
        return 3
    return 5


def is_post_delivered(post: Any) -> bool:
    """Return True if a persisted digest post was already published or sent to editorial review."""
    status = getattr(post, "moderation_status", None)
    if status in (
        ModerationStatus.PUBLISHED,
        ModerationStatus.APPROVED_NOW,
        ModerationStatus.QUEUED,
        ModerationStatus.REJECTED,
        ModerationStatus.DUPLICATE,
    ):
        return True
    if getattr(post, "published_message_id", None) is not None:
        return True
    if getattr(post, "review_message_id", None) is not None:
        return True
    # Only treat explicitly PENDING posts without message IDs as undelivered
    return status != ModerationStatus.PENDING
