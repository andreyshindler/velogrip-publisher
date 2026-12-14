"""The edit plan: what to keep, how to frame it, what text goes on screen. Validated before use."""

from __future__ import annotations

import math

from dataclasses import asdict, dataclass, field
from typing import Any

from .transcribe import Word

MIN_REEL = 3.0        # Instagram rejects reels shorter than 3 s
MIN_SEGMENT = 0.6


class PlanError(ValueError):
    pass


@dataclass
class Segment:
    start: float
    end: float
    focus: float | None = None     # this shot's crop position (0 left … 1 right); None = the plan's crop_focus
    transition: str = "cut"        # how the shot starts: cut | zoom (punch-in) | flash (white) | fade (from black)

    @property
    def length(self) -> float:
        return self.end - self.start


@dataclass
class CaptionLine:
    start: float   # source time
    end: float
    text: str


@dataclass
class EditPlan:
    segments: list[Segment]
    framing: str = "crop"                # crop | fit
    crop_focus: float = 0.5              # 0 = left edge, 1 = right edge (landscape → portrait crop)
    hook: str = ""                       # big title over the first seconds
    hook_seconds: float = 2.5
    captions: bool = True
    caption_position: str = "bottom"     # bottom | center
    caption_lines: list[CaptionLine] | None = None   # corrected text; None → use transcript words
    original_volume: float = 1.0
    music: str = ""                      # "" | "uploaded" (the owner's track) | a library track name
    music_volume: float = 0.5            # music level between sentences; lowered automatically under speech
    music_start: float | str | None = None   # where in the track to start: seconds, "loudest", or None (default)
    ig_caption: str = ""
    hashtags: list[str] = field(default_factory=list)
    summary: str = ""

    # ---- timeline -------------------------------------------------------------------------
    @property
    def duration(self) -> float:
        return sum(s.length for s in self.segments)

    def to_output(self, t: float) -> float | None:
        """Source time → reel time, or None if that moment was cut."""
        offset = 0.0
        for s in self.segments:
            if s.start <= t <= s.end:
                return offset + (t - s.start)
            offset += s.length
        return None

    def map_span(self, start: float, end: float) -> list[tuple[float, float]]:
        """A source-time span → the reel-time pieces of it that survived the cut."""
        out: list[tuple[float, float]] = []
        offset = 0.0
        for s in self.segments:
            lo, hi = max(start, s.start), min(end, s.end)
            if hi - lo > 0.05:
                out.append((offset + lo - s.start, offset + hi - s.start))
            offset += s.length
        return out

    def full_caption(self) -> str:
        tags = " ".join(t if t.startswith("#") else f"#{t}" for t in self.hashtags)
        return f"{self.ig_caption.strip()}\n\n{tags}".strip()

    def to_dict(self) -> dict:
        return asdict(self)


def _num(value: Any, default: float, lo: float, hi: float) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return min(hi, max(lo, v))


LOUDEST = "loudest"                   # = music.LOUDEST (plan.py does not import music)


def music_start(value: Any) -> float | str | None:
    """A plan's music start: seconds into the track (0–1 h), "loudest" (the strongest part), or None."""
    if value == LOUDEST:
        return LOUDEST
    if value is None or isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return round(min(3600.0, max(0.0, v)), 2) if math.isfinite(v) else None


def _in_order(segs: list[Segment]) -> list[Segment]:
    """The editor's order (several clips: the story, not the clock). A segment that overlaps one
    already taken keeps only its longest free part; back-to-back pieces of the same shot are joined."""
    taken: list[Segment] = []
    for s in segs:
        free = [(s.start, s.end)]
        for t in taken:
            nxt = []
            for lo, hi in free:
                if hi <= t.start or lo >= t.end:
                    nxt.append((lo, hi))
                else:
                    nxt += [p for p in ((lo, t.start), (t.end, hi)) if p[1] - p[0] >= MIN_SEGMENT]
            free = nxt
        if not free:
            continue
        lo, hi = max(free, key=lambda p: p[1] - p[0])
        s = Segment(lo, hi, s.focus, s.transition)
        if taken and abs(taken[-1].end - s.start) <= 0.05 and taken[-1].focus == s.focus and s.transition == "cut":
            taken[-1].end = s.end
        else:
            taken.append(s)
    return taken


def from_dict(data: dict, *, source_duration: float, max_seconds: float, keep_order: bool = False) -> EditPlan:
    """Build and sanitise a plan (from the LLM or from plan.json). Raises PlanError if unusable.
    keep_order: segments stay in the given order (several clips); otherwise sorted and merged."""
    if not isinstance(data, dict):
        raise PlanError("plan must be a JSON object")
    raw = data.get("segments") or []
    if not isinstance(raw, list) or not raw:
        raise PlanError("plan has no segments")

    segs: list[Segment] = []
    for item in raw:
        try:
            start, end = float(item["start"]), float(item["end"])
        except (KeyError, TypeError, ValueError):
            raise PlanError(f"bad segment: {item!r}")
        start, end = max(0.0, start), min(source_duration, end)
        focus = item.get("focus") if isinstance(item, dict) else None
        focus = None if focus is None else _num(focus, 0.5, 0.0, 1.0)
        transition = item.get("transition") if isinstance(item, dict) else None
        transition = transition if transition in ("zoom", "flash", "fade") else "cut"
        if end - start >= MIN_SEGMENT:
            segs.append(Segment(round(start, 3), round(end, 3), focus, transition))
    if not segs:
        raise PlanError("all segments are outside the video or too short")

    if keep_order:
        merged = _in_order(segs)
    else:
        segs.sort(key=lambda s: s.start)    # keep chronological order, merge overlaps
        merged = [segs[0]]
        for s in segs[1:]:
            if s.start < merged[-1].end or (s.start <= merged[-1].end + 0.05 and s.transition == "cut"):
                merged[-1].end = max(merged[-1].end, s.end)
            else:
                merged.append(s)

    total, trimmed = 0.0, []                # enforce the max length by trimming the tail
    for s in merged:
        room = max_seconds - total
        if room < MIN_SEGMENT:
            break
        if s.length > room:
            s = Segment(s.start, round(s.start + room, 3), s.focus, s.transition)
        trimmed.append(s)
        total += s.length
    if total < MIN_REEL:
        raise PlanError(f"reel would be {total:.1f}s; Instagram needs at least {MIN_REEL:.0f}s")

    lines = None
    if isinstance(data.get("caption_lines"), list):
        lines = []
        for item in data["caption_lines"]:
            try:
                text = str(item["text"]).strip()
                start, end = float(item["start"]), float(item["end"])
            except (KeyError, TypeError, ValueError):
                continue
            if text and end > start:
                lines.append(CaptionLine(round(start, 3), round(end, 3), text))

    hashtags = data.get("hashtags") or []
    if isinstance(hashtags, str):
        hashtags = hashtags.split()
    framing = data.get("framing") if data.get("framing") in ("crop", "fit") else "crop"
    position = data.get("caption_position") if data.get("caption_position") in ("bottom", "center") else "bottom"

    return EditPlan(
        segments=trimmed,
        framing=framing,
        crop_focus=_num(data.get("crop_focus"), 0.5, 0.0, 1.0),
        hook=str(data.get("hook") or "").strip()[:60],
        hook_seconds=_num(data.get("hook_seconds"), 2.5, 1.0, 5.0),
        captions=bool(data.get("captions", True)),
        caption_position=position,
        caption_lines=lines,
        original_volume=_num(data.get("original_volume"), 1.0, 0.0, 2.0),
        music=str(data.get("music") or "").strip()[:80],
        music_volume=_num(data.get("music_volume"), 0.5, 0.0, 1.5),
        music_start=music_start(data.get("music_start")),
        ig_caption=str(data.get("ig_caption") or "").strip()[:2000],
        hashtags=[str(h).strip() for h in hashtags if str(h).strip()][:15],
        summary=str(data.get("summary") or "").strip(),
    )


def fallback_plan(source_duration: float, words: list[Word], target: float, *,
                  orientation: str = "portrait") -> EditPlan:
    """No LLM: one continuous window of `target` seconds, placed where the most speech is."""
    target = max(MIN_REEL, min(target, source_duration))
    start = 0.0
    if words and source_duration > target:
        best, step = -1.0, 0.5
        t = 0.0
        while t + target <= source_duration + 1e-6:
            score = sum(min(w.end, t + target) - max(w.start, t) for w in words if w.end > t and w.start < t + target)
            if score > best:
                best, start = score, t
            t += step
    return EditPlan(
        segments=[Segment(round(start, 3), round(min(source_duration, start + target), 3))],
        framing="crop" if orientation == "portrait" else "fit",
        summary="Automatic cut (no AI editor)",
    )


def fallback_clips(ranges: list[tuple[float, float]], words: list[Word], target: float) -> EditPlan:
    """No LLM, several clips: an equal share of the reel from each clip, where it has the most speech."""
    share = max(MIN_SEGMENT, target / len(ranges))
    segs = []
    for lo, hi in ranges:
        inner = [Word(w.start - lo, w.end - lo, w.text) for w in words if lo <= w.start < hi]
        one = fallback_plan(hi - lo, inner, min(share, hi - lo)) if hi - lo >= MIN_SEGMENT else None
        if one:
            seg = one.segments[0]
            segs.append(Segment(round(seg.start + lo, 3), round(seg.end + lo, 3)))
    return EditPlan(segments=segs, framing="crop", summary="Automatic cut (no AI editor): a piece of every clip")
