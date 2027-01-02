"""In-memory flood and duplicate detector using only Python stdlib."""

from __future__ import annotations

import re
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Optional

from src.services.tg_chat_moderation.ad_detector import (
    ModerationDecision,
    normalize_obfuscated_text,
)

_REPEATED_CHAR_RE = re.compile(r"(.)\1{14,}", re.DOTALL)
_MAX_TRACKED_KEYS = 4000


@dataclass(slots=True)
class _FloodRecord:
    ts: float
    norm_text: str
    is_media_burst: bool


class FloodGuard:
    """Sliding-window tracker for rate limits, exact/fuzzy duplicates, caps, and media bursts."""

    def __init__(self) -> None:
        self._history: dict[tuple[int, int], deque[_FloodRecord]] = defaultdict(deque)

    def _prune_stale_keys(self, cutoff_keep: float) -> None:
        stale = [k for k, dq in self._history.items() if not dq or dq[-1].ts < cutoff_keep]
        for k in stale:
            del self._history[k]

    def check_flood(
        self,
        chat_id: int,
        user_id: int,
        text: str,
        *,
        has_media: bool = False,
        max_messages: int = 6,
        window_seconds: int = 15,
        duplicate_limit: int = 3,
        duplicate_window_seconds: int = 120,
        max_length: int = 1500,
        max_caps_ratio: float = 0.8,
        fuzzy_ratio: float = 0.85,
        now: Optional[float] = None,
    ) -> ModerationDecision:
        """Check message for flooding and update per-user sliding window history."""
        ts = now if now is not None else time.monotonic()
        raw = text or ""
        cleaned = normalize_obfuscated_text(raw)

        if max_length > 0 and len(raw) > max_length:
            return ModerationDecision(
                is_violation=True,
                category="flood",
                reason=f"слишком длинное сообщение ({len(raw)} > {max_length} симв.)",
                matched_rule="max_length",
                score=5,
            )

        if raw.count("\n") > 25:
            return ModerationDecision(
                is_violation=True,
                category="flood",
                reason="флуд переносами строк",
                matched_rule="excessive_newlines",
                score=4,
            )

        if _REPEATED_CHAR_RE.search(cleaned):
            return ModerationDecision(
                is_violation=True,
                category="flood",
                reason="флуд повторяющимися символами",
                matched_rule="repeated_chars",
                score=4,
            )

        letters = [ch for ch in raw if ch.isalpha()]
        if len(letters) >= 45:
            upper_count = sum(1 for ch in letters if ch.isupper())
            if (upper_count / len(letters)) >= max_caps_ratio:
                return ModerationDecision(
                    is_violation=True,
                    category="flood",
                    reason="злоупотребление CAPS LOCK",
                    matched_rule="caps_flood",
                    score=3,
                )

        max_keep_window = max(window_seconds, duplicate_window_seconds, 60)
        cutoff_keep = ts - max_keep_window
        if len(self._history) > _MAX_TRACKED_KEYS:
            self._prune_stale_keys(cutoff_keep)

        key = (int(chat_id), int(user_id))
        history = self._history[key]
        while history and history[0].ts < cutoff_keep:
            history.popleft()

        is_media_burst = (not cleaned) and has_media
        history.append(_FloodRecord(ts=ts, norm_text=cleaned, is_media_burst=is_media_burst))

        if max_messages > 0 and window_seconds > 0:
            rate_cutoff = ts - window_seconds
            recent_count = sum(1 for item in history if item.ts >= rate_cutoff)
            if recent_count > max_messages:
                return ModerationDecision(
                    is_violation=True,
                    category="flood",
                    reason=f"слишком частые сообщения ({recent_count} за {window_seconds} сек.)",
                    matched_rule="rate_limit",
                    score=5,
                )

        if cleaned and len(cleaned) >= 4 and duplicate_limit > 0:
            dup_cutoff = ts - duplicate_window_seconds
            exact_count = 0
            fuzzy_count = 0
            for item in history:
                if item.ts < dup_cutoff or not item.norm_text:
                    continue
                if item.norm_text == cleaned:
                    exact_count += 1
                    fuzzy_count += 1
                elif (
                    len(cleaned) >= 12
                    and len(item.norm_text) >= 12
                    and SequenceMatcher(None, cleaned, item.norm_text).ratio() >= fuzzy_ratio
                ):
                    fuzzy_count += 1

            if exact_count >= duplicate_limit:
                return ModerationDecision(
                    is_violation=True,
                    category="flood",
                    reason=f"повторение одинакового сообщения ({exact_count} раз)",
                    matched_rule="duplicate_text",
                    score=5,
                )
            if fuzzy_count >= duplicate_limit:
                return ModerationDecision(
                    is_violation=True,
                    category="flood",
                    reason=f"повторение похожего сообщения ({fuzzy_count} раз)",
                    matched_rule="fuzzy_duplicate",
                    score=5,
                )

        if is_media_burst and window_seconds > 0:
            media_limit = max(3, max_messages - 1)
            rate_cutoff = ts - window_seconds
            media_count = sum(1 for item in history if item.ts >= rate_cutoff and item.is_media_burst)
            if media_count > media_limit:
                return ModerationDecision(
                    is_violation=True,
                    category="flood",
                    reason=f"флуд медиа/стикерами ({media_count} за {window_seconds} сек.)",
                    matched_rule="media_burst",
                    score=4,
                )

        return ModerationDecision(is_violation=False)

    def clear_chat(self, chat_id: int) -> None:
        for key in [k for k in self._history if k[0] == chat_id]:
            del self._history[key]
