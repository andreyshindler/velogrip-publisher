"""The edit plan: what to keep, how to frame it, what text goes on screen. Validated before use."""

from __future__ import annotations

import math
import re

from dataclasses import asdict, dataclass, field, replace
from typing import Any

from .transcribe import Word

MIN_REEL = 3.0        # Instagram rejects reels shorter than 3 s
MIN_SEGMENT = 0.6
TEASER_MAX = 2.5      # seconds of silent action that may open the reel before the story
OUTRO_SECONDS = 1.8   # the sign-off card: the last frame held, no sound
MAX_FREEZE = 2.0
NEAR = 1.5            # seconds: how far outside its shot a moment of action may be and still belong to it
# "sent": as filmed (sorted by source time, only the teaser first); "editor": the editor's order;
# "manual": the owner's order from the storyboard
ORDERS = ("sent", "editor", "manual")
HASHTAGS = 5          # Instagram takes no more on a post (December 2025)
HOOK_LENGTH = 60
BADGES = ("cross", "check")


class PlanError(ValueError):
    pass


@dataclass
class Segment:
    start: float
    end: float
    focus: float | None = None     # this shot's crop position (0 left … 1 right); None = the plan's crop_focus
    transition: str = "cut"        # how the shot starts: cut | zoom (punch-in) | flash (white) | fade (from black)
    teaser: bool = False           # the silent action shot that opens the reel
    speed: float = 1.0             # 0.5 = slow motion (silent)
    freeze: float = 0.0            # seconds the last frame is held
    picture: float | None = None   # B-roll: this shot's sound, with the picture from that source time
    badge: str = ""                # "cross" (the mistake) | "check" (the right way)
    card: str = ""                 # a short takeaway on screen
    arrow: list[float] | None = None   # [x, y] fractions of the source picture to point at
    stabilize: bool = False        # take the camera shake out (crops a little)
    action: float | None = None    # when the action hits (a landing), in the time of the picture that is shown

    @property
    def seen(self) -> float:
        """The source time of the first picture."""
        return self.start if self.picture is None else self.picture

    @property
    def hit(self) -> float | None:
        """When the action hits, in reel seconds from the start of the shot; None when the shot does not show it."""
        return self.aim if self.aim is not None and 0 <= self.aim <= self.length / self.speed else None

    @property
    def aim(self) -> float | None:
        """The same, also when the moment is just outside the shot, which can then show its footage a bit later."""
        at = None if self.action is None else self.action - self.seen
        return None if at is None or not -NEAR <= at <= self.length + NEAR else at / self.speed

    @property
    def length(self) -> float:
        """Seconds of footage."""
        return self.end - self.start

    @property
    def mute(self) -> bool:
        return self.teaser or self.speed != 1.0

    @property
    def reel_length(self) -> float:
        """Seconds on screen."""
        return self.length / self.speed + self.freeze

    @property
    def plain(self) -> bool:
        """Nothing but a cut of the footage: may be joined with a neighbour."""
        return not (self.teaser or self.speed != 1.0 or self.freeze or self.picture is not None
                    or self.badge or self.card or self.arrow or self.stabilize)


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
    hooks: list[str] = field(default_factory=list)   # titles the owner can choose from; the chosen one is `hook`
    captions: bool = True
    caption_position: str = "bottom"     # bottom | center
    caption_lines: list[CaptionLine] | None = None   # corrected text; None → use transcript words
    original_volume: float = 1.0
    music: str = ""                      # "" | "uploaded" (the owner's track) | a library track name
    music_volume: float = 0.5            # music level between sentences; lowered automatically under speech
    music_start: float | str | None = None   # where in the track to start: seconds, "loudest", or None (default)
    beat_sync: bool = True               # with music: cuts without speech move to the song's beats (beats.py)
    drop_effect: str = "flash"           # how the shot starts where the song drops: flash | zoom | none
    fitted: dict | None = None           # the music these shots were fitted to, and how (run.cuts_on_beat)
    song_idea: dict | None = None        # no music yet: what would fit, {"mood", "search", "track"} (song_idea())
    hand_timed: bool = False             # the owner set the shots' times: cuts move only to the nearest beat
    ig_caption: str = ""
    hashtags: list[str] = field(default_factory=list)
    summary: str = ""
    order: str = "sent"
    outro: bool = False
    cuts: list[float] = field(default_factory=list)   # several clips: where one ends and the next begins

    # ---- timeline -------------------------------------------------------------------------
    @property
    def duration(self) -> float:
        return sum(s.reel_length for s in self.segments) + (OUTRO_SECONDS if self.outro else 0.0)

    def timeline(self) -> list[tuple[Segment, float, float]]:
        """Each segment with its start and end in reel time."""
        out, offset = [], 0.0
        for s in self.segments:
            out.append((s, offset, offset + s.reel_length))
            offset += s.reel_length
        return out

    def to_output(self, t: float) -> float | None:
        """Source time → reel time where that moment is heard, or None if it was cut (or is silent)."""
        for s, offset, _ in self.timeline():
            if not s.mute and s.start <= t <= s.end:
                return offset + (t - s.start)
        return None

    def map_span(self, start: float, end: float) -> list[tuple[float, float]]:
        """A source-time span → the reel-time pieces of it that are heard."""
        out: list[tuple[float, float]] = []
        for s, offset, _ in self.timeline():
            if s.mute:
                continue
            lo, hi = max(start, s.start), min(end, s.end)
            if hi - lo > 0.05:
                out.append((offset + lo - s.start, offset + hi - s.start))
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


def titles(hook: str, options: Any) -> list[str]:
    """The titles to choose from, the chosen one among them; nothing to choose → []."""
    found: list[str] = []
    for text in options if isinstance(options, list) else []:
        text = " ".join(text.split())[:HOOK_LENGTH] if isinstance(text, str) else ""
        if text and text not in found:
            found.append(text)
    if hook and hook not in found:
        found.insert(0, hook)
    return found[:4] if len(found) > 1 else []


def song_idea(value: Any) -> dict | None:
    """What music would fit: the mood for the owner (Hebrew), words to search for (English), a library track."""
    if not isinstance(value, dict):
        return None
    mood = " ".join(str(value.get("mood") or "").split())[:120]
    search = " ".join(re.findall(r"[A-Za-z]+", str(value.get("search") or ""))[:3]).lower()[:40]
    if not mood and not search:
        return None
    return {"mood": mood, "search": search, "track": str(value.get("track") or "").strip()[:80]}


def _at_cut(t: float, cuts: list[float]) -> bool:
    return any(abs(t - c) <= 0.05 for c in cuts)


def _split(s: Segment, cuts: list[float]) -> list[Segment]:
    """A shot never spans two clips, so that each can be moved or removed on its own."""
    points = [c for c in cuts if s.start < c < s.end]
    if not points or s.teaser:
        return [s]
    edges = [s.start, *points, s.end]
    spans = [(a, b) for a, b in zip(edges, edges[1:]) if b - a >= 0.3]      # drop a sliver of the next clip
    return [replace(s, start=round(a, 3), end=round(b, 3),
                    transition=s.transition if i == 0 else "cut", card=s.card if i == 0 else "",
                    freeze=s.freeze if i == len(spans) - 1 else 0.0, arrow=s.arrow if i == len(spans) - 1 else None,
                    picture=None if s.picture is None else round(s.picture + a - s.start, 3))
            for i, (a, b) in enumerate(spans)]


def _in_order(segs: list[Segment], cuts: list[float]) -> list[Segment]:
    """The given order (the editor's or the owner's, not the clock). A segment that overlaps one already
    taken keeps only its longest free part; back-to-back plain pieces of the same shot are joined.
    The teaser may show a moment that comes again later."""
    taken: list[Segment] = []
    for s in segs:
        if not s.teaser:
            free = [(s.start, s.end)]
            for t in taken:
                if t.teaser:
                    continue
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
            s = replace(s, start=lo, end=hi)
        prev = taken[-1] if taken else None
        if (prev and prev.plain and s.plain and abs(prev.end - s.start) <= 0.05 and prev.focus == s.focus
                and s.transition == "cut" and not _at_cut(s.start, cuts)):
            prev.end = s.end
            prev.action = s.action if prev.action is None else prev.action
        else:
            taken.append(s)
    return taken


def _as_filmed(segs: list[Segment], cuts: list[float]) -> list[Segment]:
    """Source order. Plain segments that overlap or touch are joined; one with an effect stays itself and
    gives up what an earlier one already shows. The teaser opens the reel."""
    teaser = [s for s in segs if s.teaser][:1]
    rest = sorted((s for s in segs if not s.teaser), key=lambda s: s.start)
    merged: list[Segment] = []
    for s in rest:
        prev = merged[-1] if merged else None
        if (prev and prev.plain and s.plain and prev.focus == s.focus and not _at_cut(s.start, cuts)
                and (s.start < prev.end or (s.start <= prev.end + 0.05 and s.transition == "cut"))):
            prev.end = max(prev.end, s.end)
            prev.action = s.action if prev.action is None else prev.action
            continue
        if prev and s.start < prev.end:
            if s.end - prev.end < MIN_SEGMENT:
                continue
            s = replace(s, start=prev.end)
        merged.append(s)
    return teaser + merged


def _segment(item: Any, source_duration: float) -> Segment | None:
    try:
        start, end = float(item["start"]), float(item["end"])
    except (KeyError, TypeError, ValueError):
        raise PlanError(f"bad segment: {item!r}")
    start, end = max(0.0, start), min(source_duration, end)
    teaser = bool(item.get("teaser"))
    if teaser:
        end = min(end, start + TEASER_MAX)
    if end - start < MIN_SEGMENT:
        return None
    focus = item.get("focus")
    focus = None if focus is None else _num(focus, 0.5, 0.0, 1.0)
    transition = item.get("transition")
    transition = transition if transition in ("zoom", "flash", "fade") else "cut"
    speed = 0.5 if _num(item.get("speed"), 1.0, 0.0, 1.0) < 0.9 else 1.0
    picture = item.get("picture")
    if picture is not None:
        picture = _num(picture, -1.0, -1.0, source_duration)
        length = end - start
        picture = None if picture < 0 or source_duration < length else round(min(picture, source_duration - length), 3)
    arrow = item.get("arrow")
    if isinstance(arrow, dict):
        arrow = [arrow.get("x"), arrow.get("y")]
    if isinstance(arrow, list) and len(arrow) == 2 and all(isinstance(v, (int, float)) for v in arrow):
        arrow = [_num(arrow[0], 0.5, 0.0, 1.0), _num(arrow[1], 0.5, 0.0, 1.0)]
    else:
        arrow = None
    badge = item.get("badge") if item.get("badge") in BADGES else ""
    action = item.get("action")
    if isinstance(action, bool) or not isinstance(action, (int, float)) or not 0 <= action <= source_duration:
        action = None
    return Segment(round(start, 3), round(end, 3), focus, transition, teaser, speed,
                   round(_num(item.get("freeze"), 0.0, 0.0, MAX_FREEZE), 2), picture, badge,
                   str(item.get("card") or "").strip()[:40], arrow,
                   item.get("stabilize") is True and arrow is None,      # an arrow needs the picture where it was
                   None if action is None else round(action, 3))


def from_dict(data: dict, *, source_duration: float, max_seconds: float, keep_order: bool = False) -> EditPlan:
    """Build and sanitise a plan (from the LLM or from plan.json). Raises PlanError if unusable.
    The plan's `order` decides how segments are arranged; a plan without one follows keep_order
    (True: as given; False: source order)."""
    if not isinstance(data, dict):
        raise PlanError("plan must be a JSON object")
    raw = data.get("segments") or []
    if not isinstance(raw, list) or not raw:
        raise PlanError("plan has no segments")
    order = data.get("order") if data.get("order") in ORDERS else ("editor" if keep_order else "sent")
    outro = bool(data.get("outro"))

    segs = [s for s in (_segment(item, source_duration) for item in raw) if s]
    if not segs:
        raise PlanError("all segments are outside the video or too short")
    for extra in [s for s in segs if s.teaser][1:]:     # one teaser; the others are ordinary shots
        extra.teaser = False

    cuts = sorted(_num(c, 0.0, 0.0, source_duration) for c in data.get("cuts") or [])
    cuts = [c for c in cuts if 0 < c < source_duration]
    segs = [part for s in segs for part in _split(s, cuts)]
    merged = _as_filmed(segs, cuts) if order == "sent" else _in_order(segs, cuts)

    limit = max_seconds - (OUTRO_SECONDS if outro else 0.0)
    total, trimmed = 0.0, []                # enforce the max length by trimming the tail
    for s in merged:
        room = limit - total
        if room < MIN_SEGMENT:
            break
        if s.reel_length > room:
            length = (room - s.freeze) * s.speed
            if length < MIN_SEGMENT:
                break
            s = replace(s, end=round(s.start + length, 3))
        trimmed.append(s)
        total += s.reel_length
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

    hook = " ".join(str(data.get("hook") or "").split())[:HOOK_LENGTH]

    return EditPlan(
        segments=trimmed,
        framing=framing,
        crop_focus=_num(data.get("crop_focus"), 0.5, 0.0, 1.0),
        hook=hook,
        hook_seconds=_num(data.get("hook_seconds"), 2.5, 1.0, 5.0),
        hooks=titles(hook, data.get("hooks")),
        captions=bool(data.get("captions", True)),
        caption_position=position,
        caption_lines=lines,
        original_volume=_num(data.get("original_volume"), 1.0, 0.0, 2.0),
        music=str(data.get("music") or "").strip()[:80],
        music_volume=_num(data.get("music_volume"), 0.5, 0.0, 1.5),
        music_start=music_start(data.get("music_start")),
        beat_sync=data.get("beat_sync") is not False,
        drop_effect=data.get("drop_effect") if data.get("drop_effect") in ("zoom", "none") else "flash",
        fitted=data["fitted"] if isinstance(data.get("fitted"), dict) else None,
        song_idea=song_idea(data.get("song_idea")),
        hand_timed=data.get("hand_timed") is True,
        ig_caption=str(data.get("ig_caption") or "").strip()[:2000],
        hashtags=[str(h).strip() for h in hashtags if str(h).strip()][:HASHTAGS],
        summary=str(data.get("summary") or "").strip(),
        order=order,
        outro=outro,
        cuts=cuts,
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
