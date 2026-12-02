"""Text cards for plan scenes: honour the author's line breaks, emphasise the numbers, match the brand.

The old card flattened "\\n" into spaces, centred one grey-on-navy paragraph and wrapped it anywhere,
so two tidy lines became a wall ("... QLC = 4 / bits per cell"). This one keeps the lines as written,
makes the first line the headline, highlights figures, and uses the same blue glow and ring as the thumbnails.
"""

from __future__ import annotations

import re
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

from services.renderer import _find_font

BG_TOP, BG_BOTTOM = (20, 22, 34), (12, 13, 20)
WHITE, MUTED = (255, 255, 255), (178, 186, 208)
ACCENT, MARKER = (74, 144, 255), (255, 214, 10)
_EMOJI = re.compile("[←-⇿⌀-⏿☀-➿⬀-⯿️‍\U0001f000-\U0001faff]")
_NUMBER = re.compile(r"^[\$€£]?\d[\d.,]*(%|×|x|[KMGT]?B(ps)?|W|GB|TB|Gbps|Mbps)?[.,:;]?$")


def clean(text: str) -> str:
    """Drop emoji and dingbats the card font cannot draw (they render as empty boxes).

    Arrows (→, ←) are kept because the font has them; lightning bolts, stars and the like are not.
    """
    keep = "←→↑↓⇒"
    return _EMOJI.sub(lambda m: m.group(0) if m.group(0) in keep else "", text).replace("  ", " ").strip()


def _wrap(d: ImageDraw.ImageDraw, text: str, font, max_w: int) -> list[str]:
    """Greedy wrap, then re-balance so the last line is never a lone word."""
    words = text.split()
    if not words:
        return [""]

    def greedy(width: int) -> list[str]:
        lines, cur = [], ""
        for w in words:
            t = f"{cur} {w}".strip()
            if cur and d.textlength(t, font=font) > width:
                lines.append(cur)
                cur = w
            else:
                cur = t
        return lines + [cur]

    lines = greedy(max_w)
    if len(lines) > 1:  # shrink the measure until the line count would change: even, balanced lines
        total = d.textlength(" ".join(words), font=font)
        width = int(total / len(lines) * 1.12)
        while width < max_w:
            trial = greedy(width)
            if len(trial) == len(lines):
                lines = trial
                break
            width += 8
    return lines


def _runs(d, line: str, font):
    """[(word, colour)] with figures in the marker yellow and arrows in the accent blue."""
    out = []
    for w in line.split(" "):
        colour = MARKER if _NUMBER.match(w) else ACCENT if w in ("→", "←", "÷") else None
        out.append((w, colour))
    return out


def render_text_card(text: str, dest: Path, width: int, height: int) -> Path:
    S = min(width, height * 16 / 9) / 1920 if width >= height else width / 1080
    portrait = height > width
    img = Image.new("RGB", (width, height), BG_BOTTOM)
    px = img.load()
    for y in range(height):  # vertical gradient
        t = y / max(height - 1, 1)
        row = tuple(int(BG_TOP[i] * (1 - t) + BG_BOTTOM[i] * t) for i in range(3))
        for x in range(width):
            px[x, y] = row
    glow = Image.new("RGB", (width, height), (0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gx, gy, gr = (int(width * 0.85), int(height * 0.12), int(min(width, height) * 0.45))
    gd.ellipse((gx - gr, gy - gr, gx + gr, gy + gr), fill=(32, 78, 200))
    glow = glow.filter(ImageFilter.GaussianBlur(int(gr * 0.6)))
    img = Image.blend(img, Image.composite(glow, img, glow.convert("L").point(lambda v: min(255, v * 2))), 0.55)
    d = ImageDraw.Draw(img)

    lines_in = [ln.strip() for ln in clean(text or "…").split("\n") if ln.strip()] or ["…"]
    margin = int(width * (0.09 if portrait else 0.11))
    bar_w = max(6, int(10 * S))
    max_w = int(width - 2 * margin - bar_w - int(40 * S))
    # parallel lines (similar length) share one size; otherwise the first line is the headline
    lens = [len(ln) for ln in lines_in]
    parallel = len(lines_in) > 1 and max(lens) / max(min(lens), 1) < 1.7
    size = int(height * 0.060) if portrait else int(height * 0.088)
    size = max(size, 12)
    while True:
        head = _find_font(size)
        sub = _find_font(int(size * (1.0 if parallel else 0.68)))
        blocks = []
        for i, ln in enumerate(lines_in):
            f = head if (i == 0 or parallel) else sub
            blocks.append((f, _wrap(d, ln, f, max_w), WHITE if (i == 0 or parallel) else MUTED))
        gap = int(size * 0.35)
        total_h = sum(len(ls) * int(f.size * 1.22) for f, ls, _ in blocks) + gap * (len(blocks) - 1)
        if total_h <= height * 0.62 or size <= 12:
            break
        size -= max(2, size // 20)
    y0 = (height - total_h) // 2
    d.rounded_rectangle((margin, y0, margin + bar_w, y0 + total_h), radius=bar_w // 2, fill=ACCENT)
    x0 = margin + bar_w + int(40 * S)
    y = y0
    for f, ls, base in blocks:
        for ln in ls:
            x = x0
            for w, colour in _runs(d, ln, f):
                d.text((x + 3, y + 3), w, font=f, fill=(0, 0, 0))  # soft shadow for legibility
                d.text((x, y), w, font=f, fill=colour or base)
                x += d.textlength(w + " ", font=f)
            y += int(f.size * 1.22)
        y += gap

    # brand ring (broken, like the logo) bottom-right
    r = int(34 * S) if not portrait else int(30 * S)
    cx, cy = width - margin, height - int(margin * 0.9)
    d.arc((cx - r, cy - r, cx + r, cy + r), start=-60, end=250, fill=WHITE, width=max(3, int(5 * S)))
    d.arc((cx - r, cy - r, cx + r, cy + r), start=250, end=300, fill=ACCENT, width=max(3, int(5 * S)))
    dot = max(3, int(5 * S))
    d.ellipse((cx - dot, cy - dot, cx + dot, cy + dot), fill=WHITE)
    dest.parent.mkdir(parents=True, exist_ok=True)
    img.save(dest)
    return dest


def render_chip(text: str, dest: Path, width: int, height: int) -> Path:
    """Full-frame transparent PNG with a small name tag in the top-left corner (for overlaying on a picture)."""
    text = clean(text)
    S = min(width, height * 16 / 9) / 1920 if width >= height else width / 1080
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    font = _find_font(max(18, int(38 * S)))
    pad_x, pad_y = int(26 * S), int(14 * S)
    tw = d.textlength(text, font=font)
    box_w = int(tw + pad_x * 2 + 22 * S)
    box_h = int(font.size + pad_y * 2)
    x0, y0 = int(48 * S), int(52 * S)
    d.rounded_rectangle((x0, y0, x0 + box_w, y0 + box_h), radius=int(box_h * 0.3), fill=(12, 13, 20, 225))
    d.rounded_rectangle((x0, y0, x0 + int(10 * S), y0 + box_h), radius=int(5 * S), fill=ACCENT + (255,))
    d.text((x0 + int(10 * S) + pad_x, y0 + pad_y - int(2 * S)), text, font=font, fill=WHITE + (255,))
    dest.parent.mkdir(parents=True, exist_ok=True)
    img.save(dest)
    return dest
