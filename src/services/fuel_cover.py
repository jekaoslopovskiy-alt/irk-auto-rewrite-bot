"""Service to generate or retrieve branded fuel digest cover images.

Supports 3 price movement scenarios:
- 'up': «ЦЕНЫ НА БЕНЗИН ВЫРОСЛИ»
- 'down': «ЦЕНЫ НА БЕНЗИН УПАЛИ»
- 'stable': «ЦЕНЫ НА БЕНЗИН БЕЗ ИЗМЕНЕНИЙ»
"""

from __future__ import annotations

from functools import lru_cache
import os
import re
from pathlib import Path
from typing import Optional, Tuple
from loguru import logger
from PIL import Image, ImageDraw, ImageFont, ImageFilter

ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets"
FONTS_DIR = ASSETS_DIR / "fonts"


@lru_cache(maxsize=1)
def _resolve_fuel_fonts() -> Tuple[Path, Path]:
    """Resolve bold and heavy TrueType font paths for fuel cover rendering."""
    font_bold_path = FONTS_DIR / "CustomFont-Bold.ttf"
    ariblk_candidates = [
        Path(r"C:\Windows\Fonts\ariblk.ttf"),
        Path("/usr/share/fonts/truetype/msttcorefonts/Arial_Black.ttf"),
        font_bold_path,
    ]
    used_font_path = font_bold_path
    for p in ariblk_candidates:
        if p.is_file():
            used_font_path = p
            break
    return font_bold_path, used_font_path


def detect_fuel_trend(text: str) -> str:
    """Analyze fuel digest text to determine overall price trend: 'up', 'down', or 'stable'."""
    if not text:
        return "up"

    first_paragraph = text.strip().split("\n\n")[0].lower()

    if re.search(r"подешевел|упал|снизил|падени", first_paragraph):
        return "down"
    if re.search(r"без изменени|стабильн|не изменил|прежн", first_paragraph):
        return "stable"
    if re.search(r"подорожал|вырос|повысил|рост", first_paragraph):
        return "up"

    # Secondary check in full text
    lower_full = text.lower()
    if "подешевел" in lower_full or "упали" in lower_full:
        return "down"
    if "без изменений" in lower_full and "подорожал" not in lower_full and "вырос" not in lower_full:
        return "stable"

    return "up"


def get_or_render_fuel_cover(trend: str = "up") -> Optional[Path]:
    """Return path to the branded fuel cover image corresponding to the price trend.

    Renders on demand if not pre-rendered.
    """
    trend_key = trend.lower()
    if trend_key not in ("up", "down", "stable"):
        trend_key = "up"

    pre_rendered = ASSETS_DIR / f"fuel_cover_{trend_key}.jpg"
    if pre_rendered.is_file():
        return pre_rendered

    # Fallback to general fuel_cover.jpg if available
    default_cover = ASSETS_DIR / "fuel_cover.jpg"
    if default_cover.is_file():
        return default_cover

    # Attempt dynamic render from background if exists
    bg_path = ASSETS_DIR / "fuel_cover_bg.jpg"
    if not bg_path.is_file():
        logger.warning(f"Fuel cover background not found at {bg_path}")
        return None

    try:
        render_fuel_cover(trend=trend_key, output_path=pre_rendered)
        return pre_rendered
    except Exception as exc:
        logger.error(f"Failed to dynamically render fuel cover for trend {trend_key}: {exc}")
        return None


def render_fuel_cover(trend: str = "up", output_path: Optional[Path] = None) -> Path:
    """Render high-resolution fuel digest cover image using Pillow."""
    bg_path = ASSETS_DIR / "fuel_cover_bg.jpg"
    if not bg_path.is_file():
        raise FileNotFoundError(f"Background image not found at {bg_path}")

    with Image.open(str(bg_path)) as bg_src:
        base = bg_src.convert("RGBA")
    w, h = base.size

    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))

    # Dark soft vignette on the left behind text
    vignette = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    vdraw = ImageDraw.Draw(vignette)
    for x in range(650):
        alpha = int(160 * (1.0 - x / 650.0) ** 1.4)
        vdraw.line([(x, 0), (x, 500)], fill=(0, 0, 0, alpha))
    vignette = vignette.filter(ImageFilter.GaussianBlur(25))
    overlay = Image.alpha_composite(overlay, vignette)
    draw = ImageDraw.Draw(overlay)

    # Font resolution
    font_bold_path, used_font_path = _resolve_fuel_fonts()

    header_size = 84
    header_font = ImageFont.truetype(str(used_font_path), header_size)

    start_x = 55
    start_y = 60

    # Draw "ЦЕНЫ НА"
    shadow_offset = 3
    for dx in (-2, -1, 0, 1, 2):
        for dy in (-2, -1, 0, 1, 2):
            if dx != 0 or dy != 0:
                draw.text((start_x + dx, start_y + dy), "ЦЕНЫ НА", font=header_font, fill=(0, 0, 0, 160))
    draw.text((start_x + shadow_offset, start_y + shadow_offset), "ЦЕНЫ НА", font=header_font, fill=(0, 0, 0, 220))
    draw.text((start_x, start_y), "ЦЕНЫ НА", font=header_font, fill=(255, 255, 255, 255))

    # Draw "БЕНЗИН"
    line2_y = start_y + 92
    for dx in (-2, -1, 0, 1, 2):
        for dy in (-2, -1, 0, 1, 2):
            if dx != 0 or dy != 0:
                draw.text((start_x + dx, line2_y + dy), "БЕНЗИН", font=header_font, fill=(0, 0, 0, 160))
    draw.text((start_x + shadow_offset, line2_y + shadow_offset), "БЕНЗИН", font=header_font, fill=(0, 0, 0, 220))
    draw.text((start_x, line2_y), "БЕНЗИН", font=header_font, fill=(255, 255, 255, 255))

    # Badge setup based on trend
    if trend == "up":
        badge_text = "ВЫРОСЛИ"
        text_color = (0, 122, 237)  # Bright cyan-blue
    elif trend == "down":
        badge_text = "УПАЛИ"
        text_color = (13, 175, 78)  # Vibrant green
    else:
        badge_text = "БЕЗ ИЗМЕНЕНИЙ"
        text_color = (71, 85, 105)  # Graphite slate

    badge_font = ImageFont.truetype(str(used_font_path), 48)
    bbox = badge_font.getbbox(badge_text)
    text_w = bbox[2] - bbox[0]
    text_h = bbox[3] - bbox[1]

    pill_pad_x = 34
    pill_pad_y = 12
    pill_w = text_w + pill_pad_x * 2
    pill_h = text_h + pill_pad_y * 2 + 4

    badge_x = start_x
    badge_y = line2_y + 110

    # Draw pill drop shadow
    shadow_rect = [badge_x + 2, badge_y + 4, badge_x + pill_w + 2, badge_y + pill_h + 4]
    draw.rounded_rectangle(shadow_rect, radius=int(pill_h / 2), fill=(0, 0, 0, 180))

    # Draw pill background
    pill_rect = [badge_x, badge_y, badge_x + pill_w, badge_y + pill_h]
    draw.rounded_rectangle(pill_rect, radius=int(pill_h / 2), fill=(255, 255, 255, 255))

    # Draw badge text inside pill
    text_draw_x = badge_x + (pill_w - text_w) // 2 - bbox[0]
    text_draw_y = badge_y + (pill_h - text_h) // 2 - bbox[1] - 2
    draw.text((text_draw_x, text_draw_y), badge_text, font=badge_font, fill=(*text_color, 255))

    # Bottom branding bar
    bar_h = 70
    bar_rect = [0, h - bar_h, w, h]
    bar_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    bdraw = ImageDraw.Draw(bar_layer)
    bdraw.rectangle(bar_rect, fill=(8, 10, 14, 240))
    bdraw.line([(0, h - bar_h), (w, h - bar_h)], fill=(35, 42, 54, 220), width=1)
    overlay = Image.alpha_composite(overlay, bar_layer)
    draw = ImageDraw.Draw(overlay)

    # Bottom text: Н А   К О Л Ё С А Х   |   И Р К У Т С К А Я   О Б Л А С Т Ь
    bot_font = ImageFont.truetype(str(font_bold_path), 21)
    bot_text = "Н А   К О Л Ё С А Х   |   И Р К У Т С К А Я   О Б Л А С Т Ь"
    bot_bbox = bot_font.getbbox(bot_text)
    bot_w = bot_bbox[2] - bot_bbox[0]
    bot_x = (w - bot_w) // 2 - bot_bbox[0]
    bot_y = h - bar_h + (bar_h - (bot_bbox[3] - bot_bbox[1])) // 2 - bot_bbox[1]
    draw.text((bot_x, bot_y), bot_text, font=bot_font, fill=(240, 240, 240, 255))

    # Watermark logo
    watermark_path = ASSETS_DIR / "watermark.png"
    if watermark_path.is_file():
        try:
            with Image.open(str(watermark_path)) as wm_src:
                wm = wm_src.convert("RGBA")
            wm_size = 54
            wm = wm.resize((wm_size, wm_size), Image.Resampling.LANCZOS)
            wm_x = w - wm_size - 30
            wm_y = h - bar_h + (bar_h - wm_size) // 2
            overlay.paste(wm, (wm_x, wm_y), wm)
        except Exception:
            pass

    final_img = Image.alpha_composite(base, overlay).convert("RGB")
    dest_path = output_path or (ASSETS_DIR / f"fuel_cover_{trend}.jpg")
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    final_img.save(str(dest_path), "JPEG", quality=95)
    return dest_path
