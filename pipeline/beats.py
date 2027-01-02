"""Cuts on the beat of the music: where the beats and bars of a track are, and moving a plan's cuts onto them.

`hear` is what a reel uses: a small model (listen.py) hears the beats and which of them open a bar, and the
loudness tells where the song drops. `snap` then makes the shots as long as one unit of the song (a bar, two
bars, half a bar) where the footage allows it, with the cuts on the strong beats. A shot with a moment of action
(a landing) shows its footage a little earlier or later, so that the moment falls on a strong beat inside it.

`find` is the spare way when the model cannot run: beats only, no bars. No audio library: ffmpeg splits the
track into four frequency bands, and a beat is a moment where a band suddenly gets louder, at a steady distance
from the others.
"""

from __future__ import annotations

import array
import json
import logging
import math
import statistics
import sys
import tempfile
from bisect import bisect_left
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Sequence

from . import memory
from .media import MemoryShort, PipelineError, run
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


# ------------------------------------------------------------------------------- beats, bars and the drop
LISTEN = 15.0             # seconds heard at a time: whole ones, so a little longer reel hears the same beats
EVEN = 0.6                # share of the beats that must come at the song's own distance
BAR_SURE = 0.25           # how much surer the model must be of the strong beats than of the others
CHANGE = 1.5              # a bar may start elsewhere from here on (a cut in the song): what that costs
DROP_ALL, DROP_BASS = 4.0, 7.0   # dB the music (or its bass) must jump, two bars against the two before
DROP_FROM, DROP_LEFT = 2.5, 1.5  # no drop this close to the start and to the end of the reel


@dataclass
class Music:
    """A piece of a track, in seconds from where the reel starts in it."""
    beats: list[float] = field(default_factory=list)
    bars: list[float] = field(default_factory=list)      # the strong beats; [] when none stand out
    drop: float | None = None

    @property
    def bar(self) -> float:
        """Seconds a bar lasts (0 without bars)."""
        return statistics.median(b - a for a, b in zip(self.bars, self.bars[1:])) if len(self.bars) > 2 else 0.0

    def moved(self, by: float) -> "Music":
        return Music([round(t + by, 3) for t in self.beats], [round(t + by, 3) for t in self.bars],
                     None if self.drop is None else round(self.drop + by, 3))


def _steady(heard: Sequence[Sequence[float]]) -> list[tuple[float, float]]:
    """(beat, how sure a bar starts there), with single missed beats filled in; [] without a steady rhythm."""
    if len(heard) < 8:
        return []
    usual = statistics.median(b[0] - a[0] for a, b in zip(heard, heard[1:]))
    out: list[tuple[float, float]] = []
    even = 0
    for (a, sure), (b, _) in zip(heard, heard[1:]):
        out.append((a, sure))
        gap = (b - a) / usual
        even += abs(gap - 1) < 0.12
        whole = round(gap)
        if 2 <= whole <= 4 and abs(gap - whole) < 0.25:
            out += [(a + (b - a) * k / whole, 0.0) for k in range(1, whole)]
    out.append((heard[-1][0], heard[-1][1]))
    return out if even / (len(heard) - 1) >= EVEN else []


def _bars(beats: Sequence[tuple[float, float]]) -> list[float]:
    """The beats that open a bar: every fourth (or third), from where the model is surest of them."""
    best: tuple[float, list[float]] = (0.0, [])
    for size, bonus in ((4, 0.08), (3, 0.0)):
        score, way = [0.0] * size, []
        for i, (_, sure) in enumerate(beats):
            top = max(range(size), key=score.__getitem__)
            way.append([k if score[k] >= score[top] - CHANGE else top for k in range(size)])
            score = [score[w] - (CHANGE if w != k else 0) for k, w in enumerate(way[-1])]
            score[i % size] += sure
        k = max(range(size), key=score.__getitem__)
        opens = []
        for i in range(len(beats) - 1, -1, -1):
            if i % size == k:
                opens.append(i)
            k = way[i][k]
        chosen = set(opens)
        rest = [sure for i, (_, sure) in enumerate(beats) if i not in chosen]
        if len(chosen) > 2 and rest:
            clear = statistics.fmean(beats[i][1] for i in chosen) - statistics.fmean(rest)
            if clear >= BAR_SURE and clear + bonus > best[0]:
                best = (clear + bonus, [beats[i][0] for i in sorted(chosen)])
    return best[1]


def _drop(bars: Sequence[float], levels: Sequence[Sequence[float]], lo: float, hi: float) -> float | None:
    """The bar between lo and hi where the music comes in hardest, when that is a real jump."""
    def loud(a: float, b: float, which: int) -> float:
        part = levels[max(0, round(a * 10)):max(0, round(b * 10))]
        return 10 * math.log10(statistics.fmean(10 ** (v[which] / 10) for v in part)) if part else -90.0

    best, found = 0.0, None
    for i in range(2, len(bars) - 2):
        if not lo <= bars[i] <= hi:
            continue
        before, after = (bars[i - 2], bars[i]), (bars[i], bars[i + 2])
        whole, bass = (loud(*after, n) - loud(*before, n) for n in (0, 1))
        each = min(loud(bars[k], bars[k + 1], 0) for k in (i, i + 1)) - loud(*before, 0)    # not one loud hit
        jump = max(whole / DROP_ALL, bass / DROP_BASS if whole > 1 else 0.0)
        if jump >= 1 and each > 1 and jump > best:
            best, found = jump, bars[i]
    return found


def _listen(src: Path, start: float, seconds: float) -> dict:
    with tempfile.TemporaryDirectory() as folder, memory.room(memory.LISTEN, "listening to the music"):
        sound = Path(folder) / "music.raw"
        run(["ffmpeg", "-nostdin", "-v", "error", "-stream_loop", "-1", "-i", src, "-vn", "-sn", "-af",
             f"aresample=48000,atrim={start:.3f}:{start + seconds:.3f},asetpts=PTS-STARTPTS,aresample=22050",
             "-t", f"{seconds:.3f}", "-ac", "1", "-c:a", "pcm_f32le", "-f", "f32le", sound], timeout=5 * 60)
        out = run([sys.executable, "-m", "pipeline.listen", sound], cwd=Path(__file__).resolve().parent.parent,
                  timeout=3 * 60).stdout
    return json.loads(out)


def hear(src: Path, start: float, seconds: float) -> Music:
    """What `seconds` of the track from `start` sound like; the song starts over when it runs out."""
    early = min(start, 2 * LISTEN / 10)                    # also what comes just before: for the first bar
    begin = start - early
    length = LISTEN * math.ceil((early + seconds + 8) / LISTEN)
    try:
        heard = _listen(src, begin, length)
    except (PipelineError, ValueError) as exc:             # also no memory: the simple way needs little
        log.warning("the beat model did not run, beats only: %s", exc)
        return Music(beats=find(src, start, seconds + MAX_SHIFT)) if seconds >= MIN_MUSIC else Music()
    beats = _steady(heard["beats"])
    if not beats:                                          # the model is unsure: the simple way, with its bars
        near = lambda t: max((sure for b, sure in heard["beats"] if abs(b - t) < 0.07), default=0.0)
        beats = [(t, near(t)) for t in find(src, begin, length)]
    bars = _bars(beats)
    drop = _drop(bars, heard["levels"], early + DROP_FROM, early + seconds - DROP_LEFT)
    music = Music([t for t, _ in beats], bars, drop).moved(-early)
    if not beats:
        log.info("music: no steady beat")
    else:
        pace = 60 / statistics.median(b - a for a, b in zip(music.beats, music.beats[1:]))
        log.info("music: %.0f beats a minute, %s, %s", pace, f"a bar every {music.bar:.2f} s" if bars else "no clear bars",
                 "no drop" if music.drop is None else f"drop at {music.drop:.1f} s")
    return music


def first_bar(music: Music, start: float) -> float:
    """How much later (or earlier) in the track the reel should start, to open on a strong beat."""
    far = music.bar * (0.55 if start else 1)               # from the top of the song there is only later
    return min((t for t in music.bars if -start <= t and abs(t) <= far), key=abs, default=0.0)


# ------------------------------------------------------------------------------- moving the cuts
MAX_SHIFT = 0.5           # seconds a cut may move
ON_BEAT = 0.02            # closer than this is on the beat (a frame is 0.033)
QUIET = 0.25              # no word may be this close to footage that is added or taken away
SLOW, BETWEEN = 0.7, 0.15 # beats further apart: halfway counts too, as if it were this much further away
SHORTEST = 0.8            # seconds: no unit shorter than this
LONGER = 1.25             # adding footage nobody chose counts more than leaving some out
OFF_GRID, WEAK = 0.75, 1.5 # of a unit: what a strong beat off the grid and any other beat cost
KEEP = 0.6                # a shot keeps at least this share of its length
LEAD, TAIL = 0.4, 0.3      # seconds of a shot before and after its action, at least
MIDDLE, PLAIN, MISSED = 0.5, 0.8, 1.5  # of a unit: an action in the middle of a bar, on another beat, on none
LONGEST = 4.5             # a shot is not made longer than this to have a strong beat inside it
EXTRA = 0.15              # of the reel: how much longer such shots may make it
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


def _with_action(plan: EditPlan, n: int, length: float, at: float, words: Sequence[Word],
                 source_duration: float) -> Segment | None:
    """Shot n `length` reel seconds long with its action `at` seconds after its start, or None when the footage
    does not reach that far, other shots show it, or someone speaks there (a voice over other pictures may)."""
    s = plan.segments[n]
    footage = (length - s.freeze) * s.speed
    if footage < max(MIN_SEGMENT, KEEP * s.length) or (s.teaser and footage > TEASER_MAX):
        return None
    if not LEAD <= at <= length - s.freeze - TAIL:
        return None
    first = round(s.action - at * s.speed, 3)
    if s.picture is not None:
        edges = [0.0, *plan.cuts, source_duration]
        lo = max(c for c in edges if c <= s.picture + 0.05)
        hi = min(c for c in edges if c >= s.picture + s.length - 0.05)
        fits = abs(footage - s.length) <= ON_BEAT and lo <= first and first + s.length <= hi
        return replace(s, picture=first) if fits else None
    last = round(first + footage, 3)
    lo, hi = _room(plan, n, source_duration)
    if first < lo or last > hi or not (s.mute or _quiet(words, min(first, s.start), max(last, s.end))):
        return None
    return replace(s, start=first, end=last)


def _unit(plan: EditPlan, music: Music) -> float:
    """How long a shot should be: half a bar, one, two or four, whichever is nearest to the planned shots."""
    shots = [s.reel_length for s in plan.segments[:len(plan.segments) - (0 if plan.outro else 1)]]
    usual = statistics.median(shots)
    even = round(music.bar / statistics.median(b - a for a, b in zip(music.beats, music.beats[1:]))) % 2 == 0
    units = [music.bar * k for k in ((0.5,) if even else ()) + (1, 2, 4)]
    return min([u for u in units if u >= SHORTEST] or units[-1:], key=lambda u: abs(math.log(u / usual)))


def _grid(music: Music, unit: float) -> list[float]:
    """The moments a cut belongs on: strong beats a unit apart, counted from the one that opens the reel."""
    bars = [t for t in music.bars if t > -0.1]
    if unit < 0.75 * music.bar:                          # and the beat in the middle of each bar
        middle = [min(music.beats, key=lambda t: abs(t - (a + b) / 2)) for a, b in zip(bars, bars[1:])]
        return sorted({*bars, *middle})
    return bars[::max(1, round(unit / music.bar))]


def snap(plan: EditPlan, music: Music, words: Sequence[Word], *, source_duration: float,
         max_seconds: float) -> tuple[int, int, int]:
    """Move the plan's cuts to the music, one after the other, by making the shot before each cut a little
    longer or shorter. Speech is never touched. → (cuts on a beat, cuts in the reel, cuts on a strong beat).

    With bars, a cut goes to the song's own grid (see _unit) up to half a unit away; another strong beat, and
    after it any other beat, only when that keeps the reel nearer to its planned length. Without bars, or when
    the owner timed the shots, a cut goes to the nearest beat, at most half a second away.

    The action of a shot goes to a strong beat inside the shot, which may become a bar longer for it (EXTRA); else
    to the middle of the bar or another beat. The picture moves under the music then, the cuts stay."""
    cuts = len(plan.segments) - (0 if plan.outro else 1)        # the sign-off card starts with a cut too
    planned = [end for _, _, end in plan.timeline()]
    halves = {round((a + b) / 2, 3) for a, b in zip(music.beats, music.beats[1:]) if b - a > SLOW}
    worth = {b: BETWEEN for b in halves} | {b: 0.0 for b in music.beats}      # beat → what choosing it costs
    reach = dict.fromkeys(worth, MAX_SHIFT)
    unit = 0.0
    if music.bar and cuts and not plan.hand_timed:
        unit = _unit(plan, music)
        worth = {b: cost + WEAK * unit for b, cost in worth.items()}
        for cost, times in ((OFF_GRID * unit, _grid(music, music.bar / 2)), (0.0, _grid(music, unit)),
                            (-unit / 4, [music.drop] if music.drop is not None else [])):
            worth.update(dict.fromkeys(times, cost))
            reach.update(dict.fromkeys(times, max(MAX_SHIFT, unit / 2 + 0.01)))
    beats = sorted(worth)
    on = opens = 0
    at = 0.0
    spare = EXTRA * plan.duration
    grid = _grid(music, unit) if unit else []
    middles = set(_grid(music, music.bar / 2)) if unit else set()

    def wishes(cut: float, n: int) -> list[float]:
        """Where this cut may go, best first: near the planned time, so small moves do not add up."""
        near = beats[bisect_left(beats, cut - max(reach.values(), default=0)):]
        near = [b for b in near[:40] if abs(b - cut) <= reach[b]]
        def cost(b: float) -> float:
            off = abs(b - planned[n]) * (LONGER if b > planned[n] else 1)
            return (off * off / unit if unit else off) + worth[b]      # a little off is fine, a lot is not
        return [(cost(b), b) for b in sorted(near, key=cost)]

    def aim(shot: Segment) -> float | None:
        return shot.hit if plan.hand_timed else shot.aim

    def spots(shot: Segment, to: float) -> list[tuple[float, float]]:
        """Where the action of a shot from `at` to `to` may hit: (what it costs, the beat)."""
        found = []
        for b in music.beats:
            if at + LEAD <= b <= to - shot.freeze - TAIL:
                far = abs(b - at - aim(shot))
                kind = 0.0 if b in music.bars else MIDDLE if b in middles else PLAIN
                if unit:
                    found.append((kind * unit + 0.1 * far - (0.25 * unit if b == music.drop else 0), b))
                elif far <= MAX_SHIFT:
                    found.append((far - (BETWEEN if b in music.bars else 0), b))
        return found

    for n in range(len(plan.segments)):
        shot = plan.segments[n]
        cut = at + shot.reel_length
        last = n >= cuts                                     # the reel ends there: no cut to move
        ends = [(by / 2, cut - by) for by in (0.0, 0.25, 0.5)] if last else wishes(cut, n)   # it may end earlier
        if aim(shot) is not None:
            longer = 0.0
            if unit and not last:                            # room for a strong beat inside the shot
                inside = next((b for b in music.bars if b >= at + LEAD), None)
                end = next((b for b in grid if inside is not None and b >= inside + TAIL + shot.freeze), None)
                if end is not None and 0.1 < end - cut <= spare and end - at <= LONGEST:
                    longer = end - cut
                    planned[n:] = [t + longer for t in planned[n:]]
                    ends = wishes(end, n)
            tries = sorted((cost + extra, to, b) for cost, to in ends for extra, b in spots(shot, to)
                           if to <= cut or plan.duration + to - cut <= max_seconds)
            best = next((c for c, *_ in tries), 0.0) + (MISSED * unit if unit else MAX_SHIFT)
            for cost, to, b in tries:
                new = _with_action(plan, n, to - at, b - at, words, source_duration) if cost <= best else None
                if new:
                    plan.segments[n] = new
                    if not last:
                        on += 1
                        opens += any(abs(to - t) < 0.001 for t in music.bars)
                    break
            else:
                new = None
            gained = plan.segments[n].reel_length - shot.reel_length
            if longer and gained < longer - 0.1:             # it did not work out: back to the planned times
                planned[n:] = [t - longer for t in planned[n:]]
            spare -= max(0.0, gained) if longer else 0.0
            if new:
                at += new.reel_length
                continue
        for _, to in [] if last else wishes(cut, n):
            by = to - cut
            if by > 0 and plan.duration + by > max_seconds:
                continue
            new = plan.segments[n] if abs(by) <= ON_BEAT else _moved(plan, n, by, words, source_duration)
            if new:
                plan.segments[n] = new
                on += 1
                opens += any(abs(to - b) < 0.001 for b in music.bars)
                break
        at += plan.segments[n].reel_length
    return on, cuts, opens


def actions_on(plan: EditPlan, music: Music) -> tuple[int, int]:
    """(moments of action on a beat, of them on a strong one)."""
    times = [start + shot.hit for shot, start, _ in plan.timeline() if shot.hit is not None]
    near = lambda beats: sum(any(abs(t - b) <= ON_BEAT for b in beats) for t in times)
    return near(music.beats), near(music.bars)


def mark_drop(plan: EditPlan, drop: float | None) -> bool:
    """The shot that starts where the song drops starts with the plan's effect for it, when it has none."""
    if drop is None or plan.drop_effect not in ("flash", "zoom"):
        return False
    for shot, start, _ in plan.timeline()[1:]:
        if abs(start - drop) <= 0.05 and shot.transition == "cut":
            shot.transition = plan.drop_effect
            return True
    return False
