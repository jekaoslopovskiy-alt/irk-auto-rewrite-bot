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


def render_fuel_index_card(
    snapshot: dict,
    prev_snapshot: Optional[dict] = None,
    trend: str = "stable",
    output_path: Optional[Path] = None,
) -> Path:
    """Render a 1200x675 Fuel Index card with average AI-92, AI-95, DT prices and week-over-week deltas."""
    cur_chains = (snapshot or {}).get("chains") or {}
    prev_chains = (prev_snapshot or {}).get("chains") or {}
    updated_date = str((snapshot or {}).get("updated_date") or "").strip()

    fuels = ("АИ-92", "АИ-95", "ДТ")
    metrics = []
    for fkey in fuels:
        cur_vals = [float(cmap[fkey]) for cmap in cur_chains.values() if isinstance(cmap, dict) and fkey in cmap]
        if not cur_vals:
            continue
        cur_avg = round(sum(cur_vals) / len(cur_vals), 2)
        prev_vals = [float(cmap[fkey]) for cmap in prev_chains.values() if isinstance(cmap, dict) and fkey in cmap]
        delta: Optional[float] = None
        if prev_vals:
            prev_avg = round(sum(prev_vals) / len(prev_vals), 2)
            delta = round(cur_avg - prev_avg, 2)
        metrics.append((fkey, cur_avg, delta))

    if not metrics:
        return render_fuel_cover(trend=trend, output_path=output_path)

    from src.services.infographic_card import (
        CARD_H,
        CARD_W,
        FOOTER_H,
        _draw_background_and_footer,
        _load_font,
        _resolve_fonts,
    )

    base = Image.new("RGB", (CARD_W, CARD_H), (12, 18, 32))
    draw = _draw_background_and_footer(base)
    font_bold, font_heavy = _resolve_fonts()

    badge_font = _load_font(font_bold, 19)
    title_font = _load_font(font_heavy, 44)
    sub_font = _load_font(font_bold, 22)
    label_font = _load_font(font_bold, 26)
    price_font = _load_font(font_heavy, 50)
    delta_font = _load_font(font_bold, 24)

    if trend == "up":
        badge_text, badge_color = "ЦЕНЫ ВЫРОСЛИ", (239, 68, 68)
    elif trend == "down":
        badge_text, badge_color = "ЦЕНЫ СНИЗИЛИСЬ", (16, 185, 129)
    else:
        badge_text, badge_color = "БЕЗ ИЗМЕНЕНИЙ", (100, 116, 139)

    bb = badge_font.getbbox(badge_text)
    pw = (bb[2] - bb[0]) + 36
    ph = 38
    draw.rounded_rectangle([64, 52, 64 + pw, 52 + ph], radius=19, fill=badge_color)
    draw.text((82, 52 + (ph - (bb[3] - bb[1])) // 2 - bb[1]), badge_text, font=badge_font, fill=(255, 255, 255))

    draw.text((64, 108), "ИНДЕКС БЕНЗИНА ИРКУТСКА", font=title_font, fill=(248, 250, 252))
    date_part = f"данные на {updated_date}  •  " if updated_date else ""
    subtitle = f"{date_part}среднее по 4 сетям: Роснефть, КрайсНефть, БРК, ОМНИ"
    draw.text((64, 168), subtitle, font=sub_font, fill=(148, 163, 184))

    gap = 28
    tile_count = len(metrics)
    total_w = CARD_W - 128
    tile_w = (total_w - gap * (tile_count - 1)) // tile_count
    tile_y1 = 240
    tile_y2 = 510

    for idx, (fkey, cur_avg, delta) in enumerate(metrics):
        x1 = 64 + idx * (tile_w + gap)
        x2 = x1 + tile_w
        draw.rounded_rectangle([x1, tile_y1, x2, tile_y2], radius=24, fill=(23, 33, 52), outline=(56, 72, 100), width=2)

        # Fuel key
        lb = label_font.getbbox(fkey)
        draw.text((x1 + (tile_w - (lb[2] - lb[0])) // 2 - lb[0], tile_y1 + 36), fkey, font=label_font, fill=(148, 163, 184))

        # Price
        price_str = f"{cur_avg:.2f}".replace(".", ",") + " ₽"
        pb = price_font.getbbox(price_str)
        draw.text((x1 + (tile_w - (pb[2] - pb[0])) // 2 - pb[0], tile_y1 + 100), price_str, font=price_font, fill=(248, 250, 252))

        # Delta pill
        if delta is None:
            d_str, d_col = "базовый замер", (148, 163, 184)
        elif abs(delta) < 0.01:
            d_str, d_col = "0,00 ₽ / нед.", (148, 163, 184)
        elif delta > 0:
            d_str, d_col = f"+{delta:.2f}".replace(".", ",") + " ₽ / нед.", (248, 113, 113)
        else:
            d_str, d_col = f"-{abs(delta):.2f}".replace(".", ",") + " ₽ / нед.", (52, 211, 153)

        db = delta_font.getbbox(d_str)
        draw.text((x1 + (tile_w - (db[2] - db[0])) // 2 - db[0], tile_y1 + 190), d_str, font=delta_font, fill=d_col)

    hint_font = _load_font(font_bold, 19)
    draw.text((64, CARD_H - FOOTER_H - 58), "Источник: fuelprice.ru/irkutsk  •  динамика к прошлой неделе", font=hint_font, fill=(100, 116, 139))

    dest_path = output_path or (ASSETS_DIR / f"fuel_index_{trend}.jpg")
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    base.save(str(dest_path), "JPEG", quality=93)
    return dest_path
