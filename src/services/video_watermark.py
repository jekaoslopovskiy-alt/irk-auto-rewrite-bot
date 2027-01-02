"""Artifact-free video watermark detection and spatio-temporal removal engine.

Key design principles:
1. Detects foreign watermarks ANYWHERE on the frame (corners, edges, and center),
   across all distinct scenes/clips in compilation videos.
2. NEVER uses FFmpeg `delogo` (which creates severe striped rectangular smears)
   and NEVER uses static full-video `removelogo` masks across unrelated clips.
3. Extracts tight pixel-level stroke/silhouette masks (not padded boxes) and
   reconstructs occluded pixels via:
   - Scene-aware presence gating (clean clips in compilations stay untouched)
   - Motion-compensated temporal donor fill from adjacent frames
   - Semi-transparent alpha attenuation for translucent center overlays
   - Multi-scale NS/TELEA + exemplar texture-preserving spatial inpainting with
     soft feathered boundary blending for stationary-camera residual pixels.
"""

from __future__ import annotations

import asyncio
import base64
from collections import deque
import gc
import io
import json
import os
from pathlib import Path
import subprocess
from typing import Any, Callable, Dict, List, Optional, Tuple
import uuid

import numpy as np
from PIL import Image
from loguru import logger
from openai import AsyncOpenAI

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


WatermarkBox = Dict[str, Any]


class VideoWatermarkCleaner:
    """Spatio-temporal video watermark detector and artifact-free cleaner."""

    def __init__(
        self,
        ai_client: Optional[AsyncOpenAI],
        ai_model: str,
        find_ffmpeg_fn: Callable[[], Optional[str]],
        find_ffprobe_fn: Callable[[], Optional[str]],
        get_dimensions_fn: Callable[[str], Tuple[int, int]],
        create_badge_fn: Callable[[int, int, Optional[str], str], Tuple[Image.Image, int, int]],
        get_badge_dims_fn: Callable[[int, int, Optional[str]], Tuple[int, int]],
        select_corner_fn: Callable[..., str],
    ) -> None:
        self._ai_client = ai_client
        self._ai_model = ai_model
        self._find_ffmpeg = find_ffmpeg_fn
        self._find_ffprobe = find_ffprobe_fn
        self._get_dimensions = get_dimensions_fn
        self._create_badge = create_badge_fn
        self._get_badge_dims = get_badge_dims_fn
        self._select_corner = select_corner_fn

    # ------------------------------------------------------------------
    # Video probing & frame sampling
    # ------------------------------------------------------------------

    def probe_video(self, video_path: str) -> Dict[str, Any]:
        """Return display width, height, fps, duration, frame_count, rotation, has_audio."""
        w, h = self._get_dimensions(video_path)
        fps = 25.0
        duration = 0.0
        frame_count = 0
        rotation = 0
        has_audio = False
        audio_codec = ""

        ffprobe = self._find_ffprobe()
        if ffprobe:
            try:
                cmd = [
                    ffprobe,
                    "-v", "error",
                    "-show_entries", "format=duration:stream=codec_type,codec_name,width,height,r_frame_rate,nb_frames,tags:stream_side_data=rotation",
                    "-of", "json",
                    video_path,
                ]
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
                if res.returncode == 0:
                    data = json.loads(res.stdout)
                    fmt = data.get("format") or {}
                    if fmt.get("duration"):
                        try:
                            duration = float(fmt["duration"])
                        except Exception:
                            pass
                    for s in data.get("streams") or []:
                        ctype = s.get("codec_type")
                        if ctype == "audio":
                            has_audio = True
                            audio_codec = str(s.get("codec_name") or "").strip().lower()
                        elif ctype == "video":
                            rfr = s.get("r_frame_rate") or "25/1"
                            if "/" in rfr:
                                num, den = rfr.split("/", 1)
                                if float(den) > 0:
                                    val = float(num) / float(den)
                                    if 5.0 <= val <= 120.0:
                                        fps = val
                            if s.get("nb_frames") and str(s["nb_frames"]).isdigit():
                                frame_count = int(s["nb_frames"])
                            for sd in s.get("side_data_list") or []:
                                if "rotation" in sd:
                                    try:
                                        rotation = int(sd["rotation"])
                                    except Exception:
                                        pass
                            if not rotation and isinstance(s.get("tags"), dict) and "rotate" in s["tags"]:
                                try:
                                    rotation = int(s["tags"]["rotate"])
                                except Exception:
                                    pass
            except Exception as err:
                logger.debug(f"ffprobe metadata check failed: {err}")

        if _OPENCV_AVAILABLE and (frame_count <= 0 or duration <= 0):
            cap = None
            try:
                cap = cv2.VideoCapture(video_path)
                if cap.isOpened():
                    cv_fps = cap.get(cv2.CAP_PROP_FPS) or fps
                    if 5.0 <= cv_fps <= 120.0:
                        fps = cv_fps
                    cv_fc = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
                    if cv_fc > 0:
                        frame_count = cv_fc
                        if duration <= 0:
                            duration = frame_count / max(1.0, fps)
            except Exception:
                pass
            finally:
                if cap is not None:
                    try:
                        cap.release()
                    except Exception:
                        pass

        if frame_count <= 0 and duration > 0:
            frame_count = max(1, int(round(duration * fps)))

        return {
            "width": max(2, w - (w % 2)),
            "height": max(2, h - (h % 2)),
            "raw_width": w,
            "raw_height": h,
            "fps": fps,
            "duration": duration,
            "frame_count": frame_count,
            "rotation": rotation,
            "has_audio": has_audio,
            "audio_codec": audio_codec,
        }


    @staticmethod
    def _audio_encode_args(meta: Optional[Dict[str, Any]]) -> List[str]:
        """Choose fast lossless audio copy for MP4-compatible codecs, or AAC transcode for opus/vorbis/etc."""
        if not meta or not meta.get("has_audio"):
            return ["-c:a", "copy"]
        codec = str(meta.get("audio_codec") or "").strip().lower()
        if codec in ("", "aac", "mp3", "alac"):
            return ["-c:a", "copy"]
        return ["-c:a", "aac", "-b:a", "128k"]

    def sample_frames(
        self,
        video_path: str,
        target_w: int,
        target_h: int,
        num_frames: int = 10,
        rotation: int = 0,
    ) -> List[Tuple[int, np.ndarray]]:
        """Sample evenly spaced BGR frames normalized to display dimensions (idx, frame)."""
        sampled: List[Tuple[int, np.ndarray]] = []
        if _OPENCV_AVAILABLE:
            cap = None
            try:
                cap = cv2.VideoCapture(video_path)
                if cap.isOpened():
                    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
                    if total > 0:
                        if total <= num_frames:
                            indices = list(range(total))
                        else:
                            start = max(0, int(total * 0.04))
                            end = min(total - 1, int(total * 0.94))
                            indices = sorted(
                                {int(round(p)) for p in np.linspace(start, max(start, end), num_frames)}
                            )
                        for idx in indices:
                            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
                            ret, frame = cap.read()
                            if ret and frame is not None:
                                fh, fw = frame.shape[:2]
                                if fw == target_h and fh == target_w and abs(rotation) in (90, 270):
                                    rot_code = (
                                        cv2.ROTATE_90_CLOCKWISE
                                        if rotation in (90, -270)
                                        else cv2.ROTATE_90_COUNTERCLOCKWISE
                                    )
                                    frame = cv2.rotate(frame, rot_code)
                                elif abs(rotation) == 180 and (fw != target_w or fh != target_h):
                                    frame = cv2.rotate(frame, cv2.ROTATE_180)
                                if frame.shape[1] != target_w or frame.shape[0] != target_h:
                                    frame = cv2.resize(frame, (target_w, target_h), interpolation=cv2.INTER_AREA)
                                sampled.append((idx, frame))
            except Exception as err:
                logger.debug(f"OpenCV sampling failed for {video_path}: {err}")
            finally:
                if cap is not None:
                    try:
                        cap.release()
                    except Exception:
                        pass

        if sampled:
            return sampled

        # Fallback via FFmpeg if OpenCV seek failed
        ffmpeg = self._find_ffmpeg()
        if ffmpeg and _OPENCV_AVAILABLE:
            for frac in (0.15, 0.50, 0.85):
                tmp_jpg = Path(video_path).parent / f".tmp_vsamp_{uuid.uuid4().hex[:8]}.jpg"
                try:
                    cmd = [
                        ffmpeg, "-y",
                        "-ss", f"{max(0.2, frac * 3.0):.2f}",
                        "-i", video_path,
                        "-vframes", "1",
                        "-q:v", "2",
                        str(tmp_jpg),
                    ]
                    res = subprocess.run(cmd, capture_output=True, timeout=10)
                    if res.returncode == 0 and tmp_jpg.is_file():
                        img = cv2.imread(str(tmp_jpg))
                        if img is not None:
                            if img.shape[1] != target_w or img.shape[0] != target_h:
                                img = cv2.resize(img, (target_w, target_h), interpolation=cv2.INTER_AREA)
                            sampled.append((len(sampled), img))
                except Exception:
                    pass
                finally:
                    if tmp_jpg.exists():
                        tmp_jpg.unlink(missing_ok=True)
        return sampled

    @staticmethod
    def _pick_diverse_scene_indices(
        sampled: List[Tuple[int, np.ndarray]],
        max_picks: int = 4,
    ) -> List[int]:
        """Pick frame indices covering distinct scenes/cuts in the sampled list."""
        n = len(sampled)
        if n <= max_picks:
            return list(range(n))

        # Compute adjacent frame MAD to find scene cuts
        diffs: List[float] = []
        smalls = [cv2.resize(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), (64, 64)) for _, f in sampled]
        for i in range(n - 1):
            mad = float(np.mean(np.abs(smalls[i + 1].astype(np.float32) - smalls[i].astype(np.float32))))
            diffs.append(mad)

        picks = {0, n // 2, n - 1}
        # Add the strongest scene cut if significant
        if diffs:
            best_cut_idx = int(np.argmax(diffs)) + 1
            if diffs[best_cut_idx - 1] > 18.0 and len(picks) < max_picks:
                picks.add(best_cut_idx)

        # Fill remaining up to max_picks evenly
        for candidate in [n // 3, (2 * n) // 3, 1, n - 2]:
            if len(picks) >= max_picks:
                break
            if 0 <= candidate < n:
                picks.add(candidate)

        return sorted(picks)[:max_picks]

    # ------------------------------------------------------------------
    # Vision AI Video Watermark Detection (anywhere, including center)
    # ------------------------------------------------------------------

    async def _detect_frame_watermarks_ai(
        self,
        frame_bgr: np.ndarray,
        orig_w: int,
        orig_h: int,
    ) -> List[WatermarkBox]:
        """Run Vision LLM on a single video frame to locate ANY foreign watermarks anywhere."""
        if not self._ai_client:
            return []

        rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
        im = Image.fromarray(rgb)
        max_dim = 1280
        if max(orig_w, orig_h) > max_dim:
            scale = max_dim / max(orig_w, orig_h)
            im = im.resize((int(orig_w * scale), int(orig_h * scale)), Image.Resampling.BILINEAR)

        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=88)
        b64 = base64.b64encode(buf.getvalue()).decode("utf-8")

        prompt = (
            "You are an expert computer vision system for detecting foreign watermarks, channel logos, "
            "and overlays on VIDEO frames.\n"
            "Your task: Find EVERY third-party watermark, competitor attribution, channel logo, or camera timestamp "
            "ANYWHERE on this video frame — including CORNERS, EDGES, AND IN THE CENTER / MIDDLE OF THE VIDEO.\n\n"
            "WHAT TO DETECT (anywhere on the frame, including the center):\n"
            "1. 'text_overlay': Channel handles, links, or attribution text anywhere (even semi-transparent text in the center), e.g. "
            "'@irkdtp', 't.me/...', 'max.ru/...', 'vk.com/...', 'ДТП 38', 'ДТП 38RUS', 'Инцидент Иркутск', "
            "'Первый Иркутский', 'Автомания', 'Тачки', 'TikTok', 'CapCut', 'VK Клипы'.\n"
            "2. 'logo_badge': Competitor channel logos, icons, stickers, circular/square badges, or opaque camera mini-maps (e.g. TimeMark map square) in any corner or floating in the frame.\n"
            "3. 'timestamp': Dashcam / CCTV / camera date, time, model, GPS, or speed overlays "
            "(e.g. '70mai', 'VIOFO', 'DDPAI', 'TimeMark', '22 ноя 2026', '19:07', '2026-11-22 10:30:00', '45km/h N52.3 E104.2').\n"
            "4. 'border_banner': Channel attribution strips along the very top or bottom edge.\n\n"
            "CRITICAL EXCLUSIONS (NEVER DETECT THESE):\n"
            "- Do NOT detect our own brand: 'НА КОЛЁСАХ'.\n"
            "- Do NOT detect natural scene elements: car license plates, street signs, billboards, shop signs, "
            "building windows, trees, traffic lights, or dashboard reflections.\n"
            "- Do NOT detect video game UI/HUD/subtitles or TV interview lower-third speaker name bars unless they contain a channel logo/link.\n\n"
            "Return tight bounding boxes normalized 0..1000 as [ymin, xmin, ymax, xmax].\n"
            "Respond ONLY with valid JSON:\n"
            "{\n"
            '  "watermarks": [\n'
            '    {"description": "...", "type": "text_overlay|logo_badge|timestamp|border_banner", '
            '"is_transparent": true, "box_2d": [ymin, xmin, ymax, xmax]}\n'
            "  ]\n"
            "}\n"
            'If none found, return {"watermarks": []}.'
        )

        last_err: Optional[Exception] = None
        for attempt in range(2):
            try:
                resp = await self._ai_client.chat.completions.create(
                    model=self._ai_model,
                    messages=[
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": prompt},
                                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                            ],
                        }
                    ],
                    temperature=0.05,
                )
                content = resp.choices[0].message.content or "{}"
                if "```json" in content:
                    content = content.split("```json")[1].split("```")[0].strip()
                elif "```" in content:
                    content = content.split("```")[1].split("```")[0].strip()

                data = json.loads(content)
                items = data.get("watermarks", [])
                return self._parse_ai_boxes(items, orig_w, orig_h)
            except Exception as err:
                last_err = err
                if attempt == 0:
                    await asyncio.sleep(0.8)
        logger.warning(f"Video AI watermark detection failed after retries: {last_err}")
        return []

    @staticmethod
    def _parse_ai_boxes(items: List[Dict[str, Any]], orig_w: int, orig_h: int) -> List[WatermarkBox]:
        """Parse and sanity-filter Vision AI detections WITHOUT rejecting center watermarks."""
        boxes: List[WatermarkBox] = []
        scene_false_positives = (
            "license plate", "госномер", "номер авто", "street sign", "road sign",
            "дорожный знак", "вывеска", "billboard", "building", "window", "headlight",
            "фара", "дерево", "tree", "game hud", "game ui", "subtitle", "субтитр",
            "интервью", "speaker", "должность",
        )
        wm_markers = (
            "@", "t.me", "vk.com", "max.ru", "http", ".ru", ".com", "канал", "channel",
            "иркутск", "irk", "дтп", "dtp", "инцидент", "первый", "лого", "logo",
            "watermark", "вотермарк", "timestamp", "дата", "время", "70mai", "viofo",
            "ddpai", "timemark", "dashcam", "регистратор", "камера", "camera", "tiktok",
            "capcut", "клипы", "reels", "badge", "эмблема", "плашка", "надпись", "штамп",
            "автомания", "тачки", "38rus", "38 rus", "gps", "km/h",
        )

        for item in items:
            if not isinstance(item, dict):
                continue
            desc = str(item.get("description", "")).strip()
            desc_l = desc.lower()
            box = item.get("box_2d")
            if not box or len(box) != 4:
                continue

            if "колёс" in desc_l or "колес" in desc_l or "koles" in desc_l:
                continue

            has_wm_marker = any(m in desc_l for m in wm_markers)
            if any(fp in desc_l for fp in scene_false_positives) and not has_wm_marker:
                logger.info(f"Skipping AI false positive '{desc}'")
                continue

            try:
                ymin, xmin, ymax, xmax = [float(v) for v in box]
            except (TypeError, ValueError):
                continue

            x1 = max(0, int(xmin * orig_w / 1000.0) - 2)
            y1 = max(0, int(ymin * orig_h / 1000.0) - 2)
            x2 = min(orig_w, int(xmax * orig_w / 1000.0) + 2)
            y2 = min(orig_h, int(ymax * orig_h / 1000.0) + 2)
            bw = x2 - x1
            bh = y2 - y1
            if bw < 8 or bh < 8:
                continue

            area_ratio = (bw * bh) / max(1, orig_w * orig_h)
            if area_ratio > 0.25:
                logger.info(f"Skipping oversized AI box '{desc}': {bw}x{bh} ({area_ratio*100:.1f}%)")
                continue
            if bw > orig_w * 0.92 and bh > orig_h * 0.28:
                continue

            wm_type = str(item.get("type") or "text_overlay").lower()
            if wm_type not in {"text_overlay", "logo_badge", "timestamp", "border_banner"}:
                wm_type = "text_overlay"

            is_transparent = bool(item.get("is_transparent", wm_type == "text_overlay"))
            boxes.append({
                "x1": x1,
                "y1": y1,
                "x2": x2,
                "y2": y2,
                "type": wm_type,
                "is_transparent": is_transparent,
                "description": desc,
            })
            logger.info(
                f"Video AI detected [{wm_type}, trans={is_transparent}] '{desc}': "
                f"({x1},{y1})-({x2},{y2}) [{bw}x{bh}]"
            )
        return boxes

    @staticmethod
    def _cluster_ai_detections(
        per_frame_detections: List[Tuple[int, List[WatermarkBox]]],
        orig_w: int,
        orig_h: int,
    ) -> List[WatermarkBox]:
        """Merge overlapping AI boxes detected across sampled frames while preserving frame indices."""
        flat: List[Dict[str, Any]] = []
        for s_idx, boxes in per_frame_detections:
            for b in boxes:
                item = dict(b)
                item["sample_indices"] = {s_idx}
                flat.append(item)

        if not flat:
            return []

        merged: List[Dict[str, Any]] = []
        gap = max(14, int(min(orig_w, orig_h) * 0.02))

        for item in flat:
            matched = None
            for m in merged:
                if (
                    item["x1"] - gap <= m["x2"]
                    and item["x2"] + gap >= m["x1"]
                    and item["y1"] - gap <= m["y2"]
                    and item["y2"] + gap >= m["y1"]
                ):
                    matched = m
                    break
            if matched is not None:
                matched["x1"] = min(matched["x1"], item["x1"])
                matched["y1"] = min(matched["y1"], item["y1"])
                matched["x2"] = max(matched["x2"], item["x2"])
                matched["y2"] = max(matched["y2"], item["y2"])
                matched["sample_indices"].update(item["sample_indices"])
                if item["type"] == "logo_badge":
                    matched["type"] = "logo_badge"
                matched["is_transparent"] = matched["is_transparent"] or item["is_transparent"]
            else:
                merged.append(item)

        # Final clamp & area safety guard
        out: List[WatermarkBox] = []
        frame_area = max(1, orig_w * orig_h)
        for m in merged:
            bw = m["x2"] - m["x1"]
            bh = m["y2"] - m["y1"]
            if (bw * bh) / frame_area <= 0.25:
                out.append(m)
        return out

    # ------------------------------------------------------------------
    # Conservative OpenCV Fallback (ONLY if AI client is absent/failed)
    # ------------------------------------------------------------------

    @staticmethod
    def _conservative_temporal_fallback(
        sampled: List[Tuple[int, np.ndarray]],
        orig_w: int,
        orig_h: int,
    ) -> List[WatermarkBox]:
        """
        Ultra-conservative multi-frame stationary stroke detector used ONLY when AI Vision is unavailable.
        Requires >= 6 frames with real background motion so stationary road/building textures
        are NEVER falsely smeared.
        """
        if not _OPENCV_AVAILABLE or len(sampled) < 6:
            return []

        grays = [cv2.cvtColor(f, cv2.COLOR_BGR2GRAY) for _, f in sampled]
        motion_scores = [
            float(np.mean(np.abs(grays[i + 1].astype(np.float32) - grays[i].astype(np.float32))))
            for i in range(len(grays) - 1)
        ]
        # Require real scene motion across at least half the frame pairs; otherwise do not guess
        if sum(1 for m in motion_scores if m >= 4.0) < max(3, len(motion_scores) // 2):
            return []

        k7 = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))
        k3 = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
        top_stack = []
        blk_stack = []
        grad_stack = []
        for g in grays:
            top_stack.append(cv2.morphologyEx(g, cv2.MORPH_TOPHAT, k7))
            blk_stack.append(cv2.morphologyEx(g, cv2.MORPH_BLACKHAT, k7))
            grad_stack.append(cv2.morphologyEx(g, cv2.MORPH_GRADIENT, k3))

        # 18th percentile across all frames: only pixels that NEVER vanish stay lit
        p_top = np.percentile(np.stack(top_stack, axis=0), 18, axis=0)
        p_blk = np.percentile(np.stack(blk_stack, axis=0), 18, axis=0)
        p_grd = np.percentile(np.stack(grad_stack, axis=0), 18, axis=0)

        # Also check temporal low-std of pixel intensity (stationary bright/dark text)
        g_stack = np.stack(grays, axis=0).astype(np.float32)
        t_std = np.std(g_stack, axis=0)

        stroke_map = np.where(
            ((p_top > 18) | (p_blk > 20)) & (p_grd > 14) & (t_std < 22.0),
            np.uint8(255),
            np.uint8(0),
        )

        # Group nearby text-like components
        k_merge = cv2.getStructuringElement(cv2.MORPH_RECT, (25, 9))
        clustered = cv2.dilate(stroke_map, k_merge, iterations=1)
        num_labels, _, stats, _ = cv2.connectedComponentsWithStats(clustered)

        boxes: List[WatermarkBox] = []
        frame_area = max(1, orig_w * orig_h)
        for i in range(1, num_labels):
            x = int(stats[i, cv2.CC_STAT_LEFT])
            y = int(stats[i, cv2.CC_STAT_TOP])
            bw = int(stats[i, cv2.CC_STAT_WIDTH])
            bh = int(stats[i, cv2.CC_STAT_HEIGHT])
            area = int(stats[i, cv2.CC_STAT_AREA])
            if bw < 24 or bh < 10 or bh > int(orig_h * 0.16):
                continue
            if (bw * bh) / frame_area > 0.06:
                continue
            # Check stroke density inside the original stroke_map
            roi_strokes = stroke_map[y : y + bh, x : x + bw]
            s_px = cv2.countNonZero(roi_strokes)
            density = s_px / max(1, bw * bh)
            if 0.04 <= density <= 0.65 and area >= 150:
                boxes.append({
                    "x1": max(0, x - 4),
                    "y1": max(0, y - 4),
                    "x2": min(orig_w, x + bw + 4),
                    "y2": min(orig_h, y + bh + 4),
                    "type": "text_overlay",
                    "is_transparent": True,
                    "description": "stationary_temporal_text",
                    "sample_indices": set(range(len(sampled))),
                })
                logger.info(
                    f"Conservative temporal fallback confirmed stationary watermark: ({x},{y},{bw},{bh})"
                )
        return boxes

    # ------------------------------------------------------------------
    # Exact Pixel-Level Mask Extraction & Active-Frame Verification
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_tight_mask_and_template(
        sampled: List[Tuple[int, np.ndarray]],
        wm: WatermarkBox,
        orig_w: int,
        orig_h: int,
    ) -> Optional[Dict[str, Any]]:
        """
        Build a razor-sharp pixel mask (NOT a box) for one watermark inside a padded ROI,
        along with a reference edge/stroke template for per-frame presence gating.
        """
        x1, y1, x2, y2 = wm["x1"], wm["y1"], wm["x2"], wm["y2"]
        bw, bh = x2 - x1, y2 - y1
        if bw < 6 or bh < 6:
            return None

        # Context pad for temporal donor matching & background sampling
        ctx_pad = 64
        rx1 = max(0, x1 - ctx_pad)
        ry1 = max(0, y1 - ctx_pad)
        rx2 = min(orig_w, x2 + ctx_pad)
        ry2 = min(orig_h, y2 + ctx_pad)
        rw, rh = rx2 - rx1, ry2 - ry1
        if rw < 16 or rh < 16:
            return None

        # Tight local coordinates of the watermark box inside ROI
        tx1, ty1 = x1 - rx1, y1 - ry1
        tx2, ty2 = x2 - rx1, y2 - ry1

        rois = [f[ry1:ry2, rx1:rx2] for _, f in sampled]
        anchor_indices = sorted(wm.get("sample_indices") or {0})
        anchor_idx = anchor_indices[0] if 0 <= anchor_indices[0] < len(rois) else 0

        # Find all sampled frames where this watermark is actually present
        # Compare gradient magnitude inside tight box vs anchor frame
        anchor_gray = cv2.cvtColor(rois[anchor_idx], cv2.COLOR_BGR2GRAY)
        anchor_edges = cv2.Canny(anchor_gray[ty1:ty2, tx1:tx2], 40, 130)
        anchor_edge_px = max(1, cv2.countNonZero(anchor_edges))

        matching_rois: List[np.ndarray] = []
        matching_sample_pos: List[int] = []
        for idx, r in enumerate(rois):
            if idx in wm.get("sample_indices", set()):
                matching_rois.append(r)
                matching_sample_pos.append(idx)
                continue
            g = cv2.cvtColor(r, cv2.COLOR_BGR2GRAY)
            edges = cv2.Canny(g[ty1:ty2, tx1:tx2], 40, 130)
            overlap = cv2.countNonZero(cv2.bitwise_and(anchor_edges, cv2.dilate(edges, np.ones((3, 3), np.uint8))))
            if (overlap / anchor_edge_px) >= 0.38:
                matching_rois.append(r)
                matching_sample_pos.append(idx)

        if not matching_rois:
            matching_rois = [rois[anchor_idx]]
            matching_sample_pos = [anchor_idx]

        # Check if background moves across matching frames
        m_grays = [cv2.cvtColor(r, cv2.COLOR_BGR2GRAY) for r in matching_rois]
        has_motion = False
        if len(m_grays) >= 3:
            diffs = [
                float(np.mean(np.abs(m_grays[i + 1].astype(np.float32) - m_grays[i].astype(np.float32))))
                for i in range(len(m_grays) - 1)
            ]
            has_motion = max(diffs) >= 2.5

        tight_box_mask = np.zeros((rh, rw), dtype=np.uint8)
        tight_box_mask[ty1:ty2, tx1:tx2] = 255

        wm_type = wm["type"]
        mask_roi = np.zeros((rh, rw), dtype=np.uint8)

        # Compact opaque graphic blocks (e.g. TimeMark mini-map) mislabeled as text_overlay -> treat as logo_badge
        aspect = bw / max(1, bh)
        if wm_type == "text_overlay" and not wm["is_transparent"] and 0.45 <= aspect <= 2.2 and bw >= 90 and bh >= 90:
            wm_type = "logo_badge"

        if wm_type == "logo_badge":
            # Expand tight_box by 4px to cover anti-aliased badge borders/rings completely
            b_tx1 = max(0, tx1 - 4)
            b_ty1 = max(0, ty1 - 4)
            b_tx2 = min(rw, tx2 + 4)
            b_ty2 = min(rh, ty2 + 4)
            # Segment exact solid badge silhouette (NOT padded rectangle)
            mask_roi = VideoWatermarkCleaner._segment_badge_silhouette(
                matching_rois, (b_tx1, b_ty1, b_tx2, b_ty2), has_motion
            )
            # If hollow/text logo inside box, refine with stroke mask
            if cv2.countNonZero(mask_roi) < max(20, int(bw * bh * 0.08)):
                mask_roi = VideoWatermarkCleaner._extract_precision_strokes(
                    matching_rois, (tx1, ty1, tx2, ty2), has_motion
                )
        else:
            # Text overlay, timestamp, or border text
            mask_roi = VideoWatermarkCleaner._extract_precision_strokes(
                matching_rois, (tx1, ty1, tx2, ty2), has_motion
            )

        # Restrict strictly to tight AI box (+5px for badges to enclose outer border rings, +2px for text)
        gate_pad = 5 if wm_type == "logo_badge" else 2
        strict_box = np.zeros((rh, rw), dtype=np.uint8)
        strict_box[max(0, ty1 - gate_pad) : min(rh, ty2 + gate_pad), max(0, tx1 - gate_pad) : min(rw, tx2 + gate_pad)] = 255
        mask_roi = cv2.bitwise_and(mask_roi, strict_box)

        nonzero = cv2.countNonZero(mask_roi)
        if nonzero < 12:
            return None

        # Prepare reference edge & stroke template for fast per-frame presence verification
        ref_grad = cv2.morphologyEx(anchor_gray, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8))
        ref_bin = (ref_grad > 22).astype(np.uint8) * 255
        ref_bin = cv2.bitwise_and(ref_bin, mask_roi)
        ref_stroke_count = max(1, cv2.countNonZero(ref_bin))

        # Check whether watermark appeared in ALL sampled scenes or only specific segments
        always_present = len(matching_sample_pos) >= max(1, len(sampled) - 1)

        return {
            "rx1": rx1,
            "ry1": ry1,
            "rx2": rx2,
            "ry2": ry2,
            "tx1": tx1,
            "ty1": ty1,
            "tx2": tx2,
            "ty2": ty2,
            "mask": mask_roi,  # uint8 (rh, rw), 255 on exact watermark pixels
            "type": wm_type,
            "is_transparent": wm["is_transparent"],
            "description": wm["description"],
            "always_present": always_present,
            "ref_edges": ref_bin,
            "ref_edge_count": ref_stroke_count,
            "anchor_roi": rois[anchor_idx].copy(),
            "_donor_cache": VideoWatermarkCleaner._build_donor_cache(mask_roi),
        }

    @staticmethod
    def _extract_precision_strokes(
        rois: List[np.ndarray],
        tight_box: Tuple[int, int, int, int],
        has_motion: bool,
    ) -> np.ndarray:
        """Extract crisp text/icon strokes inside tight_box without capturing background clutter."""
        rh, rw = rois[0].shape[:2]
        tx1, ty1, tx2, ty2 = tight_box
        k_small = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))
        k_med = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (13, 13))
        k_grad = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))

        tops_s, tops_m, blks_s, grds = [], [], [], []
        for r in rois:
            g = cv2.cvtColor(r, cv2.COLOR_BGR2GRAY)
            tops_s.append(cv2.morphologyEx(g, cv2.MORPH_TOPHAT, k_small))
            tops_m.append(cv2.morphologyEx(g, cv2.MORPH_TOPHAT, k_med))
            blks_s.append(cv2.morphologyEx(g, cv2.MORPH_BLACKHAT, k_small))
            grds.append(cv2.morphologyEx(g, cv2.MORPH_GRADIENT, k_grad))

        if len(rois) >= 3 and has_motion:
            pt7 = np.percentile(np.stack(tops_s, axis=0), 22, axis=0)
            pt13 = np.percentile(np.stack(tops_m, axis=0), 22, axis=0)
            pb7 = np.percentile(np.stack(blks_s, axis=0), 22, axis=0)
            pgr = np.percentile(np.stack(grds, axis=0), 22, axis=0)
            raw = (pt7 > 11) | (pt13 > 16) | (pb7 > 16) | ((pgr > 18) & ((pt7 > 7) | (pb7 > 7)))
        else:
            t = np.maximum(tops_s[0], tops_m[0])
            b = blks_s[0]
            gr = grds[0]
            # Also include colored high-saturation strokes inside tight box
            hsv = cv2.cvtColor(rois[0], cv2.COLOR_BGR2HSV)
            sat = hsv[:, :, 1]
            raw = (t > 20) | (b > 22) | ((gr > 30) & ((t > 12) | (b > 12))) | ((sat > 115) & (gr > 14))

        mask = np.where(raw, np.uint8(255), np.uint8(0))
        # Zero outside tight box (+2px) before connected components so surrounding scene never leaks in
        box_gate = np.zeros((rh, rw), dtype=np.uint8)
        box_gate[max(0, ty1 - 2) : min(rh, ty2 + 2), max(0, tx1 - 2) : min(rw, tx2 + 2)] = 255
        mask = cv2.bitwise_and(mask, box_gate)

        num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(mask)
        if num_labels <= 1:
            return np.zeros((rh, rw), dtype=np.uint8)

        tb_area = max(1, (tx2 - tx1) * (ty2 - ty1))
        clean = np.zeros((rh, rw), dtype=np.uint8)
        for i in range(1, num_labels):
            area = int(stats[i, cv2.CC_STAT_AREA])
            cw = int(stats[i, cv2.CC_STAT_WIDTH])
            ch = int(stats[i, cv2.CC_STAT_HEIGHT])
            if area < 4:
                continue
            # Reject huge solid background segments inside large boxes
            if tb_area > 4000 and area > tb_area * 0.40:
                continue
            if (ty2 - ty1) > 45 and ch > (ty2 - ty1) * 0.92 and cw <= 8:
                continue
            clean[labels == i] = 255

        if cv2.countNonZero(clean) < 10:
            return np.zeros((rh, rw), dtype=np.uint8)

        # Tight 1.5px dilation to cover anti-aliased fringes cleanly without bloating
        d_k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
        return cv2.dilate(clean, d_k, iterations=1)

    @staticmethod
    def _segment_badge_silhouette(
        rois: List[np.ndarray],
        tight_box: Tuple[int, int, int, int],
        has_motion: bool,
    ) -> np.ndarray:
        """Segment the exact silhouette of a solid opaque badge/logo without padding it to a rectangle."""
        rh, rw = rois[0].shape[:2]
        tx1, ty1, tx2, ty2 = tight_box
        bw = max(1, tx2 - tx1)
        bh = max(1, ty2 - ty1)

        mask = np.zeros((rh, rw), dtype=np.uint8)

        # 1. If background moves, low-temporal-std pixels inside tight_box pinpoint the static badge
        if len(rois) >= 3 and has_motion:
            stack = np.stack([cv2.cvtColor(r, cv2.COLOR_BGR2GRAY).astype(np.float32) for r in rois], axis=0)
            t_std = np.std(stack, axis=0)
            # Measure background motion std in outer border ring
            ring = np.ones((rh, rw), dtype=bool)
            ring[max(0, ty1 - 4) : min(rh, ty2 + 4), max(0, tx1 - 4) : min(rw, tx2 + 4)] = False
            border_std = float(np.median(t_std[ring])) if np.any(ring) else 12.0
            thresh = max(3.5, min(14.0, border_std * 0.42))
            static_mask = np.where(t_std <= thresh, np.uint8(255), np.uint8(0))
            box_gate = np.zeros((rh, rw), dtype=np.uint8)
            box_gate[ty1:ty2, tx1:tx2] = 255
            static_mask = cv2.bitwise_and(static_mask, box_gate)
            static_mask = cv2.morphologyEx(static_mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
            if cv2.countNonZero(static_mask) >= bw * bh * 0.12:
                d_k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
                return cv2.dilate(static_mask, d_k, iterations=1)

        # 2. GrabCut initialized with tight_box as probable foreground & outer context ring as background
        try:
            gc_mask = np.full((rh, rw), cv2.GC_BGD, dtype=np.uint8)
            gc_mask[max(0, ty1 - 2) : min(rh, ty2 + 2), max(0, tx1 - 2) : min(rw, tx2 + 2)] = cv2.GC_PR_FGD
            # Center 40% core is likely foreground
            cx1 = tx1 + bw // 4
            cx2 = tx2 - bw // 4
            cy1 = ty1 + bh // 4
            cy2 = ty2 - bh // 4
            if cx2 > cx1 and cy2 > cy1:
                gc_mask[cy1:cy2, cx1:cx2] = cv2.GC_PR_FGD
            bgd_model = np.zeros((1, 65), np.float64)
            fgd_model = np.zeros((1, 65), np.float64)
            cv2.grabCut(rois[0], gc_mask, None, bgd_model, fgd_model, 3, cv2.GC_INIT_WITH_MASK)
            fg = np.where((gc_mask == cv2.GC_FGD) | (gc_mask == cv2.GC_PR_FGD), np.uint8(255), np.uint8(0))
            fg = cv2.morphologyEx(fg, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
            if cv2.countNonZero(fg) >= bw * bh * 0.12:
                d_k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
                return cv2.dilate(fg, d_k, iterations=1)
        except Exception:
            pass

        # 3. Fallback: inner elliptical/rounded mask inside tight_box (never inflated!)
        cv2.ellipse(
            mask,
            (tx1 + bw // 2, ty1 + bh // 2),
            (max(2, bw // 2), max(2, bh // 2)),
            0, 0, 360, 255, -1,
        )
        return mask

    # ------------------------------------------------------------------
    # Spatio-Temporal Artifact-Free Frame Reconstruction
    # ------------------------------------------------------------------

    @staticmethod
    def _is_watermark_present_on_frame(frame_bgr: np.ndarray, spec: Dict[str, Any]) -> bool:
        """Fast check whether this watermark actually exists on the current frame (gates compilation cuts)."""
        if spec["always_present"]:
            return True

        roi = frame_bgr[spec["ry1"] : spec["ry2"], spec["rx1"] : spec["rx2"]]
        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
        cur_grad = cv2.morphologyEx(gray, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8))
        cur_bin = np.where(cur_grad > 18, np.uint8(255), np.uint8(0))
        cur_bin = cv2.dilate(cur_bin, np.ones((3, 3), np.uint8), iterations=1)

        overlap = cv2.countNonZero(cv2.bitwise_and(spec["ref_edges"], cur_bin))
        edge_recall = overlap / spec["ref_edge_count"]
        if edge_recall >= 0.34:
            return True

        # Also check intensity correlation inside tight box for low-contrast opaque badges
        tx1, ty1, tx2, ty2 = spec["tx1"], spec["ty1"], spec["tx2"], spec["ty2"]
        a_patch = spec["anchor_roi"][ty1:ty2, tx1:tx2]
        c_patch = roi[ty1:ty2, tx1:tx2]
        if a_patch.size > 0 and c_patch.shape == a_patch.shape:
            mad = float(np.mean(np.abs(a_patch.astype(np.float32) - c_patch.astype(np.float32))))
            if mad < 18.0:
                return True

        return False

    @staticmethod
    def _build_donor_cache(mask: np.ndarray) -> Optional[Dict[str, Any]]:
        """Precompute static context ring and alignment template mask once per watermark spec."""
        if not _OPENCV_AVAILABLE or cv2 is None:
            return None
        rh, rw = mask.shape[:2]
        k_outer = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (21, 21))
        k_inner = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        ctx_ring = cv2.subtract(cv2.dilate(mask, k_outer), cv2.dilate(mask, k_inner))
        if cv2.countNonZero(ctx_ring) < 40:
            return None
        use_half = (rw >= 96 and rh >= 64)
        ring_s = cv2.resize(ctx_ring, (rw // 2, rh // 2), interpolation=cv2.INTER_NEAREST) if use_half else ctx_ring
        sh, sw = ring_s.shape[:2]
        pad_search = min(max(18, min(sh, sw) // 3), max(4, (min(sh, sw) - 16) // 2))
        if sh <= pad_search * 2 + 8 or sw <= pad_search * 2 + 8:
            return None
        tpl_mask = (ring_s[pad_search:-pad_search, pad_search:-pad_search] > 0).astype(np.uint8) * 255
        if cv2.countNonZero(tpl_mask) < 25:
            return None
        return {
            "ctx_ring": ctx_ring,
            "ring_bool": ctx_ring > 0,
            "mask_bool": mask > 0,
            "use_half": use_half,
            "sh": sh,
            "sw": sw,
            "pad_search": pad_search,
            "tpl_mask": tpl_mask,
        }

    @staticmethod
    def _try_temporal_donor_fill(
        cur_roi: np.ndarray,
        mask: np.ndarray,
        donor_rois: List[np.ndarray],
    ) -> Tuple[np.ndarray, np.ndarray]:
        """
        Attempt to fill masked watermark pixels using real unoccluded background pixels
        from motion-aligned adjacent frames.
        Returns (filled_roi, remaining_unfilled_mask).
        """
        rh, rw = cur_roi.shape[:2]
        remaining = mask.copy()
        out = cur_roi.copy()
        if not donor_rois:
            return out, remaining

        # Context ring around mask used for motion alignment
        k_outer = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (21, 21))
        k_inner = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        ctx_ring = cv2.subtract(cv2.dilate(mask, k_outer), cv2.dilate(mask, k_inner))
        ring_px = cv2.countNonZero(ctx_ring)
        if ring_px < 40:
            return out, remaining

        cur_gray = cv2.cvtColor(cur_roi, cv2.COLOR_BGR2GRAY).astype(np.float32)
        ring_bool = ctx_ring > 0
        cur_ring_mean = float(np.mean(cur_gray[ring_bool]))

        # Downscale factor 0.5 for ultra-fast alignment if ROI is sizeable
        use_half = (rw >= 96 and rh >= 64)
        if use_half:
            cur_s = cv2.resize(cur_gray, (rw // 2, rh // 2), interpolation=cv2.INTER_AREA)
            ring_s = cv2.resize(ctx_ring, (rw // 2, rh // 2), interpolation=cv2.INTER_NEAREST)
        else:
            cur_s = cur_gray
            ring_s = ctx_ring

        # Crop central template from cur_s (leaving generous margin for up to 60-90px motion shift)
        sh, sw = cur_s.shape[:2]
        pad_search = min(max(18, min(sh, sw) // 3), max(4, (min(sh, sw) - 16) // 2))
        if sh <= pad_search * 2 + 8 or sw <= pad_search * 2 + 8:
            return out, remaining

        tpl = cur_s[pad_search:-pad_search, pad_search:-pad_search]
        tpl_mask = (ring_s[pad_search:-pad_search, pad_search:-pad_search] > 0).astype(np.uint8) * 255
        if cv2.countNonZero(tpl_mask) < 25:
            return out, remaining

        # Accumulate valid aligned donor pixels weighted by alignment confidence
        accum_bgr = np.zeros((rh, rw, 3), dtype=np.float32)
        accum_w = np.zeros((rh, rw), dtype=np.float32)
        mask_bool = mask > 0

        for d_roi in donor_rois:
            if d_roi.shape != cur_roi.shape:
                continue
            d_gray = cv2.cvtColor(d_roi, cv2.COLOR_BGR2GRAY).astype(np.float32)
            # Reject scene cuts
            if abs(float(np.mean(d_gray[ring_bool])) - cur_ring_mean) > 40.0:
                continue

            d_s = cv2.resize(d_gray, (sw, sh), interpolation=cv2.INTER_AREA) if use_half else d_gray
            try:
                res = cv2.matchTemplate(d_s, tpl, cv2.TM_CCORR_NORMED, mask=tpl_mask)
            except Exception:
                continue
            if not np.isfinite(res).all():
                continue

            _, max_val, _, max_loc = cv2.minMaxLoc(res)
            if max_val < 0.90:
                continue

            # Shift from cur to donor in full ROI coordinates
            scale = 2.0 if use_half else 1.0
            dx_d = (max_loc[0] - pad_search) * scale
            dy_d = (max_loc[1] - pad_search) * scale
            shift_mag = float(np.hypot(dx_d, dy_d))
            if shift_mag < 3.0:
                continue

            # Warp donor ROI back to align with cur_roi: sample donor at (x + dx_d, y + dy_d)
            M = np.float32([[1.0, 0.0, -dx_d], [0.0, 1.0, -dy_d]])
            warped_d = cv2.warpAffine(d_roi, M, (rw, rh), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
            # Also warp the watermark mask: pixels where warped watermark lands are STILL occluded in donor!
            warped_wm = cv2.warpAffine(mask, M, (rw, rh), flags=cv2.INTER_NEAREST, borderValue=255)
            valid_donor = mask_bool & (warped_wm == 0)
            if not np.any(valid_donor):
                continue

            # Verify aligned ring error & match brightness gain
            warped_d_f = warped_d.astype(np.float32)
            ring_err = float(np.mean(np.abs(warped_d_f[ring_bool] - cur_roi[ring_bool].astype(np.float32))))
            if ring_err > 18.0:
                continue

            # Color-balance gain correction per channel on the unmasked ring
            cur_mean_c = np.mean(cur_roi[ring_bool], axis=0)
            don_mean_c = np.mean(warped_d_f[ring_bool], axis=0)
            warped_balanced = np.clip(warped_d_f + (cur_mean_c - don_mean_c), 0, 255)

            conf = max(0.1, (max_val - 0.85) * 6.0)
            accum_bgr[valid_donor] += warped_balanced[valid_donor] * conf
            accum_w[valid_donor] += conf

        filled_px = accum_w > 0
        if np.any(filled_px):
            out_f = out.astype(np.float32)
            out_f[filled_px] = accum_bgr[filled_px] / accum_w[filled_px, None]
            out = np.clip(out_f, 0, 255).astype(np.uint8)
            remaining[filled_px] = 0

        return out, remaining

    @staticmethod
    def _spatial_inpaint_artifact_free(
        roi_bgr: np.ndarray,
        mask: np.ndarray,
        is_transparent: bool,
    ) -> np.ndarray:
        """
        Clean, texture-preserving spatial inpainting with zero rectangular smearing:
        1. For translucent overlays, gently attenuate watermark brightness/color delta first.
        2. Blend Navier-Stokes (smooth gradients) + TELEA (sharp edges).
        3. Match surrounding micro-grain inside thicker filled patches so no plastic blur appears.
        4. Soft 1.5px feathered blend at mask boundary.
        """
        if cv2.countNonZero(mask) == 0:
            return roi_bgr

        work = roi_bgr.copy()
        rh, rw = work.shape[:2]

        # Compute distance transform to distinguish thin strokes from larger opaque areas
        dist = cv2.distanceTransform(mask, cv2.DIST_L2, 3)
        max_dist = float(np.max(dist))

        # 1. Dual Navier-Stokes + TELEA inpainting
        inpaint_rad = 3 if max_dist <= 6.0 else 4
        ns_res = cv2.inpaint(work, mask, inpaint_rad, cv2.INPAINT_NS)
        telea_res = cv2.inpaint(work, mask, inpaint_rad, cv2.INPAINT_TELEA)
        inpainted = np.clip(
            0.60 * ns_res.astype(np.float32) + 0.40 * telea_res.astype(np.float32),
            0,
            255,
        )

        # 2. For semi-transparent text/logos: blend recovered underlying signal where visible
        if is_transparent and max_dist <= 7.0:
            # Check if original pixels inside mask correlate with inpainted base + positive/negative tint
            orig_f = work.astype(np.float32)
            # Only restore detail where stroke contrast is moderate (translucent, not solid opaque)
            diff_luma = np.abs(orig_f - inpainted)
            translucent_px = (mask > 0) & (np.max(diff_luma, axis=2) < 95.0)
            if np.any(translucent_px):
                # Subtle detail preservation from high-pass of original minus smooth stroke
                orig_hp = orig_f - cv2.GaussianBlur(orig_f, (5, 5), 0)
                inpainted[translucent_px] = np.clip(
                    inpainted[translucent_px] + 0.25 * orig_hp[translucent_px], 0, 255
                )

        # 3. Match natural film-grain texture in larger filled patches (> 5px radius) to eliminate plastic look
        if max_dist > 5.0:
            ring = cv2.subtract(
                cv2.dilate(mask, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (17, 17))),
                cv2.dilate(mask, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))),
            )
            if cv2.countNonZero(ring) > 30:
                gray_roi = cv2.cvtColor(work, cv2.COLOR_BGR2GRAY).astype(np.float32)
                hp = gray_roi - cv2.GaussianBlur(gray_roi, (5, 5), 0)
                grain_std = float(np.std(hp[ring > 0]))
                grain_std = min(6.5, max(0.5, grain_std * 0.75))
                rng = np.random.default_rng(42)
                noise = rng.normal(0.0, grain_std, size=(rh, rw, 1)).astype(np.float32)
                inner_weight = np.clip((dist - 2.0) / 4.0, 0.0, 1.0)[:, :, None]
                inpainted = np.clip(inpainted + noise * inner_weight, 0, 255)

        # 4. Soft feathered boundary blend so transitions are invisible
        alpha = cv2.GaussianBlur(mask.astype(np.float32) / 255.0, (3, 3), 0.8)
        alpha = np.maximum(alpha, (mask > 0).astype(np.float32) * 0.92)
        alpha_3 = alpha[:, :, None]

        blended = inpainted * alpha_3 + roi_bgr.astype(np.float32) * (1.0 - alpha_3)
        return np.clip(blended, 0, 255).astype(np.uint8)

    def _clean_frame_watermarks(
        self,
        frame_bgr: np.ndarray,
        specs: List[Dict[str, Any]],
        neighbor_frames: List[np.ndarray],
    ) -> np.ndarray:
        """Clean all active foreign watermarks on a single frame without touching clean background."""
        out = frame_bgr.copy()
        for spec in specs:
            if not self._is_watermark_present_on_frame(out, spec):
                continue

            rx1, ry1, rx2, ry2 = spec["rx1"], spec["ry1"], spec["rx2"], spec["ry2"]
            cur_roi = out[ry1:ry2, rx1:rx2]
            mask = spec["mask"]

            donor_rois = [nf[ry1:ry2, rx1:rx2] for nf in neighbor_frames]
            filled_roi, remaining = self._try_temporal_donor_fill(cur_roi, mask, donor_rois)

            if cv2.countNonZero(remaining) > 0:
                cleaned_roi = self._spatial_inpaint_artifact_free(
                    filled_roi, remaining, is_transparent=spec["is_transparent"]
                )
            else:
                # Feather-blend temporal fill smoothly along 2px edge
                alpha = cv2.GaussianBlur(mask.astype(np.float32) / 255.0, (3, 3), 0.7)[:, :, None]
                cleaned_roi = np.clip(
                    filled_roi.astype(np.float32) * alpha + cur_roi.astype(np.float32) * (1.0 - alpha),
                    0,
                    255,
                ).astype(np.uint8)

            out[ry1:ry2, rx1:rx2] = cleaned_roi
        return out

    # ------------------------------------------------------------------
    # Brand Badge Corner Selection & FFmpeg Encoding
    # ------------------------------------------------------------------

    def _select_video_badge_corner(
        self,
        sampled: List[Tuple[int, np.ndarray]],
        specs: List[Dict[str, Any]],
        width: int,
        height: int,
        custom_text: Optional[str] = None,
    ) -> str:
        """Choose the cleanest corner across up to 5 evenly spaced video frames (majority vote)."""
        if not sampled or not _OPENCV_AVAILABLE:
            return "bottom-right"
        try:
            badge_w, badge_h = self._get_badge_dims(width, height, custom_text)
            n = len(sampled)
            if n <= 5:
                picks = list(range(n))
            else:
                picks = sorted({int(round(p)) for p in np.linspace(0, n - 1, 5)})
            votes: Dict[str, int] = {}
            for idx in picks:
                preview = sampled[idx][1].copy()
                if specs:
                    preview = self._clean_frame_watermarks(preview, specs, [])
                c = self._select_corner(preview, badge_w=badge_w, badge_h=badge_h)
                votes[c] = votes.get(c, 0) + 1
            if not votes:
                return "bottom-right"
            # Tie-break prefers bottom-right, then top-right, top-left, bottom-left
            pref = {"bottom-right": 3, "top-right": 2, "top-left": 1, "bottom-left": 0}
            return max(votes.items(), key=lambda kv: (kv[1], pref.get(kv[0], 0)))[0]
        except Exception:
            return "bottom-right"

    async def process_video(
        self,
        video_path: str,
        output_path: Optional[str] = None,
        custom_text: Optional[str] = None,
        clean_foreign: bool = True,
    ) -> str:
        """
        Full async video cleaning & branding pipeline:
        1. Probe display dimensions & sample frames across all scenes.
        2. Detect foreign watermarks anywhere (corners, edges, center) via Vision AI
           (with conservative temporal-only fallback if AI is unavailable).
        3. Extract tight pixel masks + per-frame presence gating.
        4. If watermarks exist: stream frames through spatio-temporal cleaner into FFmpeg
           with our optimal-corner brand badge.
        5. If no foreign watermarks exist: fast single-pass FFmpeg badge overlay.
        6. Enforce Telegram 48 MB file-size limit.
        """
        vpath = Path(video_path)
        if not vpath.is_file():
            logger.warning(f"Video watermark: file not found {video_path}")
            return video_path

        ffmpeg_bin = self._find_ffmpeg()
        if not ffmpeg_bin:
            logger.warning("FFmpeg binary not found. Skipping video watermarking.")
            return video_path

        meta = await asyncio.to_thread(self.probe_video, video_path)
        width, height = meta["width"], meta["height"]
        fps = meta["fps"]

        sampled: List[Tuple[int, np.ndarray]] = []
        specs: List[Dict[str, Any]] = []

        if clean_foreign and _OPENCV_AVAILABLE:
            sampled = await asyncio.to_thread(
                self.sample_frames, video_path, width, height, 10, meta.get("rotation", 0)
            )
            if sampled:
                candidate_boxes: List[WatermarkBox] = []
                ai_succeeded = False
                if self._ai_client:
                    pick_pos = self._pick_diverse_scene_indices(sampled, max_picks=4)
                    ai_tasks = [
                        self._detect_frame_watermarks_ai(sampled[p][1], width, height)
                        for p in pick_pos
                    ]
                    ai_results = await asyncio.gather(*ai_tasks, return_exceptions=True)
                    ai_succeeded = any(isinstance(r, list) for r in ai_results)
                    per_frame: List[Tuple[int, List[WatermarkBox]]] = []
                    for p, res in zip(pick_pos, ai_results):
                        if isinstance(res, list) and res:
                            per_frame.append((p, res))
                    if per_frame:
                        candidate_boxes = self._cluster_ai_detections(per_frame, width, height)

                if not candidate_boxes and (not self._ai_client or not ai_succeeded):
                    candidate_boxes = await asyncio.to_thread(
                        self._conservative_temporal_fallback, sampled, width, height
                    )

                if candidate_boxes:
                    def _build_all_specs() -> List[Dict[str, Any]]:
                        built: List[Dict[str, Any]] = []
                        for box in candidate_boxes:
                            sp = self._extract_tight_mask_and_template(sampled, box, width, height)
                            if sp is not None:
                                built.append(sp)
                        return built

                    specs = await asyncio.to_thread(_build_all_specs)

        # Select cleanest corner for our brand badge (defaults to bottom-right unless cluttered)
        if not sampled and _OPENCV_AVAILABLE:
            sampled = await asyncio.to_thread(
                self.sample_frames, video_path, width, height, 3, meta.get("rotation", 0)
            )

        corner = await asyncio.to_thread(
            self._select_video_badge_corner, sampled, specs, width, height, custom_text
        )
        badge, pos_x, pos_y = self._create_badge(width, height, custom_text, corner)

        tmp_id = uuid.uuid4().hex[:10]
        badge_file = vpath.parent / f".tmp_badge_{tmp_id}.png"
        tmp_out = vpath.parent / f".tmp_wm_{tmp_id}.mp4"
        comp_out = vpath.parent / f".tmp_comp_{tmp_id}.mp4"

        try:
            await asyncio.to_thread(badge.save, str(badge_file), "PNG")

            if specs and _OPENCV_AVAILABLE:
                logger.info(
                    f"Cleaning {len(specs)} foreign watermark(s) spatio-temporally + overlaying badge ({corner}) "
                    f"on '{vpath.name}' ({width}x{height} @ {fps:.2f}fps)..."
                )
                ok = await asyncio.to_thread(
                    self._process_and_encode_streaming,
                    ffmpeg_bin,
                    str(vpath),
                    str(badge_file),
                    str(tmp_out),
                    width,
                    height,
                    fps,
                    pos_x,
                    pos_y,
                    specs,
                    self._audio_encode_args(meta),
                )
                if not ok:
                    logger.warning(f"Streaming clean failed for {vpath.name}, falling back to badge-only overlay.")
                    specs = []

            if not specs or not tmp_out.is_file() or tmp_out.stat().st_size == 0:
                logger.info(
                    f"Overlaying studio brand badge ({corner}) on '{vpath.name}' ({width}x{height})..."
                )
                cmd = [
                    ffmpeg_bin, "-y",
                    "-i", str(vpath),
                    "-i", str(badge_file),
                    "-filter_complex", f"[0:v]scale={width}:{height}:flags=lanczos[base];[base][1:v]overlay={pos_x}:{pos_y}[v]",
                    "-map", "[v]",
                    "-map", "0:a?",
                    "-c:v", "libx264",
                    "-crf", "22",
                    "-preset", "veryfast",
                    "-threads", "3",
                    "-pix_fmt", "yuv420p",
                    *self._audio_encode_args(meta),
                    "-movflags", "+faststart",
                    str(tmp_out),
                ]
                proc = await asyncio.create_subprocess_exec(
                    *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
                )
                _, stderr_bytes = await proc.communicate()
                if proc.returncode != 0:
                    logger.error(
                        f"FFmpeg badge overlay failed for {vpath.name} (code {proc.returncode}): "
                        f"{stderr_bytes.decode(errors='replace')[-400:]}"
                    )
                    return video_path

            # Telegram Bot API 50 MB limit guard (48 MB safety margin)
            max_telegram_bytes = 48 * 1024 * 1024
            if tmp_out.is_file() and tmp_out.stat().st_size > max_telegram_bytes:
                cur_mb = round(tmp_out.stat().st_size / (1024 * 1024), 1)
                logger.warning(f"Video '{vpath.name}' ({cur_mb} MB) exceeds 48 MB limit, compressing...")
                comp_cmd = [
                    ffmpeg_bin, "-y",
                    "-i", str(tmp_out),
                    "-c:v", "libx264",
                    "-crf", "27",
                    "-preset", "veryfast",
                    "-threads", "3",
                    "-pix_fmt", "yuv420p",
                    "-maxrate", "2200k",
                    "-bufsize", "4400k",
                    "-c:a", "aac",
                    "-b:a", "128k",
                    "-movflags", "+faststart",
                    str(comp_out),
                ]
                proc_c = await asyncio.create_subprocess_exec(
                    *comp_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
                )
                await proc_c.communicate()
                if proc_c.returncode == 0 and comp_out.is_file() and comp_out.stat().st_size > 0:
                    await asyncio.to_thread(os.replace, str(comp_out), str(tmp_out))

            target_out = Path(output_path) if output_path else vpath
            if not tmp_out.is_file() or tmp_out.stat().st_size == 0:
                logger.warning(f"Video watermark temp output missing/empty for {vpath.name}; keeping original.")
                return video_path
            await asyncio.to_thread(os.replace, str(tmp_out), str(target_out))
            logger.info(f"Successfully processed video watermark for: {target_out.name}")
            return str(target_out)

        except Exception as exc:
            logger.error(f"Failed video watermark pipeline for {video_path}: {exc}")
            return video_path
        finally:
            for p in (badge_file, tmp_out, comp_out):
                if p.exists():
                    try:
                        p.unlink()
                    except Exception:
                        pass
            gc.collect()

    def _process_and_encode_streaming(
        self,
        ffmpeg_bin: str,
        input_path: str,
        badge_path: str,
        output_path: str,
        width: int,
        height: int,
        fps: float,
        pos_x: int,
        pos_y: int,
        specs: List[Dict[str, Any]],
        audio_args: Optional[List[str]] = None,
    ) -> bool:
        """
        Decode raw BGR frames via FFmpeg stdout, clean active watermark masks using a rolling
        ±12-frame lookahead/lookback buffer (for temporal donor fill), and pipe cleaned frames
        into FFmpeg encoder with audio copy + brand badge overlay.
        """
        frame_bytes = width * height * 3
        dec_cmd = [
            ffmpeg_bin,
            "-v", "error",
            "-i", input_path,
            "-vf", f"scale={width}:{height}:flags=lanczos",
            "-f", "rawvideo",
            "-pix_fmt", "bgr24",
            "-",
        ]
        enc_cmd = [
            ffmpeg_bin, "-y",
            "-v", "error",
            "-f", "rawvideo",
            "-pix_fmt", "bgr24",
            "-s", f"{width}x{height}",
            "-r", f"{fps:.6f}",
            "-i", "-",
            "-i", input_path,
            "-i", badge_path,
            "-filter_complex", f"[0:v][2:v]overlay={pos_x}:{pos_y}[v]",
            "-map", "[v]",
            "-map", "1:a?",
            "-c:v", "libx264",
            "-crf", "22",
            "-preset", "veryfast",
            "-threads", "3",
            "-pix_fmt", "yuv420p",
            *(audio_args or ["-c:a", "copy"]),
            "-movflags", "+faststart",
            output_path,
        ]

        dec_proc = subprocess.Popen(dec_cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        enc_proc = subprocess.Popen(enc_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        lookback = 18
        lookahead = 18
        buf: deque[np.ndarray] = deque()
        cur_idx = 0

        def _read_exact() -> Optional[np.ndarray]:
            assert dec_proc.stdout is not None
            raw = dec_proc.stdout.read(frame_bytes)
            if not raw or len(raw) < frame_bytes:
                return None
            return np.frombuffer(raw, dtype=np.uint8).reshape((height, width, 3)).copy()

        def _cleanup_procs() -> None:
            for proc in (dec_proc, enc_proc):
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except Exception:
                            pass
                if proc.poll() is None:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    try:
                        proc.wait(timeout=5)
                    except Exception:
                        pass

        try:
            # Prime lookahead buffer
            for _ in range(lookahead + 1):
                fr = _read_exact()
                if fr is None:
                    break
                buf.append(fr)

            assert enc_proc.stdin is not None
            while cur_idx < len(buf):
                cur_frame = buf[cur_idx]
                neighbor_offsets = (-16, -10, -5, 5, 10, 16)
                neighbors = [
                    buf[cur_idx + off]
                    for off in neighbor_offsets
                    if 0 <= cur_idx + off < len(buf)
                ]
                cleaned = self._clean_frame_watermarks(cur_frame, specs, neighbors)
                enc_proc.stdin.write(cleaned.tobytes())

                nxt = _read_exact()
                if nxt is not None:
                    buf.append(nxt)
                if cur_idx >= lookback:
                    buf.popleft()
                else:
                    cur_idx += 1

                # When input ended, drain remaining lookahead frames
                if nxt is None and len(buf) == cur_idx:
                    break

            enc_proc.stdin.close()
            dec_proc.communicate(timeout=30)
            _, enc_err = enc_proc.communicate(timeout=180)
            if dec_proc.returncode != 0:
                logger.debug(f"FFmpeg decode exited with code {dec_proc.returncode}")
            if enc_proc.returncode != 0:
                logger.error(f"FFmpeg encode stderr: {enc_err.decode(errors='replace')[-400:]}")
                return False
            return True
        except Exception as err:
            logger.error(f"Streaming frame loop error: {err}")
            return False
        finally:
            _cleanup_procs()
