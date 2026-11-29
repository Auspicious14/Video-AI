"""Packaging for a plan-mode render: everything that turns an MP4 into an upload-ready video.

  * ``prepare_audio``   narration + looping music bed that ducks under the voice (+ silent tail for the end card)
  * ``make_end_card``   logo end-card frame
  * ``make_thumbnails`` three 1280x720 thumbnail variants with a fixed corner logo mark
  * ``build_metadata``  title / description (chapters, sources, credits) / tags, written next to the video

Pillow and ffmpeg are imported lazily so the pure helpers (chapters, description) can be tested without them.
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

BRAND_BG = (22, 23, 28)
BRAND_BLUE = (79, 140, 255)
WHITE = (255, 255, 255)

MUSIC_LEVEL = 0.20          # linear gain on the bed before ducking (about -14 dB); tune by ear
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
        f"[m][sc]sidechaincompress=threshold=0.03:ratio=4:attack=30:release=500[duck];"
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


def make_thumbnails(text: str, background: Path | None, logo: Path | None, out_dir: Path, stem: str,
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
        p = out_dir / f"{stem}_thumb_{tag}.png"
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
        lines.append(" ".join(bits) + f" — {c['url']}")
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
