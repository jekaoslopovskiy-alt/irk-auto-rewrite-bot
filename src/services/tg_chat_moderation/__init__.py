"""Telegram community chat moderation and paid ad slots package."""

from src.services.tg_chat_moderation.ad_detector import (
    ModerationDecision,
    check_message_for_ads_or_spam,
    normalize_obfuscated_text,
)
from src.services.tg_chat_moderation.flood_guard import FloodGuard
from src.services.tg_chat_moderation.nickname_checker import check_promo_nickname
from src.services.tg_chat_moderation.paid_slots import (
    TG_PAID_AD_TARIFFS,
    CommunityPaidAdsService,
    PaidAdTariff,
    compute_next_slot_time,
    should_pin_campaign_post,
)

__all__ = [
    "CommunityPaidAdsService",
    "FloodGuard",
    "ModerationDecision",
    "PaidAdTariff",
    "TG_PAID_AD_TARIFFS",
    "check_message_for_ads_or_spam",
    "check_promo_nickname",
    "compute_next_slot_time",
    "normalize_obfuscated_text",
    "should_pin_campaign_post",
]
