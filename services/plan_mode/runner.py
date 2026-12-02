"""Plan-mode runner: production.json -> assets -> TTS -> MP4. No LLM calls.

Reuses the existing downstream stages unchanged:
  * services.ai.media.providers.{wikimedia,pexels}  asset search
  * services.ai.media.downloader.MediaDownloader    asset download / local files
  * services.audio.generate_audio / get_audio_duration   TTS (Kokoro -> gTTS)
  * services.renderer.render_video                  Ken Burns / clip / xfade / subtitles / mux

This is the same hand-off the studio pipeline performs in
``_render_studio_video`` (image_paths + ai_clip_paths + audio + subtitle_lines),
minus every LLM agent stage in front of it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from config import OUTPUT_DIR
from services.plan_mode import cards, news, packaging
from services.plan_mode.schema import (
    ProductionPlan, Scene, Section, VisualKind, _find_phrase, _norm_words, split_durations,
)

logger = logging.getLogger(__name__)

# render_video() hard-codes 0.4s xfade between scenes (see renderer.render_video).
TRANSITION_SECONDS = 0.4
# A scene with a `cue` starts this long after the estimated moment the voice reaches the cue
# phrase. The crossfade needs TRANSITION_SECONDS to complete, and the estimate can be off by a
# few tenths of a second, so lean late: a card should never appear before it is spoken.
CUE_LAG_SECONDS = 0.35
MIN_SCENE_SECONDS = 1.5
VIDEO_SUFFIXES = {".mp4", ".mov", ".webm", ".mkv", ".m4v"}


@dataclass
class ResolvedScene:
    path: Path
    is_video: bool
    source: str                       # provider name, "url", "text_card" or "fallback"
    section: str
    scene: Scene
    credit: dict = field(default_factory=dict)
    warning: str | None = None


@dataclass
class PlanRunResult:
    video_path: Path
    duration_seconds: float
    warnings: list[str]
    credits_path: Path


# ── Assets ───────────────────────────────────────────────────────────────────

def _intent(query: str, want_video: bool):
    from services.ai.media.asset_types import AssetKind
    from services.ai.media.visual_intent import SubjectType, VisualIntent

    return VisualIntent(
        subject=query,
        subject_type=SubjectType.OBJECT,
        action="",
        search_keywords=[query],  # concise_search_query uses these verbatim
        preferred_asset_kind=AssetKind.STOCK_VIDEO if want_video else AssetKind.STOCK_IMAGE,
    )


_STOP = {"the", "and", "for", "with", "from", "that", "this", "image", "photo", "file"}


def _keywords(query: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) >= 3 and w not in _STOP]


def relevant_first(candidates, query: str):
    """Keep Commons results whose title/description mention the query, best match first.

    Commons search also matches body text, so a hit for "SK hynix memory chip" can be an unrelated
    board. Candidates sharing no keyword with the query are dropped (only if something relevant is left).
    """
    kws = _keywords(query)
    if not kws:
        return list(candidates)

    def score(c) -> int:
        hay = f"{getattr(c, 'title', '')} {getattr(c, 'description', '')}".lower()
        return sum(1 for k in kws if k in hay)

    scored = sorted(candidates, key=score, reverse=True)
    good = [c for c in scored if score(c) > 0]
    return good or list(candidates)


async def _candidates(provider, query: str, want_video: bool, limit: int = 8):
    """Search results for a scene query. A Commons query starting with 'File:' pins that exact file."""
    intent = _intent(query, want_video)
    if query.lower().startswith("file:") and hasattr(provider, "fetch_file"):
        asset = await asyncio.to_thread(provider.fetch_file, query, intent)
        return [asset] if asset else []
    found = await provider.search(intent, limit=limit)
    if not found and getattr(provider, "name", "") == "wikimedia":
        words = query.split()  # Commons ANDs the words; drop trailing ones until something matches
        while not found and len(words) > 1:
            words = words[:-1]
            found = await provider.search(_intent(" ".join(words), want_video), limit=limit)
    return relevant_first(found, query) if getattr(provider, "name", "") == "wikimedia" else found


def _pick(candidates, used_urls: set[str], want_video: bool):
    """First unused candidate; for images prefer >=1280px wide (old scans look bad)."""
    fresh = [c for c in candidates if c.url not in used_urls]
    if not want_video:
        big = [c for c in fresh if (c.width or 0) >= 1280]
        fresh = big or fresh
    return fresh[0] if fresh else None


def _looks_like_video(url: str) -> bool:
    return Path(url.split("?")[0]).suffix.lower() in VIDEO_SUFFIXES


def _image_ok(path: Path) -> bool:
    from PIL import Image

    try:
        with Image.open(path) as im:
            im.verify()
        return True
    except Exception:
        return False


def _text_card(text: str, dest: Path, width: int, height: int) -> Path:
    from services.plan_mode.cards import render_text_card

    return render_text_card(text or "…", dest, width, height)


async def _download(asset):
    from services.ai.media.downloader import MediaDownloader

    return (await asyncio.to_thread(MediaDownloader().download, asset)).local_path


async def resolve_scene(
    scene: Scene,
    *,
    section_title: str,
    index: int,
    work_dir: Path,
    plan_dir: Path,
    width: int,
    height: int,
    used_urls: set[str],
) -> ResolvedScene:
    """Turn one scene spec into a local file. Never raises: failures become a text card."""
    card_path = work_dir / f"card_{index:03d}.png"

    if scene.kind is VisualKind.TEXT_CARD:
        _text_card(scene.text or "", card_path, width, height)
        return ResolvedScene(card_path, False, "text_card", section_title, scene)

    if scene.kind is VisualKind.CHART:
        # Real clip is rendered once the scene's duration is known (after TTS). Until then, and if
        # chart rendering fails, the chart title stands in as a text card.
        _text_card(scene.fallback_text, card_path, width, height)
        return ResolvedScene(card_path, False, "chart_pending", section_title, scene)

    if scene.kind is VisualKind.NEWS:
        try:
            art = await asyncio.to_thread(news.enrich, news.Article(
                url=scene.news.url, headline=scene.news.headline, outlet=scene.news.outlet,
                date=scene.news.date, image_url=scene.news.image_url, highlight=scene.news.highlight))
            if not art.headline:
                raise RuntimeError("no headline from the plan or the page")
            lead = await asyncio.to_thread(news.fetch_image, art.image_url, work_dir / f"news_{index:03d}.img")
            shot = False
            if lead is None:  # no lead photo on the page: show the real page itself
                lead = await asyncio.to_thread(news.screenshot, art.url, work_dir / f"news_{index:03d}_shot.png")
                shot = lead is not None
            news.render_card(art, work_dir / f"news_{index:03d}.png", width, height, lead)
            credit = {"provider": "news", "url": art.url, "title": art.headline, "author": art.outlet,
                      "image": "page screenshot" if shot else (art.image_url if lead else "")}
            return ResolvedScene(work_dir / f"news_{index:03d}.png", False, "news", section_title, scene, credit)
        except Exception as exc:  # noqa: BLE001
            msg = f"scene {index} (news) fell back to a text card: {exc}"
            logger.warning(msg)
            _text_card(scene.fallback_text or section_title, card_path, width, height)
            return ResolvedScene(card_path, False, "fallback", section_title, scene, warning=msg)

    try:
        from services.ai.media.asset import MediaAsset
        from services.ai.media.asset_types import AssetKind

        if scene.kind is VisualKind.URL:
            url = scene.url or ""
            if not url.startswith(("http://", "https://", "file://")):
                local = Path(url).expanduser()
                url = str(local if local.is_absolute() else (plan_dir / local).resolve())
            is_video = _looks_like_video(url)
            asset = MediaAsset(
                url=url,
                kind=AssetKind.STOCK_VIDEO if is_video else AssetKind.STOCK_IMAGE,
                provider="url",
                provider_id=url,
                title=scene.caption or "",
            )
            credit = {"provider": "url", "url": scene.url}
        else:
            want_video = scene.kind is VisualKind.PEXELS_VIDEO
            if scene.kind is VisualKind.WIKIMEDIA:
                from services.ai.media.providers.wikimedia import WikimediaProvider as Provider
            else:
                from services.ai.media.providers.pexels import PexelsProvider as Provider
            provider = Provider()
            if not provider.is_configured():
                raise RuntimeError("PEXELS_API_KEY is not set")
            candidates = await _candidates(provider, scene.query or "", want_video)
            asset = _pick(candidates, used_urls, want_video)
            if asset is None:
                raise RuntimeError(f"no usable results for query '{scene.query}'")
            is_video = want_video
            credit = {
                "provider": asset.provider,
                "url": asset.url,
                "title": asset.title,
                "author": asset.author,
                "licensing": asset.licensing,
                "page": asset.preview_url,
            }

        path = await _download(asset)
        if not is_video and not _image_ok(path):
            raise RuntimeError(f"downloaded file is not a valid image: {path.name}")
        used_urls.add(asset.url)
        return ResolvedScene(path, is_video, asset.provider, section_title, scene, credit)

    except Exception as exc:  # noqa: BLE001 - any failure must degrade to a card, not abort the render
        msg = f"scene {index} ({scene.kind.value}) fell back to a text card: {exc}"
        logger.warning(msg)
        _text_card(scene.fallback_text or section_title, card_path, width, height)
        return ResolvedScene(card_path, False, "fallback", section_title, scene, warning=msg)


async def fetch_image_ref(ref: str, dest: Path, plan_dir: Path) -> Path | None:
    """Resolve a thumbnail image reference: local path, http(s) URL, or 'wikimedia:<query>'."""
    if not ref:
        return None
    try:
        if ref.startswith("wikimedia:"):
            from services.ai.media.providers.wikimedia import WikimediaProvider

            cands = await _candidates(WikimediaProvider(), ref.split(":", 1)[1].strip(), False)
            asset = _pick(cands, set(), False)
            if asset is None:
                return None
            path = await _download(asset)
            return path if _image_ok(path) else None
        if ref.startswith(("http://", "https://")):
            return await asyncio.to_thread(news.fetch_image, ref, dest)
        return packaging.find_local(ref, plan_dir)
    except Exception as exc:  # noqa: BLE001
        logger.warning("thumbnail image %s unavailable: %s", ref, exc)
        return None


# ── Audio ────────────────────────────────────────────────────────────────────

def _concat_audio(parts: list[Path], dest: Path) -> Path:
    """Join per-section narration (mixed wav/mp3 is fine) into one mono 44.1 kHz wav."""
    if len(parts) == 1:
        return parts[0]
    cmd = ["ffmpeg", "-y"]
    for p in parts:
        cmd += ["-i", str(p)]
    norm = "".join(
        f"[{i}:a]aresample=44100,aformat=channel_layouts=mono[a{i}];" for i in range(len(parts))
    )
    joined = "".join(f"[a{i}]" for i in range(len(parts)))
    cmd += ["-filter_complex", f"{norm}{joined}concat=n={len(parts)}:v=0:a=1[out]",
            "-map", "[out]", str(dest)]
    res = subprocess.run(cmd, capture_output=True)
    if res.returncode != 0:
        raise RuntimeError(f"audio concat failed: {res.stderr.decode()[-400:]}")
    return dest


def word_times(narration: str, start: float, duration: float) -> list[tuple[str, float, float]]:
    """Estimated (word, start, end) for every whitespace-separated token of one section.

    Time is spread by character count, with extra weight after sentence/clause punctuation
    because the voice pauses there. Same estimator drives subtitles and scene cues, so a card
    that is cued to a phrase lines up with the subtitle that shows that phrase.
    """
    tokens = narration.split()
    if not tokens or duration <= 0:
        return []
    weights = []
    for tok in tokens:
        w = max(1, len(tok)) + 1  # +1: inter-word gap
        if tok[-1] in ".?!":
            w += 9
        elif tok[-1] in ",;:":
            w += 4
        elif tok in ("\u2014", "\u2013", "-"):
            w = 4
        weights.append(w)
    total = sum(weights)
    out, cursor = [], start
    for tok, w in zip(tokens, weights):
        d = duration * w / total
        out.append((tok, cursor, cursor + d))
        cursor += d
    return out


def _card_breaks(tokens: list[str], max_words: int) -> list[int]:
    """Start indexes of the cards for ONE sentence: even-sized, snapped to a comma/colon when one is near."""
    n = len(tokens)
    if n <= max_words:
        return [0]
    k = -(-n // max_words)
    cuts = [0]
    for j in range(1, k):
        ideal = round(j * n / k)
        best = ideal
        for off in (0, -1, 1, -2, 2):  # prefer a natural pause close to the even split
            i = ideal + off
            if cuts[-1] < i < n and tokens[i - 1].rstrip()[-1:] in ",;:—-":
                best = i
                break
        cuts.append(max(best, cuts[-1] + 1))
    return cuts


def build_subtitle_lines(
    narration: str, start: float, duration: float, words_per_card: int = 8
) -> list[tuple[str, float, float]]:
    """Timed subtitle cards for one section, offset to its place in the full audio.

    A card never spans two sentences: each sentence is split on its own into even cards of at most
    ``words_per_card`` words, so the next sentence always starts on a fresh card.
    """
    wt = word_times(narration, start, duration)
    if not wt:
        return []
    sentences, cur = [], []
    for item in wt:
        cur.append(item)
        if re.search(r"[.!?][\"')\]]*$", item[0]):
            sentences.append(cur)
            cur = []
    if cur:
        sentences.append(cur)
    groups = []
    for sent in sentences:
        toks = [w for w, _, _ in sent]
        cuts = _card_breaks(toks, words_per_card) + [len(sent)]
        groups += [sent[a:b] for a, b in zip(cuts, cuts[1:])]
    out = []
    for gi, g in enumerate(groups):
        t0 = g[0][1]
        t1 = groups[gi + 1][0][1] if gi + 1 < len(groups) else start + duration
        out.append((" ".join(w for w, _, _ in g), round(t0, 3), round(t1, 3)))
    return out


def section_scene_durations(section: Section, secs: float) -> list[float]:
    """Per-scene narration time for one section, honouring `cue` anchors.

    Scene 0 always starts with the section. A later scene with a `cue` starts when the voice reaches
    that phrase (plus CUE_LAG_SECONDS). The time between two anchors is shared by the anchor scene and
    the cue-less scenes after it, by duration_weight. With no cues this equals the old weight split.
    """
    scenes = section.scenes
    n = len(scenes)
    wt = word_times(section.narration, 0.0, secs)
    raw_idx = [i for i, (tok, _, _) in enumerate(wt) if _norm_words(tok)]
    norm = [_norm_words(wt[i][0])[0] for i in raw_idx]

    anchors: dict[int, float] = {0: 0.0}
    prev_t = 0.0
    for j in range(1, n):
        cue = scenes[j].cue
        if not cue:
            continue
        pos = _find_phrase(norm, _norm_words(cue))
        if pos is None:  # schema validation prevents this; stay safe anyway
            continue
        t = wt[raw_idx[pos]][1] + CUE_LAG_SECONDS
        t = max(t, prev_t + MIN_SCENE_SECONDS)
        t = min(t, secs - MIN_SCENE_SECONDS * (n - j))
        if t <= prev_t:
            continue
        anchors[j] = t
        prev_t = t

    order = sorted(anchors)
    durations = [0.0] * n
    for k, a in enumerate(order):
        b = order[k + 1] if k + 1 < len(order) else n
        span_end = anchors[order[k + 1]] if k + 1 < len(order) else secs
        parts = split_durations(span_end - anchors[a], [scenes[x].duration_weight for x in range(a, b)])
        for x, d in zip(range(a, b), parts):
            durations[x] = d
    return durations


def scene_clip_durations(section_scene_secs: list[list[float]]) -> list[float]:
    """Per-scene clip lengths to hand to render_video, flattened across sections.

    render_video overlaps consecutive clips by TRANSITION_SECONDS (xfade). Adding
    that overlap to every clip but the last makes each scene *start* exactly where
    its narration share starts and the video end exactly at the audio end.
    """
    shares = [d for secs in section_scene_secs for d in secs]
    return [round(s + (TRANSITION_SECONDS if i < len(shares) - 1 else 0.0), 3) for i, s in enumerate(shares)]


def pick_motion(rs: "ResolvedScene", index: int) -> str | None:
    """Motion for still images (None for video clips). Text cards barely move so the text stays crisp."""
    if rs.is_video:
        return None
    if rs.source in ("text_card", "fallback", "chart_pending", "end_card"):
        return "card"
    cycle = ["zoom_in", "pan_right", "zoom_out", "pan_left", "tilt_down"]
    return cycle[index % len(cycle)]


# ── Orchestration ────────────────────────────────────────────────────────────

def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:30] or "plan"


async def run_plan(plan: ProductionPlan, out_path: Path, plan_dir: Path | None = None) -> PlanRunResult:
    from services.audio import generate_audio, get_audio_duration
    from services.renderer import dimensions_for_aspect_ratio, render_video

    plan_dir = plan_dir or Path.cwd()
    run_id = f"plan_{_slug(plan.title)}_{uuid.uuid4().hex[:6]}"
    work_dir = OUTPUT_DIR / run_id
    work_dir.mkdir(parents=True, exist_ok=True)
    width, height = dimensions_for_aspect_ratio(plan.aspect_ratio)
    warnings: list[str] = []

    # 1. Assets (per scene, in order)
    logger.info("[plan] resolving %d scenes", plan.scene_count)
    resolved: list[ResolvedScene] = []
    used_urls: set[str] = set()
    for section in plan.sections:
        for scene in section.scenes:
            rs = await resolve_scene(
                scene, section_title=section.title, index=len(resolved), work_dir=work_dir,
                plan_dir=plan_dir, width=width, height=height, used_urls=used_urls,
            )
            if rs.warning:
                warnings.append(rs.warning)
            resolved.append(rs)

    music_path = None
    if plan.music:
        try:
            if plan.music.startswith(("http://", "https://", "file://")):
                from services.ai.media.asset import MediaAsset
                from services.ai.media.asset_types import AssetKind

                music_path = await _download(
                    MediaAsset(url=plan.music, kind=AssetKind.LOCAL, provider="music", provider_id=plan.music)
                )
            else:
                music_path = packaging.find_local(plan.music, plan_dir)
                if music_path is None:
                    raise FileNotFoundError(plan.music)
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"music skipped: {exc}")

    logo_path = packaging.find_local(plan.logo, plan_dir)
    if plan.logo and logo_path is None:
        warnings.append(f"logo not found, thumbnails will have no corner mark: {plan.logo}")
    end_card_src = packaging.find_local(plan.end_card, plan_dir)
    if plan.end_card and end_card_src is None:
        warnings.append(f"end card not found, none added: {plan.end_card}")
    tail = plan.end_card_seconds if end_card_src else 0.0

    # 2. Narration, one TTS call per section so each section's real duration is known
    section_audio: list[Path] = []
    section_secs: list[float] = []
    for i, section in enumerate(plan.sections):
        logger.info("[plan] TTS section %d/%d: %s", i + 1, len(plan.sections), section.title)
        path = await generate_audio(section.narration, job_id=f"{run_id}_s{i:02d}", voice_id=plan.voice)
        section_audio.append(path)
        section_secs.append(get_audio_duration(path))
    audio_path = _concat_audio(section_audio, work_dir / "narration.wav")
    total = sum(section_secs)
    if music_path or tail:
        try:
            audio_path = packaging.prepare_audio(audio_path, music_path, work_dir / "soundtrack.wav", total, tail)
        except Exception as exc:  # noqa: BLE001 - never lose the render over the music bed
            warnings.append(f"music/end-card audio failed, using narration only: {exc}")
            music_path, tail = None, 0.0

    # 3. Timeline + subtitles
    scene_secs = [section_scene_durations(sec, secs) for sec, secs in zip(plan.sections, section_secs)]
    if tail:
        card_png = packaging.make_end_card(end_card_src, work_dir / "end_card.png", width, height)
        resolved.append(ResolvedScene(card_png, False, "end_card", "End card",
                                      Scene(kind=VisualKind.URL, url=str(end_card_src), caption="end card")))
        scene_secs.append([tail])
    durations = scene_clip_durations(scene_secs)

    # Charts need their exact on-screen duration, which is only known now.
    from services.motion import render_chart_clip

    for i, (rs, dur) in enumerate(zip(resolved, durations)):
        if rs.scene.kind is not VisualKind.CHART:
            continue
        try:
            clip = work_dir / f"chart_{i:03d}.mp4"
            await asyncio.to_thread(render_chart_clip, rs.scene.chart, dur, clip, 30, width, height)
            rs.path, rs.is_video, rs.source = clip, True, "chart"
        except Exception as exc:  # noqa: BLE001 - keep the title card rather than abort the render
            warnings.append(f"scene {i} chart failed, using its title card: {exc}")

    subtitle_lines: list[tuple[str, float, float]] = []
    if plan.subtitles:
        cursor = 0.0
        for section, secs in zip(plan.sections, section_secs):
            subtitle_lines += build_subtitle_lines(section.narration, cursor, secs)
            cursor += secs

    # Caption chips: a name tag over each labelled scene (start offset skips the 3 s hook overlay)
    chips: list[tuple[Path, float, float]] = []
    t0 = 0.0
    flat = [sc for sec in plan.sections for sc in sec.scenes]
    for i, (sc, d) in enumerate(zip(flat, [x for secs in scene_secs for x in secs])):
        if sc.label:
            start = max(t0 + 0.25, 3.2 if plan.hook else 0.0)
            end = t0 + d - 0.15
            if end - start >= 1.0:
                try:
                    png = cards.render_chip(sc.label, work_dir / f"chip_{i:03d}.png", width, height)
                    chips.append((png, start, end))
                except Exception as exc:  # noqa: BLE001
                    warnings.append(f"scene {i} label skipped: {exc}")
        t0 += d

    # 4. Render
    video = await render_video(
        audio_path=audio_path,
        image_paths=[(r.path, d) for r, d in zip(resolved, durations)],
        ai_clip_paths=[r.path if r.is_video else None for r in resolved],
        script={"hook": plan.hook, "cta": plan.cta},
        job_id=run_id,
        actual_duration=total + tail,
        subtitle_lines=subtitle_lines,
        bgm_path=None,  # the music bed is already mixed (and ducked) into audio_path
        aspect_ratio=plan.aspect_ratio,
        motions=[pick_motion(r, i) for i, r in enumerate(resolved)],
        extra_overlays=chips,
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(video), str(out_path))

    # 5. Packaging: thumbnails, chapters, upload-ready metadata
    thumbs: list[Path] = []
    if plan.thumbnail_text or plan.thumbnail_image:
        try:
            hero = await fetch_image_ref(plan.thumbnail_image, work_dir / "thumb_hero.img", plan_dir)
            inset = await fetch_image_ref(plan.thumbnail_inset, work_dir / "thumb_inset.img", plan_dir)
            if plan.thumbnail_image and hero is None:
                warnings.append(f"thumbnail photo unavailable, using the graphic style: {plan.thumbnail_image}")
            thumbs = packaging.make_thumbnails(
                plan.thumbnail_text, hero, logo_path, out_path.parent, out_path.stem,
                icon=plan.thumbnail_icon, inset=inset, stat=plan.thumbnail_stat)
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"thumbnails failed: {exc}")

    music_credit = ("Music: original instrumental track generated for Second Order (vidIQ AI Music)."
                    if music_path else "")
    scene_credits = [{"section": r.section, "kind": r.scene.kind.value, "source": r.source,
                      "caption": r.scene.caption, **r.credit} for r in resolved]
    chapters = packaging.build_chapters([s.title for s in plan.sections], section_secs)
    meta = packaging.build_metadata(
        title=plan.title, description=plan.description, tags=plan.tags, chapters=chapters,
        thumbnails=thumbs, music_credit=music_credit, scene_credits=scene_credits)
    meta["duration_seconds"] = round(total + tail, 2)
    meta["warnings"] = warnings
    meta_path = out_path.with_suffix(".youtube.json")
    meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    out_path.with_suffix(".description.txt").write_text(meta["description"], encoding="utf-8")

    # Sidecar: per-scene credits (Wikimedia/Pexels attribution)
    credits_path = out_path.with_suffix(".credits.json")
    credits_path.write_text(json.dumps({
        "title": plan.title,
        "description": plan.description,
        "tags": plan.tags,
        "duration_seconds": round(total + tail, 2),
        "warnings": warnings,
        "music": plan.music if music_path else None,
        "scenes": scene_credits,
    }, indent=2), encoding="utf-8")
    return PlanRunResult(out_path, total + tail, warnings, credits_path)
