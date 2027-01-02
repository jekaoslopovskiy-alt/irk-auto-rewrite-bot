"""MAX Messenger Channel Publishing Service (platform-api.max.ru).

Handles publishing formatted news posts (text, photos, videos, albums, and update replies)
to a target MAX channel via the official MAX Bot API:
1. Two-step media upload pipeline (POST /uploads -> multipart upload -> attachment token).
2. Dedicated MAX channel footer (stripping Telegram links first).
3. Automatic retry with backoff on MAX `attachment.not.ready` transcoding delays,
   HTTP 429 rate limits, HTML markup fallback, and transient network errors.
"""

from __future__ import annotations

import asyncio
import mimetypes
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
from loguru import logger

from src.bot.formatting import (
    MAX_MESSAGE_MAX_LENGTH,
    append_max_channel_footer,
    strip_all_formatting,
    strip_channel_footer,
    to_max_html,
)
from src.config import Settings, get_settings
from src.database.models import MediaType


class MaxPublisherService:
    """Async HTTP client for publishing posts and media to a MAX Messenger channel."""

    # Retry delays (seconds) when MAX backend is still transcoding uploaded media
    _NOT_READY_DELAYS: Tuple[float, ...] = (2.0, 4.0, 6.0, 8.0, 10.0, 12.0)
    # Brief polling delays (seconds) to wait for uploaded video readiness via GET /videos/{token}
    _VIDEO_READY_POLL_DELAYS: Tuple[float, ...] = (1.5, 2.0, 2.5, 3.0)

    def __init__(self, settings: Optional[Settings] = None) -> None:
        self.settings: Settings = settings or get_settings()
        self._client: Optional[httpx.AsyncClient] = None

    @property
    def token(self) -> str:
        return (getattr(self.settings, "MAX_BOT_TOKEN", "") or "").strip()

    @property
    def channel_id(self) -> str:
        return str(getattr(self.settings, "MAX_CHANNEL_ID", "") or "").strip()

    @property
    def base_url(self) -> str:
        raw = (getattr(self.settings, "MAX_API_BASE_URL", "") or "https://platform-api.max.ru").strip()
        return raw.rstrip("/")

    @property
    def is_configured(self) -> bool:
        return bool(self.token and self.channel_id)

    def _auth_headers(self) -> Dict[str, str]:
        return {"Authorization": self.token}

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=15.0, read=60.0, write=120.0, pool=15.0),
                follow_redirects=True,
            )
        return self._client

    async def close(self) -> None:
        """Close underlying httpx AsyncClient cleanly."""
        if self._client is not None and not self._client.is_closed:
            try:
                await self._client.aclose()
                logger.info("MaxPublisherService HTTP client closed.")
            except Exception as exc:
                logger.warning(f"Error closing MaxPublisherService HTTP client: {exc}")
        self._client = None

    async def get_me(self) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Check MAX bot token validity via GET /me."""
        if not self.token:
            return None, "MAX_BOT_TOKEN не задан в .env"
        client = self._get_client()
        try:
            resp = await client.get(f"{self.base_url}/me", headers=self._auth_headers(), timeout=15.0)
            if resp.status_code == 200:
                return resp.json(), None
            return None, f"HTTP {resp.status_code}: {resp.text[:200]}"
        except Exception as exc:
            return None, f"{type(exc).__name__}: {exc}"

    async def get_chat_info(self) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Check MAX channel accessibility via GET /chats/{chat_id}."""
        if not self.is_configured:
            return None, "MAX_BOT_TOKEN или MAX_CHANNEL_ID не заданы"
        client = self._get_client()
        try:
            resp = await client.get(
                f"{self.base_url}/chats/{self.channel_id}",
                headers=self._auth_headers(),
                timeout=15.0,
            )
            if resp.status_code == 200:
                return resp.json(), None
            return None, f"HTTP {resp.status_code}: {resp.text[:200]}"
        except Exception as exc:
            return None, f"{type(exc).__name__}: {exc}"

    @staticmethod
    def _extract_upload_token(resp_data: Any, fallback_token: Optional[str] = None) -> Optional[str]:
        """Extract attachment token from MAX upload responses (supports image photos dict & video token)."""
        if isinstance(resp_data, dict):
            direct = resp_data.get("token")
            if isinstance(direct, str) and direct.strip():
                return direct.strip()

            photos = resp_data.get("photos")
            if isinstance(photos, dict):
                for entry in photos.values():
                    if isinstance(entry, dict):
                        tok = entry.get("token")
                        if isinstance(tok, str) and tok.strip():
                            return tok.strip()

            payload = resp_data.get("payload")
            if isinstance(payload, dict):
                tok = payload.get("token")
                if isinstance(tok, str) and tok.strip():
                    return tok.strip()

        if isinstance(fallback_token, str) and fallback_token.strip():
            return fallback_token.strip()
        return None

    @staticmethod
    def _extract_message_id(resp_data: Any) -> Optional[str]:
        """Extract MAX message mid from POST /messages response."""
        if not isinstance(resp_data, dict):
            return None
        msg = resp_data.get("message")
        if isinstance(msg, dict):
            body = msg.get("body")
            if isinstance(body, dict) and body.get("mid"):
                return str(body["mid"])
            if msg.get("mid"):
                return str(msg["mid"])
        body = resp_data.get("body")
        if isinstance(body, dict) and body.get("mid"):
            return str(body["mid"])
        if resp_data.get("mid"):
            return str(resp_data["mid"])
        return None

    async def upload_media(self, file_path: str, media_type: MediaType) -> Optional[Dict[str, Any]]:
        """Upload a local image or video to MAX and return an attachment payload dict."""
        path = Path(file_path)
        if not path.is_file():
            logger.warning(f"MAX upload skipped: file not found '{file_path}'")
            return None

        upload_type = "video" if media_type == MediaType.VIDEO else "image"
        client = self._get_client()

        # Step 1: Request upload URL (and pre-issued token for video/file)
        try:
            init_resp = await client.post(
                f"{self.base_url}/uploads",
                params={"type": upload_type},
                headers=self._auth_headers(),
                timeout=30.0,
            )
            if init_resp.status_code >= 400:
                logger.error(
                    f"MAX /uploads?type={upload_type} failed (HTTP {init_resp.status_code}): {init_resp.text[:300]}"
                )
                return None
            init_data = init_resp.json()
        except Exception as exc:
            logger.error(f"MAX /uploads init error for {path.name}: {exc}")
            return None

        upload_url = init_data.get("url") if isinstance(init_data, dict) else None
        step1_token = init_data.get("token") if isinstance(init_data, dict) else None
        if not upload_url:
            logger.error(f"MAX /uploads did not return upload url for {path.name}: {init_data}")
            return None

        # Step 2: Upload binary file via multipart/form-data (field 'data') to signed CDN URL.
        # Do NOT pass Bot API Authorization header to external CDN (e.g. okcdn.ru uses ?sig=...).
        try:
            file_bytes = await asyncio.to_thread(path.read_bytes)
            mime_type = mimetypes.guess_type(path.name)[0] or (
                "video/mp4" if upload_type == "video" else "image/jpeg"
            )
            upload_resp = await client.post(
                upload_url,
                files={"data": (path.name, file_bytes, mime_type)},
                timeout=httpx.Timeout(connect=20.0, read=180.0, write=180.0, pool=20.0),
            )
            if upload_resp.status_code >= 400:
                logger.error(
                    f"MAX binary upload failed for {path.name} (HTTP {upload_resp.status_code}): {upload_resp.text[:300]}"
                )
                return None

            raw_body = (upload_resp.text or "").strip()
            if "<retval>0</retval>" in raw_body.lower() or "<error" in raw_body.lower():
                logger.error(f"MAX CDN rejected upload for {path.name}: {raw_body[:300]}")
                return None

            step2_data: Any = None
            try:
                step2_data = upload_resp.json()
            except Exception:
                # For video uploads okcdn.ru normally returns XML `<retval>1</retval>` (not JSON)
                step2_data = None
        except Exception as exc:
            logger.error(f"MAX binary upload error for {path.name}: {exc}")
            return None

        token = self._extract_upload_token(step2_data, fallback_token=step1_token)
        if not token:
            logger.error(f"MAX upload succeeded but no token returned for {path.name} (resp={step2_data})")
            return None

        if upload_type == "video":
            await self._wait_for_video_ready(token=token, filename=path.name)

        return {"type": upload_type, "payload": {"token": token}}

    async def _wait_for_video_ready(self, token: str, filename: str) -> None:
        """Briefly poll GET /videos/{token} so MAX CDN finishes indexing the video before POST /messages."""
        client = self._get_client()
        for delay in self._VIDEO_READY_POLL_DELAYS:
            await asyncio.sleep(delay)
            try:
                resp = await client.get(
                    f"{self.base_url}/videos/{token}",
                    headers=self._auth_headers(),
                    timeout=15.0,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, dict) and (data.get("urls") or data.get("duration") is not None):
                        logger.info(
                            f"MAX video '{filename}' ready (duration={data.get('duration')}ms)"
                        )
                        return
            except Exception as exc:
                logger.debug(f"MAX video readiness check error for '{filename}': {exc}")

    async def send_post(
        self,
        raw_text: str,
        media_specs: Optional[List[Tuple[str, MediaType]]] = None,
        *,
        reply_to_mid: Optional[str] = None,
        include_footer: bool = True,
    ) -> Tuple[Optional[str], Optional[str]]:
        """Publish a post (text + optional images/videos) to the configured MAX channel.

        Returns ``(message_mid, None)`` on success or ``(None, error_description)`` on failure.
        """
        if not self.is_configured:
            return None, "MAX не настроен: заполните MAX_BOT_TOKEN и MAX_CHANNEL_ID в .env"

        if include_footer:
            text_body = append_max_channel_footer(
                raw_text,
                channel_link=getattr(self.settings, "MAX_CHANNEL_LINK", None),
                footer_template=getattr(self.settings, "MAX_POST_FOOTER", None),
            )
        else:
            text_body = strip_channel_footer(raw_text)

        html_text = to_max_html(text_body, max_length=MAX_MESSAGE_MAX_LENGTH - 50)
        plain_text = strip_all_formatting(text_body)[: MAX_MESSAGE_MAX_LENGTH - 50]

        # Upload existing media files (up to 10 attachments)
        attachments: List[Dict[str, Any]] = []
        raw_media = list(media_specs or [])
        valid_media = [(fp, mt) for fp, mt in raw_media if fp and Path(fp).is_file()]
        if raw_media and not valid_media:
            logger.warning(
                f"MAX send_post: {len(raw_media)} media item(s) recorded in DB, but none exist on disk anymore! "
                f"Paths: {[fp for fp, _ in raw_media]}"
            )
        for fp, mt in valid_media[:10]:
            att = await self.upload_media(fp, mt)
            if att:
                attachments.append(att)

        payload: Dict[str, Any] = {
            "text": html_text,
            "format": "html",
        }
        if attachments:
            payload["attachments"] = attachments
        if reply_to_mid:
            payload["link"] = {"type": "reply", "mid": str(reply_to_mid)}

        client = self._get_client()
        not_ready_attempt = 0
        plain_fallback_used = False
        last_error = "Неизвестная ошибка MAX API"

        for attempt in range(1, 8):
            try:
                resp = await client.post(
                    f"{self.base_url}/messages",
                    params={"chat_id": self.channel_id},
                    headers={**self._auth_headers(), "Content-Type": "application/json"},
                    json=payload,
                    timeout=30.0,
                )

                if 200 <= resp.status_code < 300:
                    data = resp.json()
                    mid = self._extract_message_id(data) or "sent"
                    logger.info(
                        f"Published post to MAX channel {self.channel_id} (mid={mid}, attachments={len(attachments)})"
                    )
                    return mid, None

                body_text = resp.text[:400]
                body_lower = body_text.lower()
                last_error = f"HTTP {resp.status_code}: {body_text}"

                # MAX backend still processing uploaded video/image -> wait and retry
                if (
                    "attachment.not.ready" in body_lower
                    or "not.processed" in body_lower
                    or "file.not.ready" in body_lower
                ) and not_ready_attempt < len(self._NOT_READY_DELAYS):
                    delay = self._NOT_READY_DELAYS[not_ready_attempt]
                    not_ready_attempt += 1
                    logger.warning(
                        f"MAX attachment not ready yet (attempt {not_ready_attempt}); retrying in {delay}s..."
                    )
                    await asyncio.sleep(delay)
                    continue

                # HTML markup rejected -> fall back to clean plain text once
                if resp.status_code == 400 and not plain_fallback_used and any(
                    k in body_lower for k in ("format", "markup", "html", "tag")
                ):
                    plain_fallback_used = True
                    logger.warning(f"MAX HTML format rejected ({body_text}). Retrying as plain text...")
                    payload["text"] = plain_text
                    payload.pop("format", None)
                    continue

                # Rate limit
                if resp.status_code == 429:
                    retry_after = float(resp.headers.get("Retry-After", 2 * attempt))
                    logger.warning(f"MAX API rate limit (429); sleeping {retry_after}s...")
                    await asyncio.sleep(min(retry_after, 30.0))
                    continue

                # Transient 5xx
                if resp.status_code >= 500 and attempt < 4:
                    await asyncio.sleep(2.0 * attempt)
                    continue

                logger.error(f"MAX /messages failed ({last_error})")
                return None, last_error

            except (httpx.TimeoutException, httpx.TransportError) as net_err:
                last_error = f"{type(net_err).__name__}: {net_err}"
                logger.warning(f"MAX network error on attempt {attempt}: {last_error}")
                if attempt < 4:
                    await asyncio.sleep(2.0 * attempt)
                    continue
                return None, last_error
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                logger.error(f"Unexpected MAX publish error: {last_error}")
                return None, last_error

        return None, last_error

    async def send_update_reply(
        self,
        update_text: str,
        reply_to_mid: Optional[str] = None,
    ) -> Tuple[Optional[str], Optional[str]]:
        """Send an update/follow-up message to MAX, replying to the original MAX post if known."""
        reply_body = (
            f"⚡️ <b>ОБНОВЛЕНИЕ К ПОСТУ ВЫШЕ</b>\n\n"
            f"{update_text}\n\n"
            f"#ДТП_Иркутск #Уточнение"
        )
        return await self.send_post(
            raw_text=reply_body,
            media_specs=None,
            reply_to_mid=reply_to_mid,
            include_footer=False,
        )


_shared_max_publisher: Optional[MaxPublisherService] = None


def get_max_publisher_service(settings: Optional[Settings] = None) -> MaxPublisherService:
    """Return shared MaxPublisherService singleton."""
    global _shared_max_publisher
    if _shared_max_publisher is None:
        _shared_max_publisher = MaxPublisherService(settings=settings)
    return _shared_max_publisher
