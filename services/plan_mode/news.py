"""Real-world "proof" visuals: a news-article card built from a real article.

The plan gives the article URL plus the headline, outlet and date as they appear on the page. At
render time we also try to read the page's own og:title / og:site_name / og:image; the page wins
over the plan where it answers. The card shows the outlet, date, headline (with an optional phrase
highlighted like a marker pen), the article's lead image when it can be fetched, and the domain, so
viewers see the claim came from a real publication.

Headlines are never invented: with no headline from the plan or the page the scene falls back to a
text card.
"""

from __future__ import annotations

import html
import logging
import re
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
MARKER = (255, 214, 0)
PAPER = (250, 249, 246)
INK = (17, 18, 22)


@dataclass
class Article:
    url: str
    headline: str = ""
    outlet: str = ""
    date: str = ""
    image_url: str = ""
    highlight: str = ""

    @property
    def domain(self) -> str:
        host = urlparse(self.url).netloc
        return host[4:] if host.startswith("www.") else host


def _meta(page: str, key: str) -> str:
    for pat in (rf'<meta[^>]+(?:property|name)=["\']{re.escape(key)}["\'][^>]+content=["\']([^"\']+)',
                rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']{re.escape(key)}["\']'):
        m = re.search(pat, page, re.I)
        if m:
            return html.unescape(m.group(1)).strip()
    return ""


def _get(url: str, limit: int, timeout: float = 15.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en"})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - URL comes from the plan author
        return r.read(limit)


def enrich(article: Article) -> Article:
    """Fill gaps from the live page. Network failures are fine: the plan's values stand."""
    try:
        page = _get(article.url, 600_000).decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        logger.info("news: could not fetch %s (%s); using plan values", article.url, exc)
        return article
    article.headline = article.headline or _meta(page, "og:title") or _meta(page, "twitter:title")
    article.outlet = article.outlet or _meta(page, "og:site_name")
    if not article.date:
        raw = _meta(page, "article:published_time")[:10]
        article.date = raw
    article.image_url = article.image_url or _meta(page, "og:image") or _meta(page, "twitter:image")
    return article


def fetch_image(url: str, dest: Path) -> Path | None:
    if not url:
        return None
    try:
        from PIL import Image

        dest.write_bytes(_get(url, 15_000_000))
        Image.open(dest).verify()
        return dest
    except Exception as exc:  # noqa: BLE001
        logger.info("news: lead image unavailable (%s)", exc)
        return None


BLOCK_MARKERS = ("unusual activity", "not a robot", "press & hold", "captcha", "access denied", "just a moment",
                 "verify you are human", "enable javascript", "are you a human", "403 forbidden", "attention required")


def screenshot(url: str, dest: Path, timeout_ms: int = 25000) -> Path | None:
    """Top of the live article page as an image, for pages that expose no lead photo.

    Needs Playwright + Chromium (installed on the preview runner). Returns None when it is missing
    or the page will not load, so the card simply stays text-only.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return None
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 720})
                page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                page.wait_for_timeout(2500)
                # Hide cookie/consent overlays so the shot shows the article, not a banner.
                page.add_style_tag(content="[id*='cookie' i],[class*='cookie' i],[id*='consent' i],"
                                           "[class*='consent' i],[id*='onetrust' i]{display:none!important}")
                body = (page.title() + " " + page.inner_text("body")[:4000]).lower()
                if any(m in body for m in BLOCK_MARKERS):
                    logger.warning("screenshot of %s is a bot-check/paywall page; not used", url)
                    return None
                page.screenshot(path=str(dest), type="png")
            finally:
                browser.close()
        return dest if dest.exists() and dest.stat().st_size > 5000 else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("screenshot of %s failed: %s", url, exc)
        return None


def _font(size: int, serif: bool = False):
    from PIL import ImageFont

    names = (["DejaVuSerif-Bold.ttf", "LiberationSerif-Bold.ttf", "Georgia Bold.ttf"] if serif
             else ["DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf", "Arial Bold.ttf"])
    for n in names:
        for base in ("", "/usr/share/fonts/truetype/dejavu/", "/usr/share/fonts/truetype/liberation/",
                     "/Library/Fonts/", "C:/Windows/Fonts/"):
            try:
                return ImageFont.truetype(base + n, size)
            except OSError:
                continue
    from services.renderer import _find_font

    return _find_font(size)


def _wrap(draw, text: str, font, max_w: int) -> list[str]:
    words, lines, cur = text.split(), [], ""
    for w in words:
        trial = f"{cur} {w}".strip()
        if draw.textlength(trial, font=font) <= max_w or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def render_card(article: Article, out_png: Path, width: int, height: int, lead_image: Path | None = None) -> Path:
    """Paper-style article card on the brand background, slightly tilted, with a soft shadow."""
    from PIL import Image, ImageDraw, ImageFilter

    if height > width:
        return _render_card_portrait(article, out_png, width, height, lead_image)
    S = width / 1920
    bg = Image.new("RGBA", (width, height), (22, 23, 28, 255))
    cw, ch = int(1560 * S), int(820 * S)
    card = Image.new("RGBA", (cw, ch), PAPER + (255,))
    d = ImageDraw.Draw(card)
    pad = int(64 * S)

    # masthead
    outlet = (article.outlet or article.domain).upper()
    d.text((pad, pad), outlet, font=_font(int(46 * S)), fill=INK)
    if article.date:
        f = _font(int(30 * S))
        d.text((cw - pad - d.textlength(article.date, font=f), pad + int(10 * S)), article.date, font=f, fill=(110, 112, 120))
    rule_y = pad + int(78 * S)
    d.rectangle((pad, rule_y, cw - pad, rule_y + max(2, int(4 * S))), fill=INK)

    # lead image on the right
    text_right = cw - pad
    if lead_image:
        try:
            im = Image.open(lead_image).convert("RGB")
            iw, ih = int(560 * S), ch - rule_y - pad - int(40 * S)
            r = max(iw / im.width, ih / im.height)
            im = im.resize((int(im.width * r) + 1, int(im.height * r) + 1), Image.LANCZOS)
            im = im.crop(((im.width - iw) // 2, (im.height - ih) // 2, (im.width - iw) // 2 + iw, (im.height - ih) // 2 + ih))
            card.paste(im, (cw - pad - iw, rule_y + int(40 * S)))
            text_right = cw - pad - iw - int(48 * S)
        except Exception:  # noqa: BLE001
            pass

    # headline, shrinking until it fits
    max_w = text_right - pad
    max_h = ch - rule_y - pad - int(110 * S)
    size = int(84 * S)
    while True:
        font = _font(size, serif=True)
        lines = _wrap(d, article.headline, font, max_w)
        lh = int(size * 1.2)
        if lh * len(lines) <= max_h or size < 30:
            break
        size -= 4
    y = rule_y + int(44 * S)
    hl = article.highlight.lower().strip()
    for line in lines:
        if hl:  # marker behind the highlighted words that fall on this line
            for word in line.split():
                if word.lower().strip(",.:;—-\"'") and word.lower().strip(",.:;—-\"'") in hl.split():
                    x0 = pad + d.textlength(line[: line.find(word)], font=font)
                    x1 = x0 + d.textlength(word, font=font)
                    d.rectangle((x0 - 6 * S, y + size * 0.18, x1 + 6 * S, y + size * 1.12), fill=MARKER)
        d.text((pad, y), line, font=font, fill=INK)
        y += lh

    # footer: the domain, like a browser bar
    f = _font(int(28 * S))
    d.text((pad, ch - pad - int(10 * S)), article.domain, font=f, fill=(120, 122, 130))

    card = card.rotate(-1.2, expand=True, resample=Image.BICUBIC)
    shadow = Image.new("RGBA", card.size, (0, 0, 0, 0))
    shadow.putalpha(card.split()[3].filter(ImageFilter.GaussianBlur(int(24 * S))).point(lambda v: int(v * 0.6)))
    x, y0 = (width - card.width) // 2, (height - card.height) // 2
    bg.alpha_composite(shadow, (x + int(14 * S), y0 + int(22 * S)))
    bg.alpha_composite(card, (x, y0))
    out_png.parent.mkdir(parents=True, exist_ok=True)
    bg.convert("RGB").save(out_png)
    return out_png


def _render_card_portrait(article: Article, out_png: Path, width: int, height: int,
                          lead_image: Path | None = None) -> Path:
    """Vertical (Shorts) layout: masthead, lead photo across the top, big headline underneath."""
    from PIL import Image, ImageDraw, ImageFilter

    S = width / 1080
    bg = Image.new("RGBA", (width, height), (22, 23, 28, 255))
    cw, ch = int(width * 0.90), int(height * 0.58)
    card = Image.new("RGBA", (cw, ch), PAPER + (255,))
    d = ImageDraw.Draw(card)
    pad = int(48 * S)

    d.text((pad, pad), (article.outlet or article.domain).upper(), font=_font(int(44 * S)), fill=INK)
    y = pad + int(70 * S)
    if article.date:
        d.text((pad, y), article.date, font=_font(int(30 * S)), fill=(110, 112, 120))
        y += int(44 * S)
    d.rectangle((pad, y, cw - pad, y + max(2, int(4 * S))), fill=INK)
    y += int(32 * S)

    if lead_image:
        try:
            im = Image.open(lead_image).convert("RGB")
            iw, ih = cw - 2 * pad, int(ch * 0.36)
            r = max(iw / im.width, ih / im.height)
            im = im.resize((int(im.width * r) + 1, int(im.height * r) + 1), Image.LANCZOS)
            im = im.crop(((im.width - iw) // 2, (im.height - ih) // 2, (im.width - iw) // 2 + iw,
                          (im.height - ih) // 2 + ih))
            card.paste(im, (pad, y))
            y += ih + int(36 * S)
        except Exception:  # noqa: BLE001
            pass

    max_w, max_h = cw - 2 * pad, ch - y - pad - int(60 * S)
    size = int(78 * S)
    while True:
        font = _font(size, serif=True)
        lines = _wrap(d, article.headline, font, max_w)
        lh = int(size * 1.2)
        if lh * len(lines) <= max_h or size < 28:
            break
        size -= 4
    hl = article.highlight.lower().strip()
    for line in lines:
        if hl:
            for word in line.split():
                w = word.lower().strip(",.:;—-\"'")
                if w and w in hl.split():
                    x0 = pad + d.textlength(line[: line.find(word)], font=font)
                    d.rectangle((x0 - 6 * S, y + size * 0.18, x0 + d.textlength(word, font=font) + 6 * S,
                                 y + size * 1.12), fill=MARKER)
        d.text((pad, y), line, font=font, fill=INK)
        y += lh
    d.text((pad, ch - pad - int(14 * S)), article.domain, font=_font(int(28 * S)), fill=(120, 122, 130))

    card = card.rotate(-1.2, expand=True, resample=Image.BICUBIC)
    shadow = Image.new("RGBA", card.size, (0, 0, 0, 0))
    shadow.putalpha(card.split()[3].filter(ImageFilter.GaussianBlur(int(24 * S))).point(lambda v: int(v * 0.6)))
    x, y0 = (width - card.width) // 2, (height - card.height) // 2
    bg.alpha_composite(shadow, (x + int(14 * S), y0 + int(22 * S)))
    bg.alpha_composite(card, (x, y0))
    out_png.parent.mkdir(parents=True, exist_ok=True)
    bg.convert("RGB").save(out_png)
    return out_png
