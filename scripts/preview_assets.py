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
                                     width=1920, height=1080, used_urls=set())
            dest = out / f"scene_{idx:03d}_{sc.kind.value}{rs.path.suffix if not rs.is_video else '.mp4'}"
            shutil.copy(rs.path, dest)
            report.append({"scene": idx, "section": sec.title, "kind": sc.kind.value, "source": rs.source,
                           "file": dest.name, "credit": rs.credit, "warning": rs.warning})
    hero = await fetch_image_ref(plan.thumbnail_image, work / "hero.img", plan_path.parent)
    inset = await fetch_image_ref(plan.thumbnail_inset, work / "inset.img", plan_path.parent)
    logo = packaging.find_local(plan.logo, plan_path.parent)
    thumbs = packaging.make_thumbnails(plan.thumbnail_text, hero, logo, out, "ep",
                                       icon=plan.thumbnail_icon, inset=inset, stat=plan.thumbnail_stat)
    report.append({"thumbnails": [t.name for t in thumbs], "hero": str(hero), "inset": str(inset)})
    (out / "report.json").write_text(json.dumps(report, indent=2, default=str))
    _sheet(out)
    shutil.rmtree(work, ignore_errors=True)


def _sheet(out: Path) -> None:
    from PIL import Image

    files = sorted(p for p in out.glob("*.png") if p.name != "sheet.png") + sorted(out.glob("*.jpg"))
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
