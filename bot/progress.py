"""The status message while a reel is being made: current step, an overall bar with a percentage, elapsed
time and an estimate of the time left.

The pipeline thread calls Tracker.update(stage[, fraction]); the bot re-draws the message from Tracker.text()
when the step changes and every PROGRESS_EVERY seconds. To look live rather than jumpy:
- a step whose tool reports nothing (the AI plan, the frame sheets) moves by time, against how long that
  step took on earlier jobs (`Timings`, kept in RUN_DIR/progress.json);
- the steps are weighted by those learned times, so the overall rate hardly changes from step to step;
- the shown percentage glides towards the real one (a jump of 15% takes a few redraws, never goes back);
- the time left counts down between estimates instead of jumping with every new one.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from pathlib import Path
from typing import Callable

from . import texts

log = logging.getLogger(__name__)

NEW = ("download", "transcribe", "frames", "plan", "cut", "render")
REVISE = ("plan", "cut", "render")
PLAN_NEW = ("download", "transcribe", "frames", "plan")   # up to the storyboard
PLAN = ("plan",)
RENDER = ("cut", "render")                                # after the storyboard was approved
STYLE = ("download", "transcribe", "frames", "pattern")   # analysing a reference reel

# Seconds each step takes on a small CPU-only VPS, until real jobs have been timed.
DEFAULT_SECONDS = {"download": 15.0, "transcribe": 100.0, "frames": 15.0, "plan": 60.0, "cut": 45.0,
                   "render": 170.0, "pattern": 45.0}
REPORTED = ("download", "transcribe", "cut", "render")   # steps whose tool reports its own percentage
LEARN = 0.35          # weight of the newest job in the learned step times
GLIDE = 1.5           # seconds for the shown percentage to cover ~63% of the gap to the real one

BAR_CELLS = 20
CLOCKS = "🕐🕑🕒🕓🕔🕕🕖🕗🕘🕙🕚🕛"


def bar(fraction: float) -> str:
    filled = round(max(0.0, min(1.0, fraction)) * BAR_CELLS)
    return "▰" * filled + "▱" * (BAR_CELLS - filled)


def clock(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 60}:{seconds % 60:02d}"


def by_time(elapsed: float, expected: float) -> float:
    """How far a step that reports nothing probably is: in step with time up to 90% of its usual length,
    then ever slower towards 99% when it runs late."""
    x = elapsed / max(expected, 1.0)
    if x <= 1.0:
        return 0.9 * x
    return 0.9 + 0.09 * (1 - math.exp(-2 * (x - 1)))


class Timings:
    """How long each step took on earlier jobs (a moving average), kept in a small JSON file."""

    def __init__(self, path: Path | None = None):
        self.path = path if path is not None else Path(os.environ.get("RUN_DIR", "/app/run")) / "progress.json"

    def load(self) -> dict[str, float]:
        seconds = dict(DEFAULT_SECONDS)
        try:
            saved = json.loads(self.path.read_text())
            seconds.update({k: float(v) for k, v in saved.items() if k in seconds and float(v) > 0})
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        return seconds

    def learn(self, durations: dict[str, float]) -> None:
        if not durations:
            return
        seconds = self.load()
        for stage, took in durations.items():
            if stage in seconds and took > 0:
                seconds[stage] = round((1 - LEARN) * seconds[stage] + LEARN * took, 1)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(seconds))
            tmp.replace(self.path)
        except OSError as exc:
            log.debug("step times not saved: %s", exc)


class Tracker:
    def __init__(self, stages: tuple[str, ...] = NEW, now: Callable[[], float] = time.monotonic,
                 expected: dict[str, float] | None = None):
        self.stages = stages
        self.now = now
        self.expected = dict(DEFAULT_SECONDS)
        self.expected.update(expected or {})
        self.started = now()
        self.stage: str | None = None
        self.stage_started = self.started
        self.fraction: float | None = None   # what the step's tool reported
        self.took: dict[str, float] = {}     # finished steps → seconds
        self.best = 0.0                      # the real overall share never goes backwards
        self.shown = 0.0                     # what the message shows: glides towards `best`
        self.shown_at: float | None = None
        self.left: float | None = None       # the time-left estimate on the last redraw
        self.left_at: float | None = None
        self.ticks = 0
        self.waiting_since: float | None = None   # the pipeline waits for free memory
        self.lock = threading.Lock()

    def update(self, stage: str, fraction: float | None = None) -> bool:
        """Returns True when a new step started (worth an immediate redraw)."""
        if stage not in self.stages:
            return False
        with self.lock:
            new_step = stage != self.stage
            if new_step:
                t = self.now()
                if self.stage is not None:
                    self.took[self.stage] = self.took.get(self.stage, 0.0) + t - self.stage_started
                self.stage, self.stage_started = stage, t
                self.fraction = None
            if fraction is not None:
                self.fraction = max(0.0, min(1.0, fraction))
            return new_step

    def waiting(self, on: bool) -> None:
        """The pipeline started / stopped waiting for memory: the wait does not count as the step's own time."""
        with self.lock:
            if on:
                self.waiting_since = self.now()
            elif self.waiting_since is not None:
                self.stage_started += self.now() - self.waiting_since
                self.waiting_since = None

    def durations(self) -> dict[str, float]:
        """Seconds per finished step, the current one counted up to now (call when the job is done)."""
        with self.lock:
            took = dict(self.took)
            if self.stage is not None:
                took[self.stage] = took.get(self.stage, 0.0) + self.now() - self.stage_started
            return took

    def _step_fraction(self) -> float:
        if self.fraction is not None:
            return self.fraction
        return by_time(self.now() - self.stage_started, self.expected[self.stage])

    def overall(self) -> float:
        """The real share of the whole job that is done (0..0.99; 100% only when the draft is sent)."""
        with self.lock:
            if self.stage is None:
                return 0.0
            total = sum(self.expected[s] for s in self.stages)
            index = self.stages.index(self.stage)
            done = sum(self.expected[s] for s in self.stages[:index])
            done += self.expected[self.stage] * self._step_fraction()
            self.best = max(self.best, min(0.99, done / total))
            return self.best

    def _glide(self, target: float) -> float:
        t = self.now()
        if self.shown_at is None:
            self.shown = target
        else:
            step = 1 - math.exp(-(t - self.shown_at) / GLIDE)
            self.shown += (target - self.shown) * step
            if target - self.shown < 0.005:
                self.shown = target
        self.shown_at = t
        return self.shown

    def remaining(self) -> float | None:
        """Seconds left: the rest of this step at its own pace when its tool reports, else its usual
        length, plus the usual length of the steps still to come."""
        with self.lock:
            if self.stage is None:
                return None
            t = self.now()
            in_step = t - self.stage_started
            expected = self.expected[self.stage]
            f = self.fraction
            if f is not None and f >= 0.05 and in_step >= 3:
                rest = in_step * (1 - f) / f
            elif f is not None:
                rest = expected * (1 - f)
            else:
                rest = max(expected - in_step, expected * 0.1)
            index = self.stages.index(self.stage)
            rest += sum(self.expected[s] for s in self.stages[index + 1:])
            # count down between redraws; a new estimate moves it only part of the way
            if self.left is not None and self.left_at is not None:
                counted = max(0.0, self.left - (t - self.left_at))
                rest = 0.6 * counted + 0.4 * rest
            self.left, self.left_at = rest, t
            return rest

    def text(self) -> str:
        target = self.overall()
        left = self.remaining()
        with self.lock:
            overall = self._glide(target)
            stage, fraction, waiting = self.stage, self.fraction, self.waiting_since is not None
            self.ticks += 1
            face = CLOCKS[self.ticks % len(CLOCKS)]
        if stage is None:
            return texts.QUEUED_FIRST
        title = texts.WAITING_MEMORY if waiting else texts.STAGES[stage]
        if not waiting and fraction is not None and stage in REPORTED:
            title += f" {round(fraction * 100)}%"
        step = texts.PROGRESS_STEP.format(face=face, n=self.stages.index(stage) + 1, total=len(self.stages),
                                          elapsed=clock(self.now() - self.started))
        if not waiting and left is not None and self.now() - self.started >= 5:
            step += texts.PROGRESS_LEFT.format(left=clock(5 * math.ceil(left / 5)))
        return f"{title}\n{bar(overall)} {math.floor(overall * 100)}%\n{step}"
