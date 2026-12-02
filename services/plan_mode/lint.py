"""Picture-coverage lint: where does the screen have no real picture?

A "picture" is a photo, footage or article card with a lead image. Text cards and charts are not.
The estimate uses the same cue-aware timing the renderer uses, so it matches the final video closely.
"""

from __future__ import annotations

from dataclasses import dataclass

from .schema import ProductionPlan, VisualKind, estimate_duration

PICTURE_KINDS = {
    VisualKind.WIKIMEDIA, VisualKind.PEXELS_IMAGE, VisualKind.PEXELS_VIDEO, VisualKind.URL, VisualKind.NEWS,
}
MAX_GAP_SECONDS = 8.0


@dataclass
class Gap:
    section: str
    start: float
    seconds: float
    scenes: list[str]


@dataclass
class Coverage:
    total: float
    picture: float
    cards: int
    gaps: list[Gap]

    @property
    def ratio(self) -> float:
        return self.picture / self.total if self.total else 0.0


def _label(sc) -> str:
    return (sc.query or sc.text or (sc.chart.title if sc.chart else "") or (sc.news.headline if sc.news else "")
            or sc.url or sc.kind.value).replace("\n", " / ")[:48]


def coverage(plan: ProductionPlan, max_gap: float = MAX_GAP_SECONDS) -> Coverage:
    from .runner import section_scene_durations  # lazy: keeps schema/lint import light

    t = 0.0
    picture = 0.0
    cards = 0
    gaps: list[Gap] = []
    run_start: float | None = None
    run_scenes: list[str] = []
    run_section = ""

    def close(end: float) -> None:
        nonlocal run_start, run_scenes
        if run_start is not None and end - run_start > max_gap:
            gaps.append(Gap(run_section, run_start, end - run_start, list(run_scenes)))
        run_start, run_scenes = None, []

    for sec in plan.sections:
        secs = estimate_duration(sec.word_count)
        for sc, d in zip(sec.scenes, section_scene_durations(sec, secs)):
            if sc.kind in PICTURE_KINDS:
                close(t)
                picture += d
            else:
                if sc.kind is VisualKind.TEXT_CARD:
                    cards += 1
                if run_start is None:
                    run_start, run_section = t, sec.title
                run_scenes.append(_label(sc))
            t += d
    close(t)
    return Coverage(total=t, picture=picture, cards=cards, gaps=gaps)


def format_coverage(plan: ProductionPlan, max_gap: float = MAX_GAP_SECONDS) -> str:
    c = coverage(plan, max_gap)
    out = [f"Pictures:    {c.ratio:.0%} of ~{c.total:.0f}s on screen, {c.cards} text cards"]
    if not c.gaps:
        out.append(f"No stretch over {max_gap:.0f}s without a picture.")
    for g in c.gaps:
        out.append(f"WARN {g.seconds:.0f}s with no picture from {g.start:.0f}s ({g.section}): " + " | ".join(g.scenes))
    return "\n".join(out)
