"""What the edit screen (bot/web.py) shows and changes: the saved plan as shots, caption lines and music.

snapshot()  – the plan as JSON for the page
build_proxy() – a small preview video of every shot plus a few seconds around it, so a shot can be made longer
apply()     – the owner's changes → a new plan (times, text and music only; no AI)

Times of shots and captions are source times (the timeline of plan.py); "reel time" is time in the finished reel.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict

from . import align, config, media, memory, transcribe
from . import music as music_mod
from . import plan as plan_mod
from . import run as pipeline
from .jobs import Job
from .plan import EditPlan

HANDLE = 3.0          # seconds of footage around a shot that the preview has: how far a shot can be made longer
REUSE = 1.0           # an existing preview still serves when it has this much around every shot
MUSIC_MAX = 1.5
HOOK_MAX = 60


class EditError(ValueError):
    """The change cannot be made; the text is a key of bot/texts.py EDIT_ERRORS."""


# ------------------------------------------------------------------------------- preview video
def _clip_range(meta: dict, t: float) -> tuple[float, float]:
    """The clip that source time t falls in (one clip: the whole video)."""
    ranges = [(lo, lo + info.duration) for lo, info, _ in pipeline._sources(meta)]
    return next((r for r in reversed(ranges) if r[0] <= t + 1e-6), ranges[0])


def _windows(meta: dict, plan: EditPlan) -> list[dict]:
    """The footage around every shot, framed as in the reel. Shots from the same place share a window."""
    found: list[dict] = []
    for s in plan.segments:
        pieces = pipeline.segment_pieces(meta, plan, s)
        if not pieces:
            continue
        clip_lo, clip_hi = _clip_range(meta, s.start)
        found.append({"input": pieces[0].input, "framing": pieces[0].framing, "focus": round(pieces[0].focus, 3),
                      "lo": round(max(clip_lo, s.start - HANDLE), 3), "hi": round(min(clip_hi, s.end + HANDLE), 3)})
    found.sort(key=lambda w: (w["input"], w["framing"], w["focus"], w["lo"]))
    out: list[dict] = []
    for w in found:
        last = out[-1] if out else None
        if last and all(last[k] == w[k] for k in ("input", "framing", "focus")) and w["lo"] <= last["hi"]:
            last["hi"] = max(last["hi"], w["hi"])
        else:
            out.append(w)
    at = 0.0
    for w in out:
        w["at"] = round(at, 3)
        at += w["hi"] - w["lo"]
    return out


def _window_for(windows: list[dict], wanted: dict, lo: float, hi: float) -> int | None:
    return next((i for i, w in enumerate(windows)
                 if all(w[k] == wanted[k] for k in ("input", "framing", "focus"))
                 and w["lo"] <= lo + 0.01 and w["hi"] >= hi - 0.01), None)


def saved_proxy(job: Job, meta: dict, plan: EditPlan) -> dict | None:
    """The preview made earlier, when it still has every shot of this plan with some room around it."""
    try:
        data = job.read_json("proxy.json")
        windows = data["windows"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not job.file(data.get("file", "")).is_file():
        return None
    for s in plan.segments:
        pieces = pipeline.segment_pieces(meta, plan, s)
        if not pieces:
            continue
        lo, hi = _clip_range(meta, s.start)
        look = {"input": pieces[0].input, "framing": pieces[0].framing, "focus": round(pieces[0].focus, 3)}
        if _window_for(windows, look, max(lo, s.start - REUSE), min(hi, s.end + REUSE)) is None:
            return None
    return data


def build_proxy(job: Job, settings: config.Settings, progress=None) -> dict:
    """Make the preview video unless the saved one still fits. Waits for memory like every other heavy step."""
    meta, plan = job.read_json("meta.json"), pipeline.load_plan(job, settings)
    saved = saved_proxy(job, meta, plan)
    if saved:
        return saved
    windows = _windows(meta, plan)
    sources = pipeline._sources(meta)
    inputs = [(job.file(name), info.has_audio, (info.width, info.height)) for _, info, name in sources]
    pieces = [media.Piece(w["input"], round(w["lo"] - sources[w["input"]][0], 3),
                          round(w["hi"] - sources[w["input"]][0], 3), w["framing"], w["focus"]) for w in windows]
    key = hashlib.sha256(json.dumps(windows).encode()).hexdigest()[:10]
    target = job.file(f"proxy_{key}.mp4")
    partial = job.file("proxy_part.mp4")
    with memory.room(memory.CUT, "the preview"):
        media.cut_pieces(inputs, partial, pieces, progress=progress, preview=True)
    partial.replace(target)
    data = {"file": target.name, "key": key, "windows": windows}
    job.write_json("proxy.json", data)
    for old in job.path.glob("proxy_*.mp4"):
        if old != target:
            old.unlink(missing_ok=True)
    return data


# ------------------------------------------------------------------------------- captions
def _heard(plan: EditPlan, start: float, end: float) -> bool:
    return bool(plan.map_span(start, end))


def _lines(job: Job, settings: config.Settings, plan: EditPlan, meta: dict) -> tuple[list[dict], list]:
    """Every caption line that is, or could come, on screen: the plan's lines, and the speech just outside
    the shots (it is heard, and needs its caption, once the owner makes a shot longer)."""
    words = transcribe.load(job.file("transcript.json"))
    if not plan.captions:
        return [], words
    if plan.caption_lines is not None:
        lines = [{"start": c.start, "end": c.end, "text": c.text} for c in plan.caption_lines]
    else:
        lines = [{"start": g[0].start, "end": g[-1].end, "text": " ".join(w.text for w in g)}
                 for g in transcribe.to_lines([w for w in words if _heard(plan, w.start, w.end)])]
    covered = [(ln["start"], ln["end"]) for ln in lines]
    windows = _windows(meta, plan)
    around = [w for w in words if not _heard(plan, w.start, w.end)
              and any(v["lo"] <= w.start and w.end <= v["hi"] for v in windows)
              and not any(a - 0.05 <= (w.start + w.end) / 2 <= b + 0.05 for a, b in covered)]
    lines += [{"start": g[0].start, "end": g[-1].end, "text": " ".join(w.text for w in g), "extra": True}
              for g in transcribe.to_lines(around)]
    lines.sort(key=lambda ln: (ln["start"], ln["end"]))
    return lines, words


# ------------------------------------------------------------------------------- the page's data
def version(job: Job, *extra) -> str:
    """Changes whenever the reel was changed some other way (chat, a finished re-edit)."""
    return hashlib.sha256(job.file("plan.json").read_bytes() + repr(extra).encode()).hexdigest()[:16]


def snapshot(job: Job, settings: config.Settings) -> dict:
    meta, plan = job.read_json("meta.json"), pipeline.load_plan(job, settings)
    lines, words = _lines(job, settings, plan, meta)
    used: set[int] = set()
    for n, line in enumerate(lines):
        line["id"] = n
        line["words"] = align.timed_line(line["text"], line["start"], line["end"], words, used)
    proxy = saved_proxy(job, meta, plan)
    windows = proxy["windows"] if proxy else _windows(meta, plan)
    several = bool(meta.get("clips"))
    shots = []
    for n, s in enumerate(plan.segments):
        pieces = pipeline.segment_pieces(meta, plan, s)
        window = None
        if pieces:
            look = {"input": pieces[0].input, "framing": pieces[0].framing, "focus": round(pieces[0].focus, 3)}
            window = _window_for(windows, look, s.start, s.end)
        room = windows[window] if window is not None else {"lo": s.start, "hi": s.end}
        shots.append({**asdict(s), "id": n, "lo": max(room["lo"], round(s.start - HANDLE, 3)),
                      "hi": min(room["hi"], round(s.end + HANDLE, 3)), "window": window, "mute": s.mute,
                      "clip": pieces[0].input + 1 if several and pieces else None})
    draft = job.read_json("draft.json") if job.file("draft.json").exists() else {}
    uploaded = pipeline.uploaded_music(job)
    start = plan.music_start
    if start is None:                                    # not chosen in the plan: what the track came with
        start = draft.get("music_from") if draft else pipeline.upload_start(job) if plan.music == music_mod.UPLOADED else 0
    return {
        "shots": shots, "lines": lines, "captions": plan.captions, "position": plan.caption_position,
        "hook": plan.hook, "hook_seconds": plan.hook_seconds,
        "outro": plan_mod.OUTRO_SECONDS if plan.outro else 0,
        "outro_text": settings.brand.get("outro_text", "ונפגש בשבילים"), "handle": settings.brand.get("handle", ""),
        "music": {"choice": plan.music, "volume": plan.music_volume, "beat": plan.beat_sync,
                  "start": start or 0.0,
                  "fixed": bool(pipeline.upload_info(job).get("instagram")),
                  "uploaded": (pipeline.upload_name(job) or "") if uploaded else None,
                  "tracks": [t.name for t in music_mod.library(settings.music_dir)]},
        "limits": {"max": settings.max_seconds, "min": plan_mod.MIN_REEL, "shot": plan_mod.MIN_SEGMENT,
                   "hashtags": plan_mod.HASHTAGS, "teaser": plan_mod.TEASER_MAX, "hook": HOOK_MAX},
        "proxy": {"key": proxy["key"], "windows": windows} if proxy else None,
    }


# ------------------------------------------------------------------------------- the owner's changes
def _number(value, lo: float, hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise EditError("bad")
    return min(hi, max(lo, float(value)))


def _shots(plan: EditPlan, data: dict, meta: dict, wanted) -> bool:
    """The owner's shots (which, in what order, from when to when) into `data`. True when anything changed."""
    if not isinstance(wanted, list) or not wanted:
        raise EditError("empty")
    chosen, seen = [], set()
    for item in wanted:
        n = item.get("id") if isinstance(item, dict) else None
        if not isinstance(n, int) or isinstance(n, bool) or not 0 <= n < len(plan.segments) or n in seen:
            raise EditError("bad")
        seen.add(n)
        old = plan.segments[n]
        lo, hi = _clip_range(meta, old.start)
        start = round(_number(item.get("start"), lo, hi), 3)
        end = round(_number(item.get("end"), lo, hi), 3)
        if end - start < plan_mod.MIN_SEGMENT - 0.001:
            raise EditError("short_shot")
        row = dict(data["segments"][n], start=start, end=end)
        if row.get("picture") is not None:                     # B-roll stays in step with its sound
            row["picture"] = max(0.0, round(row["picture"] + start - old.start, 3))
        chosen.append(row)
    if chosen == data["segments"]:
        return False
    if any((row["start"], row["end"]) != (data["segments"][item["id"]]["start"], data["segments"][item["id"]]["end"])
           for row, item in zip(chosen, wanted)):
        data["hand_timed"] = True                              # the music may move these cuts only a little
    data["segments"], data["order"] = chosen, "manual"
    return True


def apply(job: Job, settings: config.Settings, edit: dict) -> tuple[dict, bool, list[tuple[str, str]]]:
    """The saved plan with the owner's changes → (plan, does the video change, caption fixes as (old, new))."""
    meta, plan = job.read_json("meta.json"), pipeline.load_plan(job, settings)
    duration = pipeline._info(meta).duration
    data = plan.to_dict()
    lines, _ = _lines(job, settings, plan, meta)
    changed = _shots(plan, data, meta, edit["shots"]) if "shots" in edit else False

    def check(candidate: dict) -> EditPlan:
        try:
            return plan_mod.from_dict(candidate, source_duration=duration, max_seconds=10 ** 6, keep_order=True)
        except plan_mod.PlanError as exc:
            raise EditError("too_short") from exc

    new = check(data)
    if changed and new.duration > max(settings.max_seconds, plan.duration) + 0.05:
        raise EditError("too_long")

    texts = edit.get("lines") or {}
    if not isinstance(texts, dict):
        raise EditError("bad")
    fixes, rows = [], []
    for n, line in enumerate(lines):
        text = texts.get(str(n), line["text"])
        if not isinstance(text, str) or len(text) > 200:
            raise EditError("bad")
        text = " ".join(text.split())
        if text != line["text"]:
            fixes.append((line["text"], text))
        if text and (not line.get("extra") or _heard(new, line["start"], line["end"])):
            rows.append({"start": line["start"], "end": line["end"], "text": text})
    if fixes or (changed and plan.caption_lines is not None):
        data["caption_lines"] = rows
        if fixes and not any(_heard(new, r["start"], r["end"]) for r in rows):
            data["captions"] = False
    changed = changed or bool(fixes)

    if "hook" in edit:
        if not isinstance(edit["hook"], str):
            raise EditError("bad")
        hook = " ".join(edit["hook"].split())[:HOOK_MAX]
        changed, data["hook"] = changed or hook != plan.hook, hook

    song = edit.get("music")
    if song is not None:
        if not isinstance(song, dict):
            raise EditError("bad")
        if "choice" in song:
            names = {t.name for t in music_mod.library(settings.music_dir)} | {""}
            if pipeline.uploaded_music(job):
                names.add(music_mod.UPLOADED)
            if song["choice"] not in names:
                raise EditError("no_track")
            if song["choice"] != plan.music:
                data["music"], data["music_start"], changed = song["choice"], None, True
        if "volume" in song:
            volume = round(_number(song["volume"], 0.0, MUSIC_MAX), 2)
            changed, data["music_volume"] = changed or volume != plan.music_volume, volume
        if "beat" in song:
            if not isinstance(song["beat"], bool):
                raise EditError("bad")
            changed, data["beat_sync"] = changed or song["beat"] != plan.beat_sync, song["beat"]
        if "start" in song:
            start = song["start"] if song["start"] == music_mod.LOUDEST else round(_number(song["start"], 0, 3600), 2)
            changed, data["music_start"] = changed or start != plan.music_start, start
    return check(data).to_dict(), changed, fixes
