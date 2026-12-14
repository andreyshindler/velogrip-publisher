"""Render the HyperFrames project to MP4 with headless Chrome."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Callable

from .config import Settings
from .media import PipelineError, run

log = logging.getLogger(__name__)


def _env() -> dict:
    env = dict(os.environ)
    env.setdefault("HYPERFRAMES_NO_TELEMETRY", "1")
    env.setdefault("HYPERFRAMES_NO_UPDATE_CHECK", "1")
    env.setdefault("HYPERFRAMES_SKIP_SKILLS", "1")
    return env


def lint(project: Path, settings: Settings) -> list[dict]:
    """HyperFrames' own checks. Returns the error findings; warnings are only logged."""
    try:
        proc = subprocess.run([settings.hyperframes_bin, "lint", str(project), "--json"], cwd=project, env=_env(),
                              capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        report = json.loads(proc.stdout[proc.stdout.find("{"):])
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        log.warning("hyperframes lint did not run: %s", exc)
        return []
    findings = report.get("findings", [])
    for f in findings:
        log.log(logging.WARNING if f.get("severity") == "error" else logging.DEBUG,
                "lint %s %s: %s", f.get("severity"), f.get("code"), f.get("message"))
    return [f for f in findings if f.get("severity") == "error"]


def render(project: Path, out: Path, settings: Settings, progress: Callable[[float], None] | None = None) -> Path:
    cmd = [settings.hyperframes_bin, "render", project, "-o", out, "-q", settings.render_quality,
           "--fps", "30", "--no-browser-gpu",   # not --quiet: it also hides the @hf-progress lines
           "--video-frame-format", "png"]       # footage frames lossless (the default JPEG softens them)
    if settings.render_workers != "auto":
        cmd += ["-w", settings.render_workers]
    run(cmd, cwd=project, timeout=60 * 60, env=_env(), on_line=lambda line: _render_line(line, progress))
    if not out.exists() or out.stat().st_size == 0:
        raise PipelineError("hyperframes render produced no file")
    return out


def render_overlay(project: Path, frames: Path, settings: Settings,
                   progress: Callable[[float], None] | None = None) -> Path:
    """The graphics only, as transparent PNG frames (frame_000001.png, ...) for media.composite."""
    if frames.exists():
        shutil.rmtree(frames)
    cmd = [settings.hyperframes_bin, "render", project, "-o", frames, "--format", "png-sequence",
           "--fps", "30", "--no-browser-gpu"]
    if settings.render_workers != "auto":
        cmd += ["-w", settings.render_workers]
    run(cmd, cwd=project, timeout=60 * 60, env=_env(), on_line=lambda line: _render_line(line, progress))
    if not frames.is_dir() or not any(frames.glob("*.png")):
        raise PipelineError("hyperframes render produced no frames")
    return frames


def _render_line(line: str, progress: Callable[[float], None] | None) -> bool:
    """`@hf-progress {"pct": 42, ...}` lines carry the progress; the drawn bar lines are noise."""
    text = line.strip()
    if text.startswith("@hf-progress"):
        try:
            pct = float(json.loads(text[len("@hf-progress"):]).get("pct", 0))
        except (ValueError, AttributeError):
            return True
        if progress is not None:
            progress(max(0.0, min(1.0, pct / 100)))
        return True
    return text.startswith(("█", "░"))
