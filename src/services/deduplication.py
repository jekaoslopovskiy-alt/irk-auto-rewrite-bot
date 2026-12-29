"""Deduplication Service for traffic news, incident reports, photos, and videos.

Multi-layer deduplication architecture:
1. Photo perceptual signatures: dHash + pHash + 70% center-crop dHash (catches
   re-compressed, cropped, and re-watermarked images).
2. Video perceptual signatures: 6-keyframe full + center-crop dHash + duration
   with all-pairs frame matching (catches trimmed, re-encoded, and watermarked
   duplicate videos, plus video-vs-photo cross-matching).
3. Russian text normalization + Snowball-style stemming + SHA-256 fingerprint +
   stemmed TF-IDF cosine similarity + overlap coefficient (handles short Telegram
   captions vs long RSS articles).
4. Gray-zone semantic AI verification via LLM for paraphrased news events across
   different regional sources (e.g., irkdtp vs irk.ru vs ircity_ru).
"""

from __future__ import annotations

import asyncio
from collections import Counter
import datetime
from functools import lru_cache
import hashlib
import json
import math
import re
from pathlib import Path
from types import MappingProxyType
from typing import AbstractSet, Any, Dict, List, Mapping, Optional, Set, Tuple, Union

import httpx
import numpy as np
from loguru import logger
from openai import AsyncOpenAI
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import Settings, get_settings
from src.services.llm_client import build_async_openai_client
from src.database.models import MediaItem, ModerationStatus, Post

try:
    import cv2
    _OPENCV_AVAILABLE = True
except ImportError:
    _OPENCV_AVAILABLE = False


# Hyper-common Russian function words & boilerplate traffic-channel tokens excluded from rare-entity overlap
_STOPWORDS_RU: Set[str] = {
    "и", "в", "во", "на", "по", "с", "со", "к", "ко", "о", "об", "от", "до",
    "за", "из", "у", "при", "для", "под", "над", "без", "через", "после", "перед",
    "не", "ни", "но", "а", "или", "да", "же", "бы", "ли", "то", "что", "как",
    "это", "этот", "эта", "эти", "того", "том", "тем", "все", "всё", "вся",
    "уже", "еще", "ещё", "так", "там", "тут", "здесь", "где", "когда", "кто",
    "его", "ее", "её", "их", "он", "она", "они", "мы", "вы", "я", "свой",
    "быть", "был", "была", "были", "будет", "стал", "стала", "стали", "есть",
    "год", "года", "году", "лет", "день", "дня", "час", "часа", "минут",
    "сегодня", "вчера", "завтра", "утром", "днем", "днём", "вечером", "ночью",
    "очень", "только", "просто", "можно", "нужно", "надо", "более", "пока",
    "сообщает", "сообщают", "сообщили", "пишет", "пишут", "рассказали", "стало",
    "известно", "подробнее", "читайте", "смотрите", "фото", "видео",
}

_GENERIC_REGIONAL_STEMS: Set[str] = {
    "иркутск", "област", "город", "улиц", "дорог", "трасс", "тракт",
    "дтп", "авар", "машин", "авто", "автомобил", "водител", "пассажир",
    "происшеств", "инцидент", "случ", "движен", "место", "сторон", "участк",
}

_IDF_UNIQUE: float = math.log(3.0 / 2.0) + 1.0

_CHANNEL_BOILERPLATE_RE = re.compile(
    r"(https?://\S+|t\.me/\S+|max\.ru/\S+|vk\.com/\S+|@\w+|#\w+"
    r"|читайте\s+ircity\s+в\s+ма[xх]|первый\s+иркутский\s+в\s+max"
    r"|автомания|тачки\s+и\s+точка|подписаться|прислать\s+новость)",
    re.IGNORECASE,
)


def _stem_ru_word(word: str) -> str:
    """Lightweight Russian suffix stemmer (Snowball-style) + yo->e normalization."""
    w = word.lower().replace("ё", "е")
    if len(w) <= 3 or w.isdigit():
        return w

    # Strip common Russian noun/adj/verb endings iteratively
    for suffix in (
        "иями", "ями", "ами", "ость", "ости", "ение", "ения", "ание", "ания",
        "ого", "его", "ому", "ему", "ыми", "ими", "ая", "яя", "ое", "ее",
        "ые", "ие", "ый", "ий", "ой", "ей", "ом", "ем", "ам", "ям", "ах", "ях",
        "ов", "ев", "ив", "ть", "ся", "сь", "ла", "ло", "ли", "ет", "ут", "ют",
        "ит", "ат", "ят", "ал", "ил", "ел", "ул", "ую", "юю", "а", "я", "о", "е",
        "у", "ю", "ы", "и", "ь",
    ):
        if len(w) > len(suffix) + 2 and w.endswith(suffix):
            return w[: -len(suffix)]
    return w


def normalize_text(text: str) -> str:
    """Clean and normalize Russian/Latin text, removing channel tags, URLs, and boilerplate."""
    if not text:
        return ""
    clean = _CHANNEL_BOILERPLATE_RE.sub(" ", text)
    clean = clean.replace("ё", "е").replace("Ё", "Е")
    clean = re.sub(r"[^\w\s]", " ", clean, flags=re.UNICODE)
    clean = re.sub(r"\s+", " ", clean).strip().lower()
    return clean


def extract_stemmed_tokens(text: str) -> List[str]:
    """Return meaningful stemmed content tokens (filtering short noise & stop-words)."""
    norm = normalize_text(text)
    if not norm:
        return []
    tokens: List[str] = []
    for tok in norm.split():
        if tok in _STOPWORDS_RU:
            continue
        if len(tok) <= 1 and not tok.isdigit():
            continue
        stemmed = _stem_ru_word(tok)
        if stemmed and stemmed not in _STOPWORDS_RU:
            tokens.append(stemmed)
    return tokens


@lru_cache(maxsize=2048)
def _extract_text_features(
    text: str,
) -> Tuple[Tuple[str, ...], frozenset[str], Mapping[str, int]]:
    """Extract and cache stemmed tokens, token set, and (1, 2)-gram term counts."""
    toks = tuple(extract_stemmed_tokens(text))
    tok_set = frozenset(toks)
    # Match TfidfVectorizer default token_pattern (?u)\b\w\w+\b (tokens with length >= 2)
    valid = [t for t in toks if len(t) >= 2]
    counts: Counter[str] = Counter(valid)
    for i in range(len(valid) - 1):
        counts[f"{valid[i]} {valid[i + 1]}"] += 1
    return toks, tok_set, MappingProxyType(counts)


def _tfidf_cosine_from_ngrams(
    ngrams_a: Mapping[str, int],
    ngrams_b: Mapping[str, int],
) -> float:
    """Compute exact 2-document smooth TF-IDF cosine similarity over (1, 2)-grams."""
    if not ngrams_a or not ngrams_b:
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for term, tf_a in ngrams_a.items():
        tf_b = ngrams_b.get(term)
        if tf_b is not None:
            dot += tf_a * tf_b
            norm_a += tf_a * tf_a
        else:
            w = tf_a * _IDF_UNIQUE
            norm_a += w * w
    for term, tf_b in ngrams_b.items():
        if term in ngrams_a:
            norm_b += tf_b * tf_b
        else:
            w = tf_b * _IDF_UNIQUE
            norm_b += w * w
    denom = math.sqrt(norm_a) * math.sqrt(norm_b)
    return (dot / denom) if denom > 0.0 else 0.0


def compute_text_fingerprint(text: str) -> Optional[str]:
    """Compute deterministic 64-char SHA-256 fingerprint over stemmed content tokens."""
    tokens = sorted(_extract_text_features(text)[1])
    if len(tokens) < 4:
        return None
    joined = " ".join(tokens)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def compute_text_similarity(text_a: str, text_b: str) -> float:
    """Compute stemmed TF-IDF cosine similarity between two texts."""
    toks_a, _, ngrams_a = _extract_text_features(text_a)
    toks_b, _, ngrams_b = _extract_text_features(text_b)
    if not toks_a or not toks_b:
        return 0.0
    if toks_a == toks_b:
        return 1.0
    return _tfidf_cosine_from_ngrams(ngrams_a, ngrams_b)


def compute_token_overlap(
    tokens_a: AbstractSet[str], tokens_b: AbstractSet[str]
) -> Tuple[float, int, int]:
    """
    Compute Szymkiewicz-Simpson overlap coefficient and counts of shared tokens & rare tokens.
    Returns (overlap_coeff, shared_count, shared_rare_or_number_count).
    """
    if not tokens_a or not tokens_b:
        return 0.0, 0, 0
    shared = tokens_a & tokens_b
    if not shared:
        return 0.0, 0, 0
    overlap = len(shared) / min(len(tokens_a), len(tokens_b))
    rare_shared = [
        t for t in shared
        if t.isdigit() or (len(t) >= 4 and t not in _GENERIC_REGIONAL_STEMS)
    ]
    return float(overlap), len(shared), len(rare_shared)


# ------------------------------------------------------------------
# Image & Video Perceptual Hashing
# ------------------------------------------------------------------

def _build_dct_matrix(n: int = 32) -> np.ndarray:
    """Precompute orthonormal DCT-II basis matrix for fast dependency-free pHash."""
    mat = np.empty((n, n), dtype=np.float64)
    scale0 = math.sqrt(1.0 / n)
    scale_k = math.sqrt(2.0 / n)
    for k in range(n):
        alpha = scale0 if k == 0 else scale_k
        for i in range(n):
            mat[k, i] = alpha * math.cos((math.pi * (2 * i + 1) * k) / (2.0 * n))
    return mat


_DCT_32: np.ndarray = _build_dct_matrix(32)


def _bits_to_hex(bits: np.ndarray) -> str:
    """Pack a 64-bit boolean array (row-major) into a 16-char lowercase hex string."""
    flat = np.asarray(bits, dtype=np.uint8).ravel()
    val = 0
    for b in flat:
        val = (val << 1) | int(b)
    return f"{val:016x}"


def _dhash_hex(img: Image.Image, hash_size: int = 8) -> str:
    """Compute perceptual difference hash (dHash) using Pillow + NumPy only."""
    gray = img.convert("L").resize((hash_size + 1, hash_size), Image.Resampling.LANCZOS)
    pixels = np.asarray(gray, dtype=np.int16)
    diff = pixels[:, 1:] > pixels[:, :-1]
    return _bits_to_hex(diff)


def _phash_hex(img: Image.Image, hash_size: int = 8) -> str:
    """Compute perceptual DCT hash (pHash) using Pillow + NumPy only (no SciPy).

    Excludes the DC coefficient [0, 0] from the median so uniform cards,
    screenshots, and brightness-shifted copies stay stable across JPEG saves.
    """
    gray = img.convert("L").resize((32, 32), Image.Resampling.LANCZOS)
    pixels = np.asarray(gray, dtype=np.float64)
    dct = _DCT_32 @ pixels @ _DCT_32.T
    low = dct[:hash_size, :hash_size]
    med = float(np.median(low.ravel()[1:]))
    return _bits_to_hex(low > med)


def _center_crop_pil(img: Image.Image, keep_ratio: float = 0.72) -> Image.Image:
    """Return central crop of PIL Image to remain invariant to border bars & corner watermarks."""
    w, h = img.size
    if w < 32 or h < 32:
        return img
    cw = max(16, int(w * keep_ratio))
    ch = max(16, int(h * keep_ratio))
    x1 = (w - cw) // 2
    y1 = (h - ch) // 2
    return img.crop((x1, y1, x1 + cw, y1 + ch))


def compute_image_signature(image_path: Union[Path, str]) -> Optional[Dict[str, Any]]:
    """Compute multi-hash photo signature: dHash, pHash, and center-crop dHash."""
    try:
        path = Path(image_path)
        if not path.is_file():
            return None
        with Image.open(path) as img:
            rgb = img.convert("RGB")
            dhash_full = _dhash_hex(rgb)
            phash_full = _phash_hex(rgb)
            dhash_crop = _dhash_hex(_center_crop_pil(rgb, 0.72))
            return {
                "kind": "photo",
                "dhash": dhash_full,
                "phash": phash_full,
                "crop_dhash": dhash_crop,
            }
    except Exception as exc:
        logger.warning(f"Failed to compute image signature for {image_path}: {exc}")
        return None


def compute_image_hash(image_path: Union[Path, str]) -> Optional[str]:
    """Compute perceptual difference hash (dHash) for an image file synchronously."""
    sig = compute_image_signature(image_path)
    return sig["dhash"] if sig else None


async def compute_image_hash_async(image_path: Union[Path, str]) -> Optional[str]:
    """Compute perceptual image hash asynchronously without blocking the event loop."""
    return await asyncio.to_thread(compute_image_hash, image_path)


async def compute_image_signature_async(image_path: Union[Path, str]) -> Optional[Dict[str, Any]]:
    """Compute multi-hash photo signature asynchronously."""
    return await asyncio.to_thread(compute_image_signature, image_path)


def compute_video_signature(video_path: Union[Path, str], num_frames: int = 6) -> Optional[Dict[str, Any]]:
    """
    Compute multi-frame perceptual video signature across evenly spaced keyframes.
    Each frame produces full dHash + 72% center-crop dHash (immune to border bars/logos).
    """
    if not _OPENCV_AVAILABLE:
        return None
    path = Path(video_path)
    if not path.is_file():
        return None

    cap = None
    try:
        cap = cv2.VideoCapture(str(path))
        if not cap.isOpened():
            return None

        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 25.0)
        if total_frames <= 0:
            return None

        duration = round(total_frames / max(1.0, fps), 2)
        if total_frames <= num_frames:
            indices = list(range(total_frames))
        else:
            start = max(0, int(total_frames * 0.10))
            end = min(total_frames - 1, int(total_frames * 0.90))
            indices = sorted({int(round(p)) for p in [start + (end - start) * i / max(1, num_frames - 1) for i in range(num_frames)]})

        frames_sigs: List[Dict[str, str]] = []
        for idx in indices:
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ret, frame = cap.read()
            if not ret or frame is None:
                continue
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            pil_img = Image.fromarray(rgb)
            dhash_full = _dhash_hex(pil_img)
            dhash_crop = _dhash_hex(_center_crop_pil(pil_img, 0.72))
            frames_sigs.append({"dhash": dhash_full, "crop_dhash": dhash_crop})

        if not frames_sigs:
            return None

        mid = frames_sigs[len(frames_sigs) // 2]
        return {
            "kind": "video",
            "duration": duration,
            "primary_hash": f"v:{mid['crop_dhash']}",
            "frames": frames_sigs,
        }
    except Exception as exc:
        logger.warning(f"Failed to compute video signature for {video_path}: {exc}")
        return None
    finally:
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass


async def compute_video_signature_async(video_path: Union[Path, str], num_frames: int = 6) -> Optional[Dict[str, Any]]:
    """Compute multi-frame perceptual video signature asynchronously."""
    return await asyncio.to_thread(compute_video_signature, video_path, num_frames)


def calculate_hamming_distance(hash_a: str, hash_b: str) -> int:
    """Calculate Hamming distance between two hex string perceptual hashes."""
    try:
        ha_clean = (hash_a.split(":", 1)[-1] if ":" in hash_a else hash_a).strip()
        hb_clean = (hash_b.split(":", 1)[-1] if ":" in hash_b else hash_b).strip()
        if (
            not ha_clean
            or len(ha_clean) != len(hb_clean)
            or ha_clean[0] in "+-"
            or hb_clean[0] in "+-"
        ):
            return 999
        return (int(ha_clean, 16) ^ int(hb_clean, 16)).bit_count()
    except Exception:
        return 999


def _compare_signatures(
    sig_new: Dict[str, Any],
    sig_old: Dict[str, Any],
    dhash_threshold: int = 8,
) -> Tuple[bool, float, str]:
    """
    Compare two media signatures (photo-photo, video-video, or video-photo).
    Returns (is_match, similarity_score, reason).
    """
    kind_new = sig_new.get("kind")
    kind_old = sig_old.get("kind")

    if kind_new == "photo" and kind_old == "photo":
        dists = []
        for k in ("dhash", "phash", "crop_dhash"):
            if sig_new.get(k) and sig_old.get(k):
                dists.append((k, calculate_hamming_distance(sig_new[k], sig_old[k])))
        if not dists:
            return False, 0.0, ""
        best_k, best_d = min(dists, key=lambda x: x[1])
        limit = max(6, dhash_threshold - 1) if best_k == "crop_dhash" else dhash_threshold
        if best_d <= limit:
            return True, 1.0 - (best_d / 64.0), f"Photo {best_k} match (dist: {best_d})"
        return False, 0.0, ""

    if kind_new == "video" and kind_old == "video":
        f_new = sig_new.get("frames") or []
        f_old = sig_old.get("frames") or []
        if not f_new or not f_old:
            return False, 0.0, ""

        # All-pairs minimum frame distance (handles trimmed start/end & watermarks)
        best_per_frame: List[int] = []
        for fn in f_new:
            best_d = 999
            for fo in f_old:
                d_full = calculate_hamming_distance(fn["dhash"], fo["dhash"])
                d_crop = calculate_hamming_distance(fn["crop_dhash"], fo["crop_dhash"])
                best_d = min(best_d, d_full, d_crop)
            best_per_frame.append(best_d)

        matches = [d for d in best_per_frame if d <= dhash_threshold]
        dur_new = float(sig_new.get("duration") or 0.0)
        dur_old = float(sig_old.get("duration") or 0.0)
        dur_close = True
        if dur_new > 1.0 and dur_old > 1.0:
            ratio = min(dur_new, dur_old) / max(dur_new, dur_old)
            dur_close = ratio >= 0.45 or abs(dur_new - dur_old) <= 8.0

        # Strong multi-frame video match
        if len(matches) >= 2 and dur_close:
            avg_m = sum(sorted(matches)[:3]) / min(3, len(matches))
            return True, 1.0 - (avg_m / 64.0), f"Video frame match ({len(matches)}/{len(f_new)} frames, avg dist: {avg_m:.1f})"

        # Very tight single-frame match on short clips or heavy trimming
        if len(f_new) <= 2 and matches and min(best_per_frame) <= 5 and dur_close:
            md = min(best_per_frame)
            return True, 1.0 - (md / 64.0), f"Short video frame match (dist: {md})"

        # High average frame similarity across majority of frames even without strict duration match
        sorted_d = sorted(best_per_frame)
        top_k = sorted_d[: max(2, len(sorted_d) // 2)]
        if len(top_k) >= 2 and (sum(top_k) / len(top_k)) <= max(5, dhash_threshold - 2):
            avg_m = sum(top_k) / len(top_k)
            return True, 1.0 - (avg_m / 64.0), f"Video clip match (top-k avg dist: {avg_m:.1f})"

        return False, 0.0, ""

    # Cross-match video frame vs photo (catches screenshot-vs-video reposts)
    if {kind_new, kind_old} == {"video", "photo"}:
        vid_sig = sig_new if kind_new == "video" else sig_old
        pho_sig = sig_old if kind_new == "video" else sig_new
        best_d = 999
        for vf in vid_sig.get("frames") or []:
            if pho_sig.get("dhash"):
                best_d = min(best_d, calculate_hamming_distance(vf["dhash"], pho_sig["dhash"]))
            if pho_sig.get("crop_dhash"):
                best_d = min(best_d, calculate_hamming_distance(vf["crop_dhash"], pho_sig["crop_dhash"]))
        if best_d <= max(4, dhash_threshold - 3):
            return True, 1.0 - (best_d / 64.0), f"Video-vs-photo cross-match (dist: {best_d})"

    return False, 0.0, ""


def _match_media_signatures_sync(
    incoming_sigs: List[Dict[str, Any]],
    media_hashes: List[str],
    recent_media_posts: List[Tuple[int, Optional[Dict[str, Any]]]],
    recent_legacy_media: List[Tuple[int, str]],
    dhash_threshold: int,
) -> Optional[Tuple[int, float, str]]:
    """Compare incoming media signatures & perceptual hashes synchronously in a worker thread."""
    if incoming_sigs:
        for post_id, extra in recent_media_posts:
            old_sigs = (extra or {}).get("media_signatures") or []
            if not isinstance(old_sigs, list):
                continue
            for s_new in incoming_sigs:
                for s_old in old_sigs:
                    if not isinstance(s_old, dict):
                        continue
                    is_match, mscore, mreason = _compare_signatures(
                        s_new, s_old, dhash_threshold=dhash_threshold
                    )
                    if is_match:
                        return post_id, mscore, mreason

    if media_hashes:
        for new_hash in media_hashes:
            if not new_hash:
                continue
            for existing_post_id, existing_hash in recent_legacy_media:
                if not existing_hash:
                    continue
                dist = calculate_hamming_distance(new_hash, existing_hash)
                if dist <= dhash_threshold:
                    score = 1.0 - (dist / 64.0)
                    return existing_post_id, score, f"Media pHash match (dist: {dist})"

    return None


def _score_text_candidates_sync(
    clean_raw: str,
    inc_fp: Optional[str],
    post_records: List[Tuple[int, Optional[str], Optional[str], Optional[str], Optional[str]]],
    similarity_threshold: float,
) -> Tuple[bool, Optional[int], float, str, List[Tuple[float, int, str]]]:
    """Run exact fingerprint, TF-IDF cosine, and token-overlap deduplication in a worker thread."""
    inc_tokens, inc_set, inc_ngrams = _extract_text_features(clean_raw)
    if len(inc_tokens) < 2:
        return False, None, 0.0, "Unique", []

    if inc_fp:
        for post_id, post_fp, _, _, _ in post_records:
            if post_fp and post_fp == inc_fp:
                return True, post_id, 1.0, "Exact stemmed text fingerprint match", []

    gray_zone_candidates: List[Tuple[float, int, str]] = []
    for post_id, _, raw_text, title, cleaned_text in post_records:
        texts_to_check: List[str] = []
        if raw_text and not raw_text.startswith("[Без текста"):
            texts_to_check.append(raw_text)
        combined_clean = " ".join(p for p in (title, cleaned_text) if p).strip()
        if combined_clean and combined_clean != raw_text:
            texts_to_check.append(combined_clean)

        best_sim = 0.0
        best_overlap = 0.0
        best_shared = 0
        best_rare = 0
        best_cand_text = ""

        for cand_txt in texts_to_check:
            cand_tokens, cand_set, cand_ngrams = _extract_text_features(cand_txt)
            if len(cand_tokens) < 2:
                continue
            sim = 1.0 if inc_tokens == cand_tokens else _tfidf_cosine_from_ngrams(inc_ngrams, cand_ngrams)
            overlap, shared_cnt, rare_cnt = compute_token_overlap(inc_set, cand_set)
            if sim > best_sim or overlap > best_overlap:
                best_sim = max(best_sim, sim)
                best_overlap = max(best_overlap, overlap)
                best_shared = max(best_shared, shared_cnt)
                best_rare = max(best_rare, rare_cnt)
                best_cand_text = cand_txt

        if best_sim >= similarity_threshold:
            return True, post_id, best_sim, f"Text similarity (stemmed): {best_sim:.2f}", []

        if best_overlap >= 0.78 and best_shared >= 5 and best_rare >= 2:
            return (
                True,
                post_id,
                best_overlap,
                f"Text token overlap: {best_overlap:.2f}",
                [],
            )

        in_gray_zone = (
            (best_sim >= 0.22 and best_shared >= 3)
            or (best_overlap >= 0.40 and best_shared >= 3 and best_rare >= 2)
            or (best_rare >= 3 and best_shared >= 3)
        )
        if in_gray_zone and best_cand_text:
            rank = best_sim * 0.6 + best_overlap * 0.4 + min(0.3, best_rare * 0.05)
            gray_zone_candidates.append((rank, post_id, best_cand_text))

    return False, None, 0.0, "Unique", gray_zone_candidates


class DeduplicationService:
    """Detects duplicate reports across text, photos, and videos within a multi-day window."""

    def __init__(self, settings: Optional[Settings] = None) -> None:
        self.settings: Settings = settings or get_settings()
        self._ai_client: Optional[AsyncOpenAI] = None
        self._http_client: Optional[httpx.AsyncClient] = None
        api_key = (self.settings.OPENAI_API_KEY or "").strip()
        if api_key and not api_key.startswith("AQ.") and "xxxx" not in api_key.lower():
            proxy = (getattr(self.settings, "LLM_PROXY", None) or "").strip() or None
            if proxy:
                self._http_client = httpx.AsyncClient(timeout=12.0, proxy=proxy)
            self._ai_client = build_async_openai_client(
                api_key=api_key,
                base_url=self.settings.OPENAI_BASE_URL,
                reasoning_effort=getattr(self.settings, "LLM_REASONING_EFFORT", ""),
                timeout=12.0,
                **({"http_client": self._http_client} if self._http_client else {}),
            )

    async def close(self) -> None:
        """Close underlying AsyncOpenAI and HTTP clients cleanly."""
        global _shared_deduplicator
        if self._ai_client:
            try:
                await self._ai_client.close()
            except Exception as e:
                logger.debug(f"Error closing DeduplicationService AI client: {e}")
            self._ai_client = None
        if self._http_client and not self._http_client.is_closed:
            try:
                await self._http_client.aclose()
            except Exception as e:
                logger.debug(f"Error closing DeduplicationService HTTP client: {e}")
            self._http_client = None
        _shared_deduplicator = None

    async def _verify_semantic_duplicate_ai(
        self,
        incoming_text: str,
        candidates: List[Tuple[int, str]],
    ) -> Tuple[bool, Optional[int], float, str]:
        """Use fast LLM verification on gray-zone text candidates to catch paraphrased duplicates."""
        if not self._ai_client or not candidates or not incoming_text.strip():
            return False, None, 0.0, ""

        cand_lines = []
        for pid, ctext in candidates[:3]:
            snippet = re.sub(r"\s+", " ", ctext).strip()[:320]
            cand_lines.append(f"- ID {pid}: {snippet}")

        inc_snippet = re.sub(r"\s+", " ", incoming_text).strip()[:400]
        prompt = (
            "Ты детектор дубликатов новостей и видео для автоканала Иркутска.\n"
            "Проверь, описывает ли ВХОДЯЩИЙ пост ТО ЖЕ САМОЕ конкретное событие, ДТП, новость или вирусное видео, "
            "что и один из КАНДИДАТОВ ниже (даже если текст переписан другими словами или взят из другого источника).\n\n"
            "ПРАВИЛА:\n"
            "- Это ДУБЛИКАТ, если совпадает конкретный инцидент (то же место/трасса/дата/суть ДТП, та же новость, тот же ролик).\n"
            "- Это НЕ дубликат, если события разные (например, два разных ДТП в разных местах или в разное время, "
            "или просто похожая общая тема без совпадения конкретного случая).\n\n"
            f"ВХОДЯЩИЙ ПОСТ:\n{inc_snippet}\n\n"
            "КАНДИДАТЫ:\n" + "\n".join(cand_lines) + "\n\n"
            'Ответь СТРОГО валидным JSON: {"duplicate_of_id": <int или null>, "confidence": <0.0..1.0>, "reason": "<кратко>"}'
        )

        try:
            resp = await self._ai_client.chat.completions.create(
                model=self.settings.OPENAI_MODEL,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.0,
                max_tokens=140,
            )
            content = resp.choices[0].message.content or "{}"
            if "```json" in content:
                content = content.split("```json")[1].split("```")[0].strip()
            elif "```" in content:
                content = content.split("```")[1].split("```")[0].strip()

            data = json.loads(content)
            dup_id = data.get("duplicate_of_id")
            conf = float(data.get("confidence") or 0.0)
            reason = str(data.get("reason") or "Semantic AI match")
            valid_ids = {pid for pid, _ in candidates}
            if dup_id is not None and int(dup_id) in valid_ids and conf >= 0.82:
                return True, int(dup_id), conf, f"AI semantic match ({conf:.2f}): {reason}"
        except Exception as exc:
            logger.debug(f"Semantic duplicate AI check skipped: {exc}")

        return False, None, 0.0, ""

    async def find_duplicate(
        self,
        session: AsyncSession,
        raw_text: str,
        media_hashes: List[str],
        media_signatures: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[bool, Optional[int], float, str]:
        """
        Check incoming report against recent non-duplicate posts across:
        1. Multi-frame video signatures & multi-hash photo signatures (72h lookback)
        2. Exact stemmed text fingerprint
        3. Stemmed TF-IDF + token overlap against both raw_text and title/cleaned_text (48h lookback)
        4. Gray-zone LLM semantic verification for paraphrased news/videos.

        Returns: (is_duplicate, duplicate_of_id, similarity_score, reason)
        """
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        text_hours = max(48, int(getattr(self.settings, "LOOKBACK_HOURS", 48)))
        media_hours = max(72, text_hours)
        text_cutoff = now_utc - datetime.timedelta(hours=text_hours)
        media_cutoff = now_utc - datetime.timedelta(hours=media_hours)

        incoming_sigs = [s for s in (media_signatures or []) if isinstance(s, dict)]

        # --------------------------------------------------------------
        # 1. Media Deduplication (Photos + Videos + Cross-Matching)
        # --------------------------------------------------------------
        if incoming_sigs or media_hashes:
            recent_media_posts: List[Tuple[int, Optional[Dict[str, Any]]]] = []
            if incoming_sigs:
                post_stmt = (
                    select(Post.id, Post.extra_data)
                    .where(Post.created_at >= media_cutoff)
                    .where(Post.moderation_status != ModerationStatus.DUPLICATE)
                    .order_by(Post.created_at.desc())
                )
                recent_media_posts = [(r[0], r[1]) for r in (await session.execute(post_stmt)).all()]

            recent_legacy_media: List[Tuple[int, str]] = []
            if media_hashes:
                media_stmt = (
                    select(MediaItem.post_id, MediaItem.perceptual_hash)
                    .join(Post, MediaItem.post_id == Post.id)
                    .where(Post.created_at >= media_cutoff)
                    .where(Post.moderation_status != ModerationStatus.DUPLICATE)
                    .where(MediaItem.perceptual_hash.isnot(None))
                )
                recent_legacy_media = [
                    (r[0], r[1]) for r in (await session.execute(media_stmt)).all() if r[1]
                ]

            media_match = await asyncio.to_thread(
                _match_media_signatures_sync,
                incoming_sigs,
                media_hashes,
                recent_media_posts,
                recent_legacy_media,
                self.settings.DHASH_DISTANCE_THRESHOLD,
            )
            if media_match is not None:
                m_post_id, mscore, mreason = media_match
                logger.info(f"Duplicate media detected! {mreason} with post ID {m_post_id}")
                return True, m_post_id, mscore, mreason

        # --------------------------------------------------------------
        # 2. Text & Event Deduplication
        # --------------------------------------------------------------
        clean_raw = (raw_text or "").strip()
        if not clean_raw:
            return False, None, 0.0, "Unique"

        inc_tokens = _extract_text_features(clean_raw)[0]
        if len(inc_tokens) < 2:
            # Pure boilerplate like "#пдд @irkdtp" — rely strictly on media hashes above
            return False, None, 0.0, "Unique"

        inc_fp = compute_text_fingerprint(clean_raw)

        stmt = (
            select(Post.id, Post.text_fingerprint, Post.raw_text, Post.title, Post.cleaned_text)
            .where(Post.created_at >= text_cutoff)
            .where(Post.moderation_status != ModerationStatus.DUPLICATE)
            .order_by(Post.created_at.desc())
        )
        post_records = [
            (r[0], r[1], r[2], r[3], r[4]) for r in (await session.execute(stmt)).all()
        ]

        is_dup, dup_id, dup_score, dup_reason, gray_zone_candidates = await asyncio.to_thread(
            _score_text_candidates_sync,
            clean_raw,
            inc_fp,
            post_records,
            self.settings.SIMILARITY_THRESHOLD,
        )
        if is_dup and dup_id is not None:
            logger.info(f"Duplicate text detected ({dup_reason}) with post ID {dup_id}")
            return True, dup_id, dup_score, dup_reason

        # 2c. Semantic AI verification for paraphrased news / cross-source duplicates
        if gray_zone_candidates:
            gray_zone_candidates.sort(key=lambda x: x[0], reverse=True)
            top_cands = [(pid, txt) for _, pid, txt in gray_zone_candidates[:3]]
            is_ai_dup, ai_dup_id, ai_conf, ai_reason = await self._verify_semantic_duplicate_ai(
                clean_raw, top_cands
            )
            if is_ai_dup and ai_dup_id is not None:
                logger.info(f"Duplicate detected via semantic AI! Matches post ID {ai_dup_id} ({ai_reason})")
                return True, ai_dup_id, ai_conf, ai_reason

        return False, None, 0.0, "Unique"


_shared_deduplicator: Optional[DeduplicationService] = None


def get_deduplication_service() -> DeduplicationService:
    """Return shared DeduplicationService instance."""
    global _shared_deduplicator
    if _shared_deduplicator is None:
        _shared_deduplicator = DeduplicationService()
    return _shared_deduplicator
