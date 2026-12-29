"""Branded infographic card renderer for «На колёсах | Иркутская область».

Generates shareable 1200x675 dark-theme Pillow cards:
1. Weekly Top-5 Accident Hotspots card (`render_hotspots_card`).
2. Saveable Cheat-Sheet / Federal Trigger card (`render_cheatsheet_card`).
"""

from __future__ import annotations

import html as html_lib
import re
from functools import lru_cache
from pathlib import Path
from typing import List, Optional, Tuple

from loguru import logger
from PIL import Image, ImageDraw, ImageFont

ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets"
FONTS_DIR = ASSETS_DIR / "fonts"

CARD_W = 1200
CARD_H = 675
FOOTER_H = 68

_TAG_RE = re.compile(r"<[^>]+>")
_EMOJI_STRIP_RE = re.compile(r"[\U00010000-\U0010ffff]+", flags=re.UNICODE)


@lru_cache(maxsize=1)
def _resolve_fonts() -> Tuple[Path, Path]:
    """Return (regular_bold_path, heavy_display_path) for card rendering."""
    custom_bold = FONTS_DIR / "CustomFont-Bold.ttf"
    heavy_candidates = [
        Path(r"C:\Windows\Fonts\ariblk.ttf"),
        Path("/usr/share/fonts/truetype/msttcorefonts/Arial_Black.ttf"),
        custom_bold,
    ]
    heavy = custom_bold
    for cand in heavy_candidates:
        if cand.is_file():
            heavy = cand
            break
    if not custom_bold.is_file():
        custom_bold = heavy
    return custom_bold, heavy


def _load_font(path: Path, size: int) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.truetype(str(path), size)
    except Exception:
        return ImageFont.load_default()  # type: ignore[return-value]


def _draw_background_and_footer(base: Image.Image) -> ImageDraw.ImageDraw:
    """Apply subtle dark gradient backdrop and branded bottom bar with watermark."""
    draw = ImageDraw.Draw(base)
    # Vertical gradient from deep slate to near-black
    for y in range(CARD_H):
        ratio = y / CARD_H
        r = int(13 + (9 - 13) * ratio)
        g = int(19 + (12 - 19) * ratio)
        b = int(33 + (20 - 33) * ratio)
        draw.line([(0, y), (CARD_W, y)], fill=(r, g, b))

    # Subtle diagonal accent glow in top-right corner
    glow = Image.new("RGBA", (CARD_W, CARD_H), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    gdraw.ellipse([CARD_W - 420, -220, CARD_W + 180, 320], fill=(14, 165, 233, 38))
    gdraw.ellipse([-160, CARD_H - 360, 320, CARD_H + 80], fill=(245, 158, 11, 22))
    base.paste(Image.alpha_composite(base.convert("RGBA"), glow).convert("RGB"))

    draw = ImageDraw.Draw(base)
    # Subtle inner border frame
    draw.rounded_rectangle([24, 24, CARD_W - 24, CARD_H - FOOTER_H - 18], radius=22, outline=(46, 58, 82), width=2)

    # Bottom branding bar
    font_bold, _ = _resolve_fonts()
    bar_y = CARD_H - FOOTER_H
    draw.rectangle([0, bar_y, CARD_W, CARD_H], fill=(8, 10, 15))
    draw.line([(0, bar_y), (CARD_W, bar_y)], fill=(42, 52, 70), width=2)

    bot_font = _load_font(font_bold, 20)
    bot_text = "Н А   К О Л Ё С А Х   |   И Р К У Т С К А Я   О Б Л А С Т Ь"
    bbox = bot_font.getbbox(bot_text)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    tx = (CARD_W - tw) // 2 - bbox[0]
    ty = bar_y + (FOOTER_H - th) // 2 - bbox[1]
    draw.text((tx, ty), bot_text, font=bot_font, fill=(226, 232, 240))

    wm_path = ASSETS_DIR / "watermark.png"
    if wm_path.is_file():
        try:
            with Image.open(str(wm_path)) as wm_src:
                wm = wm_src.convert("RGBA").resize((46, 46), Image.Resampling.LANCZOS)
            base.paste(wm, (CARD_W - 76, bar_y + (FOOTER_H - 46) // 2), wm)
        except Exception as exc:
            logger.debug(f"Footer watermark paste skipped: {exc}")
    return draw


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_width: int, max_lines: int = 2) -> List[str]:
    """Word-wrap text to fit within max_width pixels."""
    words = text.split()
    if not words:
        return []
    lines: List[str] = []
    cur = words[0]
    for word in words[1:]:
        trial = f"{cur} {word}"
        bbox = draw.textbbox((0, 0), trial, font=font)
        if bbox[2] - bbox[0] <= max_width:
            cur = trial
        else:
            lines.append(cur)
            cur = word
            if len(lines) >= max_lines - 1:
                break
    remaining = words[len(" ".join(lines).split()):] if lines else words
    last_line = " ".join(remaining) if lines else cur
    if last_line:
        while draw.textbbox((0, 0), last_line, font=font)[2] > max_width and len(last_line) > 10:
            last_line = last_line[:-4].rstrip() + "..."
        lines.append(last_line)
    return lines[:max_lines]


def _incident_word_ru(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "случай"
    if 2 <= n % 10 <= 4 and not (12 <= n % 100 <= 14):
        return "случая"
    return "случаев"


def render_hotspots_card(
    top_locations: List[Tuple[str, int]],
    period_label: str,
    total_incidents: int,
    output_path: Path,
) -> Path:
    """Render branded 1200x675 Top-5 accident hotspots horizontal bar infographic."""
    base = Image.new("RGB", (CARD_W, CARD_H), (12, 18, 32))
    draw = _draw_background_and_footer(base)
    font_bold, font_heavy = _resolve_fonts()

    badge_font = _load_font(font_bold, 19)
    title_font = _load_font(font_heavy, 44)
    sub_font = _load_font(font_bold, 22)
    row_font = _load_font(font_bold, 25)
    cnt_font = _load_font(font_heavy, 25)

    # Top pill badge
    badge_text = "ИТОГИ НЕДЕЛИ  •  АНТИРЕЙТИНГ"
    bb = badge_font.getbbox(badge_text)
    pw = (bb[2] - bb[0]) + 36
    ph = 38
    draw.rounded_rectangle([64, 52, 64 + pw, 52 + ph], radius=19, fill=(239, 68, 68))
    draw.text((82, 52 + (ph - (bb[3] - bb[1])) // 2 - bb[1]), badge_text, font=badge_font, fill=(255, 255, 255))

    draw.text((64, 108), "ТОП-5 АВАРИЙНЫХ МЕСТ НЕДЕЛИ", font=title_font, fill=(248, 250, 252))
    subtitle = f"Иркутск и Приангарье  •  {period_label}  •  проанализировано {total_incidents} {_incident_word_ru(total_incidents)}"
    draw.text((64, 166), subtitle, font=sub_font, fill=(148, 163, 184))

    rows = top_locations[:5]
    max_count = max((c for _, c in rows), default=1) or 1
    bar_colors = [
        (239, 68, 68),
        (249, 115, 22),
        (245, 158, 11),
        (56, 189, 248),
        (96, 165, 250),
    ]

    start_y = 224
    step_y = 70
    label_x = 122
    bar_x = 560
    bar_max_w = 450

    for idx, (loc_name, count) in enumerate(rows):
        y = start_y + idx * step_y
        color = bar_colors[idx % len(bar_colors)]

        # Rank circle
        draw.ellipse([64, y + 2, 106, y + 44], fill=color)
        rk = str(idx + 1)
        rb = cnt_font.getbbox(rk)
        draw.text(
            (64 + (42 - (rb[2] - rb[0])) // 2 - rb[0], y + 2 + (42 - (rb[3] - rb[1])) // 2 - rb[1]),
            rk,
            font=cnt_font,
            fill=(255, 255, 255),
        )

        # Location label
        clean_loc = loc_name if len(loc_name) <= 28 else loc_name[:26].rstrip() + "..."
        draw.text((label_x, y + 8), clean_loc, font=row_font, fill=(241, 245, 249))

        # Bar track + fill
        track_y1 = y + 10
        track_y2 = y + 38
        draw.rounded_rectangle([bar_x, track_y1, bar_x + bar_max_w, track_y2], radius=14, fill=(30, 41, 59))
        fill_w = max(30, int(bar_max_w * (count / max_count)))
        draw.rounded_rectangle([bar_x, track_y1, bar_x + fill_w, track_y2], radius=14, fill=color)

        # Count label on right
        cnt_text = f"{count} {_incident_word_ru(count)}"
        draw.text((bar_x + bar_max_w + 18, y + 8), cnt_text, font=row_font, fill=(226, 232, 240))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    base.save(str(output_path), "JPEG", quality=93)
    return output_path


def extract_cheatsheet_bullets(cleaned_html: str, max_bullets: int = 4) -> List[str]:
    """Deterministically extract 2-4 crisp factual bullet points from a rewritten HTML post."""
    if not cleaned_html:
        return []
    plain = html_lib.unescape(_TAG_RE.sub(" ", cleaned_html))
    plain = _EMOJI_STRIP_RE.sub("", plain)
    plain = re.sub(r"#\w+", "", plain)
    plain = re.sub(r"На\s+колёсах\s*\|.*$", "", plain, flags=re.IGNORECASE | re.DOTALL)
    lines = [re.sub(r"\s+", " ", ln).strip(" •-—\t") for ln in plain.splitlines()]
    # Skip first headline line and question lines
    body_lines = [ln for ln in lines[1:] if len(ln) >= 22 and not ln.endswith("?")]
    if len(body_lines) < 2:
        joined = " ".join(lines[1:]) if len(lines) > 1 else plain
        sents = [s.strip() for s in re.split(r"(?<=[.!])\s+", joined) if len(s.strip()) >= 20 and not s.strip().endswith("?")]
        body_lines = sents

    bullets: List[str] = []
    for item in body_lines:
        if len(item) > 135:
            item = item[:132].rsplit(" ", 1)[0].rstrip(",;:") + "..."
        bullets.append(item)
        if len(bullets) >= max_bullets:
            break
    return bullets


def render_cheatsheet_card(
    badge: str,
    title: str,
    bullets: List[str],
    output_path: Path,
) -> Optional[Path]:
    """Render branded 1200x675 saveable cheat-sheet card for media-less important posts."""
    clean_bullets = [b.strip() for b in bullets if b and b.strip()][:4]
    if len(clean_bullets) < 2:
        return None

    base = Image.new("RGB", (CARD_W, CARD_H), (12, 18, 32))
    draw = _draw_background_and_footer(base)
    font_bold, font_heavy = _resolve_fonts()

    badge_font = _load_font(font_bold, 19)
    title_font = _load_font(font_heavy, 36)
    bullet_font = _load_font(font_bold, 24)

    # Accent badge
    badge_clean = _EMOJI_STRIP_RE.sub("", badge).strip().upper() or "ВАЖНО ДЛЯ ВОДИТЕЛЕЙ"
    bb = badge_font.getbbox(badge_clean)
    pw = (bb[2] - bb[0]) + 36
    ph = 38
    draw.rounded_rectangle([64, 52, 64 + pw, 52 + ph], radius=19, fill=(14, 165, 233))
    draw.text((82, 52 + (ph - (bb[3] - bb[1])) // 2 - bb[1]), badge_clean, font=badge_font, fill=(255, 255, 255))

    # Title (up to 2 lines)
    clean_title = _EMOJI_STRIP_RE.sub("", _TAG_RE.sub("", title)).strip()
    title_lines = _wrap_text(draw, clean_title, title_font, max_width=CARD_W - 128, max_lines=2)
    cur_y = 112
    for tl in title_lines:
        draw.text((64, cur_y), tl, font=title_font, fill=(248, 250, 252))
        cur_y += 46

    cur_y = max(cur_y + 20, 220)
    # Divider
    draw.line([(64, cur_y - 10), (CARD_W - 64, cur_y - 10)], fill=(51, 65, 85), width=2)
    cur_y += 12

    for b_text in clean_bullets:
        if cur_y > CARD_H - FOOTER_H - 65:
            break
        wrapped = _wrap_text(draw, b_text, bullet_font, max_width=CARD_W - 170, max_lines=2)
        draw.ellipse([68, cur_y + 10, 82, cur_y + 24], fill=(56, 189, 248))
        for wl in wrapped:
            draw.text((100, cur_y), wl, font=bullet_font, fill=(226, 232, 240))
            cur_y += 33
        cur_y += 18

    output_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        base.save(str(output_path), "JPEG", quality=93)
        return output_path
    except Exception as exc:
        logger.warning(f"Failed to save cheatsheet card {output_path}: {exc}")
        return None
