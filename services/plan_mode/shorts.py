"""Turn sections of a full-episode plan into standalone vertical YouTube Shorts plans.

A Short is just a 9:16 plan with one section, so it renders through the same pipeline (same voice,
music bed, real photos, news cards and charts) with no extra tooling. Each is a section that already
stands on its own, a hook-first ~30 second cut, with a link back to the full video.
"""

from __future__ import annotations

import re
from typing import Any

# Keys that belong to a full episode and are meaningless (or harmful) on a Short.
_DROP = {"sections", "shorts", "thumbnail_text", "thumbnail_icon", "thumbnail_image", "thumbnail_inset",
         "thumbnail_stat", "end_card", "end_card_seconds", "chapters"}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def split_sources(description: str) -> str:
    """The 'Sources:' block of a full description (or '' if there is none)."""
    idx = description.find("Sources:")
    return description[idx:].strip() if idx >= 0 else ""


def build_short_plans(raw: dict[str, Any], stem: str) -> list[tuple[str, dict[str, Any]]]:
    """Return [(file_stem, plan_dict)] for every entry in ``raw['shorts']``."""
    by_title = {sec["title"]: sec for sec in raw.get("sections", [])}
    sources = split_sources(raw.get("description", ""))
    url = raw.get("full_video_url", "").strip()
    out: list[tuple[str, dict[str, Any]]] = []
    for spec in raw.get("shorts", []):
        section = by_title.get(spec["section"])
        if section is None:
            raise ValueError(f"short refers to unknown section {spec['section']!r}; have {sorted(by_title)}")
        plan = {k: v for k, v in raw.items() if k not in _DROP}
        link = f"Full video: {url}\n\n" if url else ""
        blurb = f"{spec['title']}. A one-minute cut from the full Second Order video.\n\n"
        plan.update(
            title=spec["title"],
            description=blurb + link + (sources + "\n\n" if sources else "") + "#Shorts",
            tags=list(dict.fromkeys(["shorts", *raw.get("tags", [])])),
            aspect_ratio="9:16",
            hook=spec["title"],
            cta=spec.get("cta", "Full video on the channel"),
            sections=[section],
        )
        out.append((f"{stem}_short_{_slug(spec['section'])}", plan))
    return out
