"""Smooth still-image motion and animated chart clips (pure PIL -> ffmpeg pipe).

Why this exists
---------------
ffmpeg's ``zoompan`` crops on whole source pixels and re-scales every frame, so
slow zooms/pans wobble and fine text shimmers. Here every frame is sampled with an
affine transform at *sub-pixel* positions (bicubic) and the frames are piped to
ffmpeg as raw video, so motion is as smooth as the math allows.

Public API
----------
render_still_clip(img_path, duration, out_path, motion, fps, width, height)
render_chart_clip(spec, duration, out_path, fps, width, height)
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Iterable, Optional, Sequence

from PIL import Image, ImageDraw

try:  # optional: ~10x faster sub-pixel warps. Falls back to PIL (slower, bilinear).
    import cv2 as _cv2
    import numpy as _np
except Exception:  # noqa: BLE001
    _cv2 = None
    _np = None

FPS_DEFAULT = 30

# motion name -> (zoom_start, zoom_end, pan_x, pan_y)
# pan_* in [-1, 1]: -1 = start at left/top edge and drift to the right/bottom, +1 = reverse,
# 0 = no pan on that axis. Zoom > 1 is required for a pan to have room to move.
MOTIONS: dict[str, tuple[float, float, float, float]] = {
    "card": (1.00, 1.03, 0.0, 0.0),        # text cards: barely-there push-in, text stays crisp
    "static": (1.00, 1.00, 0.0, 0.0),
    "zoom_in": (1.00, 1.10, 0.0, 0.0),
    "zoom_out": (1.10, 1.00, 0.0, 0.0),
    "pan_right": (1.10, 1.10, -1.0, 0.0),
    "pan_left": (1.10, 1.10, 1.0, 0.0),
    "tilt_down": (1.10, 1.10, 0.0, -1.0),
    "tilt_up": (1.10, 1.10, 0.0, 1.0),
    "diagonal_right_up": (1.10, 1.10, -1.0, 1.0),
    "diagonal_left_down": (1.10, 1.10, 1.0, -1.0),
}

# legacy renderer effect names -> motion names
LEGACY_EFFECTS = {
    "zoom_in": "zoom_in",
    "zoom_out": "zoom_out",
    "pan_right": "pan_right",
    "pan_left": "pan_left",
    "tilt_up": "tilt_up",
    "tilt_down": "tilt_down",
    "diagonal_pan_right_up": "diagonal_right_up",
    "diagonal_pan_left_down": "diagonal_left_down",
    "static": "static",
}


def _ease(t: float) -> float:
    """Smootherstep: zero velocity AND acceleration at both ends."""
    t = min(1.0, max(0.0, t))
    return t * t * t * (t * (t * 6 - 15) + 10)


def _ease_out(t: float) -> float:
    t = min(1.0, max(0.0, t))
    return 1 - (1 - t) ** 3


# ── ffmpeg raw-frame sink ────────────────────────────────────────────────────

class _Sink:
    def __init__(self, out_path: Path, width: int, height: int, fps: int):
        self.proc = subprocess.Popen(
            [
                "ffmpeg", "-y", "-v", "error",
                "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}", "-r", str(fps),
                "-i", "-",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                "-r", str(fps), str(out_path),
            ],
            stdin=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def write(self, frame_bytes: bytes) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(frame_bytes)

    def close(self) -> None:
        assert self.proc.stdin is not None
        try:
            self.proc.stdin.close()
        finally:
            err = self.proc.stderr.read().decode(errors="replace") if self.proc.stderr else ""
            code = self.proc.wait()
        if code != 0:
            raise RuntimeError(f"ffmpeg raw-frame encode failed: {err[-400:]}")


# ── Still image with smooth motion ───────────────────────────────────────────

def _cover_base(img: Image.Image, width: int, height: int) -> Image.Image:
    """Scale to cover width x height (aspect-correct), centre-crop to exactly that aspect.

    The base is at least width x height and typically larger, so zooming in never upsamples
    past the source resolution unless the source itself is small.
    """
    iw, ih = img.size
    target_ar = width / height
    if iw / ih > target_ar:  # too wide -> crop sides
        new_w = int(round(ih * target_ar))
        left = (iw - new_w) // 2
        img = img.crop((left, 0, left + new_w, ih))
    else:                    # too tall -> crop top/bottom
        new_h = int(round(iw / target_ar))
        top = (ih - new_h) // 2
        img = img.crop((0, top, iw, top + new_h))
    if img.width < width or img.height < height:
        img = img.resize((width, height), Image.LANCZOS)
    elif img.width > width * 2:
        # Large photo: pre-shrink to 2x so per-frame transforms stay fast.
        img = img.resize((width * 2, int(round(width * 2 / target_ar))), Image.LANCZOS)
    return img


def render_still_clip(
    img_path: Path,
    duration: float,
    out_path: Path,
    motion: str = "zoom_in",
    fps: int = FPS_DEFAULT,
    width: int = 1920,
    height: int = 1080,
) -> None:
    z0, z1, pan_x, pan_y = MOTIONS.get(motion, MOTIONS["zoom_in"])
    n = max(2, int(round(duration * fps)))
    with Image.open(img_path) as im:
        base = _cover_base(im.convert("RGB"), width, height)
    bw, bh = base.size
    base_arr = _np.asarray(base) if _cv2 is not None else None

    sink = _Sink(out_path, width, height, fps)
    try:
        for i in range(n):
            t = _ease(i / (n - 1))
            z = z0 + (z1 - z0) * t
            vw, vh = bw / z, bh / z                  # visible region in base pixels
            slack_x, slack_y = bw - vw, bh - vh      # room to pan
            # Position fraction along each axis: pan -1 sweeps start->end, +1 sweeps end->start,
            # 0 stays centred.
            fx = 0.5 if not pan_x else (t if pan_x < 0 else 1 - t)
            fy = 0.5 if not pan_y else (t if pan_y < 0 else 1 - t)
            left = slack_x * fx
            top = slack_y * fy
            a = vw / width
            e = vh / height
            if _cv2 is not None:
                # cv2 uses integer-centred pixels; the half-pixel term keeps the scale about centres.
                m = _np.array([[a, 0, left + 0.5 * (a - 1)], [0, e, top + 0.5 * (e - 1)]], dtype=_np.float64)
                out = _cv2.warpAffine(
                    base_arr, m, (width, height),
                    flags=_cv2.INTER_CUBIC | _cv2.WARP_INVERSE_MAP, borderMode=_cv2.BORDER_REPLICATE,
                )
                sink.write(out.tobytes())
            else:
                frame = base.transform(
                    (width, height), Image.AFFINE, (a, 0, left, 0, e, top), resample=Image.BILINEAR
                )
                sink.write(frame.tobytes())
    finally:
        sink.close()


# ── Animated chart ───────────────────────────────────────────────────────────

BG = (26, 26, 46)
INK = (240, 240, 250)
MUTED = (150, 155, 185)
GRID = (60, 62, 96)
POSITIVE = (255, 184, 77)
NEGATIVE = (255, 99, 99)


def _hex(c: str) -> tuple[int, int, int]:
    c = c.lstrip("#")
    return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, max_w: int) -> list[str]:
    lines: list[str] = []
    cur = ""
    for word in text.split():
        trial = f"{cur} {word}".strip()
        if draw.textlength(trial, font=font) <= max_w or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines


def render_chart_clip(
    spec,
    duration: float,
    out_path: Path,
    fps: int = FPS_DEFAULT,
    width: int = 1920,
    height: int = 1080,
) -> None:
    """Bars grow in (staggered, eased) then hold. Subtitle zone (bottom ~28%) is kept clear."""
    from services.renderer import _find_font

    labels: Sequence[str] = spec.labels
    values: Sequence[float] = spec.values
    k = len(values)
    colors = [_hex(c) for c in spec.colors] if spec.colors else [
        NEGATIVE if v < 0 else POSITIVE for v in values
    ]

    title_font = _find_font(max(40, int(height * 0.052)))
    portrait = height > width
    label_font = _find_font(max(32, int((width if portrait else height) * 0.040)))
    value_font = _find_font(max(44, int(height * 0.062)))
    source_font = _find_font(max(24, int(height * 0.026)))

    # Static layer: title, axis, category labels, source.
    base = Image.new("RGB", (width, height), BG)
    d = ImageDraw.Draw(base)

    top_pad = int(height * 0.06)
    title_lines = _wrap(d, spec.title, title_font, int(width * 0.90))
    ty = top_pad
    for line in title_lines:
        w = d.textlength(line, font=title_font)
        d.text(((width - w) / 2, ty), line, font=title_font, fill=INK)
        ty += int(title_font.size * 1.25)

    chart_top = ty + int(height * 0.02)
    chart_bottom = int(height * 0.71)           # subtitles live below ~0.80: keep clear
    source_y = int(height * 0.745)
    cat_h = int(label_font.size * (2.6 if portrait else 1.5))  # room for category labels (2 lines when tall)
    plot_top, plot_bottom = chart_top, chart_bottom - cat_h

    has_neg = any(v < 0 for v in values)
    vmax = max(max(values), 0.0)
    vmin = min(min(values), 0.0)
    span = (vmax - vmin) or 1.0
    # headroom for value labels above/below the bars
    head = int(value_font.size * 1.4)
    inner_top, inner_bottom = plot_top + head, plot_bottom - (head if has_neg else 0)
    scale = (inner_bottom - inner_top) / span
    zero_y = inner_top + vmax * scale

    left_pad = int(width * 0.10)
    avail = width - 2 * left_pad
    slot = avail / k
    bar_w = min(int(slot * 0.58), int(width * 0.16))

    d.line([(left_pad * 0.6, zero_y), (width - left_pad * 0.6, zero_y)], fill=GRID, width=3)
    xs = []
    for i, lab in enumerate(labels):
        cx = left_pad + slot * (i + 0.5)
        xs.append(cx)
        lines = _wrap(d, lab, label_font, int(slot * 0.95))[:2]
        ly = chart_bottom - cat_h + int(label_font.size * 0.2)
        for line in lines:
            w = d.textlength(line, font=label_font)
            d.text((cx - w / 2, ly), line, font=label_font, fill=MUTED)
            ly += int(label_font.size * 1.15)

    if getattr(spec, "source", ""):
        txt = f"Source: {spec.source}"
        w = d.textlength(txt, font=source_font)
        d.text(((width - w) / 2, source_y), txt, font=source_font, fill=MUTED)

    n = max(2, int(round(duration * fps)))
    grow_s = 1.4
    stagger_s = float(getattr(spec, 'stagger_seconds', 0.18))
    done_t = grow_s + stagger_s * (k - 1)
    sink = _Sink(out_path, width, height, fps)
    last_bytes: Optional[bytes] = None
    try:
        for i in range(n):
            t = i / fps
            if t > done_t + 0.05 and last_bytes is not None:
                sink.write(last_bytes)
                continue
            frame = base.copy()
            fd = ImageDraw.Draw(frame)
            for j, v in enumerate(values):
                p = _ease_out((t - stagger_s * j) / grow_s)
                cur = v * p
                bar_len = abs(cur) * scale
                x0, x1 = xs[j] - bar_w / 2, xs[j] + bar_w / 2
                if cur >= 0:
                    y0, y1 = zero_y - bar_len, zero_y
                else:
                    y0, y1 = zero_y, zero_y + bar_len
                if bar_len >= 1:
                    fd.rounded_rectangle([x0, y0, x1, y1], radius=10, fill=colors[j])
                text = spec.fmt.format(cur)
                tw = fd.textlength(text, font=value_font)
                if cur >= 0:
                    ty2 = y0 - value_font.size * 1.25
                else:
                    ty2 = y1 + value_font.size * 0.15
                fd.text((xs[j] - tw / 2, ty2), text, font=value_font, fill=INK)
            data = frame.tobytes()
            last_bytes = data
            sink.write(data)
    finally:
        sink.close()
