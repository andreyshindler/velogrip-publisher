"""Music under the reel: the owner's own track or one from the library, ducked under speech.

The library is a folder of audio files (MUSIC_DIR/library); the file name is the track's name, so it says
the mood ("אנרגטי - רוק", "רגוע"). The editor picks one by name when the owner asks for music.

The track is prepared with FFmpeg before rendering: looped or cut to the reel's length, loudness-normalised,
lowered while someone speaks (from the transcript's word times, so wind noise does not duck it) and faded
in and out. HyperFrames then plays it as is.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from .media import run

AUDIO_EXTENSIONS = (".mp3", ".m4a", ".aac", ".wav", ".ogg", ".oga", ".opus", ".flac")
UPLOADED = "uploaded"            # the plan's name for the track the owner sent for this reel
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


def prepare_track(src: Path, out: Path, *, duration: float, level: float,
                  speech: Sequence[tuple[float, float]]) -> Path:
    """The music bed for the reel, exactly `duration` long, as AAC in out (.m4a)."""
    fade_out = min(1.5, duration / 3)
    expr = volume_expression(level, speech)
    af = (f"aresample=48000,loudnorm=I={LOUDNESS}:TP=-1.5:LRA=11,aresample=48000,"
          f"atrim=0:{duration:.3f},asetpts=PTS-STARTPTS,"
          f"volume='{expr}':eval=frame,"
          f"afade=t=in:st=0:d=0.4,afade=t=out:st={max(0.0, duration - fade_out):.3f}:d={fade_out:.3f}")
    run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-stream_loop", "-1", "-i", src, "-vn", "-sn",
         "-af", af, "-t", f"{duration:.3f}", "-ac", "2", "-c:a", "aac", "-b:a", "192k", out], timeout=10 * 60)
    return out
