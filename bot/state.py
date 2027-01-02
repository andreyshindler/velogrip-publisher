"""What the bot knows about each job, saved as jobs/<id>/state.json so it survives restarts."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

QUEUED, WORKING, DRAFT, SCHEDULED, PUBLISHING, FAILED = "queued", "working", "draft", "scheduled", "publishing", "failed"
CHOOSING, REVIEW = "choosing", "review"   # waiting for the pattern choice / for the shots to be approved


@dataclass
class JobState:
    job_id: str
    chat_id: int
    status: str = QUEUED
    instruction: str = ""
    caption: str = ""                  # the Instagram caption the owner will publish (editable)
    draft_message_id: int | None = None
    scheduled_at: float | None = None  # unix time
    revisions: int = 0
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)
    sources: list[str] = field(default_factory=list)   # the footage, while the pattern is being chosen
    template: str = ""                 # pipeline/templates.py
    pattern: str = ""                  # template "custom": the owner's pattern as it was when chosen
    order: str = "auto"                # auto | sent | editor: may the editor move shots around?
    silent: bool | None = None         # nobody speaks in it: no transcription, no captions. None: as its pattern says
    board_message_id: int | None = None                # the storyboard waiting for approval
    cover: float | None = None         # second of the draft used as the reel's cover picture
    no_music: bool = False             # the owner wants it without a song: do not suggest one again
    took: dict[str, float] = field(default_factory=dict)   # planning steps' seconds, for "made in"

    def save(self, jobs_dir: Path) -> None:
        self.updated = time.time()
        path = jobs_dir / self.job_id / "state.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)

    @classmethod
    def load(cls, jobs_dir: Path, job_id: str) -> "JobState | None":
        if "/" in job_id or job_id.startswith("."):
            return None
        path = jobs_dir / job_id / "state.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


def all_states(jobs_dir: Path) -> list[JobState]:
    states = []
    if jobs_dir.is_dir():
        for entry in sorted(jobs_dir.iterdir()):
            if entry.is_dir() and (entry / "state.json").exists():
                st = JobState.load(jobs_dir, entry.name)
                if st:
                    states.append(st)
    return states
