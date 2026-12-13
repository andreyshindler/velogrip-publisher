"""Look at someone else's reel to learn its style: frame sheets, cut rhythm and what is said.

The owner sends the bot a reference (link or file) with "סגנון"; the bot sends back the sheets and a short
report, which the owner passes on to whoever tunes the template. Nothing here is published or kept: the job
folder is deleted when the bot has sent the results.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import config, download, media, transcribe
from .media import LABEL_FONT, MediaInfo, PipelineError, run

Progress = Callable[..., None]

MAX_SECONDS = 3 * 60
COLUMNS, ROWS = 6, 5               # 30 frames per sheet
CELL_WIDTH = 300
SCENE_THRESHOLD = 0.3              # ffmpeg scene score above which a frame starts a new shot
MIN_SHOT = 0.25                    # cuts closer than this are one cut (flashes, fast pans)
_PTS = re.compile(r"pts_time:\s*([0-9.]+)")


@dataclass
class Reference:
    info: MediaInfo
    interval: float                     # seconds between frames on the sheets
    sheets: list[Path]
    cuts: list[float]                   # seconds where a new shot starts
    words: list[transcribe.Word] = field(default_factory=list)

    @property
    def shots(self) -> int:
        return len(self.cuts) + 1

    @property
    def average_shot(self) -> float:
        return self.info.duration / self.shots

    def transcript(self) -> str:
        return transcribe.as_timed_text(self.words) if self.words else ""


def _noop(_stage: str, _fraction: float | None = None) -> None:
    pass


def analyze(job_dir: Path, source: str, settings: config.Settings, progress: Progress = _noop) -> Reference:
    progress("download")
    src = download.fetch(source, job_dir, lambda f: progress("download", f))
    info = media.probe(src)
    if info.duration > MAX_SECONDS:
        raise PipelineError(f"the video is {info.duration / 60:.1f} minutes long; a reference can be "
                            f"at most {MAX_SECONDS // 60} minutes")
    words: list[transcribe.Word] = []
    if info.has_audio:
        progress("transcribe")
        wav = job_dir / "audio.wav"
        media.extract_audio(src, wav)
        # any language: a reference is often English; the Hebrew hint is only used for Hebrew
        words = transcribe.transcribe(wav, settings, "auto", lambda f: progress("transcribe", f))
        wav.unlink(missing_ok=True)
    progress("frames")
    cuts = scene_cuts(src)
    interval = sheet_interval(info.duration)
    sheets = frame_sheets(src, job_dir, info, interval)
    return Reference(info=info, interval=interval, sheets=sheets, cuts=cuts, words=words)


def sheet_interval(duration: float) -> float:
    """Every half second for a reel; slower for longer videos, so it stays within 4 sheets."""
    per_sheet = COLUMNS * ROWS
    return max(0.5, math.ceil(duration / (4 * per_sheet) * 2) / 2)


def frame_sheets(src: Path, out_dir: Path, info: MediaInfo, interval: float) -> list[Path]:
    """Sheets of COLUMNS x ROWS frames with their time, in order."""
    height = max(120, min(640, round(CELL_WIDTH * info.height / max(1, info.width) / 2) * 2))
    label = (f"drawtext=fontfile={LABEL_FONT}:text='%{{pts\\:hms}}':x=6:y=6:fontsize=22:"
             "fontcolor=white:box=1:boxcolor=black@0.65:boxborderw=5")
    frames = max(1, math.ceil(info.duration / interval))
    rows = min(ROWS, math.ceil(frames / COLUMNS))       # a short clip: no empty rows
    vf = (f"fps=1/{interval},scale={CELL_WIDTH}:{height}:force_original_aspect_ratio=decrease,"
          f"pad={CELL_WIDTH}:{height}:(ow-iw)/2:(oh-ih)/2:color=0x202020,{label},"
          f"tile={COLUMNS}x{rows}:padding=4:margin=4:color=0x000000")
    for old in out_dir.glob("sheet_*.jpg"):
        old.unlink()
    run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", src, "-vf", vf, "-q:v", "3",
         "-start_number", "1", out_dir / "sheet_%02d.jpg"], timeout=10 * 60)
    sheets = sorted(out_dir.glob("sheet_*.jpg"))
    if not sheets:
        raise PipelineError("could not make the frame sheets")
    return sheets


def scene_cuts(src: Path) -> list[float]:
    """Times where the picture changes to a new shot (ffmpeg scene detection on a small copy)."""
    times: list[float] = []

    def on_line(line: str) -> bool:
        if "showinfo" not in line:
            return False
        m = _PTS.search(line)
        if m:
            times.append(float(m.group(1)))
        return True

    run(["ffmpeg", "-nostdin", "-hide_banner", "-i", src, "-an", "-vf",
         f"scale=320:-2,select='gt(scene,{SCENE_THRESHOLD})',showinfo", "-f", "null", "-"],
        timeout=10 * 60, on_line=on_line)
    return merge_cuts(times)


def merge_cuts(times: list[float]) -> list[float]:
    cuts: list[float] = []
    for t in sorted(times):
        if t < MIN_SHOT:
            continue
        if cuts and t - cuts[-1] < MIN_SHOT:
            continue
        cuts.append(round(t, 2))
    return cuts
