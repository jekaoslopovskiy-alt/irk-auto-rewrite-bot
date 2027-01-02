"""Service to fetch open-source weather data for Irkutsk and render
branded morning briefing infographic cards for «На колёсах | Иркутская область».
"""

from __future__ import annotations

import datetime
from functools import lru_cache
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
import numpy as np
from loguru import logger
from PIL import Image, ImageDraw, ImageFont

ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets"
FONTS_DIR = ASSETS_DIR / "fonts"

WMO_WEATHER_CODES: Dict[int, str] = {
    0: "ясно",
    1: "малооблачно",
    2: "переменная облачность",
    3: "пасмурно",
    45: "туман",
    48: "изморозь, туман",
    51: "слабая морось",
    53: "морось",
    55: "плотная морось",
    61: "небольшой дождь",
    63: "умеренный дождь",
    65: "сильный дождь",
    71: "небольшой снег",
    73: "снегопад",
    75: "сильный снегопад",
    77: "снежные зёрна",
    80: "кратковременный дождь",
    81: "ливень",
    85: "снегопад",
    86: "метель",
    95: "гроза",
}

_MONTHS_RU = [
    "", "ЯНВАРЯ", "ФЕВРАЛЯ", "МАРТА", "АПРЕЛЯ", "МАЯ", "ИЮНЯ",
    "ИЮЛЯ", "АВГУСТА", "СЕНТЯБРЯ", "ОКТЯБРЯ", "НОЯБРЯ", "ДЕКАБРЯ",
]
_WEEKDAYS_RU = [
    "ПОНЕДЕЛЬНИК", "ВТОРНИК", "СРЕДА", "ЧЕТВЕРГ", "ПЯТНИЦА", "СУББОТА", "ВОСКРЕСЕНЬЕ",
]


def _degrees_to_compass(deg: float) -> str:
    dirs = ["С", "СВ", "В", "ЮВ", "Ю", "ЮЗ", "З", "СЗ"]
    ix = int((deg + 22.5) // 45) % 8
    return dirs[ix]


def _format_temp(val: float) -> str:
    n = int(round(val))
    if n > 0:
        return f"+{n}°"
    return f"{n}°"


def _format_points_ru(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} БАЛЛ"
    if 2 <= n % 10 <= 4 and not (12 <= n % 100 <= 14):
        return f"{n} БАЛЛА"
    return f"{n} БАЛЛОВ"


def _derive_road_hint(t_min: int, t_max: int, codes: List[int]) -> str:
    """Derive honest road surface advisory strictly from Open-Meteo temps and WMO codes."""
    has_snow = any(c in (71, 73, 75, 77, 85, 86) for c in codes)
    has_rain = any(c in (51, 53, 55, 61, 63, 65, 80, 81, 95) for c in codes)
    has_fog = any(c in (45, 48) for c in codes)

    if has_snow and t_min <= 0:
        return "Снежный накат, местами гололедица"
    if has_rain and t_min <= 1:
        return "Осадки и заморозки, скользкое полотно"
    if has_rain:
        return "Мокрый асфальт, увеличенный тормозной путь"
    if has_fog:
        return "Туман, пониженная видимость на трассах"
    if t_min <= -2 and t_max >= -1:
        return "Переход через 0°C, утренняя гололедица"
    if t_min <= -15:
        return "Морозно, возможен иней и дымка у воды"
    if t_min <= 0:
        return "Местами возможна утренняя гололедица"
    return "Сухое покрытие, хорошая видимость"


async def fetch_open_weather_irkutsk(timeout: float = 10.0) -> Dict[str, Any]:
    """Fetch live weather forecast for Irkutsk from Open-Meteo open API."""
    url = "https://api.open-meteo.com/v1/forecast"
    params = {
        "latitude": 52.2978,
        "longitude": 104.2964,
        "current": "temperature_2m,apparent_temperature,weather_code,wind_speed_10m,wind_direction_10m",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,sunrise,sunset,wind_speed_10m_max,wind_direction_10m_dominant",
        "hourly": "temperature_2m,weather_code,wind_speed_10m,wind_direction_10m",
        "timezone": "Asia/Irkutsk",
        "forecast_days": 1,
    }

    for attempt in range(2):
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.get(url, params=params)
                if resp.status_code == 200:
                    data = resp.json()
                    daily = data.get("daily", {})
                    hourly = data.get("hourly", {})

                    sunrise = daily.get("sunrise", ["2026-01-01T08:24"])[0].split("T")[1][:5]
                    sunset = daily.get("sunset", ["2026-01-01T17:09"])[0].split("T")[1][:5]
                    t_max = int(round(daily.get("temperature_2m_max", [-3])[0]))
                    t_min = int(round(daily.get("temperature_2m_min", [-8])[0]))

                    times = hourly.get("time", [])
                    temps = hourly.get("temperature_2m", [])
                    codes = hourly.get("weather_code", [])
                    winds = hourly.get("wind_speed_10m", [])
                    wdirs = hourly.get("wind_direction_10m", [])

                    time_map = {
                        t.split("T")[1][:5]: (temp, int(code), wind, wdir)
                        for t, temp, code, wind, wdir in zip(times, temps, codes, winds, wdirs)
                    }

                    m_temp, m_code, _, _ = time_map.get("08:00", (t_min, 3, 10, 300))
                    d_temp, d_code, _, _ = time_map.get("13:00", (t_max, 3, 14, 300))
                    e_temp, e_code, _, _ = time_map.get("19:00", (round((t_min + t_max) / 2), 1, 11, 300))

                    max_wind_kmh = float(daily.get("wind_speed_10m_max", [15])[0])
                    max_wind_ms = max(1, round(max_wind_kmh / 3.6))
                    min_wind_ms = max(1, max_wind_ms - 3)
                    wind_dir_deg = float(daily.get("wind_direction_10m_dominant", [300])[0])
                    road_hint = _derive_road_hint(t_min, t_max, [m_code, d_code, e_code])

                    return {
                        "is_live": True,
                        "sunrise": sunrise,
                        "sunset": sunset,
                        "t_max": t_max,
                        "t_min": t_min,
                        "range_str": f"{_format_temp(t_min)} ... {_format_temp(t_max)}",
                        "morning": {
                            "temp": _format_temp(m_temp),
                            "desc": WMO_WEATHER_CODES.get(m_code, "пасмурно"),
                            "code": m_code,
                        },
                        "day": {
                            "temp": _format_temp(d_temp),
                            "desc": WMO_WEATHER_CODES.get(d_code, "облачно"),
                            "code": d_code,
                        },
                        "evening": {
                            "temp": _format_temp(e_temp),
                            "desc": WMO_WEATHER_CODES.get(e_code, "малооблачно"),
                            "code": e_code,
                        },
                        "wind": {
                            "speed": f"{min_wind_ms}–{max_wind_ms + 1} м/с",
                            "dir": _degrees_to_compass(wind_dir_deg),
                        },
                        "road_hint": road_hint,
                    }
        except Exception as exc:
            logger.warning(f"Open-Meteo weather attempt {attempt + 1}/2 failed: {type(exc).__name__}: {exc}")

    return {
        "is_live": False,
        "sunrise": "08:24",
        "sunset": "17:09",
        "t_max": -3,
        "t_min": -8,
        "range_str": "-8° ... -3°",
        "morning": {"temp": "-7°", "desc": "пасмурно", "code": 3},
        "day": {"temp": "-3°", "desc": "переменная облачность", "code": 2},
        "evening": {"temp": "-6°", "desc": "малооблачно", "code": 1},
        "wind": {"speed": "3–6 м/с", "dir": "СЗ"},
        "road_hint": "Местами возможна утренняя гололедица",
    }


def format_weather_for_prompt(weather_data: Optional[Dict[str, Any]]) -> str:
    """Format Open-Meteo weather_data into a concise factual line for LLM digest grounding."""
    if not weather_data:
        return "Данные о погоде временно недоступны."
    m = weather_data.get("morning", {})
    d = weather_data.get("day", {})
    e = weather_data.get("evening", {})
    w = weather_data.get("wind", {})
    road = weather_data.get("road_hint", "")
    return (
        f"Температура днём {weather_data.get('range_str', '')}: "
        f"утром {m.get('temp', '')} ({m.get('desc', '')}), "
        f"днём {d.get('temp', '')} ({d.get('desc', '')}), "
        f"вечером {e.get('temp', '')} ({e.get('desc', '')}). "
        f"Ветер {w.get('dir', '')} {w.get('speed', '')}. "
        f"Покрытие: {road}."
    )


# ------------------------------------------------------------------
# Dynamic Vector Weather & Traffic Icons
# ------------------------------------------------------------------

def _draw_sun(draw: ImageDraw.ImageDraw, cx: int, cy: int, r: int = 16) -> None:
    col = (251, 191, 36, 255)
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=col)
    for i in range(8):
        ang = i * (math.pi / 4)
        draw.line(
            [
                (cx + (r + 5) * math.cos(ang), cy + (r + 5) * math.sin(ang)),
                (cx + (r + 11) * math.cos(ang), cy + (r + 11) * math.sin(ang)),
            ],
            fill=col,
            width=3,
        )


def _draw_moon(draw: ImageDraw.ImageDraw, cx: int, cy: int, r: int = 18) -> None:
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(226, 232, 240, 255))
    draw.ellipse([cx - r + 10, cy - r - 4, cx + r + 10, cy + r - 4], fill=(15, 23, 42, 255))


def _draw_cloud(draw: ImageDraw.ImageDraw, cx: int, cy: int, col=(241, 245, 249, 248)) -> None:
    draw.ellipse([cx - 26, cy - 6, cx + 4, cy + 18], fill=col)
    draw.ellipse([cx - 12, cy - 16, cx + 16, cy + 14], fill=col)
    draw.ellipse([cx + 2, cy - 6, cx + 28, cy + 18], fill=col)
    draw.rounded_rectangle([cx - 24, cy + 2, cx + 26, cy + 18], radius=6, fill=col)


def _draw_sun_cloud(draw: ImageDraw.ImageDraw, cx: int, cy: int) -> None:
    _draw_sun(draw, cx + 12, cy - 12, r=12)
    _draw_cloud(draw, cx - 2, cy + 4)


def _draw_snowflake(
    draw: ImageDraw.ImageDraw,
    cx: int,
    cy: int,
    radius: int = 24,
    color=(224, 242, 254, 250),
    width: int = 3,
) -> None:
    for i in range(6):
        angle = i * (math.pi / 3)
        x2 = cx + radius * math.cos(angle)
        y2 = cy + radius * math.sin(angle)
        draw.line([(cx, cy), (x2, y2)], fill=color, width=width)
        bx = cx + radius * 0.58 * math.cos(angle)
        by = cy + radius * 0.58 * math.sin(angle)
        bl = radius * 0.34
        draw.line([(bx, by), (bx + bl * math.cos(angle + math.pi / 5), by + bl * math.sin(angle + math.pi / 5))], fill=color, width=width)
        draw.line([(bx, by), (bx + bl * math.cos(angle - math.pi / 5), by + bl * math.sin(angle - math.pi / 5))], fill=color, width=width)


def _draw_rain(draw: ImageDraw.ImageDraw, cx: int, cy: int) -> None:
    _draw_cloud(draw, cx, cy - 8)
    drop_col = (56, 189, 248, 255)
    for dx in (-14, 0, 14):
        draw.line([(cx + dx, cy + 14), (cx + dx - 4, cy + 24)], fill=drop_col, width=3)


def _draw_fog(draw: ImageDraw.ImageDraw, cx: int, cy: int) -> None:
    _draw_cloud(draw, cx, cy - 8, col=(203, 213, 225, 220))
    mist = (148, 163, 184, 230)
    for dy, hw in ((14, 22), (22, 16)):
        draw.line([(cx - hw, cy + dy), (cx + hw, cy + dy)], fill=mist, width=3)


def _draw_storm(draw: ImageDraw.ImageDraw, cx: int, cy: int) -> None:
    _draw_cloud(draw, cx, cy - 8, col=(148, 163, 184, 240))
    bolt = [(cx + 2, cy + 8), (cx - 6, cy + 19), (cx + 1, cy + 19), (cx - 4, cy + 29)]
    draw.line(bolt, fill=(251, 191, 36, 255), width=3)


def _draw_weather_icon(draw: ImageDraw.ImageDraw, cx: int, cy: int, code: int, is_evening: bool = False) -> None:
    if code == 0:
        if is_evening:
            _draw_moon(draw, cx, cy)
        else:
            _draw_sun(draw, cx, cy)
    elif code in (1, 2):
        _draw_sun_cloud(draw, cx, cy)
    elif code == 3:
        _draw_cloud(draw, cx, cy)
    elif code in (45, 48):
        _draw_fog(draw, cx, cy)
    elif code in (51, 53, 55, 61, 63, 65, 80, 81):
        _draw_rain(draw, cx, cy)
    elif code in (71, 73, 75, 77, 85, 86):
        _draw_snowflake(draw, cx, cy, radius=22)
    elif code == 95:
        _draw_storm(draw, cx, cy)
    else:
        _draw_cloud(draw, cx, cy)


def _draw_wind_streams(draw: ImageDraw.ImageDraw, cx: int, cy: int) -> None:
    col = (186, 230, 253, 240)
    lines = [
        [(cx - 28, cy - 11), (cx + 8, cy - 11), (cx + 18, cy - 16), (cx + 24, cy - 10), (cx + 17, cy - 4)],
        [(cx - 34, cy), (cx + 16, cy), (cx + 28, cy - 3), (cx + 34, cy + 4), (cx + 25, cy + 10)],
        [(cx - 18, cy + 11), (cx + 8, cy + 11), (cx + 17, cy + 15), (cx + 13, cy + 21)],
    ]
    for pts in lines:
        for k in range(len(pts) - 1):
            draw.line([pts[k], pts[k + 1]], fill=col, width=3)


def _draw_traffic_light(draw: ImageDraw.ImageDraw, cx: int, cy: int, level: Optional[int]) -> None:
    w, h = 34, 80
    draw.rounded_rectangle(
        [cx - w // 2, cy - h // 2, cx + w // 2, cy + h // 2],
        radius=12,
        fill=(10, 16, 28, 250),
        outline=(56, 78, 108, 220),
        width=2,
    )
    r = 8
    is_red = level is not None and level >= 7
    is_yel = level is not None and 4 <= level < 7
    is_grn = level is not None and level < 4

    red_col = (239, 68, 68, 255) if is_red else (55, 25, 28, 175)
    yel_col = (245, 158, 11, 255) if is_yel else (58, 45, 20, 175)
    grn_col = (34, 197, 94, 255) if is_grn else (20, 50, 32, 175)

    draw.ellipse([cx - r, cy - 23 - r, cx + r, cy - 23 + r], fill=red_col)
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=yel_col)
    draw.ellipse([cx - r, cy + 23 - r, cx + r, cy + 23 + r], fill=grn_col)


def _wrap_text(text: str, font: ImageFont.FreeTypeFont, max_w: int, max_lines: int = 2) -> List[str]:
    words = text.split()
    lines: List[str] = []
    cur = ""
    for w in words:
        test = f"{cur} {w}".strip()
        bbox = font.getbbox(test)
        if (bbox[2] - bbox[0]) <= max_w:
            cur = test
        else:
            if cur:
                lines.append(cur)
                if len(lines) >= max_lines:
                    return lines
            cur = w
    if cur and len(lines) < max_lines:
        lines.append(cur)
    return lines or [text]


def _fit_text_ellipsis(text: str, font: ImageFont.FreeTypeFont, max_w: int) -> str:
    if (font.getbbox(text)[2] - font.getbbox(text)[0]) <= max_w:
        return text
    s = text
    while len(s) > 4:
        s = s[:-1].rstrip()
        cand = s + "…"
        if (font.getbbox(cand)[2] - font.getbbox(cand)[0]) <= max_w:
            return cand
    return text[:4]


@lru_cache(maxsize=1)
def _resolve_fonts() -> Tuple[Path, Path, Path]:
    font_bold = FONTS_DIR / "CustomFont-Bold.ttf"
    heavy = font_bold
    for p in (Path(r"C:\Windows\Fonts\ariblk.ttf"), Path("/usr/share/fonts/truetype/msttcorefonts/Arial_Black.ttf"), font_bold):
        if p.is_file():
            heavy = p
            break
    body = font_bold
    for p in (Path(r"C:\Windows\Fonts\segoeuib.ttf"), Path(r"C:\Windows\Fonts\arialbd.ttf"), font_bold):
        if p.is_file():
            body = p
            break
    return font_bold, heavy, body


def render_morning_card(
    weather_data: Dict[str, Any],
    traffic_info: Optional[Dict[str, Any]] = None,
    style: str = "dark",
    output_path: Optional[Path] = None,
    now_local: Optional[datetime.datetime] = None,
    period_label: Optional[str] = None,
) -> str:
    """Render clean 900x1200 (3:4) weather & live Yandex traffic card synchronized with digest text."""
    W, H = 900, 1200
    font_bold_path, heavy_font_path, body_font_path = _resolve_fonts()

    # Exact traffic state — NEVER invent a fake number when level is None, and preserve 0 properly!
    traffic = traffic_info or {}
    traffic_level: Optional[int] = traffic.get("level")
    traffic_hint = (traffic.get("hint") or "").strip()
    traffic_time = (traffic.get("time") or "").strip()
    if traffic_level is not None:
        traffic_score_text = _format_points_ru(int(traffic_level))
        traffic_subtitle = traffic_hint or ("На дорогах свободно" if traffic_level < 4 else ("Местами затруднения" if traffic_level < 7 else "Плотный трафик"))
    else:
        traffic_score_text = "НЕТ ДАННЫХ"
        traffic_subtitle = traffic_hint or "Сервис Яндекс.Пробок временно недоступен"

    # 1. Background with fast vectorized gradient vignette
    baikal_bg_file = ASSETS_DIR / "baikal_card_bg.jpg"
    if style == "dark" and baikal_bg_file.is_file():
        with Image.open(str(baikal_bg_file)) as bg_src:
            bg = bg_src.convert("RGBA")
        bw, bh = bg.size
        scale = max(W / bw, H / bh)
        bg = bg.resize((int(bw * scale), int(bh * scale)), Image.Resampling.LANCZOS)
        cx, cy = (bg.size[0] - W) // 2, (bg.size[1] - H) // 2
        canvas = bg.crop((cx, cy, cx + W, cy + H))

        grad = np.zeros((H, W, 4), dtype=np.uint8)
        y_ratio = np.linspace(0.0, 1.0, H, dtype=np.float32)[:, None]
        grad[:, :, 0] = 7
        grad[:, :, 1] = 13
        grad[:, :, 2] = 26
        grad[:, :, 3] = np.clip(168 + 62 * y_ratio, 0, 255).astype(np.uint8)
        canvas = Image.alpha_composite(canvas, Image.fromarray(grad, mode="RGBA"))
    else:
        canvas = Image.new("RGBA", (W, H), (10, 16, 28, 255))

    ui = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(ui)

    # 2. Header: Sunrise pill | Circular Logo | Sunset pill
    logo_size = 96
    logo_cx, logo_cy = W // 2, 86
    chosen_logo = (ASSETS_DIR / "logo.jpg") if (ASSETS_DIR / "logo.jpg").is_file() else (ASSETS_DIR / "watermark.png")
    if chosen_logo.is_file():
        try:
            with Image.open(str(chosen_logo)) as logo_src:
                logo_img = logo_src.convert("RGBA").resize((logo_size, logo_size), Image.Resampling.LANCZOS)
            mask = Image.new("L", (logo_size, logo_size), 0)
            ImageDraw.Draw(mask).ellipse([0, 0, logo_size, logo_size], fill=255)
            ring_r = logo_size // 2 + 5
            draw.ellipse([logo_cx - ring_r, logo_cy - ring_r, logo_cx + ring_r, logo_cy + ring_r], outline=(56, 189, 248, 235), width=3)
            canvas.paste(logo_img, (logo_cx - logo_size // 2, logo_cy - logo_size // 2), mask)
        except Exception as e:
            logger.debug(f"Logo paste warning: {e}")

    pill_w, pill_h = 230, 70
    pill_y = logo_cy - pill_h // 2
    sub_lbl_f = ImageFont.truetype(str(font_bold_path), 16)
    sub_val_f = ImageFont.truetype(str(heavy_font_path), 27)

    for px_c, lbl, val, col in (
        (175, "ВОСХОД", weather_data.get("sunrise", "08:24"), (56, 189, 248, 255)),
        (W - 175, "ЗАКАТ", weather_data.get("sunset", "17:09"), (251, 146, 60, 255)),
    ):
        box = [px_c - pill_w // 2, pill_y, px_c + pill_w // 2, pill_y + pill_h]
        draw.rounded_rectangle(box, radius=pill_h // 2, fill=(13, 22, 40, 215), outline=(51, 75, 110, 185), width=2)
        lb = sub_lbl_f.getbbox(lbl)
        draw.text((px_c - (lb[2] - lb[0]) // 2 - lb[0], pill_y + 11 - lb[1]), lbl, font=sub_lbl_f, fill=col)
        vb = sub_val_f.getbbox(val)
        draw.text((px_c - (vb[2] - vb[0]) // 2 - vb[0], pill_y + 34 - vb[1]), val, font=sub_val_f, fill=(255, 255, 255, 255))

    # 3. Date badge + Hero Daily Temperature Range
    dt = now_local or datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
    date_prefix = f"{period_label.strip().upper()}  •  " if period_label and period_label.strip() else ""
    date_label = f"{date_prefix}ИРКУТСК  •  {dt.day} {_MONTHS_RU[dt.month]}, {_WEEKDAYS_RU[dt.weekday()]}"
    date_f = ImageFont.truetype(str(font_bold_path), 19)
    db = date_f.getbbox(date_label)
    dw = db[2] - db[0]
    dp_w = dw + 44
    dp_x = (W - dp_w) // 2
    draw.rounded_rectangle([dp_x, 166, dp_x + dp_w, 204], radius=19, fill=(15, 28, 50, 215), outline=(56, 189, 248, 110), width=1)
    draw.text(((W - dw) // 2 - db[0], 176 - db[1]), date_label, font=date_f, fill=(186, 230, 253, 255))

    hero_f = ImageFont.truetype(str(heavy_font_path), 82)
    range_str = weather_data.get("range_str", "-8° ... -3°")
    rb = hero_f.getbbox(range_str)
    rx = (W - (rb[2] - rb[0])) // 2 - rb[0]
    ry = 228 - rb[1]
    draw.text((rx + 3, ry + 4), range_str, font=hero_f, fill=(0, 0, 0, 200))
    draw.text((rx, ry), range_str, font=hero_f, fill=(255, 255, 255, 255))

    # 4. Three Symmetrical Weather Cards (УТРО | ДЕНЬ | ВЕЧЕР)
    margin = 46
    col_gap = 20
    col_w = (W - margin * 2 - col_gap * 2) // 3  # 256px each
    grid_y = 352
    grid_h = 278

    period_f = ImageFont.truetype(str(font_bold_path), 17)
    temp_col_f = ImageFont.truetype(str(heavy_font_path), 54)
    desc_col_f = ImageFont.truetype(str(body_font_path), 21)

    periods = [
        ("УТРО", weather_data.get("morning", {}), False),
        ("ДЕНЬ", weather_data.get("day", {}), False),
        ("ВЕЧЕР", weather_data.get("evening", {}), True),
    ]
    for idx, (pname, pdata, is_eve) in enumerate(periods):
        x0 = margin + idx * (col_w + col_gap)
        y0 = grid_y
        # Shadow + Glass card
        draw.rounded_rectangle([x0 + 2, y0 + 6, x0 + col_w + 2, y0 + grid_h + 6], radius=24, fill=(0, 0, 0, 95))
        draw.rounded_rectangle([x0, y0, x0 + col_w, y0 + grid_h], radius=24, fill=(14, 24, 42, 225), outline=(48, 72, 108, 190), width=2)
        draw.line([(x0 + 22, y0 + 1), (x0 + col_w - 22, y0 + 1)], fill=(255, 255, 255, 60), width=1)

        ccx = x0 + col_w // 2
        # Centered Period Pill
        pb = period_f.getbbox(pname)
        pw = (pb[2] - pb[0]) + 28
        draw.rounded_rectangle([ccx - pw // 2, y0 + 18, ccx + pw // 2, y0 + 48], radius=10, fill=(24, 52, 88, 235))
        draw.text((ccx - (pb[2] - pb[0]) // 2 - pb[0], y0 + 25 - pb[1]), pname, font=period_f, fill=(56, 189, 248, 255))

        # Dynamic Weather Icon
        _draw_weather_icon(draw, ccx, y0 + 100, int(pdata.get("code", 3)), is_evening=is_eve)

        # Temperature
        t_txt = str(pdata.get("temp", "0°"))
        tb = temp_col_f.getbbox(t_txt)
        draw.text((ccx - (tb[2] - tb[0]) // 2 - tb[0], y0 + 148 - tb[1]), t_txt, font=temp_col_f, fill=(255, 255, 255, 255))

        # Wrapped description (up to 2 lines, centered)
        desc_txt = str(pdata.get("desc", "")).capitalize()
        lines = _wrap_text(desc_txt, desc_col_f, col_w - 28, max_lines=2)
        for li, line in enumerate(lines):
            lb = desc_col_f.getbbox(line)
            draw.text(
                (ccx - (lb[2] - lb[0]) // 2 - lb[0], y0 + 216 + li * 26 - lb[1]),
                line,
                font=desc_col_f,
                fill=(203, 213, 225, 255),
            )

    # 5. Full-width Card: Wind & Road Surface Advisory
    full_w = W - margin * 2  # 808px
    wind_y = grid_y + grid_h + 22
    wind_h = 152
    draw.rounded_rectangle([margin + 2, wind_y + 6, margin + full_w + 2, wind_y + wind_h + 6], radius=24, fill=(0, 0, 0, 95))
    draw.rounded_rectangle([margin, wind_y, margin + full_w, wind_y + wind_h], radius=24, fill=(14, 24, 42, 228), outline=(48, 72, 108, 190), width=2)
    draw.line([(margin + 24, wind_y + 1), (margin + full_w - 24, wind_y + 1)], fill=(255, 255, 255, 60), width=1)

    w_pill = "ВЕТЕР И ДОРОГА"
    wpb = period_f.getbbox(w_pill)
    draw.rounded_rectangle([margin + 28, wind_y + 20, margin + 28 + (wpb[2] - wpb[0]) + 24, wind_y + 50], radius=9, fill=(24, 52, 88, 235))
    draw.text((margin + 40 - wpb[0], wind_y + 27 - wpb[1]), w_pill, font=period_f, fill=(56, 189, 248, 255))

    wind_info = weather_data.get("wind", {})
    wind_val = f"{wind_info.get('dir', 'СЗ')}  •  {wind_info.get('speed', '3–6 м/с')}"
    wind_val_f = ImageFont.truetype(str(heavy_font_path), 34)
    wvb = wind_val_f.getbbox(wind_val)
    draw.text((margin + 28 - wvb[0], wind_y + 66 - wvb[1]), wind_val, font=wind_val_f, fill=(255, 255, 255, 255))

    road_f = ImageFont.truetype(str(body_font_path), 22)
    road_txt = _fit_text_ellipsis(weather_data.get("road_hint", "Учитывайте дорожные условия"), road_f, full_w - 150)
    rd_b = road_f.getbbox(road_txt)
    draw.text((margin + 28 - rd_b[0], wind_y + 112 - rd_b[1]), road_txt, font=road_f, fill=(186, 230, 253, 245))

    _draw_wind_streams(draw, margin + full_w - 72, wind_y + wind_h // 2)

    # 6. Full-width Hero Card: Live Yandex Traffic
    tr_y = wind_y + wind_h + 22
    tr_h = 266

    if traffic_level is None:
        accent_col = (148, 163, 184, 255)
        pill_bg = (45, 55, 72, 230)
        border_col = (100, 116, 139, 195)
    elif traffic_level < 4:
        accent_col = (74, 222, 128, 255)
        pill_bg = (20, 62, 42, 235)
        border_col = (34, 197, 94, 180)
    elif traffic_level < 7:
        accent_col = (251, 191, 36, 255)
        pill_bg = (66, 48, 18, 235)
        border_col = (245, 158, 11, 185)
    else:
        accent_col = (248, 113, 113, 255)
        pill_bg = (74, 24, 28, 235)
        border_col = (239, 68, 68, 195)

    draw.rounded_rectangle([margin + 2, tr_y + 6, margin + full_w + 2, tr_y + tr_h + 6], radius=24, fill=(0, 0, 0, 105))
    draw.rounded_rectangle([margin, tr_y, margin + full_w, tr_y + tr_h], radius=24, fill=(15, 26, 46, 238), outline=border_col, width=2)
    draw.line([(margin + 24, tr_y + 1), (margin + full_w - 24, tr_y + 1)], fill=(255, 255, 255, 70), width=1)

    tr_tag = f"ЯНДЕКС.ПРОБКИ • {traffic_time}" if traffic_time else "ЯНДЕКС.ПРОБКИ • ИРКУТСК"
    tpb = period_f.getbbox(tr_tag)
    draw.rounded_rectangle([margin + 28, tr_y + 22, margin + 28 + (tpb[2] - tpb[0]) + 24, tr_y + 52], radius=9, fill=pill_bg)
    draw.text((margin + 40 - tpb[0], tr_y + 29 - tpb[1]), tr_tag, font=period_f, fill=accent_col)

    tr_score_f = ImageFont.truetype(str(heavy_font_path), 58 if traffic_level is not None else 44)
    tsb = tr_score_f.getbbox(traffic_score_text)
    draw.text((margin + 28 - tsb[0], tr_y + 72 - tsb[1]), traffic_score_text, font=tr_score_f, fill=accent_col)

    tr_sub_f = ImageFont.truetype(str(body_font_path), 24)
    sub_fit = _fit_text_ellipsis(traffic_subtitle, tr_sub_f, full_w - 140)
    ssb = tr_sub_f.getbbox(sub_fit)
    draw.text((margin + 28 - ssb[0], tr_y + 146 - ssb[1]), sub_fit, font=tr_sub_f, fill=(226, 232, 240, 255))

    # 10-segment visual congestion bar
    bar_x0 = margin + 28
    bar_y0 = tr_y + 202
    seg_gap = 8
    total_bar_w = full_w - 140
    seg_w = (total_bar_w - seg_gap * 9) // 10
    seg_h = 22
    for s_idx in range(10):
        sx = bar_x0 + s_idx * (seg_w + seg_gap)
        is_active = traffic_level is not None and s_idx < int(traffic_level)
        if is_active:
            seg_col = (34, 197, 94, 245) if s_idx < 3 else ((245, 158, 11, 245) if s_idx < 6 else (239, 68, 68, 245))
        else:
            seg_col = (30, 44, 68, 190)
        draw.rounded_rectangle([sx, bar_y0, sx + seg_w, bar_y0 + seg_h], radius=6, fill=seg_col)

    _draw_traffic_light(draw, margin + full_w - 64, tr_y + 128, level=traffic_level)

    # 7. Bottom Branding Bar
    bar_h = 64
    bar_y = H - bar_h
    draw.rectangle([0, bar_y, W, H], fill=(7, 11, 20, 252))
    draw.line([(0, bar_y), (W, bar_y)], fill=(45, 68, 102, 220), width=1)

    bot_font = ImageFont.truetype(str(font_bold_path), 21)
    bot_text = "Н А   К О Л Ё С А Х   |   И Р К У Т С К А Я   О Б Л А С Т Ь"
    bb = bot_font.getbbox(bot_text)
    draw.text(
        ((W - (bb[2] - bb[0])) // 2 - bb[0], bar_y + (bar_h - (bb[3] - bb[1])) // 2 - bb[1]),
        bot_text,
        font=bot_font,
        fill=(241, 245, 249, 255),
    )

    out_rgb = Image.alpha_composite(canvas, ui).convert("RGB")
    dest_path = Path(output_path) if output_path else (ASSETS_DIR / "morning_card.jpg")
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    out_rgb.save(str(dest_path), "JPEG", quality=95)
    return str(dest_path)
