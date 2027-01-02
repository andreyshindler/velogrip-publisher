"""Room in the server's memory before a heavy step.

The VPS runs other services too (about 6 of its 8 GB). A heavy step started without enough free memory
does not fail: the whole server swaps itself to a standstill. So every heavy step first waits for room."""

from __future__ import annotations

import logging
import os
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Callable, Iterator

from . import stop
from .media import MemoryShort

log = logging.getLogger(__name__)

# MB a step takes at its peak, measured in the image (2 CPUs; 4K60 HEVC clip, 1080x1920 reel)
SPEECH = 1100       # whisper large-v3-turbo
LANGUAGE = 300      # whisper base: which language each sentence is in
EDITOR = 500        # Claude Code (an estimate)
CUT = 500           # ffmpeg
LISTEN = 500        # the beat model (listen.py)
RENDER = 500        # headless Chrome, then ffmpeg
MARGIN = 400        # stays free for everything else on the server
SETTLE = 20.0       # seconds until a step that just started has taken its memory

MEMINFO = Path("/proc/meminfo")
POLL = 3.0
# called with True when a step starts waiting for memory and with False when it goes on (the bot shows it)
on_wait: ContextVar[Callable[[bool], None] | None] = ContextVar("on_wait", default=None)

_lock = threading.Lock()
_started: dict[object, tuple[float, int]] = {}      # steps running now: (since, MB)


def available() -> int | None:
    """MB that can be used without swapping, for the whole server (also from inside a container)."""
    try:
        for line in MEMINFO.read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def max_wait() -> float:
    try:
        return 60 * float(os.environ.get("MEMORY_WAIT_MINUTES") or 15)
    except ValueError:
        return 15 * 60.0


def _take(need: int) -> tuple[object | None, int]:
    """Start a step if there is room. Steps that only just started have not used their memory yet: count it."""
    with _lock:
        free = available()
        if free is None:                       # not Linux, or no /proc: nothing to go by
            free = 1 << 30
        free -= sum(mb for since, mb in _started.values() if time.monotonic() - since < SETTLE)
        if free < need + MARGIN:
            return None, free
        key = object()
        _started[key] = (time.monotonic(), need)
        return key, free


@contextmanager
def room(need: int, step: str) -> Iterator[None]:
    """Run a step that takes `need` MB once that much is free; MemoryShort when it does not free up in time."""
    key, free = _take(need)
    if key is None:
        report, began = on_wait.get(), time.monotonic()
        log.warning("%s waits for memory: %d MB free, needs %d", step, free, need + MARGIN)
        if report is not None:
            report(True)
        try:
            while key is None:
                if time.monotonic() - began >= max_wait():
                    raise MemoryShort(f"not enough memory for {step}: {free} MB free, needs {need + MARGIN}")
                time.sleep(POLL)
                stop.check()
                key, free = _take(need)
        finally:
            if report is not None:
                report(False)
        log.info("%s goes on after %.0f s", step, time.monotonic() - began)
    try:
        yield
    finally:
        with _lock:
            _started.pop(key, None)
