"""AI Rewriter Service powered by Google Gemini (OpenAI-compatible endpoint).

Responsible for:
1. Automated classification of incoming messages (relevant traffic vs ad/spam/flood).
2. Journalistic rewriting tailored to Irkutsk automotive channels.
3. Generating alternative headlines, summaries, and daily morning/evening digests.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import re
from typing import Any, Dict, List, Optional, Tuple
import httpx
from loguru import logger
import openai
from openai import AsyncOpenAI
from pydantic import BaseModel, Field

from src.bot.formatting import append_channel_footer, strip_asterisks, to_telegram_html
from src.config import Settings, get_settings
from src.services.llm_client import build_async_openai_client
from src.services.prompts import (
    ALTERNATIVE_TITLE_PROMPT_TEMPLATE,
    CATEGORY_WRITER_PROMPTS,
    CHAT_HIGHWAYS_SUMMARY_PROMPT,
    CLASSIFY_POST_SYSTEM_PROMPT,
    EDITORIAL_REPAIR_USER_PROMPT_TEMPLATE,
    EVENING_DIGEST_PROMPT_TEMPLATE,
    EVENING_TRAFFIC_PROMPT_TEMPLATE,
    FACT_CHECK_SYSTEM_PROMPT,
    FUEL_WEEK_PROMPT_TEMPLATE,
    IRKUTSK_EDITORIAL_SYSTEM_PROMPT,
    MIDDAY_TRAFFIC_PROMPT_TEMPLATE,
    MORNING_DIGEST_SYSTEM_PROMPT,
    MORNING_DIGEST_USER_PROMPT_TEMPLATE,
    MORNING_TRAFFIC_PROMPT_TEMPLATE,
    POLL_GENERATION_PROMPT,
    REWRITE_POST_PROMPT_TEMPLATE,
    REWRITE_SYSTEM_PROMPT,
    REWRITE_USER_PROMPT_TEMPLATE,
    SHORTEN_POST_PROMPT_TEMPLATE,
    WEEKLY_DIGEST_PROMPT_TEMPLATE,
    get_default_evening_digest_text,
    get_default_evening_traffic_text,
    get_default_fuel_digest_text,
    get_default_midday_traffic_text,
    get_default_morning_digest_text,
    get_default_weekly_digest_text,
    get_safe_factual_morning_digest,
)


class AIRewriterService:
    """Service handling all LLM calls with connection pooling, retries, and fallback."""

    def __init__(self, settings: Optional[Settings] = None) -> None:
        self.settings: Settings = settings or get_settings()
        self.client: Optional[AsyncOpenAI] = None
        self._http_client: Optional[httpx.AsyncClient] = None
        self._concurrency_semaphore: asyncio.Semaphore = asyncio.Semaphore(3)

        # Resolve API key and Base URL dynamically
        if self.settings.OPENAI_API_KEY and not self.settings.OPENAI_API_KEY.startswith("AQ."):
            self.api_key = self.settings.OPENAI_API_KEY
            self.base_url = self.settings.OPENAI_BASE_URL or "https://api.groq.com/openai/v1"
        elif self.settings.GEMINI_API_KEY and self.settings.GEMINI_API_KEY.startswith("AIzaSy"):
            self.api_key = self.settings.GEMINI_API_KEY
            self.base_url = self.settings.GEMINI_BASE_URL or "https://generativelanguage.googleapis.com/v1beta/openai/"
        else:
            self.api_key = (
                self.settings.OPENAI_API_KEY
                or self.settings.GEMINI_API_KEY
                or self.settings.GOOGLE_API_KEY
                or ""
            )
            self.base_url = (
                self.settings.OPENAI_BASE_URL
                or self.settings.GEMINI_BASE_URL
                or "https://api.groq.com/openai/v1"
            )

        proxy = getattr(self.settings, "LLM_PROXY", None)
        timeout_val = getattr(self.settings, "LLM_TIMEOUT", 50.0)
        if self.api_key and "xxxx" not in self.api_key:
            # Configure with explicit timeout to prevent hanging connections
            self._http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(timeout_val, connect=10.0, read=max(30.0, timeout_val - 5.0)),
                limits=httpx.Limits(max_keepalive_connections=10, max_connections=20, keepalive_expiry=10.0),
                proxy=proxy if proxy else None,
            )
            self.client = build_async_openai_client(
                api_key=self.api_key,
                base_url=self.base_url,
                reasoning_effort=getattr(self.settings, "LLM_REASONING_EFFORT", ""),
                http_client=self._http_client,
            )

    async def close(self) -> None:
        """Gracefully release client resources and close underlying HTTP sessions."""
        global _shared_ai_rewriter
        if self.client:
            try:
                await self.client.close()
            except Exception as e:
                logger.debug(f"Error closing AsyncOpenAI client: {e}")
            self.client = None
        if self._http_client and not self._http_client.is_closed:
            try:
                await self._http_client.aclose()
            except Exception as e:
                logger.debug(f"Error closing httpx client: {e}")
            self._http_client = None
        _shared_ai_rewriter = None
        logger.info("AIRewriterService HTTP client closed.")

    def _get_model(self) -> str:
        """Resolve primary model name depending on active provider."""
        base = (self.base_url or "").lower()
        if "groq.com" in base:
            return self.settings.OPENAI_MODEL or "llama-3.3-70b-versatile"
        if "x.ai" in base:
            return self.settings.OPENAI_MODEL or "grok-2-latest"
        if "deepseek.com" in base:
            return self.settings.OPENAI_MODEL or "deepseek-chat"
        if "openrouter.ai" in base:
            return self.settings.OPENAI_MODEL or "meta-llama/llama-3.3-70b-instruct:free"

        model = self.settings.OPENAI_MODEL or self.settings.GEMINI_MODEL or "llama-3.3-70b-versatile"
        normalized = model.lower().replace("-", " ").replace("_", " ").strip()
        if normalized in (
            "flash lite 3.5",
            "flash lite 3 5",
            "gemini flash lite 3.5",
            "3.5 flash lite",
        ):
            return "gemini-3.5-flash-lite"
        return model

    def _get_candidate_models(self) -> List[str]:
        """Return priority list of models to try according to the configured provider."""
        primary_model = self._get_model()
        candidates = [primary_model]
        base = (self.base_url or "").lower()

        if "groq.com" in base:
            for fallback in ("llama-3.3-70b-versatile", "llama-3.1-8b-instant"):
                if fallback not in candidates:
                    candidates.append(fallback)
        elif "x.ai" in base:
            for fallback in ("grok-2-latest", "grok-beta"):
                if fallback not in candidates:
                    candidates.append(fallback)
        elif "deepseek.com" in base:
            if "deepseek-chat" not in candidates:
                candidates.append("deepseek-chat")
        elif "openrouter.ai" in base:
            for fallback in ("google/gemini-2.0-flash-exp:free", "meta-llama/llama-3.3-70b-instruct:free", "deepseek/deepseek-chat"):
                if fallback not in candidates:
                    candidates.append(fallback)
        elif "openai.com" in base:
            for fallback in ("gpt-4o-mini", "gpt-4o"):
                if fallback not in candidates:
                    candidates.append(fallback)
        elif "generativelanguage.googleapis.com" in base:
            for fallback in ("gemini-3.8-flash", "gemini-2.5-flash"):
                if fallback not in candidates:
                    candidates.append(fallback)
        return candidates

    def _extract_json_payload(self, content: str) -> Dict[str, Any]:
        """Robustly parse JSON from LLM responses even if wrapped in markdown blocks."""
        text = (content or "").strip()
        if text.startswith("```"):
            text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
            text = re.sub(r"\n?```$", "", text).strip()
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            match = re.search(r"\{.*\}", text, re.DOTALL)
            if match:
                return json.loads(match.group(0))
            raise

    _RED_LIST_PATTERNS = (
        (re.compile(r"подробност[ьи]\s+уточня[ею]тся", re.IGNORECASE), "Убрать штамп «подробности уточняются»"),
        (re.compile(r"подробностей\s+пока\s+нет", re.IGNORECASE), "Убрать фразу-заглушку «подробностей пока нет»"),
        (re.compile(r"обстоятельств[ао]\s+выясня[ею]тся", re.IGNORECASE), "Убрать штамп «обстоятельства выясняются»"),
        (re.compile(r"информаци[яи]\s+уточня[ею]тся", re.IGNORECASE), "Убрать штамп «информация уточняется»"),
        (re.compile(r"о\s+пострадавших[^.\n]{0,30}не\s+сообща[ею]тся", re.IGNORECASE), "Убрать фразу-заглушку «о пострадавших не сообщается»"),
        (re.compile(r"о\s+затруднении\s+движения\s+не\s+сообща[ею]тся", re.IGNORECASE), "Убрать фразу-заглушку «о затруднении движения не сообщается»"),
        (re.compile(r"дорожно-транспортн\w+\s+происшестви\w+", re.IGNORECASE), "Заменить канцеляризм «дорожно-транспортное происшествие» на «ДТП» или «авария»"),
        (re.compile(r"водителям\s+рекомендуется", re.IGNORECASE), "Убрать шаблонный совет «водителям рекомендуется»"),
        (re.compile(r"безопасн\w+\s+скоростн\w+\s+режим", re.IGNORECASE), "Убрать штамп «безопасный скоростной режим»"),
        (re.compile(r"будьте\s+внимательн\w+\s+на\s+этом\s+участке", re.IGNORECASE), "Убрать дежурную фразу «будьте внимательны на этом участке»"),
        (re.compile(r"бьют\s+тревогу", re.IGNORECASE), "Убрать штамп «бьют тревогу»"),
        (re.compile(r"разыгралась\s+настоящая\s+комедия", re.IGNORECASE), "Убрать штамп «разыгралась настоящая комедия»"),
        (re.compile(r"стал\s+звездой\s+интернета", re.IGNORECASE), "Убрать выдумку/штамп «стал звездой интернета»"),
        (re.compile(r"видео\s+(?:мгновенно\s+)?разлетелось", re.IGNORECASE), "Убрать выдумку «видео разлетелось»"),
        (re.compile(r"просят\s+прекратить\s+этот\s+беспредел", re.IGNORECASE), "Убрать заезженный штамп «просят прекратить этот беспредел»"),
    )

    _POLL_VETO_RE = re.compile(
        r"погиб|смертельн|на\s+смерть|труп|скончал|реб[её]н[оа]к\s+пострад|дети\s+пострад",
        re.IGNORECASE,
    )

    _TOPONYM_BUG_PATTERNS = (
        (re.compile(r"ул\.\s*Версаль|улиц[аеу]\s+Версаль", re.IGNORECASE), "Топонимическая ошибка: «Версаль» — это ТЦ «Версаль» (ул. Академическая), а не улица"),
        (re.compile(r"ул\.\s*Батарейн|улиц[аеу]\s+Батарейн", re.IGNORECASE), "Топонимическая ошибка: писать «в микрорайоне Батарейная» / «в районе ст. Батарейная», а не «ул. Батарейная»"),
        (re.compile(r"ул\.\s*Кайск[а-я]+\s+Профсоюзн", re.IGNORECASE), "Топонимическая ошибка: это перекрёсток ул. Кайской и Профсоюзной, а не одна улица"),
        (re.compile(r"\bна\s+Иркутск-2\b", re.IGNORECASE), "Ошибка предлога/падежа: писать «в Иркутске-2» или «во Втором Иркутске»"),
    )

    @staticmethod
    def _clean_source_length(raw_text: str) -> int:
        """Compute meaningful source text length without hashtags, @mentions, and URLs."""
        s = re.sub(r"https?://\S+|t\.me/\S+", "", raw_text or "")
        s = re.sub(r"@\w+", "", s)
        s = re.sub(r"#\w+", "", s)
        s = re.sub(r"\s+", " ", s).strip()
        return len(s)

    def _build_editorial_context(
        self,
        raw_text: str,
        *,
        media_summary: Optional[str] = None,
        source_name: Optional[str] = None,
        original_created_at: Optional[datetime.datetime] = None,
        hot_cluster_count: int = 0,
        extra_source_snippets: Optional[List[str]] = None,
    ) -> tuple[str, bool]:
        """Build metadata context (source, media, local timestamps, short-caption flag) for editorial prompts."""
        tz = getattr(self.settings, "tz", datetime.timezone(datetime.timedelta(hours=8)))
        now_local = datetime.datetime.now(tz)
        clean_len = self._clean_source_length(raw_text)
        is_short_caption = clean_len < 110

        lines: List[str] = [
            f"Текущее время публикации (Иркутск): {now_local.strftime('%d.%m.%Y %H:%M')}",
        ]
        if original_created_at is not None:
            orig_dt = original_created_at
            if orig_dt.tzinfo is None:
                orig_dt = orig_dt.replace(tzinfo=datetime.timezone.utc)
            orig_local = orig_dt.astimezone(tz)
            lines.append(f"Время оригинала (Иркутск): {orig_local.strftime('%d.%m.%Y %H:%M')}")
        if source_name:
            lines.append(f"Источник: {source_name}")
        if media_summary:
            lines.append(f"Медиа к посту: {media_summary}")
        lines.append(f"Длина полезного текста исходника: {clean_len} симв.")
        if is_short_caption:
            lines.append(
                "РЕЖИМ КОРОТКОЙ ПОДПИСИ: ДА — не раздувай пост, 1 заголовок + 1–2 коротких предложения строго по фактам (до 260 симв. до хештегов), без блока «Место/Участники/Проезд»."
            )
        if hot_cluster_count >= 2:
            lines.append(
                f"ГЛАВНАЯ ТЕМА ЧАСА: событие подтвердили уже {hot_cluster_count} независимых источника. "
                "Собери одну цельную, точную сводку из проверенных фактов (без штампа «молния!» и без выдумок)."
            )
            snippets = [str(s).strip()[:300] for s in (extra_source_snippets or []) if str(s).strip()]
            for idx, snip in enumerate(snippets[:3], 1):
                lines.append(f"Дополнительное сообщение #{idx}: {snip}")
        return "\n".join(lines), is_short_caption

    _DIRECTION_CONTRADICTION_PAIRS = (
        (
            re.compile(r"\b(?:в\s+сторону\s+центра|в\s+центр|к\s+центру)\b", re.IGNORECASE),
            re.compile(r"\b(?:из\s+центра|от\s+центра)\b", re.IGNORECASE),
            "в центр / из центра",
        ),
        (
            re.compile(r"\b(?:на\s+въезд|при\s+въезде)\b", re.IGNORECASE),
            re.compile(r"\b(?:на\s+выезд|при\s+выезде)\b", re.IGNORECASE),
            "въезд / выезд",
        ),
        (
            re.compile(r"\b(?:в\s+сторону\s+иркутска|в\s+иркутск)\b", re.IGNORECASE),
            re.compile(r"\bиз\s+иркутска\b", re.IGNORECASE),
            "в Иркутск / из Иркутска",
        ),
    )

    _PAST_WEATHER_BUG_RE = re.compile(
        r"зимой\s+был[ао]?\s+[^.\n]{0,30}снег|снег\s+[^.\n]{0,30}зимой\s+был",
        re.IGNORECASE,
    )

    def _audit_draft_post(
        self,
        raw_text: str,
        draft_text: str,
        is_short_caption: bool = False,
    ) -> List[str]:
        """Deterministic editorial linter catching red-list clichés, Irkutsk toponym errors, direction contradictions, and bloat."""
        if not draft_text:
            return []
        plain = re.sub(r"<[^>]+>", "", draft_text)
        raw_lower = (raw_text or "").lower()
        issues: List[str] = []

        for pat, msg in self._RED_LIST_PATTERNS:
            if pat.search(plain):
                issues.append(msg)

        for pat, msg in self._TOPONYM_BUG_PATTERNS:
            if pat.search(plain):
                issues.append(msg)

        # Headline vs body direction contradiction check
        non_empty_lines = [line.strip() for line in plain.splitlines() if line.strip()]
        if len(non_empty_lines) >= 2:
            headline = non_empty_lines[0]
            body = "\n".join(non_empty_lines[1:])
            for pat_a, pat_b, label in self._DIRECTION_CONTRADICTION_PAIRS:
                source_has_both = bool(pat_a.search(raw_lower) and pat_b.search(raw_lower))
                if source_has_both:
                    continue
                head_a, head_b = bool(pat_a.search(headline)), bool(pat_b.search(headline))
                body_a, body_b = bool(pat_a.search(body)), bool(pat_b.search(body))
                if (head_a and body_b) or (head_b and body_a):
                    issues.append(
                        f"Противоречие направления ({label}) между заголовком и текстом поста — сверь строго с исходником и исправь."
                    )

        # Awkward retrospective phrasing for ongoing winter snowfall
        if self._PAST_WEATHER_BUG_RE.search(plain) and not self._PAST_WEATHER_BUG_RE.search(raw_lower):
            issues.append(
                "Неверное время для текущей погоды («зимой был снег») — если речь о текущей обстановке, пиши в настоящем времени."
            )

        # Short-caption bloat check: short source (<90 chars) expanded into >360 chars body
        clean_src_len = self._clean_source_length(raw_text)
        if is_short_caption and clean_src_len < 90:
            body_no_tags = re.sub(r"#\w+", "", plain)
            body_no_tags = re.sub(r"На колёсах\s*\|\s*(?:Подписаться|Чат водителей|Прислать новость).*", "", body_no_tags, flags=re.IGNORECASE | re.DOTALL)
            body_no_tags = re.sub(r"\s+", " ", body_no_tags).strip()
            if len(body_no_tags) > 360:
                issues.append(
                    f"Текст сильно раздут ({len(body_no_tags)} симв. при коротком исходнике {clean_src_len} симв.) — высокий риск выдумки. Сократи до 1 заголовка и 1–2 точных предложений (до 260 симв.)."
                )

        # Deduplicate while preserving order
        return list(dict.fromkeys(issues))

    async def rewrite_post(
        self,
        raw_text: str,
        *,
        media_summary: Optional[str] = None,
        source_name: Optional[str] = None,
        original_created_at: Optional[datetime.datetime] = None,
        hot_cluster_count: int = 0,
        extra_source_snippets: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Two-step editorial pipeline:
        1) Classify, filter spam, and extract verified facts (JSON, temp=0.1).
        2) Write category-specific Telegram HTML post (plain HTML, temp=0.45/0.55).
        3) Deterministic editorial linter with at most 1 targeted repair call.
        """
        if not self.client or not self.api_key or "xxxx" in self.api_key:
            if getattr(self.settings, "STRICT_AI_REWRITE", True):
                logger.error("STRICT AI REWRITE: LLM API key not configured. Rejecting post as requested by user.")
                return {
                    "is_rejected": True,
                    "rejection_reason": "Нейросеть не настроена (отсутствует рабочий API ключ LLM)",
                    "title": None,
                    "cleaned_text": None,
                    "location": None,
                    "vehicles": None,
                    "traffic_status": None,
                    "summary": "",
                    "suggested_poll": None,
                }
            logger.info("LLM API key not configured or is placeholder. Using rule-based fallback rewriter.")
            return self._fallback_rewrite(raw_text)

        editorial_ctx, is_short_heuristic = self._build_editorial_context(
            raw_text,
            media_summary=media_summary,
            source_name=source_name,
            original_created_at=original_created_at,
            hot_cluster_count=hot_cluster_count,
            extra_source_snippets=extra_source_snippets,
        )
        classify_user_prompt = (
            f"КОНТЕКСТ:\n{editorial_ctx}\n\n"
            f"ИСХОДНОЕ СООБЩЕНИЕ:\n{raw_text}"
        )

        # --- Step 1: Classify & extract verified facts (JSON, temperature=0.1) ---
        parsed_data: Optional[Dict[str, Any]] = None
        used_model: Optional[str] = None
        last_exc: Optional[Exception] = None

        async with self._concurrency_semaphore:
            candidate_models = self._get_candidate_models()
            max_retries = max(1, getattr(self.settings, "LLM_MAX_RETRIES", 2))

            for model in candidate_models:
                for attempt in range(max_retries):
                    try:
                        try:
                            response = await self.client.chat.completions.create(
                                model=model,
                                temperature=0.1,
                                response_format={"type": "json_object"},
                                messages=[
                                    {"role": "system", "content": CLASSIFY_POST_SYSTEM_PROMPT},
                                    {"role": "user", "content": classify_user_prompt},
                                ],
                            )
                        except Exception as format_err:
                            if "response_format" in str(format_err).lower() or "400" in str(format_err):
                                response = await self.client.chat.completions.create(
                                    model=model,
                                    temperature=0.1,
                                    messages=[
                                        {
                                            "role": "system",
                                            "content": CLASSIFY_POST_SYSTEM_PROMPT
                                            + "\nВАЖНО: Ответ СТРОГО в формате валидного JSON без markdown.",
                                        },
                                        {"role": "user", "content": classify_user_prompt},
                                    ],
                                )
                            else:
                                raise

                        content = (response.choices[0].message.content or "{}").strip()
                        parsed_data = self._extract_json_payload(content)
                        used_model = model
                        break
                    except (openai.RateLimitError, openai.APITimeoutError, openai.APIConnectionError) as net_err:
                        last_exc = net_err
                        if attempt < max_retries - 1:
                            wait_time = 2 ** (attempt + 1)
                            logger.warning(
                                f"LLM API network/quota issue in classify step on {model} (attempt {attempt+1}/{max_retries}): {net_err}. Backoff {wait_time}s..."
                            )
                            await asyncio.sleep(wait_time)
                        else:
                            logger.warning(f"Exhausted retries in classify step for {model}: {net_err}")
                    except json.JSONDecodeError as json_err:
                        last_exc = json_err
                        logger.warning(f"Failed to parse classify JSON from {model}: {json_err}. Trying next candidate...")
                        break
                    except Exception as exc:
                        last_exc = exc
                        logger.warning(f"Model {model} failed in classify step: {exc}. Trying next candidate...")
                        break
                if parsed_data is not None:
                    break

        if parsed_data is None:
            logger.error(f"All LLM candidate models failed in classify step: {last_exc}.")
            if getattr(self.settings, "STRICT_AI_REWRITE", True):
                logger.error("STRICT AI REWRITE: Neural network call failed. Suppressing template fallback to ensure only neural rewrites.")
                return {
                    "is_rejected": True,
                    "rejection_reason": f"Сбой нейросети: {last_exc}",
                    "title": None,
                    "cleaned_text": None,
                    "location": None,
                    "vehicles": None,
                    "traffic_status": None,
                    "summary": "",
                    "suggested_poll": None,
                }
            return self._fallback_rewrite(raw_text)

        is_ad = bool(parsed_data.get("is_ad_or_spam", False))
        is_relevant = bool(parsed_data.get("is_relevant", True))
        rejection_reason = parsed_data.get("rejection_reason")

        if is_ad or not is_relevant:
            reason = rejection_reason or "Отклонено AI (реклама, спам или не относится к дорожной тематике)"
            logger.info(f"AI Filter rejected message: {reason}")
            return {
                "is_rejected": True,
                "rejection_reason": reason,
                "title": None,
                "cleaned_text": None,
                "location": parsed_data.get("location"),
                "vehicles": parsed_data.get("vehicles"),
                "traffic_status": parsed_data.get("traffic_status"),
                "summary": parsed_data.get("summary", ""),
                "suggested_poll": None,
            }

        news_category = str(parsed_data.get("news_category") or "regional_incident").strip()
        if news_category not in CATEGORY_WRITER_PROMPTS:
            news_category = "regional_incident"

        is_short_caption = bool(is_short_heuristic or parsed_data.get("is_short_caption"))
        facts_list = parsed_data.get("facts")
        if isinstance(facts_list, list):
            facts_text = "\n".join(f"- {str(f).strip()}" for f in facts_list if str(f).strip())
        else:
            facts_text = ""

        # --- Step 2: Category-specific editorial writer (plain HTML, dynamic temperature) ---
        writer_system_prompt = CATEGORY_WRITER_PROMPTS[news_category]
        writer_temp = 0.55 if news_category in ("road_curiosity", "eyewitness_complaint", "car_release") else 0.45
        writer_user_parts = [
            f"КОНТЕКСТ:\n{editorial_ctx}",
            f"ИСХОДНОЕ СООБЩЕНИЕ:\n{raw_text}",
        ]
        if facts_text:
            writer_user_parts.append(f"ПРОВЕРЕННЫЕ ФАКТЫ (ИСПОЛЬЗУЙ ТОЛЬКО ИХ):\n{facts_text}")
        if is_short_caption:
            writer_user_parts.append(
                "НАПОМИНАНИЕ: Это короткая подпись. Напиши компактно: заголовок в <b>...</b> + 1–2 точных предложения + 1–2 хештега."
            )
        writer_user_prompt = "\n\n".join(writer_user_parts)

        draft_post = await self._chat_completion_with_retry(
            messages=[
                {"role": "system", "content": writer_system_prompt},
                {"role": "user", "content": writer_user_prompt},
            ],
            temperature=writer_temp,
            max_tokens=1200,
        )

        # If model accidentally wrapped HTML in JSON, unwrap it safely
        if draft_post and draft_post.strip().startswith("{") and "}" in draft_post:
            try:
                maybe_json = self._extract_json_payload(draft_post)
                draft_post = str(maybe_json.get("formatted_post") or maybe_json.get("summary") or draft_post)
            except Exception as exc:
                logger.debug(f"JSON unwrap skipped for draft post: {exc}")

        # --- Step 3: Deterministic editorial linter + max 1 targeted repair ---
        if draft_post:
            issues = self._audit_draft_post(raw_text, draft_post, is_short_caption=is_short_caption)
            if issues:
                logger.info(f"Editorial linter flagged {len(issues)} issue(s): {issues}. Running 1-shot repair.")
                issues_str = "\n".join(f"- {iss}" for iss in issues)
                repair_prompt = EDITORIAL_REPAIR_USER_PROMPT_TEMPLATE.format(
                    issues=issues_str,
                    raw_text=raw_text,
                    draft_text=draft_post,
                )
                repaired = await self._chat_completion_with_retry(
                    messages=[
                        {"role": "system", "content": writer_system_prompt},
                        {"role": "user", "content": repair_prompt},
                    ],
                    temperature=0.25,
                    max_tokens=1200,
                )
                if repaired and len(repaired.strip()) > 20:
                    draft_post = repaired.strip()

        formatted_post = (draft_post or "").strip() or parsed_data.get("formatted_post")
        if not formatted_post:
            formatted_post = self._build_post_from_parts(parsed_data)

        formatted_post = to_telegram_html(formatted_post)
        channel_link = getattr(self.settings, "CHANNEL_LINK", None)
        formatted_post = append_channel_footer(formatted_post, channel_link=channel_link)

        title = str(parsed_data.get("title") or parsed_data.get("title_hint") or "").strip()
        if formatted_post:
            first_line = formatted_post.strip().split("\n")[0].strip()
            clean_line = re.sub(r"<[^>]+>", "", first_line).strip()
            if clean_line:
                title = clean_line
        title = strip_asterisks(title)
        if not title:
            title = "🚗 Дорожная обстановка в Иркутске"

        logger.info(
            f"Successfully rewritten post using model: {used_model} (two-step, category={news_category}, short={is_short_caption})"
        )
        poll_data = parsed_data.get("suggested_poll")
        valid_poll = poll_data if isinstance(poll_data, dict) and "question" in poll_data else None
        summary_val = parsed_data.get("summary") or (facts_text[:250] if facts_text else "")

        raw_poll_worthy = bool(parsed_data.get("poll_worthy", False))
        poll_question = str(parsed_data.get("poll_question") or "").strip()[:140]
        raw_opts = parsed_data.get("poll_options")
        clean_opts: List[str] = []
        if isinstance(raw_opts, list):
            clean_opts = [str(o).strip()[:100] for o in raw_opts if str(o).strip()][:4]

        # Deterministic safety veto: never attach auto-polls to tragedies/fatalities
        combined_check = f"{raw_text} {formatted_post}"
        has_tragedy = bool(self._POLL_VETO_RE.search(combined_check))
        poll_worthy = (
            raw_poll_worthy
            and not has_tragedy
            and bool(poll_question)
            and 3 <= len(clean_opts) <= 4
        )
        if not poll_worthy:
            poll_question = ""
            clean_opts = []

        return {
            "is_rejected": False,
            "rejection_reason": None,
            "title": title,
            "cleaned_text": formatted_post,
            "location": parsed_data.get("location") or "Иркутск",
            "vehicles": parsed_data.get("vehicles") or None,
            "traffic_status": parsed_data.get("traffic_status") or None,
            "summary": summary_val,
            "suggested_poll": valid_poll,
            "news_category": news_category,
            "poll_worthy": poll_worthy,
            "poll_question": poll_question or None,
            "poll_options": clean_opts or None,
        }

    async def generate_alternative_title(self, text: str, current_title: Optional[str] = None) -> str:
        """Generate a punchy alternative headline with emoji."""
        if not text:
            return "🚗 Дорожная обстановка в Иркутске"

        prompt = ALTERNATIVE_TITLE_PROMPT_TEMPLATE.format(text=text)
        if self.client and self.api_key and "xxxx" not in self.api_key:
            async with self._concurrency_semaphore:
                max_retries = max(1, getattr(self.settings, "LLM_MAX_RETRIES", 2))
                for model in self._get_candidate_models():
                    for attempt in range(max_retries):
                        try:
                            resp = await self.client.chat.completions.create(
                                model=model,
                                temperature=0.7,
                                max_tokens=100,
                                messages=[{"role": "user", "content": prompt}],
                            )
                            title = (resp.choices[0].message.content or "").strip()
                            clean_title = strip_asterisks(title).replace('"', "").strip()
                            clean_title = re.sub(r"<[^>]+>", "", clean_title).strip()
                            if clean_title and clean_title.lower() != (current_title or "").strip().lower():
                                return clean_title
                            break
                        except (openai.RateLimitError, openai.APITimeoutError, openai.APIConnectionError) as net_err:
                            if attempt < max_retries - 1:
                                await asyncio.sleep(2 ** (attempt + 1))
                            else:
                                logger.warning(f"Failed to generate title via {model}: {net_err}")
                        except Exception as e:
                            logger.warning(f"Error generating alternative title via {model}: {e}")
                            break

        return self._fallback_alternative_title(text, current_title)

    async def rewrite_post_content(self, text: str) -> str:
        """Rewrite the post using alternative journalistic wording while preserving facts, structure, and word count."""
        if not text:
            return ""

        word_count = len(text.split())
        # Allocate plenty of tokens: Russian Cyrillic BPE + emojis + HTML tags take 2-4 tokens per word.
        # Use generous ceiling so text is NEVER truncated mid-sentence.
        max_output_tokens = max(2048, int(word_count * 5))
        prompt = REWRITE_POST_PROMPT_TEMPLATE.format(text=text)

        if self.client and self.api_key and "xxxx" not in self.api_key:
            async with self._concurrency_semaphore:
                max_retries = max(1, getattr(self.settings, "LLM_MAX_RETRIES", 2))
                for model in self._get_candidate_models():
                    for attempt in range(max_retries):
                        try:
                            resp = await self.client.chat.completions.create(
                                model=model,
                                temperature=0.4,
                                max_tokens=max_output_tokens,
                                messages=[
                                    # Dedicated text-only system prompt (no JSON formatting instructions)
                                    {"role": "system", "content": REWRITE_SYSTEM_PROMPT},
                                    {"role": "user", "content": prompt},
                                ],
                            )
                            choice = resp.choices[0]
                            content = (choice.message.content or "").strip()

                            # If model output was cut off due to token limits, don't return broken text
                            if getattr(choice, "finish_reason", None) == "length":
                                logger.warning(
                                    f"Rewrite output on {model} was truncated by max_tokens ({max_output_tokens})! Retrying..."
                                )
                                max_output_tokens = min(4096, max_output_tokens + 1024)
                                if attempt < max_retries - 1:
                                    continue

                            # If model mistakenly returned JSON, extract the formatted_post or summary field
                            if (content.startswith("{") or "formatted_post" in content) and "}" in content:
                                try:
                                    parsed = self._extract_json_payload(content)
                                    content = parsed.get("formatted_post") or parsed.get("summary") or content
                                except Exception:
                                    pass

                            if content and len(content) > 30:
                                formatted = to_telegram_html(content)
                                if formatted:
                                    channel_link = getattr(self.settings, "CHANNEL_LINK", None)
                                    return append_channel_footer(formatted, channel_link=channel_link)
                            break
                        except (openai.RateLimitError, openai.APITimeoutError, openai.APIConnectionError) as net_err:
                            if attempt < max_retries - 1:
                                wait_time = 2 ** (attempt + 1)
                                logger.warning(
                                    f"Rate limit / timeout during rewrite on {model}: {net_err}. Retrying in {wait_time}s..."
                                )
                                await asyncio.sleep(wait_time)
                            else:
                                logger.warning(f"Failed to rewrite post content via {model}: {net_err}")
                        except Exception as e:
                            logger.warning(f"Error rewriting post content via {model}: {e}")
                            break

        return self._fallback_rewrite_text(text)

    def _fallback_rewrite_text(self, text: str) -> str:
        """Rule-based fallback rewriter that refreshes formatting while preserving full word count."""
        if not text:
            return ""
        clean = strip_asterisks(text)
        formatted = to_telegram_html(clean) or clean
        channel_link = getattr(self.settings, "CHANNEL_LINK", None)
        return append_channel_footer(formatted, channel_link=channel_link)

    async def shorten_post(self, text: str) -> str:
        """Alias for rewrite_post_content for backward compatibility."""
        return await self.rewrite_post_content(text)


    def _fallback_alternative_title(self, text: str, current_title: Optional[str] = None) -> str:
        """Generate dynamic contextual alternative titles based on text content."""
        clean = re.sub(r"<[^>]+>", "", text or "")

        vehicles = []
        veh_patterns = [
            r"(?:автомобил[ьяеий]|грузовик[а-я]*|большегруз[а-я]*|фура|тягач|КамАЗ[а-я]*|самосвал)",
            r"(?:электросамокат[а-я]*|самокат[а-я]*|мотоцикл[а-я]*|мопед|байк)",
            r"(?:маршрутк[а-я]*|автобус[а-я]*|трамва[я-я]*|троллейбус[а-я]*)",
            r"(?:легковушк[а-я]*|иномарк[а-я]*|седан|кроссовер|джип|хэтчбек)",
            r"(?:Toyota|Honda|Nissan|Hyundai|Kia|Lada|ВАЗ|BMW|Mercedes|Mazda|Subaru|Lexus)[A-Za-z0-9\-]*",
        ]
        for pat in veh_patterns:
            m = re.findall(pat, clean, re.IGNORECASE)
            if m:
                vehicles.extend(m[:2])

        loc_match = re.search(
            r"(?:ул\.\s*[А-Яа-я\-]+(?:\s*,\s*\d+[А-Яа-я]?)?|[А-Яа-я\-]+(?:ском|цком)\s+округе|Ново-Ленино|Свердловск[а-я]*|Октябрьск[а-я]*|Правобережн[а-я]*|плотин[а-е]\s+ГЭС|Байкальск[а-я]*|Трактов[а-я]*|Лермонтов[а-я]*)",
            clean,
            re.IGNORECASE,
        )
        loc = loc_match.group(0).strip() if loc_match else "Иркутске"

        action = "ДТП"
        if re.search(r"опрокинул[сяасьо]+|перевернул[сяасьо]+", clean, re.IGNORECASE):
            action = "опрокидывание"
        elif re.search(r"лобов[оеых]+|в лоб", clean, re.IGNORECASE):
            action = "лобовое столкновение"
        elif re.search(r"сбит[а-я]*|наезд на пешехода", clean, re.IGNORECASE):
            action = "наезд на пешехода"
        elif re.search(r"горит|пожар|возгорание", clean, re.IGNORECASE):
            action = "возгорание авто"
        elif re.search(r"ищ[ем|ут]+|виновник|скрылся|съехал", clean, re.IGNORECASE):
            action = "поиск виновника"

        veh_str = " и ".join(dict.fromkeys(vehicles[:2])) if vehicles else "автомобилей"
        candidates = [
            f"🚨 {action.capitalize()}: {veh_str} ({loc})",
            f"💥 Жесткая авария: {veh_str} в {loc}",
            f"⚠️ Внимание: {action} с участием {veh_str}",
            f"🚗 Обстановка на дорогах: инцидент ({loc})",
            f"📍 {loc}: подробности серьезного ДТП",
        ]

        clean_curr = re.sub(r"^[🚨💥⚠️🚗📍⚡️\s]+", "", current_title or "").strip().lower()
        match_idx = -1
        for idx, c in enumerate(candidates):
            clean_c = re.sub(r"^[🚨💥⚠️🚗📍⚡️\s]+", "", c).strip().lower()
            if clean_c == clean_curr:
                match_idx = idx
                break

        next_idx = (match_idx + 1) % len(candidates)
        return candidates[next_idx]

    async def verify_and_clean_digest(self, draft_text: str, facts_context: str) -> str:
        """Rigorous Fact-Checker / Critic pass.

        Detects and purges hallucinations, verifies claims strictly against facts_context,
        and ensures compliance with HTML tags and formatting.
        """
        if not draft_text or not self.client or not self.api_key or "xxxx" in self.api_key:
            return to_telegram_html(strip_asterisks(draft_text)) or draft_text

        prompt = (
            f"ПРОВЕРЕННЫЕ ИСХОДНЫЕ ФАКТЫ ЗА 24 ЧАСА:\n{facts_context}\n\n"
            f"ЧЕРНОВИК УТРЕННЕГО ДАЙДЖЕСТА ДЛЯ ПРОВЕРКИ:\n{draft_text}"
        )

        async with self._concurrency_semaphore:
            max_retries = max(1, getattr(self.settings, "LLM_MAX_RETRIES", 2))
            for model in self._get_candidate_models():
                for attempt in range(max_retries):
                    try:
                        try:
                            resp = await self.client.chat.completions.create(
                                model=model,
                                temperature=0.1,  # Low temperature for strict factual auditing
                                max_tokens=2000,
                                response_format={"type": "json_object"},
                                messages=[
                                    {"role": "system", "content": FACT_CHECK_SYSTEM_PROMPT},
                                    {"role": "user", "content": prompt},
                                ],
                            )
                        except Exception as format_err:
                            if "response_format" in str(format_err).lower() or "400" in str(format_err):
                                resp = await self.client.chat.completions.create(
                                    model=model,
                                    temperature=0.1,
                                    max_tokens=2000,
                                    messages=[
                                        {"role": "system", "content": FACT_CHECK_SYSTEM_PROMPT + "\nВАЖНО: Ответ СТРОГО в формате валидного JSON."},
                                        {"role": "user", "content": prompt},
                                    ],
                                )
                            else:
                                raise

                        content = (resp.choices[0].message.content or "{}").strip()
                        parsed = self._extract_json_payload(content)
                        has_hallucinations = bool(parsed.get("has_hallucinations", False))
                        verified_text = parsed.get("verified_text")

                        if has_hallucinations:
                            hallucinations = parsed.get("detected_hallucinations") or []
                            logger.warning(
                                f"Fact-checker caught hallucinations in morning digest ({model}): {hallucinations}. "
                                f"Applying purged verified text."
                            )

                        if verified_text and len(verified_text) > 100:
                            cleaned = to_telegram_html(strip_asterisks(verified_text))
                            if cleaned:
                                return cleaned
                        break
                    except Exception as err:
                        logger.warning(f"Fact-checker attempt failed on {model}: {err}")
                        break

        # If LLM verification pass failed, return safe cleaned draft
        return to_telegram_html(strip_asterisks(draft_text)) or draft_text

    async def generate_morning_digest(
        self,
        verified_events: Optional[List[Dict[str, Any]]] = None,
        incidents_summary: str = "",
        traffic_info: Optional[Dict[str, Any]] = None,
        weather_data: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Generate daily morning briefing with rigorous two-step verification.

        Step 1: Grounded draft generation synchronized with live Yandex Traffic & Open-Meteo weather.
        Step 2: Fact-checker critic pass to purge any hallucinations.
        """
        from src.services.morning_card import format_weather_for_prompt

        now = datetime.datetime.now(self.settings.tz)
        date_str = now.strftime("%d.%m.%Y")

        # Format live traffic summary (single source of truth — never invent fake scores!)
        traffic_summary = "данные Яндекс.Пробок временно недоступны"
        if traffic_info:
            lvl = traffic_info.get("level")
            hint = (traffic_info.get("hint") or "").strip()
            if lvl is not None:
                traffic_summary = f"{lvl} из 10 баллов" + (f" ({hint})" if hint else "")
            elif traffic_info.get("summary"):
                traffic_summary = str(traffic_info["summary"])
            elif hint:
                traffic_summary = hint

        weather_summary = format_weather_for_prompt(weather_data)

        # Filter events: KEEP ONLY real local road incidents, traffic restrictions, road works
        # Strict exclusion: completely remove federal car releases, curiosities, foreign auto news
        events_list = verified_events or []
        road_events: List[Dict[str, Any]] = []

        for ev in events_list:
            cat = str(ev.get("category", "")).lower()
            src_str = str(ev.get("source_name", "")).lower()
            if cat in ("car_release", "federal_auto_news", "road_curiosity", "ad") or "tachki" in src_str:
                continue
            road_events.append(ev)

        # Build structured verified facts context
        facts_lines: List[str] = []
        if road_events:
            for idx, ev in enumerate(road_events[:10], start=1):
                t = ev.get("title", "").strip()
                s = ev.get("source_name", "Открытый источник").strip()
                sum_text = ev.get("summary", "").strip()
                cat = ev.get("category", "новость")
                facts_lines.append(f"[{idx}] Источник: {s} | Категория: {cat} | Заголовок: {t}")
                if sum_text and sum_text != t:
                    facts_lines.append(f"    Суть: {sum_text[:200]}")
        elif incidents_summary:
            facts_lines.append(f"Оперативные дорожные факты:\n{incidents_summary}")
        else:
            facts_lines.append("За прошедшие сутки крупных происшествий, ДТП и перекрытий в базе не зафиксировано.")

        facts_context = (
            f"Оценка дорожных сервисов (Яндекс.Пробки): {traffic_summary}\n"
            f"Актуальный прогноз погоды (Open-Meteo): {weather_summary}\n\n"
            + "\n".join(facts_lines)
        )

        # If no LLM configured, use deterministic factual generator
        if not self.client or not self.api_key or "xxxx" in self.api_key:
            return get_safe_factual_morning_digest(
                date_str=date_str,
                incidents=road_events,
                traffic_summary=traffic_summary,
            )

        # Step 1: Generate draft via DeepSeek / LLM
        recent_incidents_text = (
            "\n".join(facts_lines)
            if facts_lines
            else "За прошедшие сутки крупных происшествий, ДТП и перекрытий в базе не зафиксировано."
        )
        prompt = MORNING_DIGEST_USER_PROMPT_TEMPLATE.format(
            date_str=date_str,
            traffic_summary=traffic_summary,
            weather_summary=weather_summary,
            recent_incidents=recent_incidents_text,
        )
        system_prompt = MORNING_DIGEST_SYSTEM_PROMPT.format(date_str=date_str)

        draft_content: Optional[str] = None
        async with self._concurrency_semaphore:
            for model in self._get_candidate_models():
                try:
                    resp = await self.client.chat.completions.create(
                        model=model,
                        temperature=0.2,  # Low temperature for strict factual adherence
                        max_tokens=1500,
                        messages=[
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": prompt},
                        ],
                    )
                    draft_content = (resp.choices[0].message.content or "").strip()
                    if draft_content and len(draft_content) > 100:
                        break
                except Exception as draft_err:
                    logger.warning(f"Failed to generate morning digest draft with {model}: {draft_err}")

        if not draft_content:
            logger.warning("All LLM attempts for morning digest draft failed. Using safe factual fallback.")
            return get_safe_factual_morning_digest(
                date_str=date_str,
                incidents=road_events,
                traffic_summary=traffic_summary,
            )

        # Step 2: Strict Fact-Checking verification pass
        logger.info("Executing Fact-Checker verification pass on morning digest draft...")
        verified_digest = await self.verify_and_clean_digest(
            draft_text=draft_content,
            facts_context=facts_context,
        )

        return verified_digest or get_safe_factual_morning_digest(
            date_str=date_str,
            incidents=road_events,
            traffic_summary=traffic_summary,
        )

    async def _chat_completion_with_retry(
        self,
        messages: List[Dict[str, str]],
        temperature: float,
        max_tokens: Optional[int] = None,
        response_format: Optional[Dict[str, str]] = None,
    ) -> Optional[str]:
        """Execute chat completion with concurrency semaphore, candidate model fallback, and retry backoff."""
        if not self.client or not self.api_key or "xxxx" in self.api_key:
            return None

        max_retries = max(1, getattr(self.settings, "LLM_MAX_RETRIES", 2))
        async with self._concurrency_semaphore:
            for model in self._get_candidate_models():
                for attempt in range(max_retries):
                    try:
                        kwargs: Dict[str, Any] = {
                            "model": model,
                            "temperature": temperature,
                            "messages": messages,
                        }
                        if max_tokens is not None:
                            kwargs["max_tokens"] = max_tokens
                        if response_format is not None:
                            kwargs["response_format"] = response_format

                        try:
                            resp = await self.client.chat.completions.create(**kwargs)
                        except Exception as fmt_err:
                            if response_format is not None and (
                                "response_format" in str(fmt_err).lower() or "400" in str(fmt_err)
                            ):
                                kwargs.pop("response_format", None)
                                resp = await self.client.chat.completions.create(**kwargs)
                            else:
                                raise

                        content = (resp.choices[0].message.content or "").strip()
                        if content:
                            return content
                        break
                    except (openai.RateLimitError, openai.APITimeoutError, openai.APIConnectionError) as net_err:
                        if attempt < max_retries - 1:
                            wait_time = 2 ** (attempt + 1)
                            logger.warning(
                                f"LLM transient error on {model} (attempt {attempt + 1}/{max_retries}): {net_err}. Backoff {wait_time}s..."
                            )
                            await asyncio.sleep(wait_time)
                        else:
                            logger.warning(f"Exhausted retries for {model}: {net_err}")
                    except Exception as exc:
                        logger.warning(f"LLM completion failed on {model}: {exc}")
                        break
        return None

    async def generate_evening_traffic(
        self,
        incidents_summary: str = "",
        traffic_info: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Generate an evening rush hour traffic briefing (17:40 local time)."""
        now = datetime.datetime.now(self.settings.tz)
        date_str = now.strftime("%d.%m.%Y")

        traffic_summary = "данные Яндекс.Пробок временно недоступны"
        if traffic_info:
            lvl = traffic_info.get("level")
            hint = (traffic_info.get("hint") or "").strip()
            if lvl is not None:
                traffic_summary = f"{lvl} из 10 баллов" + (f" ({hint})" if hint else "")
            elif traffic_info.get("summary"):
                traffic_summary = str(traffic_info["summary"])
            elif hint:
                traffic_summary = hint

        recent_incidents_text = (
            incidents_summary.strip()
            if (incidents_summary or "").strip()
            else "За последние часы крупных аварий, перекрытий и сообщений о заторах в базе не зафиксировано."
        )
        prompt = EVENING_TRAFFIC_PROMPT_TEMPLATE.format(
            date_str=date_str,
            traffic_summary=traffic_summary,
            recent_incidents=recent_incidents_text,
        )
        content = await self._chat_completion_with_retry(
            messages=[{"role": "user", "content": prompt}],
            temperature=0.25,
            max_tokens=1500,
        )
        return to_telegram_html(content) if content else get_default_evening_traffic_text(date_str, traffic_summary=traffic_summary)

    async def generate_midday_traffic(
        self,
        incidents_summary: str = "",
        traffic_info: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Generate a midday lunch traffic briefing (12:30–13:30 local time)."""
        now = datetime.datetime.now(self.settings.tz)
        date_str = now.strftime("%d.%m.%Y")

        traffic_summary = "данные Яндекс.Пробок временно недоступны"
        if traffic_info:
            lvl = traffic_info.get("level")
            hint = (traffic_info.get("hint") or "").strip()
            if lvl is not None:
                traffic_summary = f"{lvl} из 10 баллов" + (f" ({hint})" if hint else "")
            elif traffic_info.get("summary"):
                traffic_summary = str(traffic_info["summary"])
            elif hint:
                traffic_summary = hint

        recent_incidents_text = (
            incidents_summary.strip()
            if (incidents_summary or "").strip()
            else "За последние часы крупных аварий, перекрытий и сообщений о заторах в базе не зафиксировано."
        )
        prompt = MIDDAY_TRAFFIC_PROMPT_TEMPLATE.format(
            date_str=date_str,
            traffic_summary=traffic_summary,
            recent_incidents=recent_incidents_text,
        )
        content = await self._chat_completion_with_retry(
            messages=[{"role": "user", "content": prompt}],
            temperature=0.25,
            max_tokens=1500,
        )
        return to_telegram_html(content) if content else get_default_midday_traffic_text(date_str, traffic_summary=traffic_summary)

    async def generate_evening_digest(self, events_summary: str = "") -> str:
        """Generate a cohesive daily evening traffic retrospective for Irkutsk (21:00 local time)."""
        now = datetime.datetime.now(self.settings.tz)
        date_str = now.strftime("%d.%m.%Y")
        recent_incidents_text = (
            events_summary.strip()
            if (events_summary or "").strip()
            else "Проверенных дорожных сводок за день в переданном контексте нет."
        )
        prompt = EVENING_DIGEST_PROMPT_TEMPLATE.format(
            date_str=date_str,
            recent_incidents=recent_incidents_text,
        )

        content = await self._chat_completion_with_retry(
            messages=[{"role": "user", "content": prompt}],
            temperature=0.3,
            max_tokens=2000,
        )
        return to_telegram_html(content) if content else get_default_evening_digest_text(date_str)

    async def generate_fuel_digest(self, fuel_context: str = "") -> str:
        """Generate the weekly 'Топливная неделя' fuel price review."""
        now = datetime.datetime.now(self.settings.tz)
        date_str = now.strftime("%d.%m.%Y")
        channel_link = (getattr(self.settings, "CHANNEL_LINK", "") or "").strip()

        f_context = (
            f"Оперативные данные по региональным АЗС и рынку:\n{fuel_context}\n\n"
            if fuel_context
            else "Розничные цены на АЗС Иркутской области (Роснефть, КрайсНефть, БРК, ОМНИ).\n\n"
        )
        prompt = FUEL_WEEK_PROMPT_TEMPLATE.format(date_str=date_str, fuel_context=f_context)

        content = await self._chat_completion_with_retry(
            messages=[{"role": "user", "content": prompt}],
            temperature=0.4,
            max_tokens=2500,
        )
        final_text = to_telegram_html(content) if content else get_default_fuel_digest_text(date_str)
        return append_channel_footer(final_text, channel_link=channel_link)

    async def generate_weekly_digest(self, weekly_context: str = "") -> str:
        """Generate the big Sunday weekly digest of top automotive & road news."""
        now = datetime.datetime.now(self.settings.tz)
        date_str = now.strftime("%d.%m.%Y")

        w_context = (
            f"Сводка ключевых тем и событий за прошедшую неделю:\n{weekly_context}\n\n"
            if weekly_context
            else "Главные дорожные инциденты, решения властей, ремонты дорог и федеральные новости недели.\n\n"
        )
        prompt = WEEKLY_DIGEST_PROMPT_TEMPLATE.format(date_str=date_str, weekly_context=w_context)

        content = await self._chat_completion_with_retry(
            messages=[{"role": "user", "content": prompt}],
            temperature=0.4,
            max_tokens=3000,
        )
        return to_telegram_html(content) if content else get_default_weekly_digest_text(date_str)

    async def summarize_chat_highways(
        self,
        reports: List[Tuple[str, str]],
        max_bullets: int = 3,
    ) -> Optional[str]:
        """Summarize factual highway condition reports from the community chat."""
        if not reports:
            return None

        cap = max(1, min(int(max_bullets), 5))
        lines_in = [
            f"[{ts}] {text[:220].replace(chr(10), ' ').strip()}"
            for ts, text in reports[:25]
            if (text or "").strip()
        ]
        if not lines_in:
            return None

        prompt = CHAT_HIGHWAYS_SUMMARY_PROMPT.format(
            reports_text="\n".join(lines_in),
            max_bullets=cap,
        )
        content = await self._chat_completion_with_retry(
            messages=[{"role": "user", "content": prompt}],
            temperature=0.15,
            max_tokens=350,
        )
        if not content:
            return None

        stripped = content.strip()
        if stripped.upper() == "NONE" or stripped.upper().startswith("NONE"):
            return None

        cleaned = to_telegram_html(strip_asterisks(stripped))
        if not cleaned:
            return None

        bullets: List[str] = []
        for raw_line in cleaned.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith(("•", "- ", "— ")):
                normalized = line if line.startswith("•") else f"• {line[2:].strip()}"
                bullets.append(normalized)
            if len(bullets) >= cap:
                break

        return "\n".join(bullets) if bullets else None

    async def generate_poll_for_post(self, text: str, exclude_question: Optional[str] = None) -> Dict[str, Any]:
        """Generate a contextual poll (question + 2-4 options) for a given post."""
        prompt = POLL_GENERATION_PROMPT.format(text=text[:1500])
        if exclude_question:
            prompt += f"\n\nВАЖНО: Придумай ДРУГОЙ вопрос, отличающийся от: {exclude_question}"

        content = await self._chat_completion_with_retry(
            messages=[{"role": "user", "content": prompt}],
            temperature=0.6,
            response_format={"type": "json_object"},
        )
        if content:
            try:
                data = self._extract_json_payload(content)
                q = str(data.get("question", "")).strip()
                opts = [str(o).strip() for o in data.get("options", []) if str(o).strip()]
                if q and len(opts) >= 2:
                    return {"question": q, "options": opts[:4]}
            except Exception as e:
                logger.warning(f"Failed to parse generated poll JSON: {e}. Using contextual fallback.")

        return self._get_contextual_fallback_poll(text, exclude_question)

    def _get_contextual_fallback_poll(self, text: str, exclude_question: Optional[str] = None) -> Dict[str, Any]:
        """Contextual rule-based poll suggestions based on post topic."""
        lower = (text or "").lower()
        if any(w in lower for w in ["дтп", "авари", "столкнул", "перевернул", "сбил"]):
            candidates = [
                {
                    "question": "📊 Кто, по вашему мнению, виноват в данном ДТП?",
                    "options": ["Водитель первого авто", "Водитель второго авто", "Дорожные условия / гололёд", "Обоюдная вина"],
                },
                {
                    "question": "🚗 Что чаще всего приводит к таким авариям в городе?",
                    "options": ["Превышение скорости", "Невнимательность / телефон", "Несоблюдение дистанции", "Состояние дорожного покрытия"],
                },
            ]
        elif any(w in lower for w in ["пробк", "затор", "мост", "тягун", "трафик", "час пик"]):
            candidates = [
                {
                    "question": "🚦 Как сейчас дорожная обстановка на вашем маршруте?",
                    "options": ["Еду свободно, без задержек", "Плотный рабочий трафик", "Глухая пробка, стоим", "Объехал проблемный участок"],
                },
                {
                    "question": "🚗 Какой мост в Иркутске сейчас наиболее загружен?",
                    "options": ["Академический мост", "Глазковский мост", "Иннокентьевский мост", "Плотина ГЭС"],
                },
            ]
        elif any(w in lower for w in ["снег", "гололед", "уборк", "наледь", "пгм", "грейдер", "сугроб"]):
            candidates = [
                {
                    "question": "❄️ Как оцениваете состояние дорог и уборку снега сегодня?",
                    "options": ["Дороги почищены и посыпаны", "Снежная каша и колея", "Сплошной каток, очень скользко", "Спецтехнику не видел"],
                },
                {
                    "question": "⚠️ На каких участках в городе сейчас опаснее всего?",
                    "options": ["На спусках и подъемах", "На мостах и путепроводах", "Перед перекрестками и зебрами", "Во дворах и проездах"],
                },
            ]
        elif any(w in lower for w in ["бензин", "топлив", "дизель", "азс"]):
            candidates = [
                {
                    "question": "⛽ На какой сети АЗС вы чаще всего заправляетесь в области?",
                    "options": ["Роснефть", "КрайсНефть", "БРК", "ОМНИ / Другие"],
                },
                {
                    "question": "📈 Как оцениваете динамику цен на автомобильное топливо?",
                    "options": ["Цены растут слишком быстро", "Умеренный рост", "Пока относительно стабильно", "Перешел на газ / экономлю"],
                },
            ]
        elif any(w in lower for w in ["пдд", "штраф", "налог", "утильсбор", "закон", "осаго"]):
            candidates = [
                {
                    "question": "⚖️ Поддерживаете ли вы эти изменения для автомобилистов?",
                    "options": ["Да, это повысит безопасность", "Нет, это лишняя нагрузка на водителей", "Нужно доработать правила", "Затрудняюсь ответить"],
                },
            ]
        else:
            candidates = [
                {
                    "question": "🚗 Насколько актуальна эта дорожная информация для вас?",
                    "options": ["Очень полезна, скорректировал маршрут", "Полезно знать для общей картины", "Мой маршрут не затронут", "Показать результаты"],
                },
            ]

        for cand in candidates:
            if cand["question"] != exclude_question:
                return cand
        return candidates[0]

    def _fallback_rewrite(self, raw_text: str) -> Dict[str, Any]:
        """Clean ads, strictly verify auto topic, and generate a structured fallback if LLM is down."""
        from src.services.content_filter import ContentFilter

        is_clean, reason = ContentFilter.check_is_clean(raw_text, require_auto_topic=True)
        if not is_clean:
            return {
                "is_rejected": True,
                "rejection_reason": reason or "Отклонено эвристическим фильтром (оффтоп/спам)",
                "title": None,
                "cleaned_text": None,
                "location": "Иркутск",
                "vehicles": "Уточняется",
                "traffic_status": "Уточняется",
                "summary": "",
                "suggested_poll": None,
            }

        # Clean external links & mentions
        cleaned = re.sub(r"https?://\S+", "", raw_text)
        cleaned = re.sub(r"t\.me/\S+", "", cleaned)
        cleaned = re.sub(r"@\w+", "", cleaned)
        cleaned = re.sub(r"(подпишись|прислать новость|наш бот|наш канал|реклама).*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()

        if not cleaned or not ContentFilter.is_auto_related(cleaned):
            return {
                "is_rejected": True,
                "rejection_reason": "Не содержит значимой автомобильной или дорожной информации",
                "title": None,
                "cleaned_text": None,
                "location": "Иркутск",
                "vehicles": "Уточняется",
                "traffic_status": "Уточняется",
                "summary": "",
                "suggested_poll": None,
            }

        first_line = cleaned.split("\n")[0][:80].strip()
        first_line = re.sub(r"^[🚗🚨💥⚠️📍🚘👀⚡️\s]+", "", first_line).strip()

        lower_clean = cleaned.lower()
        is_release = any(w in lower_clean for w in ["новинк", "рестайлинг", "старт продаж", "дебют", "премьер", "поколени", "кроссовер", "электромобил", "тест-драйв", "drom"])
        is_curiosity = any(w in lower_clean for w in ["курьез", "смешн", "прикол", "юмор", "нелеп", "водятел", "мастер парковк"])

        if is_release:
            title = f"🚘 {first_line}" if first_line else "🚘 Автоновинка на рынке"
            formatted_post = (
                f"<b>{title}</b>\n\n"
                f"🚘 <b>Автомир / Новинка:</b> {first_line[:50]}\n\n"
                f"{cleaned}\n\n"
                f"#АвтоНовинки #Авторынок #Drom #НаКолёсах"
            )
        elif is_curiosity:
            title = f"👀 {first_line}" if first_line else "👀 Курьезная ситуация на дороге"
            formatted_post = (
                f"<b>{title}</b>\n\n"
                f"{cleaned}\n\n"
                f"#АвтоЮмор #Курьез #НаКолёсах"
            )
        else:
            title = f"🚗 {first_line}" if first_line else "🚗 Дорожная обстановка в Иркутске"
            formatted_post = (
                f"<b>{title}</b>\n\n"
                f"{cleaned}\n\n"
                f"#НаКолёсах38 #ИркутскаяОбласть #Дороги38"
            )

        channel_link = getattr(self.settings, "CHANNEL_LINK", None)
        formatted_post = append_channel_footer(formatted_post, channel_link=channel_link)

        return {
            "is_rejected": False,
            "rejection_reason": None,
            "title": title,
            "cleaned_text": formatted_post,
            "location": "Иркутск" if not is_release else "Россия",
            "vehicles": None,
            "traffic_status": None,
            "summary": cleaned[:200],
            "suggested_poll": None,
        }

    def _build_post_from_parts(self, data: Dict[str, Any]) -> str:
        category = data.get("news_category")
        title = data.get("title", "🚗 Дорожный инцидент")
        location = (data.get("location") or "").strip()
        vehicles = (data.get("vehicles") or "").strip()
        traffic = (data.get("traffic_status") or "").strip()
        summary = (data.get("summary") or "").strip()

        if category == "road_curiosity":
            return (
                f"<b>{title}</b>\n\n"
                f"{summary}\n\n"
                f"#АвтоЮмор #Курьез #НаКолёсах"
            )
        elif category == "eyewitness_complaint":
            return (
                f"<b>{title}</b>\n\n"
                f"{summary}\n\n"
                f"#НародныйКонтроль #НаКолёсах38 #Иркутск"
            )
        elif category == "federal_auto_news":
            return (
                f"<b>{title}</b>\n\n"
                f"{summary}\n\n"
                f"#АвтоНовости #ПДД #Законы #НаКолёсах"
            )
        elif category == "car_release":
            return (
                f"<b>{title}</b>\n\n"
                f"{summary}\n\n"
                f"#АвтоНовинки #Авторынок #Drom #НаКолёсах"
            )

        # regional_incident (ДТП / аварии / перекрытия трасс) - строгая структура
        # Опускаем любые пункты шаблона, по которым нет точных данных или указано 'уточняется' / 'выясняется'
        meta_items = []
        uncertain_keywords = [
            "уточн", "выясн", "неизвестн", "нет данных", "не сообщ",
            "требует обновления", "не указан", "устанавлива"
        ]

        if location and not any(w in location.lower() for w in uncertain_keywords):
            meta_items.append(f"📍 <b>Место:</b> {location}")
        if vehicles and not any(w in vehicles.lower() for w in uncertain_keywords):
            meta_items.append(f"🚗 <b>Участники:</b> {vehicles}")
        if traffic and not any(w in traffic.lower() for w in uncertain_keywords):
            meta_items.append(f"🚦 <b>Проезд:</b> {traffic}")

        meta_block = "\n".join(meta_items)
        if meta_block:
            meta_block = f"\n\n{meta_block}"

        return (
            f"<b>{title}</b>"
            f"{meta_block}\n\n"
            f"{summary}\n\n"
            f"#НаКолёсах38 #ИркутскаяОбласть #Дороги38 #ДТП38"
        )


# Global singleton instance for shared connection pool
_shared_ai_rewriter: Optional[AIRewriterService] = None


def get_ai_rewriter() -> AIRewriterService:
    """Get or initialize singleton AIRewriterService to reuse HTTP session."""
    global _shared_ai_rewriter
    if _shared_ai_rewriter is None:
        _shared_ai_rewriter = AIRewriterService()
    return _shared_ai_rewriter
