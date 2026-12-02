"""Packaging for a plan-mode render: everything that turns an MP4 into an upload-ready video.

  * ``prepare_audio``   narration + looping music bed that ducks under the voice (+ silent tail for the end card)
  * ``make_end_card``   logo end-card frame
  * ``make_thumbnails`` three 1280x720 thumbnail variants with a fixed corner logo mark
  * ``build_metadata``  title / description (chapters, sources, credits) / tags, written next to the video

Pillow and ffmpeg are imported lazily so the pure helpers (chapters, description) can be tested without them.
"""

from __future__ import annotations

import re
import logging
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

BRAND_BG = (22, 23, 28)
BRAND_BLUE = (79, 140, 255)
WHITE = (255, 255, 255)

MUSIC_LEVEL = 0.12          # linear gain on the bed before ducking (about -18 dB); tune by ear
END_CARD_FADE_SECONDS = 0.6
THUMB_SIZE = (1280, 720)
MIN_CHAPTER_SECONDS = 10.0  # YouTube ignores chapters shorter than 10 s
DESCRIPTION_LIMIT = 5000    # YouTube's description cap in characters


# ── Paths ────────────────────────────────────────────────────────────────────

def find_local(path: str | None, plan_dir: Path) -> Path | None:
    """Resolve a plan-relative path. Tries the plan's folder, its parent (repo root for episodes/), then cwd."""
    if not path:
        return None
    p = Path(path).expanduser()
    if p.is_absolute():
        return p if p.exists() else None
    for base in (plan_dir, plan_dir.parent, Path.cwd()):
        cand = (base / p).resolve()
        if cand.exists():
            return cand
    return None


# ── Audio ────────────────────────────────────────────────────────────────────

def audio_filter_graph(total: float, tail: float, music: bool) -> str:
    """ffmpeg filter graph: narration (+ silent tail) mixed with a looping, ducked music bed."""
    full = total + tail
    narr = f"[0:a]aresample=44100,aformat=channel_layouts=stereo,apad=pad_dur={tail:.3f},atrim=0:{full:.3f}"
    if not music:
        return f"{narr}[out]"
    fade_out_start = max(0.0, full - 2.0)
    return (
        f"{narr},asplit=2[n][sc];"
        f"[1:a]aresample=44100,aformat=channel_layouts=stereo,aloop=loop=-1:size=2147483647,"
        f"atrim=0:{full:.3f},afade=t=in:st=0:d=2,afade=t=out:st={fade_out_start:.3f}:d=2,"
        f"volume={MUSIC_LEVEL}[m];"
        f"[m][sc]sidechaincompress=threshold=0.02:ratio=6:attack=20:release=1800[duck];"
        f"[n][duck]amix=inputs=2:duration=first:normalize=0[out]"
    )


def prepare_audio(narration: Path, music: Path | None, out: Path, total: float, tail: float = 0.0) -> Path:
    """Write the final soundtrack: narration, a silent ``tail`` after it, and the music bed under both.

    The bed loops to cover the whole video, fades in and out, and is ducked by the narration (sidechain),
    so it swells slightly in the tail where the end card is shown. The renderer normalises loudness afterwards.
    """
    cmd = ["ffmpeg", "-y", "-i", str(narration)]
    if music:
        cmd += ["-i", str(music)]
    cmd += ["-filter_complex", audio_filter_graph(total, tail, music is not None),
            "-map", "[out]", "-ar", "44100", str(out)]
    res = subprocess.run(cmd, capture_output=True)
    if res.returncode != 0:
        raise RuntimeError(f"audio prepare failed: {res.stderr.decode()[-500:]}")
    return out


# ── Images ───────────────────────────────────────────────────────────────────

def _font(size: int):
    from services.renderer import _find_font

    return _find_font(size)


def _load_logo(logo: Path):
    from PIL import Image

    return Image.open(logo).convert("RGBA")


def logo_mark(logo: Path):
    """Just the ring symbol (no wordmark): everything above the first empty gap in the logo."""
    from PIL import Image

    img = _load_logo(logo)
    alpha = img.split()[3]
    w, h = img.size
    rows = [alpha.crop((0, y, w, y + 1)).getbbox() is not None for y in range(h)]
    seen, gap = False, 0
    cut = h
    for y, filled in enumerate(rows):
        if filled:
            seen, gap = True, 0
        elif seen:
            gap += 1
            if gap > max(4, h // 50):
                cut = y - gap
                break
    mark = img.crop((0, 0, w, cut))
    box = mark.split()[3].getbbox()
    return mark.crop(box) if box else mark


def _cover(img, size):
    from PIL import Image

    w, h = size
    r = max(w / img.width, h / img.height)
    img = img.resize((max(w, int(img.width * r)), max(h, int(img.height * r))), Image.LANCZOS)
    left, top = (img.width - w) // 2, (img.height - h) // 2
    return img.crop((left, top, left + w, top + h))


def make_end_card(logo: Path, out_png: Path, width: int, height: int,
                  line: str = "Subscribe for the next one") -> Path:
    """Dark frame with the full logo centred and one quiet line under it."""
    from PIL import Image, ImageDraw

    canvas = Image.new("RGBA", (width, height), BRAND_BG + (255,))
    lg = _load_logo(logo)
    target_h = int(height * 0.60)
    lg = lg.resize((int(lg.width * target_h / lg.height), target_h), Image.LANCZOS)
    y0 = int(height * 0.12)
    canvas.alpha_composite(lg, ((width - lg.width) // 2, y0))
    if line:
        draw = ImageDraw.Draw(canvas)
        font = _font(max(26, int(height * 0.034)))
        tw = draw.textlength(line, font=font)
        draw.text(((width - tw) / 2, y0 + target_h + int(height * 0.06)), line, font=font, fill=(170, 176, 190, 255))
    out_png.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(out_png)
    return out_png


def _fit_lines(draw, lines: list[str], max_w: int, max_h: int, start: int):
    size = start
    while size > 40:
        font = _font(size)
        widest = max(draw.textlength(t, font=font) for t in lines)
        if widest <= max_w and size * 1.12 * len(lines) <= max_h:
            return font, size
        size -= 6
    return _font(40), 40


def _draw_text(draw, lines, font, size, x, y, last_blue=True, stroke=7):
    for i, line in enumerate(lines):
        colour = BRAND_BLUE if (last_blue and i == len(lines) - 1 and len(lines) > 1) else WHITE
        draw.text((x, y + i * int(size * 1.12)), line, font=font, fill=colour,
                  stroke_width=stroke, stroke_fill=(0, 0, 0))


YELLOW = (255, 212, 0)
RED = (232, 48, 58)


def _icon_ram():
    from PIL import Image, ImageDraw

    S = 2
    w, h = 640 * S, 250 * S
    im = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((0, 0, w, h - 40 * S), radius=18 * S, fill=(24, 150, 96), outline=WHITE, width=6 * S)
    n = 8
    cw = (w - 80 * S) / n
    for i in range(n):
        x = 40 * S + i * cw + 8 * S
        d.rounded_rectangle((x, 40 * S, x + cw - 16 * S, h - 90 * S), radius=8 * S, fill=(22, 24, 30),
                            outline=(80, 84, 96), width=2 * S)
        d.rectangle((x + 14 * S, 62 * S, x + cw - 30 * S, 72 * S), fill=(130, 134, 146))
    pins = 36
    pw = (w - 60 * S) / pins
    for i in range(pins):
        x = 30 * S + i * pw
        if abs(x - w * 0.4) < 14 * S:
            continue
        d.rectangle((x + 2 * S, h - 40 * S, x + pw - 2 * S, h), fill=(244, 204, 64))
    return im


def _icon_ssd():
    from PIL import Image, ImageDraw

    S = 2
    w, h = 520 * S, 330 * S
    im = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((0, 0, w - 50 * S, h), radius=28 * S, fill=(38, 42, 58), outline=WHITE, width=6 * S)
    d.rectangle((0, h * 0.62, w - 50 * S, h * 0.62 + 34 * S), fill=BRAND_BLUE)
    f = _font(150 * S // 2)
    d.text((44 * S, 36 * S), "SSD", font=f, fill=WHITE)
    for i in range(7):
        d.rectangle((w - 40 * S, 40 * S + i * 36 * S, w, 62 * S + i * 36 * S), fill=(244, 204, 64))
    return im


def _icon_usbc():
    from PIL import Image, ImageDraw

    S = 2
    w, h = 600 * S, 270 * S
    im = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((0, 0, w, h), radius=h // 2, fill=(206, 211, 222), outline=WHITE, width=6 * S)
    d.rounded_rectangle((34 * S, 34 * S, w - 34 * S, h - 34 * S), radius=(h - 68 * S) // 2, fill=(20, 22, 28))
    d.rounded_rectangle((90 * S, h // 2 - 20 * S, w - 90 * S, h // 2 + 20 * S), radius=20 * S, fill=(206, 211, 222))
    return im


ICONS = {"ram": (_icon_ram, "up"), "ssd": (_icon_ssd, "up"), "usbc": (_icon_usbc, "question")}


def _badge(size: int, kind: str):
    from PIL import Image, ImageDraw

    S = 2
    im = Image.new("RGBA", (size * S, size * S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    c = size * S / 2
    colour = RED if kind == "up" else YELLOW
    d.ellipse((0, 0, size * S - 1, size * S - 1), fill=colour, outline=WHITE, width=6 * S)
    if kind == "up":
        d.polygon([(c, c - 0.30 * size * S), (c + 0.28 * size * S, c + 0.02 * size * S), (c + 0.12 * size * S, c + 0.02 * size * S),
                   (c + 0.12 * size * S, c + 0.30 * size * S), (c - 0.12 * size * S, c + 0.30 * size * S),
                   (c - 0.12 * size * S, c + 0.02 * size * S), (c - 0.28 * size * S, c + 0.02 * size * S)], fill=WHITE)
    else:
        f = _font(int(size * S * 0.70))
        tw = d.textlength("?", font=f)
        d.text((c - tw / 2, c - size * S * 0.42), "?", font=f, fill=(20, 22, 28))
    return im.resize((size, size), Image.LANCZOS)


def _glow_bg(W, H, cx, cy, radius, colour=(40, 90, 220)):
    import numpy as np
    from PIL import Image

    yy, xx = np.mgrid[0:H, 0:W]
    d = np.sqrt((xx - cx) ** 2 + (yy - cy) ** 2) / radius
    g = np.clip(1 - d, 0, 1) ** 2
    base = np.array([10, 12, 22], dtype=float) + (yy / H)[..., None] * np.array([6, 6, 10])
    arr = base + g[..., None] * np.array(colour, dtype=float)
    return Image.fromarray(np.clip(arr, 0, 255).astype("uint8"), "RGB").convert("RGBA")


def _place_icon(base, name, width, cx, cy, angle=0):
    """Icon with drop shadow, blue glow and an optional price/question badge, centred at (cx, cy)."""
    from PIL import Image, ImageFilter

    fn, badge = ICONS[name]
    ic = fn()
    ic = ic.resize((width, int(ic.height * width / ic.width)), Image.LANCZOS)
    if angle:
        ic = ic.rotate(angle, expand=True, resample=Image.BICUBIC)
    alpha = ic.split()[3]
    pad = 90
    layer = Image.new("RGBA", (ic.width + pad * 2, ic.height + pad * 2), (0, 0, 0, 0))
    big = Image.new("L", layer.size, 0)
    big.paste(alpha, (pad, pad))
    glow = Image.new("RGBA", layer.size, BRAND_BLUE + (0,))
    glow.putalpha(big.filter(ImageFilter.GaussianBlur(28)).point(lambda v: min(255, int(v * 1.15))))
    layer.alpha_composite(glow)
    shadow = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    shadow.putalpha(big.filter(ImageFilter.GaussianBlur(10)).point(lambda v: int(v * 0.7)))
    layer.alpha_composite(shadow, (8, 12))
    layer.alpha_composite(ic, (pad, pad))
    if badge:
        b = _badge(int(width * 0.30), badge)
        layer.alpha_composite(b, (layer.width - b.width - pad // 3, pad // 3))
    base.alpha_composite(layer, (int(cx - layer.width / 2), int(cy - layer.height / 2)))


def _text_block(draw, lines, font, size, x, y, align="left", W=0, highlight=True):
    """Bold uppercase text: white lines, last line yellow, thick black outline plus a hard shadow."""
    lh = int(size * 1.08)
    for i, line in enumerate(lines):
        colour = YELLOW if (highlight and i == len(lines) - 1 and len(lines) > 1) else WHITE
        tw = draw.textlength(line, font=font)
        xx = x if align == "left" else (W - tw) / 2
        yy = y + i * lh
        draw.text((xx + 6, yy + 8), line, font=font, fill=(0, 0, 0), stroke_width=10, stroke_fill=(0, 0, 0))
        draw.text((xx, yy), line, font=font, fill=colour, stroke_width=10, stroke_fill=(0, 0, 0))
    return lh * len(lines)


def _icon_thumbnails(text: str, background: Path | None, logo: Path | None, out_dir: Path, stem: str,
                     icon: str = "") -> list[Path]:
    """Three high-contrast 1280x720 variants for Test & Compare. Big 2-line text (last line yellow), a bold
    icon with a price/question badge, and the logo ring mark in the same bottom-right corner every time."""
    from PIL import Image, ImageDraw, ImageEnhance

    W, H = THUMB_SIZE
    lines = [ln.strip().upper() for ln in text.replace("\\n", "\n").split("\n") if ln.strip()] or ["SECOND ORDER"]
    icon = icon if icon in ICONS else ""
    photo = None
    if background and background.exists():
        try:
            photo = _cover(Image.open(background).convert("RGB"), (W, H))
        except Exception as exc:  # noqa: BLE001
            logger.warning("thumbnail background unusable (%s); using brand background", exc)
    mark = logo_mark(logo) if logo and logo.exists() else None
    out_dir.mkdir(parents=True, exist_ok=True)
    outputs: list[Path] = []

    def stamp(img):
        if mark is not None:
            mh = 100
            m = mark.resize((int(mark.width * mh / mark.height), mh), Image.LANCZOS)
            img.alpha_composite(m, (W - m.width - 36, H - mh - 30))
        return img

    def save(img, tag):
        p = out_dir / f"{stem} - thumbnail {tag}.png"
        stamp(img).convert("RGB").save(p)
        outputs.append(p)

    # A — icon right, big stacked text left on a blue glow
    a_lines = [w for ln in lines[:-1] for w in ln.split()] + [lines[-1]] if len(lines) > 1 else lines
    if len(a_lines) > 3:
        a_lines = lines
    base = _glow_bg(W, H, W * 0.74, H * 0.48, 620)
    d = ImageDraw.Draw(base)
    text_w = int(W * (0.50 if icon else 0.86))
    font, size = _fit_lines(d, a_lines, text_w, int(H * 0.84), 240)
    block = int(size * 1.08 * len(a_lines))
    if icon:
        _place_icon(base, icon, 440, W * 0.745, H * 0.46, angle=-7)
    d = ImageDraw.Draw(base)
    _text_block(d, a_lines, font, size, 48, (H - block) / 2 - 6)
    save(base, "A")

    # B — photo (or glow) darkened and tinted, huge text bottom-left, icon top-right
    if photo is not None:
        base = ImageEnhance.Contrast(ImageEnhance.Brightness(photo).enhance(0.55)).enhance(1.25).convert("RGBA")
        base.alpha_composite(Image.new("RGBA", (W, H), (15, 40, 120, 70)))
    else:
        base = _glow_bg(W, H, W * 0.3, H * 0.3, 700, colour=(30, 60, 170))
    d = ImageDraw.Draw(base)
    font, size = _fit_lines(d, lines, int(W * 0.90), int(H * 0.62), 250)
    block = int(size * 1.08 * len(lines))
    if icon:
        _place_icon(base, icon, 380, W * 0.76, H * 0.26, angle=6)
    d = ImageDraw.Draw(base)
    _text_block(d, lines, font, size, 52, H - block - 36)
    save(base, "B")

    # C — centred, icon on top, yellow highlight bar behind the last line
    base = _glow_bg(W, H, W * 0.5, H * 0.30, 560)
    d = ImageDraw.Draw(base)
    font, size = _fit_lines(d, lines, int(W * 0.88), int(H * 0.44), 200)
    lh = int(size * 1.08)
    block = lh * len(lines)
    y0 = H - block - 60
    if icon:
        _place_icon(base, icon, 440, W * 0.5, y0 / 2 + 10)
    d = ImageDraw.Draw(base)
    for i, line in enumerate(lines):
        tw = d.textlength(line, font=font)
        yy = y0 + i * lh
        last = i == len(lines) - 1 and len(lines) > 1
        if last:
            d.rounded_rectangle(((W - tw) / 2 - 28, yy + size * 0.06, (W + tw) / 2 + 28, yy + size * 1.02), radius=16, fill=YELLOW)
            d.text(((W - tw) / 2, yy), line, font=font, fill=(12, 14, 22))
        else:
            d.text(((W - tw) / 2 + 5, yy + 7), line, font=font, fill=(0, 0, 0), stroke_width=10, stroke_fill=(0, 0, 0))
            d.text(((W - tw) / 2, yy), line, font=font, fill=WHITE, stroke_width=10, stroke_fill=(0, 0, 0))
    save(base, "C")
    return outputs


# ── Photo thumbnails: the "Second Order" look ────────────────────────────────
# A real, colour-graded photo of the thing the viewer owns (the effect), the cause shown inside the
# channel's broken ring (the logo motif), a blue arc pointing from cause to effect, one hard number
# on a price-tag chip, and at most three words. The ring is what makes it recognisably ours.

def _grade(photo, W, H):
    from PIL import Image, ImageEnhance

    img = _cover(photo.convert("RGB"), (W, H))
    img = ImageEnhance.Color(img).enhance(0.85)
    img = ImageEnhance.Contrast(img).enhance(1.25)
    img = ImageEnhance.Brightness(img).enhance(0.78).convert("RGBA")
    img.alpha_composite(Image.new("RGBA", (W, H), (10, 30, 80, 55)))  # cool, cinematic cast
    return img


def _side_shade(W, H, from_left=True, strength=235, reach=0.62):
    import numpy as np
    from PIL import Image

    x = np.linspace(0, 1, W) if from_left else np.linspace(1, 0, W)
    a = np.clip(1 - x / reach, 0, 1) ** 1.4 * strength
    arr = np.zeros((H, W, 4), dtype="uint8")
    arr[..., :3] = (8, 9, 14)
    arr[..., 3] = a[None, :].astype("uint8")
    return Image.fromarray(arr, "RGBA")


def _ring_inset(photo, d: int):
    """Circular crop of the cause photo inside the logo's broken ring (white arc + blue arc)."""
    from PIL import Image, ImageDraw

    S = 2
    D = d * S
    pad = int(D * 0.24)
    out = Image.new("RGBA", (D + 2 * pad, D + 2 * pad), (0, 0, 0, 0))
    c = _cover(photo.convert("RGB"), (D, D)).convert("RGBA")
    mask = Image.new("L", (D, D), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, D - 1, D - 1), fill=255)
    out.paste(c, (pad, pad), mask)
    dr = ImageDraw.Draw(out)
    w = int(D * 0.055)
    box1 = (pad - w * 1.4, pad - w * 1.4, pad + D + w * 1.4, pad + D + w * 1.4)
    dr.arc(box1, 100, 330, fill=WHITE, width=w)                    # white arc, like the logo
    box2 = (pad - w * 3.2, pad - w * 3.2, pad + D + w * 3.2, pad + D + w * 3.2)
    dr.arc(box2, 290, 20, fill=BRAND_BLUE, width=w)               # outer blue arc
    for ang in (100, 330):                                         # round caps
        import math
        r = (box1[2] - box1[0]) / 2 - w / 2
        cx, cy = out.width / 2, out.height / 2
        x, y = cx + r * math.cos(math.radians(ang)), cy + r * math.sin(math.radians(ang))
        dr.ellipse((x - w / 2, y - w / 2, x + w / 2, y + w / 2), fill=WHITE)
    return out.resize((out.width // S, out.height // S), Image.LANCZOS)


def _arc_arrow(img, start, end, bend=0.35, width=14, colour=BRAND_BLUE):
    """Curved arrow from start to end (quadratic Bezier) with a solid head."""
    import math
    from PIL import ImageDraw

    (x0, y0), (x1, y1) = start, end
    mx, my = (x0 + x1) / 2, (y0 + y1) / 2
    nx, ny = -(y1 - y0), (x1 - x0)
    cx, cy = mx + nx * bend, my + ny * bend
    pts = [((1 - t) ** 2 * x0 + 2 * (1 - t) * t * cx + t ** 2 * x1,
            (1 - t) ** 2 * y0 + 2 * (1 - t) * t * cy + t ** 2 * y1) for t in [i / 40 for i in range(37)]]
    d = ImageDraw.Draw(img)
    d.line(pts, fill=(0, 0, 0, 160), width=width + 8, joint="curve")
    d.line(pts, fill=colour, width=width, joint="curve")
    (ax, ay), (bx, by) = pts[-2], pts[-1]
    ang = math.atan2(by - ay, bx - ax)
    L = width * 3.2
    tip = (bx + math.cos(ang) * L * 0.9, by + math.sin(ang) * L * 0.9)
    left = (bx + math.cos(ang + 2.4) * L * 0.6, by + math.sin(ang + 2.4) * L * 0.6)
    right = (bx + math.cos(ang - 2.4) * L * 0.6, by + math.sin(ang - 2.4) * L * 0.6)
    d.polygon([tip, left, right], fill=colour)


def _stat_chip(img, text, x, y, size=78, colour=None):
    """Price-tag chip: red rounded label with a punched hole, white bold number."""
    from PIL import ImageDraw

    colour = colour or RED
    d = ImageDraw.Draw(img)
    f = _font(size)
    tw = d.textlength(text, font=f)
    h = int(size * 1.45)
    hole = int(size * 0.25)
    W = img.width
    x = min(x, W - (tw + hole + size * 0.9) - 30)
    box = (x, y, x + tw + hole + size * 0.9, y + h)
    d.rounded_rectangle((box[0] + 6, box[1] + 9, box[2] + 6, box[3] + 9), radius=h // 4, fill=(0, 0, 0, 150))
    d.rounded_rectangle(box, radius=h // 4, fill=colour, outline=WHITE, width=5)
    d.text((x + hole + size * 0.2, y + (h - size * 1.18) / 2), text, font=f, fill=WHITE)
    return box


def _photo_thumbnails(lines, hero, inset, stat, mark, out_dir, stem):
    from PIL import Image, ImageDraw

    W, H = THUMB_SIZE
    photo = Image.open(hero)
    cause = Image.open(inset) if inset else None
    outs: list[Path] = []

    def finish(img, tag, corner_mark=True):
        if corner_mark and mark is not None:
            mh = 84
            m = mark.resize((int(mark.width * mh / mark.height), mh), Image.LANCZOS)
            img.alpha_composite(m, (W - m.width - 30, H - mh - 26))
        p = out_dir / f"{stem} - thumbnail {tag}.png"
        img.convert("RGB").save(p)
        outs.append(p)

    # A — photo, text left, stat chip under it, ring (cause) top-right with arrow down to the subject
    img = _grade(photo, W, H)
    img.alpha_composite(_side_shade(W, H, True, 240, 0.66))
    d = ImageDraw.Draw(img)
    font, size = _fit_lines(d, lines, int(W * 0.50), int(H * 0.52), 210)
    block = int(size * 1.08 * len(lines))
    top = 70 if stat else (H - block) / 2
    _text_block(d, lines, font, size, 52, top)
    if stat:
        _stat_chip(img, stat, 52, int(top + block + 26), size=70)
    if cause is not None:
        ring = _ring_inset(cause, 250)
        rx, ry = W - ring.width - 20, 6
        img.alpha_composite(ring, (rx, ry))
        _arc_arrow(img, (rx + ring.width * 0.22, ry + ring.height * 0.86), (W * 0.66, H * 0.70), bend=-0.25)
    finish(img, "A", corner_mark=cause is None)

    # B — no words: photo, one giant number, ring
    img = _grade(photo, W, H)
    img.alpha_composite(_side_shade(W, H, True, 200, 0.55))
    if stat:
        _stat_chip(img, stat, 48, H - 250, size=118)
    else:
        d = ImageDraw.Draw(img)
        font, size = _fit_lines(d, lines, int(W * 0.6), int(H * 0.4), 200)
        _text_block(d, lines, font, size, 52, H - size * 1.08 * len(lines) - 50)
    if cause is not None:
        ring = _ring_inset(cause, 300)
        img.alpha_composite(ring, (W - ring.width - 10, 0))
    finish(img, "B", corner_mark=cause is None)

    # C — cause → effect split: cause in the ring on the left, effect photo on the right, text along the bottom
    img = Image.new("RGBA", (W, H), (12, 13, 20, 255))
    right = _grade(photo, int(W * 0.66), H)
    fade = Image.linear_gradient("L").rotate(90, expand=True).resize(right.size)  # left edge transparent
    fade = fade.transpose(Image.FLIP_LEFT_RIGHT).point(lambda v: min(255, int(v * 2.4)))
    right.putalpha(fade)
    img.alpha_composite(right, (W - right.width, 0))
    img.alpha_composite(_side_shade(W, H, True, 255, 0.50))
    if cause is not None:
        ring = _ring_inset(cause, 330)
        img.alpha_composite(ring, (30, 40))
        _arc_arrow(img, (30 + ring.width * 0.92, 40 + ring.height * 0.30), (W * 0.62, H * 0.34), bend=-0.22, width=18)
    d = ImageDraw.Draw(img)
    font, size = _fit_lines(d, [" ".join(lines)], int(W * 0.86), int(H * 0.22), 150)
    _text_block(d, [" ".join(lines)], font, size, 52, H - size * 1.08 - 44, highlight=False)
    if stat:
        _stat_chip(img, stat, int(W * 0.53), int(H * 0.54), size=62)
    finish(img, "C", corner_mark=cause is None)
    return outs


_BAD_FILENAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def safe_filename(title: str, limit: int = 120) -> str:
    """The video title as a file name: keeps spaces and apostrophes, drops characters no OS allows."""
    name = _BAD_FILENAME.sub("", title or "").strip()
    name = re.sub(r"\s+", " ", name).rstrip(" .")[:limit].rstrip(" .")
    return name or "video"


def make_thumbnails(text: str, background: Path | None, logo: Path | None, out_dir: Path, stem: str,
                    icon: str = "", inset: Path | None = None, stat: str = "") -> list[Path]:
    """Three variants for Test & Compare. With a real photo: the Second Order photo look. Without one:
    the graphic look (drawn icon + glow)."""
    lines = [ln.strip().upper() for ln in text.replace("\\n", "\n").split("\n") if ln.strip()] or ["SECOND ORDER"]
    out_dir.mkdir(parents=True, exist_ok=True)
    if background and background.exists():
        try:
            mark = logo_mark(logo) if logo and logo.exists() else None
            return _photo_thumbnails(lines, background, inset if inset and inset.exists() else None,
                                     stat, mark, out_dir, stem)
        except Exception as exc:  # noqa: BLE001
            logger.warning("photo thumbnail failed (%s); using the graphic style", exc)
    return _icon_thumbnails(text, None, logo, out_dir, stem, icon=icon)


def extract_frame(video: Path, out_png: Path, at: float = 1.0) -> Path | None:
    res = subprocess.run(["ffmpeg", "-y", "-ss", f"{at}", "-i", str(video), "-frames:v", "1", str(out_png)],
                         capture_output=True)
    return out_png if res.returncode == 0 and out_png.exists() else None


# ── Metadata ─────────────────────────────────────────────────────────────────

def format_timestamp(seconds: float) -> str:
    s = int(round(seconds))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def build_chapters(titles: list[str], section_secs: list[float]) -> list[tuple[str, str]]:
    """(timestamp, title) per section. Sections shorter than 10 s are folded into the previous chapter,
    and the first chapter always starts at 0:00 (both are YouTube requirements). Needs 3+ to be shown."""
    chapters: list[tuple[float, str]] = []
    cursor = 0.0
    for title, secs in zip(titles, section_secs):
        if not chapters or secs >= MIN_CHAPTER_SECONDS:
            chapters.append((cursor, title))
        cursor += secs
    out = [(format_timestamp(t), name) for t, name in chapters]
    return out if len(out) >= 3 else []


def split_description(description: str) -> tuple[str, str]:
    """(summary, sources_block). The plan's description is a summary followed by an optional 'Sources:' block."""
    marker = "\nSources:"
    if marker in description:
        head, tail = description.split(marker, 1)
        return head.strip(), "Sources:" + tail.rstrip()
    return description.strip(), ""


def image_credit_lines(scene_credits: list[dict]) -> list[str]:
    """Attribution for Wikimedia Commons images (most are CC BY / CC BY-SA and need a credit)."""
    lines, seen = [], set()
    for c in scene_credits:
        if c.get("provider") != "wikimedia" or not c.get("url"):
            continue
        key = c["url"]
        if key in seen:
            continue
        seen.add(key)
        bits = [c.get("title") or "Wikimedia Commons image"]
        if c.get("author"):
            bits.append(f"by {c['author']}")
        if c.get("licensing"):
            bits.append(f"({c['licensing']})")
        lines.append(" ".join(bits) + f" — {c.get('page') or c['url']}")
    return lines


def build_description(*, summary: str, chapters: list[tuple[str, str]], sources: str, music_credit: str,
                      image_credits: list[str], hashtags: list[str]) -> str:
    parts = [summary]
    if chapters:
        parts.append("Chapters:\n" + "\n".join(f"{t} {name}" for t, name in chapters))
    if sources:
        parts.append(sources)
    notes = ["Voice: AI-generated narration (text-to-speech)."]
    if music_credit:
        notes.append(music_credit)
    parts.append("\n".join(notes))
    if image_credits:
        parts.append("Image credits:\n" + "\n".join(image_credits))
    if hashtags:
        parts.append(" ".join(hashtags[:3]))
    text = "\n\n".join(p for p in parts if p)
    if len(text) > DESCRIPTION_LIMIT:
        text = text[: DESCRIPTION_LIMIT - 1].rstrip() + "…"
    return text


def build_metadata(*, title: str, description: str, tags: list[str], chapters: list[tuple[str, str]],
                   thumbnails: list[Path], music_credit: str, scene_credits: list[dict]) -> dict:
    summary, sources = split_description(description)
    hashtags = ["#" + "".join(ch for ch in t.title() if ch.isalnum()) for t in tags[:3]]
    hashtags = [h for h in hashtags if len(h) > 1]
    full = build_description(summary=summary, chapters=chapters, sources=sources, music_credit=music_credit,
                             image_credits=image_credit_lines(scene_credits), hashtags=hashtags)
    # YouTube: tags field is limited to 500 characters in total.
    kept, used = [], 0
    for t in tags:
        if used + len(t) + 1 > 500:
            break
        kept.append(t)
        used += len(t) + 1
    return {
        "title": title[:100],
        "description": full,
        "tags": kept,
        "chapters": [{"time": t, "title": n} for t, n in chapters],
        "category_id": "28",           # Science & Technology
        "default_language": "en",
        "made_for_kids": False,
        "thumbnails": [str(p) for p in thumbnails],
        "visibility_on_upload": "private",
    }
