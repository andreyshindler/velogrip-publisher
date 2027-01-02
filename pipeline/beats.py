"""Cuts on the beat of the music: where the beats of a track are, and moving a plan's cuts onto them.

No audio library: ffmpeg splits the track into four frequency bands, and the rest is a few sums. A beat is a
moment where a band suddenly gets louder, at a steady distance from the others. First the tempo (the distance
at which the sudden changes repeat), then the best chain of beats at about that distance.
"""

from __future__ import annotations

import array
import logging
import math
import sys
import tempfile
from bisect import bisect_left
from dataclasses import replace
from pathlib import Path
from typing import Sequence

from .media import run
from .plan import MAX_FREEZE, MIN_SEGMENT, TEASER_MAX, EditPlan, Segment
from .transcribe import Word

log = logging.getLogger(__name__)

RATE = 11025
HOP = 110                 # samples per step: about 10 ms
STEP = HOP / RATE
BANDS = ("lowpass=f=150", "highpass=f=150,lowpass=f=600", "highpass=f=600,lowpass=f=2500", "highpass=f=2500")
SLOWEST, FASTEST = 1.0, 0.3   # seconds between beats: 60–200 a minute
USUAL = 0.5                   # of two distances that fit equally well (a beat or two), the one nearer 120 a minute
CLEAR = 0.15                  # how much of the changes must repeat at the beat's distance to call it a rhythm
MIN_MUSIC = 4.0               # seconds of music needed to tell


def changes(src: Path, start: float, seconds: float) -> list[float]:
    """How much louder every 10 ms is than the one before, over four bands (looped like the music bed)."""
    split = f"asplit={len(BANDS)}" + "".join(f"[i{n}]" for n in range(len(BANDS)))
    bands = ";".join(f"[i{n}]{band},aformat=sample_fmts=s16:channel_layouts=mono[o{n}]" for n, band in enumerate(BANDS))
    joined = "".join(f"[o{n}]" for n in range(len(BANDS)))
    graph = (f"[0:a:0]aresample=48000,atrim={start:.3f}:{start + seconds:.3f},asetpts=PTS-STARTPTS,"
             f"aformat=channel_layouts=mono,aresample={RATE},{split};{bands};{joined}join=inputs={len(BANDS)}:channel_layout=quad[out]")
    with tempfile.TemporaryDirectory() as folder:
        out = Path(folder) / "bands.raw"
        run(["ffmpeg", "-nostdin", "-v", "error", "-stream_loop", "-1", "-i", src, "-filter_complex", graph,
             "-map", "[out]", "-t", f"{seconds:.3f}", "-c:a", "pcm_s16le", "-f", "s16le", out], timeout=5 * 60)
        raw = out.read_bytes()
    samples = array.array("h")
    samples.frombytes(raw[:len(raw) // 2 * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    count = len(BANDS)
    steps = len(samples) // (HOP * count)
    total = [0.0] * steps
    for band in range(count):
        own = samples[band::count]
        levels = []
        for i in range(steps):
            part = own[i * HOP:(i + 1) * HOP]
            levels.append(math.log10(1.0 + 1e-3 * math.sumprod(part, part) / HOP))
        for i in range(2, steps):                  # against two steps back: an attack takes 10–20 ms
            total[i] += max(0.0, levels[i] - levels[i - 2])
    return total


def _peaks_only(rise: Sequence[float]) -> list[float]:
    """Without the local average (loud passages would win everywhere), scaled to a spread of 1."""
    n, wide = len(rise), round(0.5 / STEP)
    sums = [0.0]
    for v in rise:
        sums.append(sums[-1] + v)
    flat = [max(0.0, v - (sums[min(n, i + wide + 1)] - sums[max(0, i - wide)])
                / (min(n, i + wide + 1) - max(0, i - wide))) for i, v in enumerate(rise)]
    spread = math.sqrt(sum(v * v for v in flat) / n) if n else 0.0
    return [v / spread for v in flat] if spread > 1e-9 else [0.0] * n


def tempo(peaks: Sequence[float]) -> tuple[float, float]:
    """(steps between beats, how clearly the changes repeat at that distance 0–1); (0, 0) when nothing does."""
    n = len(peaks)
    soft = [(peaks[max(0, i - 1)] + 2 * peaks[i] + peaks[min(n - 1, i + 1)]) / 4 for i in range(n)]
    mean = sum(soft) / n if n else 0.0
    soft = [v - mean for v in soft]
    power = sum(v * v for v in soft)
    if power <= 1e-9:
        return 0.0, 0.0
    longest = min(n - 1, 4 * round(SLOWEST / STEP) + 4)
    repeat = [math.sumprod(soft[lag:], soft[:n - lag]) / power * n / (n - lag) for lag in range(longest + 1)]

    def at(lag: float) -> float:
        i = int(lag)
        return repeat[i] + (lag - i) * (repeat[i + 1] - repeat[i]) if i + 1 <= longest else 0.0

    best, found, clear = 0.0, 0.0, 0.0
    lag = FASTEST / STEP
    while lag <= SLOWEST / STEP:
        own = [at(lag * k) for k in (1, 2, 3, 4)]
        # squared: the wish for a usual tempo may choose between a beat and two, not one beat and a half
        score = max(0.0, sum(own) / len(own)) ** 2 * math.exp(-0.5 * math.log2(lag * STEP / USUAL) ** 2)
        if score > best:
            best, found, clear = score, lag, max(own)
        lag += 0.25
    return found, clear


def chain(peaks: Sequence[float], period: float) -> list[int]:
    """The steps of the beats: the chain with the strongest changes whose distances stay near the period."""
    n = len(peaks)
    near, far = round(period / 2), round(period * 2)
    cost = [-100.0 * math.log(gap / period) ** 2 for gap in range(near, far + 1)]
    score, before = list(peaks), [-1] * n
    for i in range(near, n):
        best, where = 0.0, -1
        for k in range(min(len(cost), i - near + 1)):
            value = score[i - near - k] + cost[k]
            if value > best:
                best, where = value, i - near - k
        score[i] += best
        before[i] = where
    tail = max(0, n - round(period))
    at = max(range(tail, n), key=score.__getitem__) if n else -1
    out = []
    while at >= 0:
        out.append(at)
        at = before[at]
    return out[::-1]


def find(src: Path, start: float, seconds: float) -> list[float]:
    """The beats of `seconds` of the track from `start`, in seconds from there. [] without a clear rhythm."""
    if seconds < MIN_MUSIC:
        return []
    peaks = _peaks_only(changes(src, start, seconds))
    period, clear = tempo(peaks)
    if not period or clear < CLEAR:
        log.info("music: no clear beat (%.2f)", clear)
        return []
    found = [round(i * STEP, 3) for i in chain(peaks, period)]
    log.info("music: %.0f beats a minute (%.2f clear), %d beats", 60 / (period * STEP), clear, len(found))
    return found


# ------------------------------------------------------------------------------- moving the cuts
MAX_SHIFT = 0.5           # seconds a cut may move
ON_BEAT = 0.02            # closer than this is on the beat (a frame is 0.033)
QUIET = 0.25              # no word may be this close to footage that is added or taken away
SLOW, BETWEEN = 0.7, 0.15 # beats further apart: halfway counts too, as if it were this much further away
KEEP = 0.6                # a shot keeps at least this share of its length
APART = 0.06              # between two shots of the same footage: closer ones are joined when a plan is read


def _quiet(words: Sequence[Word], lo: float, hi: float) -> bool:
    return not any(w.end > lo - QUIET and w.start < hi + QUIET for w in words)


def _room(plan: EditPlan, n: int, source_duration: float) -> tuple[float, float]:
    """How far shot n's footage may grow both ways: to the clip's ends and to footage other shots show."""
    s = plan.segments[n]
    edges = [0.0, *plan.cuts, source_duration]
    lo = max(c for c in edges if c <= s.start + 0.05)
    hi = min(c for c in edges if c >= s.end - 0.05)
    if not s.teaser:
        for k, other in enumerate(plan.segments):
            if k != n and not other.teaser:
                if other.end <= s.start + 0.05:
                    lo = max(lo, other.end + APART)
                if other.start >= s.end - 0.05:
                    hi = min(hi, other.start - APART)
    return lo, hi


def _moved(plan: EditPlan, n: int, by: float, words: Sequence[Word], source_duration: float) -> Segment | None:
    """Shot n made `by` reel seconds longer (or shorter), or None when that would touch speech or other shots."""
    s = plan.segments[n]
    if s.freeze:                                   # the held frame gives or takes the time
        freeze = round(s.freeze + by, 3)
        return replace(s, freeze=freeze) if 0.3 <= freeze <= MAX_FREEZE else None
    footage = by * s.speed
    length = s.length + footage
    if length < max(MIN_SEGMENT, KEEP * s.length) or (s.teaser and length > TEASER_MAX):
        return None
    if s.picture is not None and by > 0:           # the other picture may end there
        return None
    lo, hi = _room(plan, n, source_duration)
    end, start = s.end + footage, s.start - footage
    if (by < 0 or end <= hi) and (s.mute or _quiet(words, min(s.end, end), max(s.end, end))):
        return replace(s, end=round(end, 3))
    if s.picture is None and (by < 0 or start >= lo) and (s.mute or _quiet(words, min(s.start, start),
                                                                          max(s.start, start))):
        return replace(s, start=round(start, 3))
    return None


def snap(plan: EditPlan, beats: Sequence[float], words: Sequence[Word], *, source_duration: float,
         max_seconds: float) -> tuple[int, int]:
    """Move the plan's cuts to the nearest beat, one after the other, by making the shot before each cut a
    little longer or shorter. Speech is never touched. → (cuts on a beat, cuts in the reel)."""
    cuts = len(plan.segments) - (0 if plan.outro else 1)        # the sign-off card starts with a cut too
    planned = [end for _, _, end in plan.timeline()]
    halves = {round((a + b) / 2, 3) for a, b in zip(beats, beats[1:]) if b - a > SLOW}
    beats = sorted([*beats, *halves])
    on, at = 0, 0.0
    for n in range(cuts):
        cut = at + plan.segments[n].reel_length
        i = bisect_left(beats, cut)
        near = sorted((b for b in beats[max(0, i - 2):i + 2] if abs(b - cut) <= MAX_SHIFT),
                      key=lambda b: abs(b - planned[n]) + (BETWEEN if b in halves else 0))
        for by in (b - cut for b in near):         # nearest to the planned time, so small moves do not add up
            if abs(by) <= ON_BEAT:
                on += 1
                break
            if by > 0 and plan.duration + by > max_seconds:
                continue
            new = _moved(plan, n, by, words, source_duration)
            if new:
                plan.segments[n] = new
                on += 1
                break
        at += plan.segments[n].reel_length
    return on, cuts
