"""The moment of action in a shot (a landing, the top of a jump), found to the frame, so it can hit the beat.

The editor sees a frame a second and can only say about when it happens. `find` looks again: a dense strip of
frames around each of those times, all in one question to Claude, which picks the frame where it happens.
What was found is kept in the job folder (actions.json): the same moment is never looked for twice."""

from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Sequence

from . import media, stop
from .config import Settings
from .media import MemoryShort, PipelineError

log = logging.getLogger(__name__)

FPS = 12                  # pictures a second in a strip: a moment is found to about 0.04 s
AROUND = 1.0              # seconds looked at on both sides of the editor's time
COLUMNS = 6
MOST = 10                 # strips in one question
SAME = 0.08               # seconds: closer than this is the moment found before
SAVED = "actions.json"

ASK = """These pictures are strips of frames from mountain-bike footage, {fps} frames a second, in reading order; \
every frame has its number. Each strip is around one action moment. Open all of them with the Read tool:
{strips}

For each strip give the number of the ONE frame where the action hits, the frame a video editor would put on \
the beat of the music:
- a jump or a drop: the landing, the first frame in which a wheel touches the ground (or the water) again. Not \
the last frame in the air, and not when the rider has already sunk into the landing. Compare neighbouring \
frames: the gap under the wheel closes, then the picture or the rider jolts.
- a bunny hop or a wheelie: the wheel coming back down. A sharp turn or a berm: the deepest lean. Anything \
else: the one frame where the movement peaks or something hits.
- null when the strip shows no such moment, it is cut off, or you cannot tell to within two or three frames. \
A wrong frame is worse than none.
"""

SCHEMA = {"type": "object", "required": ["moments"], "properties": {"moments": {"type": "array", "items": {
    "type": "object", "required": ["strip", "frame"],
    "properties": {"strip": {"type": "integer"}, "frame": {"type": ["integer", "null"]},
                   "what": {"type": "string"}}}}}}


def _saved(folder: Path) -> list[dict]:
    try:
        rows = json.loads((folder / SAVED).read_text(encoding="utf-8"))
        return [r for r in rows if r["lo"] <= r["hi"] and (r["at"] is None or r["lo"] <= r["at"] <= r["hi"])]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def known(rows: Sequence[dict], about: float) -> dict | None:
    """What was found before for this time: the moment itself, or a look that had it in the middle."""
    for r in rows:
        if r["at"] is not None and abs(r["at"] - about) <= SAME:
            return r
    return next((r for r in rows if abs(r["about"] - about) <= 0.25), None)


def find(job_dir: Path, settings: Settings, sources: Sequence[tuple[float, float, str]],
         times: Sequence[float]) -> list[float | None]:
    """About when → exactly when, for each time (source time; None: nothing there, or it cannot be told).
    sources: (where the clip starts, its length, its file). Without Claude nothing is exact."""
    from . import editor                                   # it imports much; only needed here
    rows = _saved(job_dir)
    open_ = [t for t in dict.fromkeys(times) if known(rows, t) is None][:MOST]
    if open_ and settings.editor == "claude":
        looks = []
        for n, about in enumerate(open_, 1):
            offset, length, name = next((s for s in reversed(sources) if s[0] <= about + 1e-6), sources[0])
            lo = max(offset, min(about - AROUND, offset + length - 2 * AROUND))
            hi = min(offset + length, lo + 2 * AROUND)
            looks.append({"strip": n, "about": about, "lo": round(lo, 3), "hi": round(hi, 3), "file": name,
                          "offset": offset, "image": f"action_{n}.jpg"})
        try:
            with ThreadPoolExecutor(2, initializer=stop.flag.set, initargs=(stop.flag.get(),)) as pool:
                list(pool.map(lambda k: media.strip(job_dir / k["file"], job_dir / k["image"], k["lo"] - k["offset"],
                                                    k["hi"] - k["lo"], FPS, COLUMNS), looks))
            reply, _ = editor.ask_claude(ASK.format(fps=FPS, strips="\n".join(
                f"- strip {k['strip']}: `{k['image']}`" for k in looks)), job_dir, settings, SCHEMA)
            reply = reply if isinstance(reply, dict) else editor.extract_json(reply)
            frames = {m.get("strip"): m.get("frame") for m in reply.get("moments") or [] if isinstance(m, dict)}
            for k in looks:
                frame = frames.get(k["strip"])
                at = None
                if isinstance(frame, int) and not isinstance(frame, bool) and 0 <= frame <= (k["hi"] - k["lo"]) * FPS:
                    at = round(k["lo"] + frame / FPS, 3)
                rows.append({"about": k["about"], "lo": k["lo"], "hi": k["hi"], "at": at})
            (job_dir / SAVED).write_text(json.dumps(rows), encoding="utf-8")
        except MemoryShort:
            raise
        except (PipelineError, ValueError, AttributeError) as exc:      # the reel is fine without it
            log.warning("no exact action moments: %s", exc)
        finally:
            for k in looks:
                (job_dir / k["image"]).unlink(missing_ok=True)
    found = [known(rows, t) for t in times]
    return [r["at"] if r else None for r in found]
