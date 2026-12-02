"""Pydantic schema + pure helpers for a hand-written production plan.

Deliberately dependency-light (pydantic only): validating a plan and printing a
dry-run summary must work with no network, no ffmpeg, no API keys.
"""

from __future__ import annotations

import json
from enum import Enum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

WORDS_PER_MINUTE = 150  # same pace generate_video.py assumes (2.5 words/sec)
MIN_RECOMMENDED_SCENE_SECONDS = 2.0


class VisualKind(str, Enum):
    WIKIMEDIA = "wikimedia"          # Wikimedia Commons image search, no API key
    PEXELS_IMAGE = "pexels_image"    # needs PEXELS_API_KEY
    PEXELS_VIDEO = "pexels_video"    # needs PEXELS_API_KEY
    URL = "url"                      # direct http(s) URL or local file (image or video)
    TEXT_CARD = "text_card"          # generated title card, fully offline
    CHART = "chart"                  # animated bar chart from `chart` data, fully offline
    NEWS = "news"                    # real article card (outlet, date, headline, lead image) from `news`


_QUERY_KINDS = {VisualKind.WIKIMEDIA, VisualKind.PEXELS_IMAGE, VisualKind.PEXELS_VIDEO}


class _Strict(BaseModel):
    # Reject unknown keys so typos ("scene" vs "scenes") fail loudly.
    model_config = ConfigDict(extra="forbid")


class ChartSpec(_Strict):
    """Data for an animated bar chart. Only put numbers here that a cited source states."""

    type: Literal["bar"] = "bar"
    title: str = Field(..., min_length=1)
    labels: list[str] = Field(..., min_length=1, max_length=6)
    values: list[float] = Field(..., min_length=1, max_length=6)
    fmt: str = Field("{:g}", description="Python format for the value label, e.g. '{:+.0f}%'")
    colors: list[str] | None = Field(None, description="Optional #rrggbb per bar")
    source: str = Field("", description="Shown under the chart as 'Source: ...'")
    stagger_seconds: float = Field(0.18, ge=0, le=30, description="Delay between each bar starting to grow; "
                                   "raise it when the voice reaches each number seconds apart")

    @model_validator(mode="after")
    def _consistent(self) -> "ChartSpec":
        if len(self.labels) != len(self.values):
            raise ValueError("chart labels and values must have the same length")
        if self.colors is not None and len(self.colors) != len(self.values):
            raise ValueError("chart colors must match the number of values")
        try:
            self.fmt.format(1.0)
        except (ValueError, IndexError, KeyError) as exc:
            raise ValueError(f"chart fmt is not a valid format string: {exc}") from exc
        return self


class NewsSpec(_Strict):
    url: str = Field(..., description="The real article URL")
    headline: str = Field("", description="Headline exactly as published (the live page's og:title wins)")
    outlet: str = Field("", description="Publication name, e.g. Tom's Hardware")
    date: str = Field("", description="Publish date as shown, e.g. 9 Jan 2026")
    highlight: str = Field("", description="Words in the headline to mark with a highlighter")
    image_url: str = Field("", description="Lead image; default is the page's og:image")


class Scene(_Strict):
    kind: VisualKind
    query: str | None = Field(None, description="Search text for wikimedia / pexels_* kinds")
    url: str | None = Field(None, description="http(s) URL or local path for kind=url")
    text: str | None = Field(None, description="Text shown for kind=text_card (also the fallback card text)")
    caption: str | None = Field(None, description="Free-form note. Not rendered; kept in the credits sidecar")
    label: str | None = Field(None, max_length=40, description="Short name shown as a chip in the top-left corner "
                              "while this scene is on screen, e.g. 'Thunderbolt 5 cable'")
    duration_weight: float = Field(1.0, gt=0, le=100, description="Relative share of the section's narration time")
    cue: str | None = Field(
        None,
        description="Phrase from this section's narration. The scene starts when the voice says it "
                    "(so a stat card never shows before it is spoken). Scenes without a cue share the time "
                    "between neighbouring cues by duration_weight.",
    )
    chart: ChartSpec | None = Field(None, description="Data for kind=chart")
    news: NewsSpec | None = Field(None, description="Article for kind=news")

    @field_validator("query", "url", "text", "caption", "cue", "label")
    @classmethod
    def _blank_to_none(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        return v or None

    @model_validator(mode="after")
    def _required_fields_for_kind(self) -> "Scene":
        if self.kind in _QUERY_KINDS and not self.query:
            raise ValueError(f"kind '{self.kind.value}' requires 'query'")
        if self.kind is VisualKind.URL and not self.url:
            raise ValueError("kind 'url' requires 'url'")
        if self.kind is VisualKind.TEXT_CARD and not self.text:
            raise ValueError("kind 'text_card' requires 'text'")
        if self.kind is VisualKind.NEWS and self.news is None:
            raise ValueError("kind=news needs a `news` object with at least `url`")
        if self.kind is VisualKind.CHART and self.chart is None:
            raise ValueError("kind 'chart' requires 'chart'")
        return self

    @property
    def fallback_text(self) -> str:
        """Text for the text-card used when asset retrieval fails."""
        news = f"{self.news.outlet}: {self.news.headline}".strip(": ") if self.news else ""
        return self.text or self.caption or self.query or (self.chart.title if self.chart else "") or news


class Section(_Strict):
    title: str = Field(..., min_length=1)
    narration: str = Field(..., description="Spoken text for this section")
    scenes: list[Scene] = Field(..., min_length=1)

    @field_validator("narration")
    @classmethod
    def _narration_not_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("narration must not be empty")
        return v

    @model_validator(mode="after")
    def _cues_exist_in_narration(self) -> "Section":
        norm = _norm_words(self.narration)
        for sc in self.scenes:
            if sc.cue and _find_phrase(norm, _norm_words(sc.cue)) is None:
                raise ValueError(f"scene cue not found in the section narration: '{sc.cue}'")
        return self

    @property
    def word_count(self) -> int:
        return len(self.narration.split())


class ShortSpec(_Strict):
    """One YouTube Short cut from a section of this plan (see make_shorts.py)."""

    section: str = Field(..., description="Title of the section to turn into a Short")
    title: str = Field(..., min_length=1, max_length=100)
    cta: str = Field("Full video on the channel", description="Text shown over the last seconds")


class ProductionPlan(_Strict):
    title: str = Field(..., min_length=1)
    description: str = ""
    tags: list[str] = Field(default_factory=list)
    aspect_ratio: Literal["16:9", "9:16", "1:1"] = "16:9"
    voice: str | None = Field(None, description="Kokoro voice id (e.g. 'am_adam') or a VOICE_REGISTRY key")
    music: str | None = Field(None, description="Background music: local path or http(s) URL (mixed at -18 dB)")
    hook: str = Field("", description="Optional text overlaid for the first 3 seconds")
    cta: str = Field("", description="Optional text overlaid for the last 5 seconds")
    subtitles: bool = True
    full_video_url: str = Field("", description="Link to the published full video (used in Shorts descriptions)")
    shorts: list[ShortSpec] = Field(default_factory=list, description="Shorts to cut from this plan's sections")
    thumbnail_text: str = Field("", description="2-4 words for the thumbnail (use \\n for line breaks); "
                                "empty = no thumbnails are made")
    thumbnail_icon: str = Field("", description="Fallback graphic when no photo: ram | ssd | usbc")
    thumbnail_image: str = Field("", description="Real photo of the subject (the effect): path, URL or 'wikimedia:<query>'")
    thumbnail_inset: str = Field("", description="Photo of the cause, shown in the Second Order ring: path, URL or 'wikimedia:<query>'")
    thumbnail_stat: str = Field("", description="One hard number for the price-tag chip, e.g. '$149 → $239'")
    logo: str | None = Field(None, description="Transparent logo PNG used as the thumbnail corner mark")
    end_card: str | None = Field(None, description="Logo image shown after the narration ends")
    end_card_seconds: float = Field(3.0, ge=1.0, le=10.0, description="How long the end card is shown")
    sections: list[Section] = Field(..., min_length=1)

    @property
    def word_count(self) -> int:
        return sum(s.word_count for s in self.sections)

    @property
    def scene_count(self) -> int:
        return sum(len(s.scenes) for s in self.sections)

    @property
    def estimated_duration_seconds(self) -> float:
        return estimate_duration(self.word_count)

    @property
    def narration(self) -> str:
        return "\n\n".join(s.narration for s in self.sections)


def _norm_words(text: str) -> list[str]:
    """Lower-case words with surrounding punctuation stripped (for cue matching)."""
    out = []
    for w in text.split():
        w = w.strip(".,;:!?\"'()[]{}\u2014\u2013-").lower()
        if w:
            out.append(w)
    return out


def _find_phrase(words: list[str], phrase: list[str]) -> int | None:
    """Index of the first word of ``phrase`` inside ``words`` (None if absent)."""
    n = len(phrase)
    if n == 0:
        return None
    for i in range(len(words) - n + 1):
        if words[i:i + n] == phrase:
            return i
    return None


def estimate_duration(word_count: int, wpm: int = WORDS_PER_MINUTE) -> float:
    return word_count / wpm * 60.0


def split_durations(total: float, weights: list[float]) -> list[float]:
    """Split ``total`` seconds across scenes proportionally to ``weights``.

    The parts always sum to exactly ``total`` (the last part absorbs rounding).
    """
    if not weights:
        return []
    if any(w <= 0 for w in weights):
        raise ValueError("weights must be positive")
    weight_sum = sum(weights)
    parts = [round(total * w / weight_sum, 3) for w in weights]
    parts[-1] = round(total - sum(parts[:-1]), 3)
    return parts


def load_plan(path: str | Path) -> ProductionPlan:
    """Read and validate a plan file. Raises pydantic.ValidationError / ValueError."""
    raw = Path(path).read_text(encoding="utf-8")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}: invalid JSON: {exc}") from exc
    return ProductionPlan.model_validate(data)


def format_summary(plan: ProductionPlan) -> str:
    """Human-readable dry-run report (no network)."""
    lines = [
        f"Title:      {plan.title}",
        f"Aspect:     {plan.aspect_ratio}",
        f"Voice:      {plan.voice or '(default)'}",
        f"Music:      {plan.music or '(none)'}",
        f"Sections:   {len(plan.sections)}",
        f"Scenes:     {plan.scene_count}",
        f"Words:      {plan.word_count}",
        f"Est. time:  {plan.estimated_duration_seconds:.0f}s at {WORDS_PER_MINUTE} wpm",
        "",
    ]
    for i, sec in enumerate(plan.sections, 1):
        sec_secs = estimate_duration(sec.word_count)
        lines.append(f"[{i}] {sec.title}  ({sec.word_count} words, ~{sec_secs:.0f}s)")
        parts = split_durations(sec_secs, [sc.duration_weight for sc in sec.scenes])
        for j, (sc, secs) in enumerate(zip(sec.scenes, parts), 1):
            detail = sc.query or sc.url or sc.text or ""
            flag = "  <-- short" if secs < MIN_RECOMMENDED_SCENE_SECONDS else ""
            lines.append(f"     {j}. {sc.kind.value:<13} ~{secs:4.1f}s  {detail[:60]}{flag}")
    kinds = {sc.kind for s in plan.sections for sc in s.scenes}
    env = []
    if kinds & {VisualKind.PEXELS_IMAGE, VisualKind.PEXELS_VIDEO}:
        env.append("PEXELS_API_KEY")
    lines += ["", "Env needed: " + (", ".join(env) if env else "none")]
    return "\n".join(lines)
