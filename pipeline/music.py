"""Music under the reel: the owner's own track or one from the library, ducked under speech.

The library is a folder of audio files (MUSIC_DIR/library); the file name is the track's name, so it says
the mood ("אנרגטי - רוק", "רגוע"). The editor picks one by name when the owner asks for music.

The track is prepared with FFmpeg before rendering: looped or cut to the reel's length, loudness-normalised,
lowered while someone speaks (from the transcript's word times, so wind noise does not duck it) and faded
in and out. HyperFrames then plays it as is.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from .media import run

AUDIO_EXTENSIONS = (".mp3", ".m4a", ".aac", ".wav", ".ogg", ".oga", ".opus", ".flac")
UPLOADED = "uploaded"            # the plan's name for the track the owner sent for this reel
LOUDEST = "loudest"              # music_start: the strongest part of the track
DUCK = 0.4                       # music level under speech, relative to its level between sentences (-8 dB)
RAMP = 0.35                      # seconds to go down before speech and back up after it
JOIN_GAP = 1.2                   # pauses shorter than this stay ducked (no pumping between words)
LOUDNESS = -12                   # LUFS the track is normalised to before its volume is applied (×0.5 → about -18)


@dataclass
class Track:
    name: str
    path: Path


def library(music_dir: Path) -> list[Track]:
    folder = music_dir / "library"
    if not folder.is_dir():
        return []
    return sorted((Track(p.stem, p) for p in folder.iterdir()
                   if p.is_file() and p.suffix.lower() in AUDIO_EXTENSIONS), key=lambda t: t.name)


def find(music_dir: Path, name: str) -> Track | None:
    wanted = name.strip().casefold()
    return next((t for t in library(music_dir) if t.name.casefold() == wanted), None)


def safe_name(name: str) -> str:
    """A track name that is also a safe file name."""
    name = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", " ", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:60]


def speech_spans(times: Sequence[tuple[float, float]], join_gap: float = JOIN_GAP) -> list[tuple[float, float]]:
    """Word times (reel time) → stretches of speech, short pauses included."""
    spans: list[tuple[float, float]] = []
    for start, end in sorted(times):
        if spans and start - spans[-1][1] < join_gap:
            spans[-1] = (spans[-1][0], max(spans[-1][1], end))
        else:
            spans.append((start, end))
    return spans


def volume_expression(level: float, spans: Sequence[tuple[float, float]], duck: float = DUCK,
                      ramp: float = RAMP) -> str:
    """An FFmpeg volume expression: `level` between sentences, level*duck while speaking, smooth ramps."""
    if not spans:
        return f"{level:.3f}"
    terms = [f"min(clip((t-{s - ramp:.3f})/{ramp},0,1),clip(({e + ramp:.3f}-t)/{ramp},0,1))" for s, e in spans]
    ducked = terms[0]
    for term in terms[1:]:
        ducked = f"max({ducked},{term})"
    return f"{level:.3f}*(1-{1 - duck:.3f}*{ducked})"


STEP = 0.5                       # resolution of the loudness scan, seconds


def track_seconds(src: Path) -> float:
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", src], timeout=60)
    try:
        return float(out.stdout.strip())
    except ValueError:
        return 0.0


def loudness_levels(src: Path, step: float = STEP) -> list[float]:
    """RMS level (dB) of every `step` seconds of the track; -inf for silence."""
    rate = 8000
    out = run(["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-i", src, "-vn", "-ac", "1", "-af",
               f"aresample={rate},asetnsamples=n={int(rate * step)}:p=0,astats=metadata=1:reset=1,"
               "ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-",
               "-f", "null", "-"], timeout=5 * 60)
    levels = []
    for line in out.stdout.splitlines():
        if "RMS_level=" in line:
            try:
                levels.append(float(line.split("=", 1)[1]))
            except ValueError:
                levels.append(float("-inf"))
    return levels


def loudest_start(levels: Sequence[float], duration: float, step: float = STEP) -> float:
    """Start (s) of the `duration`-long window with the most energy: usually the chorus or the drop."""
    n = max(1, round(duration / step))
    if len(levels) <= n:
        return 0.0
    power = [0.0 if v == float("-inf") else 10 ** (v / 10) for v in levels]
    window = sum(power[:n])
    best, best_i = window, 0
    for i in range(1, len(power) - n + 1):
        window += power[i + n - 1] - power[i - 1]
        if window > best * 1.0001:          # ties → the earlier start
            best, best_i = window, i
    return best_i * step


def resolve_start(src: Path, start: float | str | None, duration: float) -> float:
    """The plan's music_start → seconds into the track (0 when it would start past the end)."""
    if start in (None, 0, 0.0):
        return 0.0
    if start == LOUDEST:
        return loudest_start(loudness_levels(src), duration)
    length = track_seconds(src)
    start = float(start)
    if length and start >= length - 1:
        return max(0.0, length - duration) if length > duration else 0.0
    return start


MAX_PREVIEWS = 8                 # pieces of the song sent to listen to, besides the strongest one


@dataclass
class Preview:
    start: float
    end: float
    path: Path
    loudest: bool = False


def preview_starts(length: float, duration: float, loudest: float,
                   pieces: int = MAX_PREVIEWS) -> list[tuple[float, bool]]:
    """Where the listening pieces start: the strongest part first, then the song in even steps
    (reel-long, or longer for a long song, rounded to 5 s), skipping steps right next to the strongest."""
    if length <= duration + 1:
        return [(0.0, False)]
    step = math.ceil(max(duration, length / pieces) / 5) * 5
    starts = [i * step for i in range(pieces) if i * step < length - min(duration, step) / 2]
    near = min(5.0, duration / 2)
    return [(float(loudest), True)] + [(float(s), False) for s in starts if abs(s - loudest) >= near]


def previews(src: Path, folder: Path, duration: float) -> list[Preview]:
    """Short MP3s of the song, each as long as the reel, to choose a part by ear."""
    folder.mkdir(parents=True, exist_ok=True)
    length = track_seconds(src)
    loud = round(loudest_start(loudness_levels(src), duration)) if length > duration + 1 else 0
    items = []
    for i, (start, is_loud) in enumerate(preview_starts(length, duration, loud)):
        end = min(length, start + duration) if length else start + duration
        out = folder / f"preview_{i}.mp3"
        run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-ss", f"{start:.2f}", "-t", f"{end - start:.2f}", "-i", src,
             "-vn", "-sn", "-af", f"afade=t=in:d=0.2,afade=t=out:st={max(0.0, end - start - 0.5):.2f}:d=0.5",
             "-ac", "2", "-c:a", "libmp3lame", "-b:a", "128k", out], timeout=120)
        items.append(Preview(start, end, out, is_loud))
    return items


def prepare_track(src: Path, out: Path, *, duration: float, level: float,
                  speech: Sequence[tuple[float, float]], start: float = 0.0, fade_in: float = 0.4) -> Path:
    """The music bed for the reel, exactly `duration` long, from `start` s into the track (looping
    from the top when it runs out), as AAC in out (.m4a). fade_in: short when it starts on a beat."""
    fade_out = min(1.5, duration / 3)
    expr = volume_expression(level, speech)
    af = (f"aresample=48000,loudnorm=I={LOUDNESS}:TP=-1.5:LRA=11,aresample=48000,"
          f"atrim={start:.3f}:{start + duration:.3f},asetpts=PTS-STARTPTS,"
          f"volume='{expr}':eval=frame,"
          f"afade=t=in:st=0:d={fade_in:.3f},afade=t=out:st={max(0.0, duration - fade_out):.3f}:d={fade_out:.3f}")
    run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-stream_loop", "-1", "-i", src, "-vn", "-sn",
         "-af", af, "-t", f"{duration:.3f}", "-ac", "2", "-c:a", "aac", "-b:a", "192k", out], timeout=10 * 60)
    return out
