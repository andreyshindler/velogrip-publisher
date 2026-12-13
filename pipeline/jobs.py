"""Per-job working folders under jobs/<id>/, always removed when the job is over."""

from __future__ import annotations

import json
import secrets
import shutil
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


class Job:
    """A working folder for one reel. Files inside it:

    source.mp4       downloaded / uploaded footage
    meta.json        ffprobe summary of the source
    audio.wav        16 kHz mono for whisper
    transcript.json  word-level transcript
    contact.jpg      frame grid the editor looks at
    plan.json        the current edit plan
    edit.mp4         cut + framed 1080x1920 footage
    hf/              HyperFrames project (index.html + assets)
    draft.mp4        the finished reel
    """

    def __init__(self, path: Path):
        self.path = path
        self.id = path.name

    @classmethod
    def create(cls, jobs_dir: Path, job_id: str | None = None) -> "Job":
        jobs_dir.mkdir(parents=True, exist_ok=True)
        job_id = job_id or time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(3)
        path = jobs_dir / job_id
        path.mkdir()
        return cls(path)

    @classmethod
    def open(cls, jobs_dir: Path, job_id: str) -> "Job":
        path = jobs_dir / job_id
        if not path.is_dir() or "/" in job_id or job_id.startswith("."):
            raise FileNotFoundError(f"no job {job_id!r}")
        return cls(path)

    def file(self, name: str) -> Path:
        return self.path / name

    def read_json(self, name: str) -> Any:
        return json.loads(self.file(name).read_text(encoding="utf-8"))

    def write_json(self, name: str, data: Any) -> Path:
        target = self.file(name)
        target.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return target

    def cleanup(self) -> None:
        shutil.rmtree(self.path, ignore_errors=True)


@contextmanager
def temporary_job(jobs_dir: Path, keep: bool = False) -> Iterator[Job]:
    """A job folder that is deleted on exit, also when the pipeline fails."""
    job = Job.create(jobs_dir)
    try:
        yield job
    finally:
        if not keep:
            job.cleanup()


def sweep_stale(jobs_dir: Path, max_age_hours: float) -> list[str]:
    """Delete job folders older than max_age_hours (drafts nobody approved, crashed runs)."""
    removed: list[str] = []
    if not jobs_dir.is_dir():
        return removed
    cutoff = time.time() - max_age_hours * 3600
    for entry in jobs_dir.iterdir():
        if entry.is_dir() and entry.stat().st_mtime < cutoff:
            shutil.rmtree(entry, ignore_errors=True)
            removed.append(entry.name)
    return removed
