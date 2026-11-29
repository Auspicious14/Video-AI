"""Fetch a plan's real-world visuals (news cards, Wikimedia photos, thumbnails) without TTS or video,
and save them plus a contact sheet, so the look can be checked before a full render.

    python scripts/preview_assets.py episodes/ep02_ram.json previews/ep02_ram
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services.plan_mode import packaging  # noqa: E402
from services.plan_mode.runner import fetch_image_ref, resolve_scene  # noqa: E402
from services.plan_mode.schema import VisualKind, load_plan  # noqa: E402

PREVIEW_KINDS = {VisualKind.NEWS, VisualKind.WIKIMEDIA, VisualKind.URL}


async def main(plan_file: str, out_dir: str) -> None:
    plan_path = Path(plan_file).resolve()
    plan = load_plan(plan_path)
    from services.renderer import dimensions_for_aspect_ratio

    W, H = dimensions_for_aspect_ratio(plan.aspect_ratio)
    out = Path(out_dir)
    work = out / "_work"
    work.mkdir(parents=True, exist_ok=True)
    report = []
    idx = 0
    for sec in plan.sections:
        for sc in sec.scenes:
            idx += 1
            if sc.kind not in PREVIEW_KINDS:
                continue
            rs = await resolve_scene(sc, section_title=sec.title, index=idx, work_dir=work, plan_dir=plan_path.parent,
                                     width=W, height=H, used_urls=set())
            dest = out / f"scene_{idx:03d}_{sc.kind.value}{rs.path.suffix if not rs.is_video else '.mp4'}"
            shutil.copy(rs.path, dest)
            report.append({"scene": idx, "section": sec.title, "kind": sc.kind.value, "source": rs.source,
                           "file": dest.name, "credit": rs.credit, "warning": rs.warning})
    await _candidate_sheets(plan, plan_path, out, work)
    hero = await fetch_image_ref(plan.thumbnail_image, work / "hero.img", plan_path.parent)
    inset = await fetch_image_ref(plan.thumbnail_inset, work / "inset.img", plan_path.parent)
    logo = packaging.find_local(plan.logo, plan_path.parent)
    thumbs = packaging.make_thumbnails(plan.thumbnail_text, hero, logo, out, "ep",
                                       icon=plan.thumbnail_icon, inset=inset, stat=plan.thumbnail_stat)
    report.append({"thumbnails": [t.name for t in thumbs], "hero": str(hero), "inset": str(inset)})
    (out / "report.json").write_text(json.dumps(report, indent=2, default=str))
    _sheet(out)
    shutil.rmtree(work, ignore_errors=True)


async def _candidate_sheets(plan, plan_path: Path, out: Path, work: Path) -> None:
    """For each Commons query, save a numbered sheet of the top candidates (with exact file titles)
    so a weak pick can be replaced by pinning `File:<title>` as the scene query."""
    from PIL import Image, ImageDraw

    from services.ai.media.providers.wikimedia import WikimediaProvider
    from services.plan_mode.runner import _download, _image_ok, _intent, relevant_first

    queries: list[tuple[str, str]] = []
    idx = 0
    for sec in plan.sections:
        for sc in sec.scenes:
            idx += 1
            if sc.kind is VisualKind.WIKIMEDIA and sc.query and not sc.query.lower().startswith("file:"):
                queries.append((f"scene_{idx:03d}", sc.query))
    for tag, ref in (("thumb_hero", plan.thumbnail_image), ("thumb_inset", plan.thumbnail_inset)):
        if ref and ref.startswith("wikimedia:") and not ref.split(":", 1)[1].lower().startswith("file:"):
            queries.append((tag, ref.split(":", 1)[1].strip()))

    listing = {}
    for tag, q in queries:
        try:
            cands = relevant_first(await WikimediaProvider().search(_intent(q, False), limit=8), q)[:6]
        except Exception as exc:  # noqa: BLE001
            listing[tag] = {"query": q, "error": str(exc)}
            continue
        tiles, info = [], []
        for n, c in enumerate(cands, 1):
            try:
                path = await _download(c)
                if not _image_ok(path):
                    continue
                im = packaging._cover(Image.open(path).convert("RGB"), (480, 270))
                d = ImageDraw.Draw(im)
                d.rectangle((0, 0, 44, 44), fill=(220, 30, 30))
                d.text((14, 12), str(n), fill="white", font=packaging_font(26))
                tiles.append(im)
                info.append({"n": n, "title": c.title, "licence": c.licensing, "author": c.author, "page": c.preview_url})
            except Exception:  # noqa: BLE001
                continue
        if tiles:
            cols = 3
            rows = (len(tiles) + cols - 1) // cols
            sheet = Image.new("RGB", (480 * cols, 270 * rows), (0, 0, 0))
            for i, t in enumerate(tiles):
                sheet.paste(t, ((i % cols) * 480, (i // cols) * 270))
            sheet.save(out / f"cands_{tag}.jpg", quality=82)
        listing[tag] = {"query": q, "candidates": info}
    (out / "candidates.json").write_text(json.dumps(listing, indent=2, default=str))


def packaging_font(size: int):
    from services.plan_mode.news import _font

    return _font(size)


def _sheet(out: Path) -> None:
    from PIL import Image

    files = sorted(p for p in out.glob("*.png") if p.name != "sheet.png") + sorted(p for p in out.glob("*.jpg") if not p.name.startswith("cands_"))
    if not files:
        return
    tw, th, cols = 480, 270, 3
    rows = (len(files) + cols - 1) // cols
    sheet = Image.new("RGB", (tw * cols, th * rows), (0, 0, 0))
    for i, f in enumerate(files):
        try:
            im = packaging._cover(Image.open(f).convert("RGB"), (tw, th))
            sheet.paste(im, ((i % cols) * tw, (i // cols) * th))
        except Exception:  # noqa: BLE001
            pass
    sheet.save(out / "sheet.png")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], sys.argv[2]))
