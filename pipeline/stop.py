"""Stopping a job the owner gave up on, in the middle of a step.

The bot sets `flag` to an event for the job it works on (the pipeline's thread inherits it, as with memory.on_wait).
Once the event is set, the tool that runs now is killed with everything it started, and no further one starts."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Iterator

CHECK = 0.3          # seconds between looks at the flag

flag: ContextVar[threading.Event | None] = ContextVar("stop", default=None)


class Stopped(BaseException):
    """Not an Exception: the pipeline goes on without a step that failed, but not without one that was stopped."""


def check() -> None:
    event = flag.get()
    if event is not None and event.is_set():
        raise Stopped()


def _children(pid: int) -> list[int]:
    """Every process under this one (headless Chrome runs in a process group of its own)."""
    parents: dict[int, list[int]] = {}
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            parent = int(stat.read_text(errors="replace").rpartition(")")[2].split()[1])
        except (OSError, ValueError, IndexError):       # it ended meanwhile
            continue
        parents.setdefault(parent, []).append(int(stat.parent.name))
    found, todo = [], [pid]
    while todo:
        below = parents.get(todo.pop(), [])
        found += below
        todo += below
    return found


def kill(proc: subprocess.Popen) -> None:
    below = _children(proc.pid)
    proc.kill()
    for pid in below:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


@contextmanager
def watching(proc: subprocess.Popen) -> Iterator[None]:
    """Kills the process when the owner stops the job."""
    event, ended = flag.get(), threading.Event()
    if event is None:
        yield
        return

    def watch() -> None:
        while not ended.wait(CHECK):
            if event.is_set():
                kill(proc)
                return
    threading.Thread(target=watch, daemon=True).start()
    try:
        yield
    finally:
        ended.set()
