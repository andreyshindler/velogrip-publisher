"""Render the HyperFrames project to MP4 with headless Chrome."""

from __future__ import annotations

import json
import logging
import os
import subprocess
from pathlib import Path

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


def render(project: Path, out: Path, settings: Settings) -> Path:
    cmd = [settings.hyperframes_bin, "render", project, "-o", out, "-q", settings.render_quality,
           "--fps", "30", "--no-browser-gpu", "--quiet"]
    if settings.render_workers != "auto":
        cmd += ["-w", settings.render_workers]
    run(cmd, cwd=project, timeout=60 * 60, env=_env())
    if not out.exists() or out.stat().st_size == 0:
        raise PipelineError("hyperframes render produced no file")
    return out
