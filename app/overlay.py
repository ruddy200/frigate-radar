"""Vykreslení rychlosti, času, místa a značky do fotky."""
import io
import os
from datetime import datetime

from PIL import Image, ImageDraw, ImageFont

from . import db

FONT_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
FONT_REG = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


def _font(size: int, bold=True):
    try:
        return ImageFont.truetype(FONT_BOLD if bold else FONT_REG, size)
    except OSError:
        return ImageFont.load_default(size)


def make_sign(limit: int, size: int) -> Image.Image:
    """Vygeneruje značku B20a (nejvyšší dovolená rychlost)."""
    big = size * 4
    img = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((0, 0, big - 1, big - 1), fill=(200, 16, 46, 255))
    ring = int(big * 0.11)
    d.ellipse((ring, ring, big - 1 - ring, big - 1 - ring), fill=(255, 255, 255, 255))
    text = str(int(limit))
    fsize = int(big * (0.48 if len(text) <= 2 else 0.36))
    f = _font(fsize)
    d.text((big / 2, big / 2), text, font=f, fill=(0, 0, 0, 255), anchor="mm")
    return img.resize((size, size), Image.LANCZOS)


def _sign_image(s: dict, size: int) -> Image.Image:
    if s.get("sign_custom") and os.path.exists(db.SIGN_PATH):
        img = Image.open(db.SIGN_PATH).convert("RGBA")
        ratio = size / max(img.size)
        return img.resize((max(1, int(img.width * ratio)), max(1, int(img.height * ratio))), Image.LANCZOS)
    return make_sign(int(s["speed_limit"]), size)


def _corner(pos: str, W: int, H: int, w: int, h: int, m: int):
    x = m if "left" in pos else W - w - m
    y = m if "top" in pos else H - h - m
    return x, y


def fmt_time(ts_local: str) -> str:
    dt = datetime.strptime(ts_local, "%Y-%m-%d %H:%M:%S")
    return dt.strftime("%-d. %-m. %Y  %H:%M:%S")


def render(img: Image.Image, p: dict, s: dict) -> Image.Image:
    """p = průjezd (dict): speed (kalibrovaná), ts_local, direction_label."""
    img = img.convert("RGB")
    if not s["ov_enabled"]:
        return img
    W, H = img.size
    scale = max(20, int(s["ov_scale"])) / 100
    m = max(6, int(H * 0.02))
    base = max(12, int(H * 0.042 * scale))

    lines = []  # (text, font, color)
    speed = p.get("speed")
    if s["ov_speed"] and speed is not None:
        over = speed > float(s["speed_limit"])
        color = (255, 70, 70) if (over and s["ov_highlight"]) else (255, 255, 255)
        lines.append((f"{speed:.0f} km/h", _font(int(base * 1.6)), color))
    if s["ov_time"]:
        lines.append((fmt_time(p["ts_local"]), _font(base, False), (255, 255, 255)))
    if s["ov_location"] and s["location_text"]:
        lines.append((s["location_text"], _font(base, False), (255, 255, 255)))
    if s["ov_direction"] and p.get("direction_label"):
        lines.append((p["direction_label"], _font(base, False), (255, 255, 255)))

    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)

    box = None
    if lines:
        pad = int(base * 0.5)
        gap = int(base * 0.25)
        sizes = [d.textbbox((0, 0), t, font=f) for t, f, _ in lines]
        bw = max(b[2] - b[0] for b in sizes) + 2 * pad
        bh = sum(b[3] - b[1] for b in sizes) + gap * (len(lines) - 1) + 2 * pad
        bx, by = _corner(s["ov_text_pos"], W, H, bw, bh, m)
        alpha = int(255 * int(s["ov_bg_opacity"]) / 100)
        d.rounded_rectangle((bx, by, bx + bw, by + bh), radius=int(base * 0.4), fill=(0, 0, 0, alpha))
        y = by + pad
        for (t, f, col), b in zip(lines, sizes):
            d.text((bx + pad - b[0], y - b[1]), t, font=f, fill=col + (255,))
            y += (b[3] - b[1]) + gap
        box = (bx, by, bw, bh)

    out = Image.alpha_composite(img.convert("RGBA"), overlay)

    if s["ov_sign"]:
        size = max(24, int(H * 0.17 * scale))
        sign = _sign_image(s, size)
        sx, sy = _corner(s["ov_sign_pos"], W, H, sign.width, sign.height, m)
        if box and s["ov_sign_pos"] == s["ov_text_pos"]:
            # stejný roh -> značku dáme vedle textového boxu
            bx, by, bw, bh = box
            sx = bx + bw + m if "left" in s["ov_sign_pos"] else bx - sign.width - m
        out.alpha_composite(sign, (int(sx), int(sy)))

    return out.convert("RGB")


def to_jpeg(img: Image.Image, quality=88) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def placeholder(W=1280, H=720) -> Image.Image:
    img = Image.new("RGB", (W, H), (70, 80, 90))
    d = ImageDraw.Draw(img)
    d.rectangle((0, int(H * 0.35), W, int(H * 0.55)), fill=(90, 95, 100))
    d.text((W / 2, H * 0.2), "Ukázka – zatím žádná fotka", font=_font(int(H * 0.05)),
           fill=(200, 200, 200), anchor="mm")
    return img
