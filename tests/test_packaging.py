"""Tests for plan-mode packaging helpers. No network; ffmpeg only where noted.

Run: python3 -m pytest -q tests/test_packaging.py
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services.plan_mode import packaging as pk  # noqa: E402


def test_timestamp_format():
    assert pk.format_timestamp(0) == "0:00"
    assert pk.format_timestamp(65) == "1:05"
    assert pk.format_timestamp(3725) == "1:02:05"


def test_chapters_start_at_zero_and_fold_short_sections():
    ch = pk.build_chapters(["a", "b", "c", "d"], [30, 8, 25, 40])
    assert ch[0] == ("0:00", "a")
    assert [n for _, n in ch] == ["a", "c", "d"]  # 8 s section folded into the previous chapter
    assert ch[1][0] == "0:38"


def test_chapters_need_three():
    assert pk.build_chapters(["a", "b"], [30, 30]) == []


def test_split_description():
    summary, sources = pk.split_description("Hello.\n\nSources:\nX: http://x")
    assert summary == "Hello."
    assert sources.startswith("Sources:")
    assert pk.split_description("Only text") == ("Only text", "")


def test_metadata_description_has_chapters_sources_and_credits():
    meta = pk.build_metadata(
        title="T" * 120, description="Sum.\n\nSources:\nA: http://a", tags=["RAM prices", "AI", "DDR5", "x"],
        chapters=[("0:00", "Intro"), ("0:30", "Two"), ("1:00", "Three")], thumbnails=[],
        music_credit="Music: test.",
        scene_credits=[{"provider": "wikimedia", "url": "http://w", "title": "Pic", "author": "Ann", "licensing": "CC BY 4.0"},
                       {"provider": "pexels", "url": "http://p"}])
    d = meta["description"]
    assert len(meta["title"]) == 100
    assert "0:30 Two" in d and "Sources:" in d and "Music: test." in d
    assert "Pic by Ann (CC BY 4.0)" in d and "http://p" not in d
    assert d.rstrip().endswith("#RamPrices #Ai #Ddr5")
    assert meta["visibility_on_upload"] == "private"


def test_description_limit():
    d = pk.build_description(summary="x" * 6000, chapters=[], sources="", music_credit="", image_credits=[], hashtags=[])
    assert len(d) <= pk.DESCRIPTION_LIMIT


def test_find_local_checks_plan_parent(tmp_path):
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "m.mp3").write_bytes(b"x")
    (tmp_path / "episodes").mkdir()
    assert pk.find_local("assets/m.mp3", tmp_path / "episodes") == (tmp_path / "assets" / "m.mp3").resolve()
    assert pk.find_local("nope.mp3", tmp_path / "episodes") is None
    assert pk.find_local(None, tmp_path) is None


def test_filter_graph_variants():
    assert "sidechaincompress" in pk.audio_filter_graph(60, 3, music=True)
    g = pk.audio_filter_graph(60, 3, music=False)
    assert "sidechaincompress" not in g and "apad=pad_dur=3.000" in g


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_prepare_audio_adds_tail(tmp_path):
    def run(*a):
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *a], check=True)

    run("-f", "lavfi", "-i", "sine=f=220:d=2", str(tmp_path / "n.wav"))
    run("-f", "lavfi", "-i", "sine=f=110:d=1", str(tmp_path / "m.mp3"))
    out = pk.prepare_audio(tmp_path / "n.wav", tmp_path / "m.mp3", tmp_path / "o.wav", 2.0, 3.0)
    dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(out)],
                               capture_output=True, text=True).stdout)
    assert abs(dur - 5.0) < 0.1  # short music loops to cover narration + tail


def test_thumbnails_and_end_card(tmp_path):
    PIL = pytest.importorskip("PIL.Image")
    logo = tmp_path / "logo.png"
    img = PIL.new("RGBA", (400, 500), (0, 0, 0, 0))
    for y in range(20, 300):  # "ring"
        for x in range(100, 300):
            img.putpixel((x, y), (255, 255, 255, 255))
    for y in range(400, 460):  # "wordmark" after a gap
        for x in range(50, 350):
            img.putpixel((x, y), (255, 255, 255, 255))
    img.save(logo)
    mark = pk.logo_mark(logo)
    assert mark.height < 320  # wordmark cut off
    thumbs = pk.make_thumbnails("TWO\nLINES", None, logo, tmp_path, "ep", icon="ram")
    assert len(thumbs) == 3 and all(PIL.open(t).size == (1280, 720) for t in thumbs)
    card = pk.make_end_card(logo, tmp_path / "e.png", 640, 360)
    assert PIL.open(card).size == (640, 360)


def test_news_card_renders_without_network(tmp_path):
    pytest.importorskip("PIL.Image")
    from services.plan_mode import news

    art = news.Article(url="https://www.example.com/a", headline="Prices surge as AI demand grows",
                       outlet="Example News", date="1 Jan 2026", highlight="surge")
    assert art.domain == "example.com"
    out = news.render_card(art, tmp_path / "n.png", 960, 540)
    from PIL import Image

    assert Image.open(out).size == (960, 540)


def test_news_meta_parsing():
    from services.plan_mode import news

    page = '<meta property="og:title" content="Hello &amp; world"><meta content="Site" property="og:site_name">'
    assert news._meta(page, "og:title") == "Hello & world"
    assert news._meta(page, "og:site_name") == "Site"


def test_photo_thumbnails(tmp_path):
    PIL = pytest.importorskip("PIL.Image")
    photo = tmp_path / "p.jpg"
    PIL.new("RGB", (1600, 900), (90, 120, 160)).save(photo)
    outs = pk.make_thumbnails("AI OUTBID\nYOU", photo, None, tmp_path, "ep", inset=photo, stat="$149 → $239")
    assert [p.name for p in outs] == ["ep - thumbnail A.png", "ep - thumbnail B.png", "ep - thumbnail C.png"]


def test_safe_filename_keeps_title_readable():
    from services.plan_mode.packaging import safe_filename

    assert safe_filename("Why Is RAM So Expensive?") == "Why Is RAM So Expensive"
    assert safe_filename("Your RAM now costs double. Here's why") == "Your RAM now costs double. Here's why"
    assert safe_filename('A/B: "C" <D>|E  ') == "AB C DE"
    assert safe_filename("???") == "video"
    assert len(safe_filename("x" * 300)) <= 120
