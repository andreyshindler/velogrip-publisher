"""Per-job working folders under jobs/<id>/, always removed when the job is over."""

from __future__ import annotations

import json
import logging
import secrets
import shutil
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

log = logging.getLogger("pipeline.jobs")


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
        log.info("%s: job folder created", job_id)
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
        """Delete the folder with everything in it. Logged, also when something could not be deleted."""
        if not self.path.exists():
            return
        files = [p for p in self.path.rglob("*") if p.is_file()]
        size = 0
        for p in files:
            try:
                size += p.stat().st_size
            except OSError:
                pass
        shutil.rmtree(self.path, ignore_errors=True)
        if self.path.exists():
            log.warning("%s: job folder NOT fully deleted", self.id)
        else:
            log.info("%s: job folder deleted (%d files, %.0f MB)", self.id, len(files), size / 1e6)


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
            Job(entry).cleanup()
            removed.append(entry.name)
    return removed
