"""Service for foreign watermark removal and channel brand watermarking.

Uses non-blocking execution in a thread pool (asyncio.to_thread) to avoid stalling
the main asyncio event loop during computer vision and image processing.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Optional, Tuple, List, Dict, Any
import uuid
import httpx
import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageOps
from loguru import logger
from openai import AsyncOpenAI
from src.config import Settings, get_settings
from src.database.models import MediaType
from src.services.llm_client import build_async_openai_client
from src.services.video_watermark import VideoWatermarkCleaner

try:
    import cv2
    try:
        cv2.setNumThreads(2)
    except Exception as exc:
        logger.debug(f"cv2.setNumThreads skipped: {exc}")
    _OPENCV_AVAILABLE = True
except ImportError:
    cv2: Any = None
    _OPENCV_AVAILABLE = False


class WatermarkService:
    """Service for cleaning foreign watermarks and overlaying crisp channel branding."""

    def __init__(self, settings: Optional[Settings] = None) -> None:
        self.settings: Settings = settings or get_settings()
        self._ai_client: Optional[AsyncOpenAI] = None
        self._http_client: Optional[httpx.AsyncClient] = None
        self._video_semaphore: asyncio.Semaphore = asyncio.Semaphore(1)
        api_key = (self.settings.OPENAI_API_KEY or "").strip()
        if api_key and not api_key.startswith("AQ.") and "xxxx" not in api_key.lower():
            proxy = (getattr(self.settings, "LLM_PROXY", None) or "").strip() or None
            if proxy:
                self._http_client = httpx.AsyncClient(timeout=25.0, proxy=proxy)
            self._ai_client = build_async_openai_client(
                api_key=api_key,
                base_url=self.settings.OPENAI_BASE_URL,
                reasoning_effort=getattr(self.settings, "LLM_REASONING_EFFORT", ""),
                timeout=25.0,
                **({"http_client": self._http_client} if self._http_client else {}),
            )

    async def close(self) -> None:
        """Close underlying AsyncOpenAI and HTTP clients."""
        global _shared_watermark_service
        if self._ai_client:
            try:
                await self._ai_client.close()
            except Exception:
                pass
            self._ai_client = None
        if self._http_client and not self._http_client.is_closed:
            try:
                await self._http_client.aclose()
            except Exception:
                pass
            self._http_client = None
        _shared_watermark_service = None

    async def detect_foreign_watermarks_ai(self, image_path: str) -> List[Tuple[int, int, int, int]]:
        """
        Detect any foreign watermarks anywhere on the image using Vision LLM.
        Returns pixel bounding boxes [(x1, y1, x2, y2), ...]
        """
        if not self._ai_client:
            return []
        try:
            import io
            with Image.open(image_path) as im:
                orig_w, orig_h = im.size
                max_dim = 1280
                if max(orig_w, orig_h) > max_dim:
                    scale = max_dim / max(orig_w, orig_h)
                    new_w, new_h = int(orig_w * scale), int(orig_h * scale)
                    im_resized = im.resize((new_w, new_h), Image.Resampling.BILINEAR)
                else:
                    im_resized = im.copy()
                
                buf = io.BytesIO()
                im_resized.convert("RGB").save(buf, format="JPEG", quality=85)
                b64 = base64.b64encode(buf.getvalue()).decode("utf-8")

            prompt = (
                "You are an expert computer vision model for identifying foreign Telegram and social media channel watermarks.\n"
                "Your task: Detect ONLY third-party foreign channel watermarks, competitor handles, attribution text, "
                "and surveillance timestamps overlayed on the image (e.g. '@channel_name', 't.me/...', 'vk.com/...', 'ПЕРВЫЙ ИРКУТСКИЙ', 'ДТП 38', 'Инцидент Иркутск', camera dates/time stamps, or corner channel logos).\n\n"
                "CRITICAL RULES - WHAT IS NOT A WATERMARK (NEVER DETECT THESE):\n"
                "1. HEADLINES & POST CONTENT: Do NOT detect main article titles, poster text, news headlines, or infographic typography (e.g. 'ЦЕНЫ НА БЕНЗИН', 'ВЫРОСЛИ', 'ДТП', 'ВНИМАНИЕ', numbers, prices, statistics). This is the primary subject of the graphic!\n"
                "2. NATURAL SCENE TEXT: Do NOT detect text on street signs, billboards, car license plates, gas station boards, or clothing/uniforms.\n"
                "3. OUR OWN BRAND: Do NOT detect 'НА КОЛЁСАХ'.\n\n"
                "WHAT TO DETECT (ONLY THIS):\n"
                "- Competitor channel attribution bars or strips along the bottom or top border (e.g. 'ПЕРВЫЙ ИРКУТСКИЙ').\n"
                "- Social media usernames or links (e.g. '@...', 't.me/...').\n"
                "- Competitor channel logo icons in corners.\n"
                "- Camera / dashcam timestamps.\n\n"
                "Coordinates must be normalized from 0 to 1000: [ymin, xmin, ymax, xmax] where (0,0) is top-left and (1000,1000) is bottom-right.\n\n"
                "Respond ONLY with valid JSON in this format:\n"
                "{\n"
                '  "watermarks": [\n'
                '    {"description": "...", "box_2d": [ymin, xmin, ymax, xmax]}\n'
                "  ]\n"
                "}\n"
                'If no foreign watermarks are found, return {"watermarks": []}.'
            )

            content = "{}"
            last_ai_err: Optional[Exception] = None
            for attempt in range(2):
                try:
                    try:
                        resp = await self._ai_client.chat.completions.create(
                            model=self.settings.OPENAI_MODEL,
                            response_format={"type": "json_object"},
                            messages=[{
                                "role": "user",
                                "content": [
                                    {"type": "text", "text": prompt},
                                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}
                                ]
                            }],
                            temperature=0.1
                        )
                    except Exception as fmt_err:
                        if "response_format" in str(fmt_err).lower() or "400" in str(fmt_err):
                            resp = await self._ai_client.chat.completions.create(
                                model=self.settings.OPENAI_MODEL,
                                messages=[{
                                    "role": "user",
                                    "content": [
                                        {"type": "text", "text": prompt},
                                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}
                                    ]
                                }],
                                temperature=0.1
                            )
                        else:
                            raise
                    content = resp.choices[0].message.content or "{}"
                    last_ai_err = None
                    break
                except Exception as retry_err:
                    last_ai_err = retry_err
                    if attempt == 0:
                        await asyncio.sleep(1.0)
            if last_ai_err is not None:
                raise last_ai_err
            if "```json" in content:
                content = content.split("```json")[1].split("```")[0].strip()
            elif "```" in content:
                content = content.split("```")[1].split("```")[0].strip()

            data = json.loads(content)
            items = data.get("watermarks", [])
            boxes: List[Tuple[int, int, int, int]] = []
            content_words = [
                "uniform", "форма", "одежда", "шеврон", "погон",
                "signboard", "вывеска", "табличка",
                "номер", "знак", "госномер", "plate",
                "price", "цена", "цены", "рубл", "бензин",
                "headline", "заголовок", "название", "статья", "выросли",
            ]
            for item in items:
                box = item.get("box_2d")
                desc = str(item.get("description", "")).lower()

                # Filter out our own brand badge
                if "колёс" in desc or "koles" in desc:
                    continue

                has_channel_marker = any(
                    m in desc
                    for m in [
                        "@", "t.me", "vk.com", ".ru/", "http", "канал", "иркутск",
                        "первый", "дтп 38", "dtp38", "инцидент", "лого", "logo", "watermark",
                        "вотермарк", "время", "дата", "timestamp", "штамп", "собака",
                        "max.ru", "irkdtp", "дтп38", "max.ru/irkdtp", "38rus", "38 rus",
                        "дтп38rus", "dtp 38", "dtp_38", "дпс", "мвд", "гибдд", "регистратор",
                        "видеорегистратор", "наклейка", "стикер", "badge", "эмблема", "значок",
                        "плашка", "камера", "cam",
                    ]
                )
                if any(cw in desc for cw in content_words) and not has_channel_marker:
                    logger.info(f"Skipping false positive text detection '{desc}'")
                    continue

                if box and len(box) == 4:
                    ymin, xmin, ymax, xmax = box
                    # Filter out bottom-right if it's our own brand badge
                    if ymin > 650 and xmin > 650 and ("колёс" in desc or "koles" in desc):
                        continue

                    y1 = max(0, int(ymin * orig_h / 1000) - 2)
                    y2 = min(orig_h, int(ymax * orig_h / 1000) + 2)
                    x1 = max(0, int(xmin * orig_w / 1000) - 2)
                    x2 = min(orig_w, int(xmax * orig_w / 1000) + 2)
                    bw = x2 - x1
                    bh = y2 - y1
                    if bh <= 10 or bw <= 10:
                        continue

                    # 1. Total area guard: Watermarks are NEVER massive headlines or banners (>12% or >15% if channel marker)
                    max_area_ratio = 0.15 if has_channel_marker else 0.10
                    if (bw * bh) > (orig_w * orig_h * max_area_ratio):
                        logger.info(f"Skipping AI detection '{desc}': area too large ({bw}x{bh} px, >{int(max_area_ratio*100)}% of image)")
                        continue

                    # 2. Height guard: Badges/handles can be taller in wide letterbox video (up to 45% if channel marker or 38% in corner)
                    is_corner_zone = (x1 < orig_w * 0.40 or x2 > orig_w * 0.60) and (y1 < orig_h * 0.40 or y2 > orig_h * 0.60)
                    max_h_ratio = 0.45 if has_channel_marker else (0.38 if is_corner_zone else 0.25)
                    if bh > (orig_h * max_h_ratio):
                        logger.info(f"Skipping AI detection '{desc}': height too tall ({bh}px > {int(max_h_ratio*100)}% of image height)")
                        continue

                    # 3. Position guard: Central Core Exclusion
                    # True watermarks are on the perimeter/corners/edges. Text in the center is image content.
                    is_in_center_core = (
                        y1 > int(orig_h * 0.18) and y2 < int(orig_h * 0.82) and
                        x1 > int(orig_w * 0.18) and x2 < int(orig_w * 0.82)
                    )
                    if is_in_center_core and not has_channel_marker:
                        logger.info(f"Skipping central core text '{desc}' ({x1},{y1})-({x2},{y2}) as photo content")
                        continue

                    # 4. Wide text guard: If text is wider than 60% of image, it must be near top/bottom border
                    # UNLESS it explicitly contains a confirmed channel watermark / handle marker
                    if bw > (orig_w * 0.60):
                        is_near_border = (y1 < int(orig_h * 0.15)) or (y2 > int(orig_h * 0.85))
                        if not is_near_border and not has_channel_marker:
                            logger.info(f"Skipping wide text '{desc}' ({bw}px) not near border as headline")
                            continue

                    boxes.append((x1, y1, x2, y2))
                    logger.info(f"AI detected foreign watermark '{item.get('description')}': ({x1}, {y1}) - ({x2}, {y2})")
            return boxes
        except Exception as e:
            logger.warning(f"AI watermark detection error for {image_path}: {e}")
            return []

    async def detect_photo_watermarks_and_layout_ai(
        self, image_path: str
    ) -> tuple[Optional[List[Tuple[int, int, int, int]]], List[Tuple[int, int, int, int]], Optional[str]]:
        """
        Comprehensive AI vision analysis for photos:
        1. Identifies foreign third-party competitor watermarks/logos to clean.
        2. Identifies legitimate post headlines/captions/infographics to protect from being covered.
        3. Recommends the cleanest corner for overlaying our channel badge without overlapping any text.
        """
        if not self._ai_client:
            return None, [], None
        try:
            import io
            with Image.open(image_path) as im:
                orig_w, orig_h = im.size
                max_dim = 1280
                if max(orig_w, orig_h) > max_dim:
                    scale = max_dim / max(orig_w, orig_h)
                    new_w, new_h = int(orig_w * scale), int(orig_h * scale)
                    im_resized = im.resize((new_w, new_h), Image.Resampling.BILINEAR)
                else:
                    im_resized = im.copy()

                buf = io.BytesIO()
                im_resized.convert("RGB").save(buf, format="JPEG", quality=85)
                b64 = base64.b64encode(buf.getvalue()).decode("utf-8")

            prompt = (
                "You are an expert computer vision model for Telegram news channel media formatting.\n"
                "Your task: Analyze this image to identify two distinct types of visual elements:\n\n"
                "1. FOREIGN COMPETITOR WATERMARKS TO REMOVE ('watermarks'):\n"
                "- Third-party channel names, competitor handles, attribution text, or stamps (e.g. '@channel', 't.me/...', 'vk.com/...', 'ПЕРВЫЙ ИРКУТСКИЙ', 'ДТП 38', 'Инцидент Иркутск').\n"
                "- Third-party channel logos, icons, corner badges, or surveillance camera timestamps.\n"
                "- These will be cleanly inpainted and removed from the image.\n\n"
                "2. POST CONTENT / HEADLINES TO PROTECT ('text_boxes'):\n"
                "- Legitimate article titles, headlines, subtitles, explanatory captions, price tags, or infographic typography (e.g. 'ЦЕНЫ НА БЕНЗИН', 'ВЫРОСЛИ', 'СЗАДИ — ДВЕ ПОДЪЁМНЫЕ СЕКЦИИ...', statistics, car specs).\n"
                "- These are the primary subject of the graphic and MUST NEVER be covered by our watermark badge.\n\n"
                "3. RECOMMENDED BADGE CORNER ('recommended_corner'):\n"
                "- Choose the cleanest corner with NO text and minimal background clutter for overlaying our channel's badge: 'bottom-right', 'top-right', 'top-left', or 'bottom-left'.\n\n"
                "Coordinates must be normalized from 0 to 1000: [ymin, xmin, ymax, xmax] where (0,0) is top-left and (1000,1000) is bottom-right.\n\n"
                "Respond ONLY with valid JSON in this format:\n"
                "{\n"
                '  "watermarks": [\n'
                '    {"description": "...", "box_2d": [ymin, xmin, ymax, xmax]}\n'
                "  ],\n"
                '  "text_boxes": [\n'
                '    {"text": "...", "box_2d": [ymin, xmin, ymax, xmax]}\n'
                "  ],\n"
                '  "recommended_corner": "bottom-right" | "top-right" | "top-left" | "bottom-left"\n'
                "}\n"
                'If no foreign watermarks are found, return "watermarks": [].'
            )

            resp = await self._ai_client.chat.completions.create(
                model=self.settings.OPENAI_MODEL,
                messages=[{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}
                    ]
                }],
                temperature=0.1
            )
            content = resp.choices[0].message.content or "{}"
            if "```json" in content:
                content = content.split("```json")[1].split("```")[0].strip()
            elif "```" in content:
                content = content.split("```")[1].split("```")[0].strip()

            data = json.loads(content)
            items = data.get("watermarks", [])
            raw_text_boxes = data.get("text_boxes", [])
            recommended_corner = data.get("recommended_corner")

            # Parse foreign watermarks to remove
            wm_boxes: List[Tuple[int, int, int, int]] = []
            content_words = [
                "uniform", "форма", "одежда", "шеврон", "погон",
                "signboard", "вывеска", "табличка",
                "номер", "знак", "госномер", "plate",
                "price", "цена", "цены", "рубл", "бензин",
                "headline", "заголовок", "название", "статья", "выросли",
                "подъемные", "подъёмные", "секции", "посадки",
            ]
            for item in items:
                box = item.get("box_2d")
                desc = str(item.get("description", "")).lower()

                if "колёс" in desc or "koles" in desc:
                    continue

                has_channel_marker = any(
                    m in desc
                    for m in [
                        "@", "t.me", "vk.com", ".ru/", "http", "канал", "иркутск",
                        "первый", "дтп 38", "dtp38", "инцидент", "лого", "logo", "watermark",
                        "вотермарк", "время", "дата", "timestamp", "штамп", "собака",
                        "max.ru", "irkdtp", "дтп38", "max.ru/irkdtp", "38rus", "38 rus",
                        "дтп38rus", "dtp 38", "dtp_38", "дпс", "мвд", "гибдд", "регистратор",
                        "видеорегистратор", "наклейка", "стикер", "badge", "эмблема", "значок",
                        "плашка", "камера", "cam",
                    ]
                )
                if any(cw in desc for cw in content_words) and not has_channel_marker:
                    logger.info(f"Skipping false positive watermark detection '{desc}'")
                    continue

                if box and len(box) == 4:
                    ymin, xmin, ymax, xmax = box
                    if ymin > 650 and xmin > 650 and ("колёс" in desc or "koles" in desc):
                        continue

                    y1 = max(0, int(ymin * orig_h / 1000) - 2)
                    x1 = max(0, int(xmin * orig_w / 1000) - 2)
                    y2 = min(orig_h, int(ymax * orig_h / 1000) + 2)
                    x2 = min(orig_w, int(xmax * orig_w / 1000) + 2)

                    bw = x2 - x1
                    bh = y2 - y1

                    max_area_ratio = 0.15 if has_channel_marker else 0.10
                    if (bw * bh) > (orig_w * orig_h * max_area_ratio):
                        logger.info(f"Skipping AI detection '{desc}': area too large ({bw}x{bh} px, >{int(max_area_ratio*100)}% of image)")
                        continue

                    is_corner_zone = (x1 < orig_w * 0.40 or x2 > orig_w * 0.60) and (y1 < orig_h * 0.40 or y2 > orig_h * 0.60)
                    max_h_ratio = 0.45 if has_channel_marker else (0.38 if is_corner_zone else 0.25)
                    if bh > (orig_h * max_h_ratio):
                        logger.info(f"Skipping AI detection '{desc}': height too tall ({bh}px > {int(max_h_ratio*100)}% of image height)")
                        continue

                    is_in_center_core = (
                        y1 > int(orig_h * 0.18) and y2 < int(orig_h * 0.82) and
                        x1 > int(orig_w * 0.18) and x2 < int(orig_w * 0.82)
                    )
                    if is_in_center_core and not has_channel_marker:
                        continue

                    wm_boxes.append((x1, y1, x2, y2))
                    logger.info(f"AI detected foreign watermark '{item.get('description')}': ({x1}, {y1}) - ({x2}, {y2})")

            # Parse content text boxes to protect
            protected_text_boxes: List[Tuple[int, int, int, int]] = []
            for tb in raw_text_boxes:
                tbox = tb.get("box_2d") if isinstance(tb, dict) else tb
                if tbox and len(tbox) == 4:
                    ymin, xmin, ymax, xmax = tbox
                    ty1 = max(0, int(ymin * orig_h / 1000) - 4)
                    tx1 = max(0, int(xmin * orig_w / 1000) - 4)
                    ty2 = min(orig_h, int(ymax * orig_h / 1000) + 4)
                    tx2 = min(orig_w, int(xmax * orig_w / 1000) + 4)
                    protected_text_boxes.append((tx1, ty1, tx2, ty2))

            logger.info(
                f"Photo AI layout analysis: {len(wm_boxes)} watermarks to clean, "
                f"{len(protected_text_boxes)} text regions protected, "
                f"recommended corner: '{recommended_corner}'"
            )
            return wm_boxes, protected_text_boxes, recommended_corner
        except Exception as e:
            logger.warning(f"Photo AI layout analysis error for {image_path}: {e}")
            return None, [], None

    def get_watermark_text(self) -> str:
        """Resolve channel watermark text or fallback."""
        text = getattr(self.settings, "WATERMARK_TEXT", None)
        if text:
            return text
        channel = self.settings.PUBLIC_CHANNEL_ID
        if channel.startswith("@"):
            return channel
        return "@NovieLudy"

    def _load_font(self, font_size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
        """
        Load a modern bold TrueType font with robust fallbacks:
        1. Bundled font in src/assets/fonts/
        2. System fonts (Linux Debian / Windows)
        3. Scaled default font if supported by Pillow
        """
        base_dir = Path(__file__).resolve().parent.parent
        font_candidates = [
            base_dir / "assets" / "fonts" / "CustomFont-Bold.ttf",
            base_dir / "assets" / "fonts" / "Roboto-Bold.ttf",
            base_dir / "assets" / "fonts" / "DejaVuSans-Bold.ttf",
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
            Path("C:/Windows/Fonts/arialbd.ttf"),
            Path("C:/Windows/Fonts/segoeuib.ttf"),
            "DejaVuSans-Bold.ttf",
            "arial.ttf",
        ]

        for candidate in font_candidates:
            try:
                cand_str = str(candidate) if isinstance(candidate, Path) else candidate
                if isinstance(candidate, Path) and not candidate.exists():
                    continue
                return ImageFont.truetype(cand_str, font_size)
            except Exception:
                continue

        # Pillow 10.1.0+ supports `size` parameter in load_default()
        try:
            return ImageFont.load_default(size=font_size)  # type: ignore
        except TypeError:
            return ImageFont.load_default()

    def clean_foreign_watermarks(
        self,
        img_bgr: np.ndarray,
        detected_boxes: Optional[List[Tuple[int, int, int, int]]] = None,
    ) -> np.ndarray:
        """High-precision foreign watermark removal across AI-detected boxes and common zones."""
        if not _OPENCV_AVAILABLE or cv2 is None:
            return img_bgr

        h, w = img_bgr.shape[:2]
        result = img_bgr.copy()

        # 1. Clean AI-detected bounding boxes if provided
        if detected_boxes is not None:
            frame_area = max(1, h * w)
            for x1, y1, x2, y2 in detected_boxes:
                x1, y1 = max(0, x1), max(0, y1)
                x2, y2 = min(w, x2), min(h, y2)
                bw, bh = x2 - x1, y2 - y1
                if bw < 8 or bh < 8:
                    continue

                aspect = bw / max(1, bh)
                is_badge = (0.38 <= aspect <= 2.6) and bw >= 24 and bh >= 24
                is_corner = (x1 < w * 0.38 or x2 > w * 0.62) and (y1 < h * 0.38 or y2 > h * 0.62)
                box_ratio = (bw * bh) / frame_area

                # Solid badge/emblem in corner: tight elliptical/silhouette mask + texture-matched NS/TELEA
                if is_badge and is_corner and box_ratio <= 0.10:
                    pad = max(8, min(20, bw // 10))
                    ix1 = max(0, x1 - pad)
                    iy1 = max(0, y1 - pad)
                    ix2 = min(w, x2 + pad)
                    iy2 = min(h, y2 + pad)
                    roi = result[iy1:iy2, ix1:ix2]
                    rh_b, rw_b = roi.shape[:2]
                    sil_mask = np.zeros((rh_b, rw_b), dtype=np.uint8)
                    cv2.ellipse(
                        sil_mask,
                        ((x1 - ix1) + bw // 2, (y1 - iy1) + bh // 2),
                        (max(4, int(bw * 0.54)), max(4, int(bh * 0.54))),
                        0, 0, 360, 255, -1,
                    )
                    result[iy1:iy2, ix1:ix2] = self._spatial_inpaint_photo(roi, sil_mask)
                    logger.info(f"Cleaned foreign badge/logo via silhouette inpaint at ({ix1}, {iy1}) - ({ix2}, {iy2}) [{bw}x{bh}]")
                    continue

                roi = result[y1:y2, x1:x2]
                cleaned_roi, was_cleaned = self._inpaint_detected_box(roi)
                if was_cleaned:
                    result[y1:y2, x1:x2] = cleaned_roi
                    logger.info(f"Cleaned AI-detected watermark strokes at ({x1}, {y1}) - ({x2}, {y2}) [{bw}x{bh}]")
                elif box_ratio <= 0.08 and (y1 < int(h * 0.20) or y2 > int(h * 0.80) or x1 < int(w * 0.20) or x2 > int(w * 0.80)):
                    box_mask = np.zeros((h, w), dtype=np.uint8)
                    cv2.rectangle(box_mask, (x1, y1), (x2, y2), 255, -1)
                    result = cv2.inpaint(result, box_mask, 4, cv2.INPAINT_TELEA)
                    logger.info(f"Cleaned small AI-detected watermark via box inpaint at ({x1}, {y1}) - ({x2}, {y2}) [{bw}x{bh}]")
                else:
                    logger.info(
                        f"Skipped destructive full-box inpaint on large or interior ROI ({x1}, {y1}) - ({x2}, {y2}) [{bw}x{bh}] "
                        "because no crisp watermark strokes were isolated."
                    )

            return result

        # 2. Fallback: heuristic outer corner zones ONLY if AI detection was not performed (detected_boxes is None)
        # Note: Central, middle, and body zones are strictly excluded to protect photo subjects, headlines, and posters.
        zones = [
            ("bottom_right", int(w * 0.75), int(h * 0.75), w, h),
            ("bottom_left", 0, int(h * 0.75), int(w * 0.25), h),
            ("top_right", int(w * 0.75), 0, w, int(h * 0.25)),
            ("top_left", 0, 0, int(w * 0.25), int(h * 0.25)),
            ("bottom_edge_strip", 0, int(h * 0.93), w, h),
        ]

        for name, x1, y1, x2, y2 in zones:
            corner = result[y1:y2, x1:x2]
            ch, cw = corner.shape[:2]
            if ch < 25 or cw < 25:
                continue

            cleaned_corner, was_cleaned = self._inpaint_corner_strokes(corner)
            if was_cleaned:
                result[y1:y2, x1:x2] = cleaned_corner
                logger.info(f"Cleaned foreign watermark strokes in {name} zone ({cw}x{ch})")

        return result

    @staticmethod
    def _extract_stroke_mask(rois_bgr: List[np.ndarray], *, dilate_size: int = 5) -> np.ndarray:
        """
        Build a tight binary stroke mask for watermark letters/icons inside one or more aligned BGR ROIs.
        When multiple video frames are passed, uses a temporal 35th-percentile filter so moving
        cars/background vanish while stationary watermark strokes stay sharp.
        """
        if not rois_bgr:
            return np.zeros((1, 1), dtype=np.uint8)

        rh, rw = rois_bgr[0].shape[:2]
        if rh < 5 or rw < 5:
            return np.zeros((rh, rw), dtype=np.uint8)

        k_small = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))
        k_med = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11))
        k_grad = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))

        bright_small_maps: List[np.ndarray] = []
        bright_med_maps: List[np.ndarray] = []
        dark_maps: List[np.ndarray] = []
        grad_maps: List[np.ndarray] = []

        for roi in rois_bgr:
            if roi.shape[:2] != (rh, rw):
                continue
            gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
            top_s = cv2.morphologyEx(gray, cv2.MORPH_TOPHAT, k_small)
            top_m = cv2.morphologyEx(gray, cv2.MORPH_TOPHAT, k_med)
            blk_s = cv2.morphologyEx(gray, cv2.MORPH_BLACKHAT, k_small)
            grad = cv2.morphologyEx(gray, cv2.MORPH_GRADIENT, k_grad)

            bright_small_maps.append(top_s)
            bright_med_maps.append(top_m)
            dark_maps.append(blk_s)
            grad_maps.append(grad)

        if not bright_small_maps:
            return np.zeros((rh, rw), dtype=np.uint8)

        multi_frame = len(bright_small_maps) >= 3
        if multi_frame:
            # Low temporal percentile (20-22%) eliminates moving vehicles/background while preserving stationary strokes
            pers_t7 = np.percentile(np.stack(bright_small_maps, axis=0), 22, axis=0)
            pers_t11 = np.percentile(np.stack(bright_med_maps, axis=0), 20, axis=0)
            pers_b7 = np.percentile(np.stack(dark_maps, axis=0), 20, axis=0)

            raw_bool = (pers_t7 > 10) | (pers_t11 > 18) | (pers_b7 > 22)
        else:
            pers_bright = np.maximum(bright_small_maps[0], bright_med_maps[0])
            pers_dark = dark_maps[0]
            pers_grad = grad_maps[0]
            roi0 = rois_bgr[0]
            b, g, r = roi0[:, :, 0].astype(int), roi0[:, :, 1].astype(int), roi0[:, :, 2].astype(int)
            # High-saturation colored logo accents (yellow/red) only when paired with local contrast
            mask_accent = (
                ((r > 135) & (g > 135) & (b < 130) & ((r + g) - 2 * b > 60))
                | ((r > 135) & (g < 90) & (b < 90))
            ) & ((pers_grad > 12) | (pers_bright > 10) | (pers_dark > 10))

            raw_bool = (
                (pers_bright > 24)
                | (pers_dark > 24)
                | ((pers_grad > 34) & ((pers_bright > 14) | (pers_dark > 14)))
                | mask_accent
            )

        raw_mask = np.where(raw_bool, np.uint8(255), np.uint8(0))

        # Filter connected components to reject tiny noise and huge background edges/poles
        num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(raw_mask)
        if num_labels <= 1:
            return np.zeros((rh, rw), dtype=np.uint8)

        filtered = np.zeros((rh, rw), dtype=np.uint8)
        roi_area = rh * rw
        for i in range(1, num_labels):
            area = int(stats[i, cv2.CC_STAT_AREA])
            cw_i = int(stats[i, cv2.CC_STAT_WIDTH])
            ch_i = int(stats[i, cv2.CC_STAT_HEIGHT])
            if area < 6:
                continue
            # Reject giant background structures occupying >28% of a sizeable ROI
            if roi_area > 3000 and area > roi_area * 0.28:
                continue
            # Reject tall thin vertical background edges (e.g. fence posts / poles) spanning >85% of ROI height
            if rh > 60 and ch_i > rh * 0.85 and cw_i <= 14:
                continue
            filtered[labels == i] = 255

        if cv2.countNonZero(filtered) < 12:
            return np.zeros((rh, rw), dtype=np.uint8)

        d_k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (dilate_size, dilate_size))
        return cv2.dilate(filtered, d_k, iterations=1)

    @staticmethod
    def _spatial_inpaint_photo(roi_bgr: np.ndarray, mask: np.ndarray) -> np.ndarray:
        """Artifact-free photo inpainting: NS/TELEA blend + micro-grain match + soft feathered edge."""
        if not _OPENCV_AVAILABLE or cv2 is None or cv2.countNonZero(mask) == 0:
            return roi_bgr
        work = roi_bgr.copy()
        rh, rw = work.shape[:2]
        dist = cv2.distanceTransform(mask, cv2.DIST_L2, 3)
        max_dist = float(np.max(dist))
        rad = 3 if max_dist <= 5.0 else 4
        ns_res = cv2.inpaint(work, mask, rad, cv2.INPAINT_NS)
        telea_res = cv2.inpaint(work, mask, rad, cv2.INPAINT_TELEA)
        inpainted = np.clip(0.60 * ns_res.astype(np.float32) + 0.40 * telea_res.astype(np.float32), 0, 255)

        if max_dist > 4.0:
            ring = cv2.subtract(
                cv2.dilate(mask, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (15, 15))),
                cv2.dilate(mask, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))),
            )
            if cv2.countNonZero(ring) > 25:
                gray_roi = cv2.cvtColor(work, cv2.COLOR_BGR2GRAY).astype(np.float32)
                hp = gray_roi - cv2.GaussianBlur(gray_roi, (5, 5), 0)
                grain_std = min(6.0, max(0.5, float(np.std(hp[ring > 0])) * 0.7))
                rng = np.random.default_rng(42)
                noise = rng.normal(0.0, grain_std, size=(rh, rw, 1)).astype(np.float32)
                inner_w = np.clip((dist - 1.5) / 3.5, 0.0, 1.0)[:, :, None]
                inpainted = np.clip(inpainted + noise * inner_w, 0, 255)

        alpha = cv2.GaussianBlur(mask.astype(np.float32) / 255.0, (3, 3), 0.8)
        alpha = np.maximum(alpha, (mask > 0).astype(np.float32) * 0.94)[:, :, None]
        blended = inpainted * alpha + roi_bgr.astype(np.float32) * (1.0 - alpha)
        return np.clip(blended, 0, 255).astype(np.uint8)

    @staticmethod
    def _inpaint_detected_box(roi: np.ndarray) -> tuple[np.ndarray, bool]:
        """Tightly isolate and inpaint watermark text and logo strokes inside a photo ROI."""
        rh, rw = roi.shape[:2]
        if rh < 5 or rw < 5:
            return roi, False

        mask_dilated = WatermarkService._extract_stroke_mask([roi], dilate_size=5)
        nonzero = cv2.countNonZero(mask_dilated)
        if nonzero < 15:
            return roi, False

        # Guard against inpainting an entire scene if mask covers >55% of a large ROI
        if (rh * rw) > 4000 and nonzero > (rh * rw) * 0.55:
            return roi, False

        cleaned = WatermarkService._spatial_inpaint_photo(roi, mask_dilated)
        return cleaned, True

    @staticmethod
    def _inpaint_corner_strokes(roi: np.ndarray) -> tuple[np.ndarray, bool]:
        """Isolate sharp typographic text strokes and inpaint them with Navier-Stokes."""
        ch, cw = roi.shape[:2]
        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)

        # 1. Morphological Top-Hat (bright text/emblems) & Black-Hat (dark text)
        k_size = 9
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (k_size, k_size))
        tophat = cv2.morphologyEx(gray, cv2.MORPH_TOPHAT, kernel)
        blackhat = cv2.morphologyEx(gray, cv2.MORPH_BLACKHAT, kernel)

        # Threshold high local contrast
        _, thresh_top = cv2.threshold(tophat, 38, 255, cv2.THRESH_BINARY)
        _, thresh_black = cv2.threshold(blackhat, 38, 255, cv2.THRESH_BINARY)
        combined = cv2.bitwise_or(thresh_top, thresh_black)

        # Morphological gradient to isolate sharp letter contours
        grad = cv2.morphologyEx(gray, cv2.MORPH_GRADIENT, cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3)))
        _, grad_mask = cv2.threshold(grad, 45, 255, cv2.THRESH_BINARY)
        stroke_candidates = cv2.bitwise_and(combined, grad_mask)

        # Connected components filter: keep only components shaped like text strokes
        num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(stroke_candidates)
        if num_labels > 140 or num_labels < 4:
            return roi, False
        clean_mask = np.zeros_like(stroke_candidates)
        matched_components = 0
        total_stroke_area = 0

        for i in range(1, num_labels):
            area = stats[i, cv2.CC_STAT_AREA]
            w = stats[i, cv2.CC_STAT_WIDTH]
            h = stats[i, cv2.CC_STAT_HEIGHT]
            # Character stroke constraints (excludes giant background objects or full-width lines)
            if 8 < area < (ch * cw * 0.12) and w < (cw * 0.75) and h < (ch * 0.45):
                clean_mask[labels == i] = 255
                matched_components += 1
                total_stroke_area += area

        # Require multiple character-like strokes to confirm a watermark (avoids false positives on natural scenery)
        if matched_components < 3 or total_stroke_area < 35:
            return roi, False

        # Minimal dilation (only 1-2px to cover anti-aliased font edges)
        k_dil = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
        clean_mask = cv2.dilate(clean_mask, k_dil, iterations=1)

        # Inpaint with Navier-Stokes (smooth gradient preservation, no radial blur smudges)
        cleaned_roi = cv2.inpaint(roi, clean_mask, 3, cv2.INPAINT_NS)
        return cleaned_roi, True

    def _get_badge_dimensions(
        self,
        base_width: int,
        base_height: int,
        custom_text: Optional[str] = None,
    ) -> tuple[int, int]:
        """Calculate badge width and height tailored to the base image dimensions."""
        assets_dir = Path(__file__).resolve().parent.parent / "assets"
        graphic_wm_path = assets_dir / "watermark.png"
        if graphic_wm_path.exists():
            target_size = max(64, min(148, int(min(base_width, base_height) * 0.135)))
            pad = max(4, int(target_size * 0.06))
            plate_total = target_size + pad * 2
            return plate_total, plate_total

        text = custom_text or self.get_watermark_text()
        font_size = max(26, int(min(base_width, base_height) * 0.042))
        font = self._load_font(font_size)
        bbox = font.getbbox(text)
        text_w = bbox[2] - bbox[0]
        text_h = bbox[3] - bbox[1]
        pad_x = int(font_size * 0.72)
        pad_y = int(font_size * 0.42)
        return text_w + pad_x * 2, text_h + pad_y * 2

    def select_optimal_badge_corner(
        self,
        img_bgr: np.ndarray,
        badge_w: int,
        badge_h: int,
        text_boxes: Optional[List[Tuple[int, int, int, int]]] = None,
        ai_corner: Optional[str] = None,
    ) -> str:
        """
        Dynamically determine the optimal corner for placing our channel's watermark badge.
        Prevents overlapping any headlines, subtitles, infographic text, or dense focal subjects.
        """
        h, w = img_bgr.shape[:2]
        margin_x = max(16, int(w * 0.025))
        margin_y = max(16, int(h * 0.025))

        corners = {
            "bottom-right": (w - badge_w - margin_x, h - badge_h - margin_y, w - margin_x, h - margin_y),
            "top-right": (w - badge_w - margin_x, margin_y, w - margin_x, margin_y + badge_h),
            "top-left": (margin_x, margin_y, margin_x + badge_w, margin_y + badge_h),
            "bottom-left": (margin_x, h - badge_h - margin_y, margin_x + badge_w, h - margin_y),
        }

        gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY)
        edges = cv2.Canny(gray, 50, 150)

        # Baseline priority bias: BR is traditional default, then TR, TL, BL
        bias = {
            "bottom-right": 0.0,
            "top-right": 0.005,
            "top-left": 0.010,
            "bottom-left": 0.012,
        }

        def boxes_overlap(b1: Tuple[int, int, int, int], b2: Tuple[int, int, int, int], pad: int = 10) -> bool:
            return not (
                b1[2] <= b2[0] - pad
                or b1[0] >= b2[2] + pad
                or b1[3] <= b2[1] - pad
                or b1[1] >= b2[3] + pad
            )

        text_boxes = text_boxes or []
        corner_scores: Dict[str, float] = {}

        for c_name, (cx1, cy1, cx2, cy2) in corners.items():
            # 1. Collision check against content text boxes
            has_text_collision = any(boxes_overlap((cx1, cy1, cx2, cy2), tb) for tb in text_boxes)

            # 2. Local edge density and contrast in corner ROI
            roi_edges = edges[cy1:cy2, cx1:cx2]
            roi_gray = gray[cy1:cy2, cx1:cx2]
            ed = float(np.mean(roi_edges > 0))
            std = float(np.std(roi_gray))

            score = ed + (std / 1000.0) + bias.get(c_name, 0.0)

            if has_text_collision:
                score += 100.0  # Strongly disqualify corners colliding with text

            # High edge density typical of text strokes (>= 0.035)
            if ed >= 0.035:
                score += 5.0
            if ed >= 0.060:
                score += 10.0

            # AI recommendation bonus if free of text collisions
            if ai_corner and ai_corner.lower().replace("_", "-") == c_name and not has_text_collision:
                score -= 0.05

            corner_scores[c_name] = score

        best_corner = min(corner_scores.keys(), key=lambda k: corner_scores[k])
        logger.info(f"Optimal badge corner selection: '{best_corner}' (scores: {corner_scores})")
        return best_corner

    def create_watermark_badge(
        self,
        base_width: int,
        base_height: int,
        custom_text: Optional[str] = None,
        corner: str = "bottom-right",
    ) -> tuple[Image.Image, int, int]:
        """
        Create a crisp, standalone RGBA watermark badge tailored to the media resolution.
        Returns:
            (badge_image, pos_x, pos_y)
        where (pos_x, pos_y) is coordinate to place the badge based on the chosen corner.
        """
        text = custom_text or self.get_watermark_text()
        assets_dir = Path(__file__).resolve().parent.parent / "assets"
        graphic_wm_path = assets_dir / "watermark.png"

        margin_x = max(16, int(base_width * 0.025))
        margin_y = max(16, int(base_height * 0.025))
        corner_clean = (corner or "bottom-right").lower().replace("_", "-")

        if graphic_wm_path.exists():
            with Image.open(graphic_wm_path) as wm_file:
                wm_rgba = wm_file.convert("RGBA")
                target_size = max(64, min(148, int(min(base_width, base_height) * 0.135)))
                pad = max(4, int(target_size * 0.06))
                plate_total = target_size + pad * 2
                badge = Image.new("RGBA", (plate_total, plate_total), (0, 0, 0, 0))
                draw = ImageDraw.Draw(badge)

                radius = max(8, int(plate_total * 0.28))
                plate_fill = (12, 18, 32, 190)
                border_color = (56, 189, 248, 210)
                border_width = max(2, int(plate_total * 0.016))

                draw.rounded_rectangle(
                    [0, 0, plate_total - 1, plate_total - 1],
                    radius=radius,
                    fill=plate_fill,
                    outline=border_color,
                    width=border_width,
                )

                scaled_wm = wm_rgba.resize((target_size, target_size), Image.Resampling.LANCZOS)
                badge.paste(scaled_wm, (pad, pad), scaled_wm)

                if corner_clean == "top-right":
                    pos_x = base_width - plate_total - margin_x
                    pos_y = margin_y
                elif corner_clean == "top-left":
                    pos_x = margin_x
                    pos_y = margin_y
                elif corner_clean == "bottom-left":
                    pos_x = margin_x
                    pos_y = base_height - plate_total - margin_y
                else:  # "bottom-right"
                    pos_x = base_width - plate_total - margin_x
                    pos_y = base_height - plate_total - margin_y

                return badge, pos_x, pos_y

        # Fallback: Text pill badge if graphic watermark.png is not found
        font_size = max(26, int(min(base_width, base_height) * 0.042))
        font = self._load_font(font_size)
        bbox = font.getbbox(text)
        text_w = bbox[2] - bbox[0]
        text_h = bbox[3] - bbox[1]

        pad_x = int(font_size * 0.72)
        pad_y = int(font_size * 0.42)
        badge_w = text_w + pad_x * 2
        badge_h = text_h + pad_y * 2

        badge = Image.new("RGBA", (badge_w, badge_h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(badge)
        badge_bg = (15, 23, 42, 235)
        border_color = (64, 196, 194, 235)
        corner_radius = max(6, int(badge_h * 0.35))

        draw.rounded_rectangle(
            [0, 0, badge_w - 1, badge_h - 1],
            radius=corner_radius,
            fill=badge_bg,
            outline=border_color,
            width=2,
        )

        text_x = pad_x - bbox[0]
        text_y = pad_y - bbox[1]
        draw.text((text_x + 1, text_y + 2), text, font=font, fill=(0, 0, 0, 220))
        draw.text((text_x, text_y), text, font=font, fill=(255, 255, 255, 255))

        if corner_clean == "top-right":
            pos_x = base_width - badge_w - margin_x
            pos_y = margin_y
        elif corner_clean == "top-left":
            pos_x = margin_x
            pos_y = margin_y
        elif corner_clean == "bottom-left":
            pos_x = margin_x
            pos_y = base_height - badge_h - margin_y
        else:  # "bottom-right"
            pos_x = base_width - badge_w - margin_x
            pos_y = base_height - badge_h - margin_y

        return badge, pos_x, pos_y

    async def apply_watermark_to_image(
        self,
        image_path: str,
        output_path: Optional[str] = None,
        custom_text: Optional[str] = None,
    ) -> str:
        """
        Asynchronously clean foreign watermarks using AI detection and overlay channel branding badge
        in an optimal corner that never overlaps headlines, subtitles, or captions.
        """
        if not getattr(self.settings, "WATERMARK_ENABLED", True):
            return image_path

        out_path = output_path or image_path
        text = custom_text or self.get_watermark_text()
        clean_foreign = getattr(self.settings, "WATERMARK_CLEAN_FOREIGN", True)

        detected_boxes: Optional[List[Tuple[int, int, int, int]]] = None
        text_boxes: Optional[List[Tuple[int, int, int, int]]] = None
        ai_corner: Optional[str] = None

        if clean_foreign and self._ai_client:
            detected_boxes, text_boxes, ai_corner = await self.detect_photo_watermarks_and_layout_ai(image_path)

        return await asyncio.to_thread(
            self.apply_watermark_sync,
            image_path=image_path,
            output_path=out_path,
            custom_text=text,
            detected_boxes=detected_boxes,
            text_boxes=text_boxes,
            ai_corner=ai_corner,
        )

    def apply_watermark_sync(
        self,
        image_path: str,
        output_path: Optional[str] = None,
        custom_text: Optional[str] = None,
        detected_boxes: Optional[List[Tuple[int, int, int, int]]] = None,
        text_boxes: Optional[List[Tuple[int, int, int, int]]] = None,
        ai_corner: Optional[str] = None,
    ) -> str:
        """
        Synchronous image cleaning & watermarking implementation:
        1. Optionally removes/inpaints foreign watermarks (via AI detected boxes or heuristic zones).
        2. Dynamically evaluates corners to avoid any text/headlines and selects the cleanest location.
        3. Overlays the official transparent graphic brand watermark badge in that optimal corner.
        """
        if not getattr(self.settings, "WATERMARK_ENABLED", True):
            return image_path

        out_path = output_path or image_path
        text = custom_text or self.get_watermark_text()

        # Skip re-watermarking our own generated branded cards
        fname_low = Path(image_path).name.lower()
        if fname_low.startswith(("morning_card", "fuel_index", "fuel_cover", "hotspots_", "cheatsheet_")):
            logger.debug(f"Skipping watermark overlay on pre-branded card: {fname_low}")
            return image_path

        try:
            # Load with EXIF orientation normalization so smartphone portrait photos stay upright
            with Image.open(image_path) as raw_pil:
                oriented_pil = ImageOps.exif_transpose(raw_pil).convert("RGB")

            # 1. Foreign watermark cleaning
            clean_foreign = getattr(self.settings, "WATERMARK_CLEAN_FOREIGN", True)
            base_pil: Image.Image

            if clean_foreign and _OPENCV_AVAILABLE:
                bgr_img = cv2.cvtColor(np.array(oriented_pil), cv2.COLOR_RGB2BGR)
                cleaned_bgr = self.clean_foreign_watermarks(bgr_img, detected_boxes=detected_boxes)
                rgb_img = cv2.cvtColor(cleaned_bgr, cv2.COLOR_BGR2RGB)
                base_pil = Image.fromarray(rgb_img)
            else:
                base_pil = oriented_pil

            with base_pil:
                base = base_pil.convert("RGBA")
                width, height = base.size

                badge_w, badge_h = self._get_badge_dimensions(width, height, text)

                chosen_corner = "bottom-right"
                if _OPENCV_AVAILABLE:
                    try:
                        analysis_bgr = cv2.cvtColor(np.array(base_pil), cv2.COLOR_RGB2BGR)
                        chosen_corner = self.select_optimal_badge_corner(
                            analysis_bgr,
                            badge_w=badge_w,
                            badge_h=badge_h,
                            text_boxes=text_boxes,
                            ai_corner=ai_corner,
                        )
                    except Exception as corner_err:
                        logger.warning(f"Error selecting optimal badge corner: {corner_err}. Using default.")
                        chosen_corner = "bottom-right"

                badge, pos_x, pos_y = self.create_watermark_badge(width, height, text, corner=chosen_corner)
                overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
                overlay.paste(badge, (pos_x, pos_y), badge)

                watermarked = Image.alpha_composite(base, overlay)
                final_img = watermarked.convert("RGB")
                tmp_out = Path(out_path).parent / f".tmp_wm_{uuid.uuid4().hex[:10]}.jpg"
                final_img.save(str(tmp_out), format="JPEG", quality=95, optimize=True)
                os.replace(str(tmp_out), str(out_path))

            logger.info(
                f"Applied brand watermark badge to image: {Path(out_path).name} "
                f"in corner '{chosen_corner}' (clean_foreign={clean_foreign})"
            )
            return out_path

        except Exception as exc:
            logger.warning(f"Failed to process watermark for {image_path}: {exc}. Keeping original.")
            return image_path

    @staticmethod
    def _find_ffmpeg_bin() -> Optional[str]:
        bin_path = shutil.which("ffmpeg")
        if bin_path:
            return bin_path
        candidate = Path(__file__).resolve().parent.parent.parent / "tools" / "ffmpeg" / "bin" / "ffmpeg.exe"
        if candidate.is_file():
            return str(candidate)
        return None

    @staticmethod
    def _find_ffprobe_bin() -> Optional[str]:
        bin_path = shutil.which("ffprobe")
        if bin_path:
            return bin_path
        candidate = Path(__file__).resolve().parent.parent.parent / "tools" / "ffmpeg" / "bin" / "ffprobe.exe"
        if candidate.is_file():
            return str(candidate)
        return None

    def get_video_dimensions(self, video_path: str) -> tuple[int, int]:
        """Retrieve actual display dimensions of a video, taking rotation metadata into account."""
        ffprobe_bin = self._find_ffprobe_bin()
        if ffprobe_bin:
            try:
                cmd = [
                    ffprobe_bin,
                    "-v", "error",
                    "-select_streams", "v:0",
                    "-show_entries", "stream=width,height,tags:stream_side_data=rotation",
                    "-of", "json",
                    video_path,
                ]
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
                if res.returncode == 0:
                    data = json.loads(res.stdout)
                    streams = data.get("streams")
                    if streams:
                        s = streams[0]
                        w = int(s.get("width", 0))
                        h = int(s.get("height", 0))
                        rot = 0
                        for sd in s.get("side_data_list", []):
                            if "rotation" in sd:
                                try:
                                    rot = int(sd["rotation"])
                                except Exception:
                                    pass
                        if not rot and "tags" in s and "rotate" in s["tags"]:
                            try:
                                rot = int(s["tags"]["rotate"])
                            except Exception:
                                pass
                        if abs(rot) in (90, 270):
                            w, h = h, w
                        if w > 0 and h > 0:
                            return w, h
            except Exception as e:
                logger.debug(f"ffprobe dimension check failed for {video_path}: {e}")

        # Fallback to OpenCV
        if _OPENCV_AVAILABLE:
            cap = None
            try:
                cap = cv2.VideoCapture(video_path)
                if cap.isOpened():
                    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
                    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
                    if w > 0 and h > 0:
                        return w, h
            except Exception as e:
                logger.debug(f"OpenCV dimension check failed for {video_path}: {e}")
            finally:
                if cap is not None:
                    try:
                        cap.release()
                    except Exception:
                        pass

        return 1280, 720

    def _get_video_cleaner(self) -> VideoWatermarkCleaner:
        """Return configured spatio-temporal video watermark cleaner."""
        return VideoWatermarkCleaner(
            ai_client=self._ai_client,
            ai_model=self.settings.OPENAI_MODEL,
            find_ffmpeg_fn=self._find_ffmpeg_bin,
            find_ffprobe_fn=self._find_ffprobe_bin,
            get_dimensions_fn=self.get_video_dimensions,
            create_badge_fn=self.create_watermark_badge,
            get_badge_dims_fn=self._get_badge_dimensions,
            select_corner_fn=self.select_optimal_badge_corner,
        )

    async def apply_watermark_to_video(
        self,
        video_path: str,
        output_path: Optional[str] = None,
        custom_text: Optional[str] = None,
    ) -> str:
        """
        Clean foreign watermarks anywhere on the video (including center and compilations)
        without rectangular delogo/removelogo artifacts, and overlay our crisp channel badge.
        """
        if not getattr(self.settings, "WATERMARK_ENABLED", True):
            return video_path

        clean_foreign = getattr(self.settings, "WATERMARK_CLEAN_FOREIGN", True)
        cleaner = self._get_video_cleaner()
        async with self._video_semaphore:
            return await cleaner.process_video(
                video_path=video_path,
                output_path=output_path,
                custom_text=custom_text,
                clean_foreign=clean_foreign,
            )

    async def apply_watermark_to_media(
        self,
        media_path: str,
        media_type: MediaType | str = "photo",
        output_path: Optional[str] = None,
        custom_text: Optional[str] = None,
    ) -> str:
        """Universal dispatcher for watermarking both photos and videos."""
        is_video = False
        if isinstance(media_type, MediaType):
            is_video = (media_type == MediaType.VIDEO)
        else:
            m_str = str(media_type).lower()
            is_video = ("video" in m_str) or Path(media_path).suffix.lower() in {
                ".mp4", ".mov", ".avi", ".mkv", ".webm"
            }

        if is_video:
            return await self.apply_watermark_to_video(media_path, output_path, custom_text)
        return await self.apply_watermark_to_image(media_path, output_path, custom_text)


_shared_watermark_service: Optional[WatermarkService] = None


def get_watermark_service() -> WatermarkService:
    """Return shared WatermarkService instance."""
    global _shared_watermark_service
    if _shared_watermark_service is None:
        _shared_watermark_service = WatermarkService()
    return _shared_watermark_service
