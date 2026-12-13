"""The status message while a reel is being made: current step, an overall bar with a percentage, elapsed time.

The pipeline thread calls Tracker.update(stage[, fraction]); the bot re-draws the message from Tracker.text()
when the step changes and every few seconds (so the clock moves even when a tool reports no progress).
"""

from __future__ import annotations

import threading
import time
from typing import Callable

from . import texts

NEW = ("download", "transcribe", "frames", "plan", "cut", "render")
REVISE = ("plan", "cut", "render")
STYLE = ("download", "transcribe", "frames")   # analysing a reference reel

# Rough share of the total time of each step on a small CPU-only VPS (only the ratios matter).
WEIGHTS = {"download": 4, "transcribe": 26, "frames": 4, "plan": 14, "cut": 10, "render": 42}

BAR_CELLS = 10


def bar(fraction: float) -> str:
    filled = round(max(0.0, min(1.0, fraction)) * BAR_CELLS)
    return "▰" * filled + "▱" * (BAR_CELLS - filled)


def clock(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 60}:{seconds % 60:02d}"


class Tracker:
    def __init__(self, stages: tuple[str, ...] = NEW, now: Callable[[], float] = time.monotonic):
        self.stages = stages
        self.now = now
        self.started = now()
        self.stage: str | None = None
        self.fraction: float | None = None
        self.best = 0.0                     # the overall percentage never goes backwards
        self.lock = threading.Lock()

    def update(self, stage: str, fraction: float | None = None) -> bool:
        """Returns True when a new step started (worth an immediate redraw)."""
        if stage not in self.stages:
            return False
        with self.lock:
            new_step = stage != self.stage
            self.stage = stage
            if fraction is not None:
                self.fraction = max(0.0, min(1.0, fraction))
            elif new_step:
                self.fraction = None
            return new_step

    def overall(self) -> float:
        with self.lock:
            if self.stage is None:
                return 0.0
            total = sum(WEIGHTS[s] for s in self.stages)
            index = self.stages.index(self.stage)
            done = sum(WEIGHTS[s] for s in self.stages[:index])
            done += WEIGHTS[self.stage] * (self.fraction or 0.0)
            self.best = max(self.best, min(0.99, done / total))   # 100% only when the draft is sent
            return self.best

    def text(self) -> str:
        overall = self.overall()
        with self.lock:
            stage, fraction = self.stage, self.fraction
        if stage is None:
            return texts.QUEUED_FIRST
        title = texts.STAGES[stage]
        if fraction is not None and stage in ("download", "transcribe", "cut", "render"):
            title += f" {round(fraction * 100)}%"
        step = texts.PROGRESS_STEP.format(n=self.stages.index(stage) + 1, total=len(self.stages),
                                          elapsed=clock(self.now() - self.started))
        return f"{title}\n{bar(overall)} {round(overall * 100)}%\n{step}"
