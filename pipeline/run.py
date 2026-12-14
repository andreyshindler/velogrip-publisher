"""Pipeline steps and the command line.

    python -m pipeline.run SOURCE [--prompt TEXT] [--out reel.mp4] [--music track.mp3] ...

SOURCE is a video file or a link (YouTube, Instagram, Drive …). In Docker:

    docker compose run --rm reels reel /app/jobs/in/clip.mp4 --prompt "ריל של 20 שניות" --out /app/jobs/out/reel.mp4

The bot uses the same two steps: prepare() once per video, draft() for every (re-)edit.
"""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import sys
import time
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Callable

from . import compose, config, download, editor, media, render, transcribe
from . import music as music_mod
from . import plan as plan_mod
from .jobs import Job, temporary_job
from .media import MediaInfo, PipelineError
from .plan import EditPlan

log = logging.getLogger("pipeline")

# progress(stage) when a stage starts, progress(stage, fraction 0..1) while it runs (when the tool reports it).
# Stages: download, transcribe, frames, plan, cut, render.
Progress = Callable[..., None]


def _noop(_stage: str, _fraction: float | None = None) -> None:
    pass


def _within(progress: Progress, stage: str) -> Callable[[float], None]:
    return lambda fraction: progress(stage, fraction)


def prepare(job: Job, source: str, settings: config.Settings, *, language: str | None = None,
            transcript: Path | None = None, progress: Progress = _noop) -> dict:
    """Download/copy the footage, probe it, transcribe it, make the frame grid. Saved in the job folder."""
    t0 = time.monotonic()
    progress("download")
    src = download.fetch(source, job.path, _within(progress, "download"))
    info = media.probe(src)
    if info.duration > 15 * 60:
        raise PipelineError(f"the video is {info.duration / 60:.0f} minutes long; send at most 15 minutes")

    if transcript is not None:                       # tests / re-runs: reuse a transcript
        words = transcribe.load(transcript)
    elif info.has_audio:
        progress("transcribe")
        media.extract_audio(src, job.file("audio.wav"))
        words = transcribe.transcribe(job.file("audio.wav"), settings, language, _within(progress, "transcribe"))
        job.file("audio.wav").unlink(missing_ok=True)
    else:
        words = []
    transcribe.save(words, job.file("transcript.json"))

    progress("frames")
    interval = media.contact_sheet(src, job.file("contact.jpg"), info.duration)
    meta = {"source": src.name, "info": info.to_dict(), "contact_interval": interval,
            "words": len(words), "prepare_seconds": round(time.monotonic() - t0, 1)}
    job.write_json("meta.json", meta)
    log.info("prepared %s: %.1fs %s, %d words", src.name, info.duration, info.orientation, len(words))
    return meta


MAX_CLIPS = 10
SHEET_FRAMES = 36                   # frames over all the contact sheets of a several-clip job


def prepare_many(job: Job, sources: list[str], settings: config.Settings, *, language: str | None = None,
                 progress: Progress = _noop) -> dict:
    """Several clips for one reel: they become one timeline (clip 1, then clip 2 …) that the editor
    cuts like a single source; the cut takes each piece from its own file. One transcript, one
    contact sheet per clip with timeline times."""
    if not sources:
        raise PipelineError("no clips")
    if len(sources) > MAX_CLIPS:
        raise PipelineError(f"{len(sources)} clips; send at most {MAX_CLIPS}")
    t0 = time.monotonic()
    progress("download")
    clips, offset = [], 0.0
    for i, source in enumerate(sources):
        src = download.fetch(source, job.path, lambda f, i=i: progress("download", (i + f) / len(sources)),
                             stem=f"clip_{i}")
        info = media.probe(src)
        clips.append({"file": src.name, "info": info.to_dict(), "offset": round(offset, 3)})
        offset += info.duration
    if offset > 15 * 60:
        raise PipelineError(f"the clips are {offset / 60:.0f} minutes together; send at most 15 minutes")
    infos = [_info(c) for c in clips]

    if any(i.has_audio for i in infos):
        progress("transcribe")
        media.timeline_audio([(job.file(c["file"]), i.duration, i.has_audio) for c, i in zip(clips, infos)],
                             job.file("audio.wav"))
        words = transcribe.transcribe(job.file("audio.wav"), settings, language, _within(progress, "transcribe"))
        job.file("audio.wav").unlink(missing_ok=True)
    else:
        words = []
    transcribe.save(words, job.file("transcript.json"))

    progress("frames")
    for n, (c, info) in enumerate(zip(clips, infos), 1):
        budget = max(4, min(30, round(SHEET_FRAMES * info.duration / offset)))
        c["sheet"] = f"contact_{n}.jpg"
        c["interval"] = media.contact_sheet(job.file(c["file"]), job.file(c["sheet"]), info.duration, budget,
                                            offset=c["offset"], tag=f"C{n} ")
        progress("frames", n / len(clips))
    first = infos[0]
    smallest = min(infos, key=lambda i: min(i.width, i.height))
    combined = MediaInfo(duration=round(offset, 3), width=smallest.width, height=smallest.height, fps=first.fps,
                         has_audio=any(i.has_audio for i in infos), video_codec=first.video_codec,
                         pix_fmt=first.pix_fmt, audio_codec=first.audio_codec)
    meta = {"source": None, "clips": clips, "info": combined.to_dict(),
            "contact_interval": min(c["interval"] for c in clips),
            "words": len(words), "prepare_seconds": round(time.monotonic() - t0, 1)}
    job.write_json("meta.json", meta)
    log.info("prepared %d clips, %.1fs together, %d words", len(clips), offset, len(words))
    return meta


def _info(meta: dict) -> MediaInfo:
    data = {k: v for k, v in meta["info"].items() if k != "orientation"}
    return MediaInfo(**data)


def _caption_lines(job: Job, settings: config.Settings) -> tuple[dict, list[dict]]:
    """The saved plan and its caption lines in the order they appear in the reel (source times). A plan
    whose captions come straight from the transcript gets them as lines here, so they can be corrected."""
    data = job.read_json("plan.json")
    meta = job.read_json("meta.json")
    plan = plan_mod.from_dict(data, source_duration=_info(meta).duration, max_seconds=settings.max_seconds,
                              keep_order=bool(meta.get("clips")))
    if plan.caption_lines is not None:
        lines = [{"start": c.start, "end": c.end, "text": c.text} for c in plan.caption_lines]
    elif plan.captions:
        words = [w for w in transcribe.load(job.file("transcript.json")) if plan.map_span(w.start, w.end)]
        lines = [{"start": g[0].start, "end": g[-1].end, "text": " ".join(w.text for w in g)}
                 for g in transcribe.to_lines(words)]
    else:
        lines = []

    def reel_start(line: dict) -> float:
        pieces = plan.map_span(line["start"], line["end"])
        return pieces[0][0] if pieces else float("inf")
    lines = [ln for ln in sorted(lines, key=reel_start) if reel_start(ln) != float("inf")]
    return data, lines


def caption_rows(job: Job, settings: config.Settings) -> list[str]:
    """The reel's caption lines as text, one per row, in reel order (what the owner corrects)."""
    return [ln["text"] for ln in _caption_lines(job, settings)[1]]


def with_caption_rows(job: Job, settings: config.Settings, rows: list[str]) -> dict:
    """The saved plan with the owner's corrected caption text, row for row ("-" removes a line). The
    times stay; the words take the time they were said from the transcript when the draft is made."""
    data, lines = _caption_lines(job, settings)
    if len(rows) != len(lines):
        raise ValueError(f"expected {len(lines)} rows, got {len(rows)}")
    fixed = [dict(ln, text=row.strip()) for ln, row in zip(lines, rows) if row.strip() not in ("", "-")]
    data = dict(data, caption_lines=fixed, captions=bool(fixed))
    return data


def draft(job: Job, settings: config.Settings, *, instruction: str = "", feedback: str = "",
          music: Path | None = None, max_seconds: float | None = None, plan_override: dict | None = None,
          progress: Progress = _noop) -> dict:
    """Plan (or re-plan) the edit and render draft.mp4. Returns a summary for the bot / CLI."""
    t0 = time.monotonic()
    meta = job.read_json("meta.json")
    info = _info(meta)
    words = transcribe.load(job.file("transcript.json"))
    max_seconds = min(max_seconds or settings.max_seconds, settings.max_seconds)
    uploaded = music if music is not None else uploaded_music(job)
    tracks = [t.name for t in music_mod.library(settings.music_dir)]
    previous = None
    clips = meta.get("clips") or None                    # several clips on one timeline
    if job.file("plan.json").exists():
        previous = plan_mod.from_dict(job.read_json("plan.json"), source_duration=info.duration,
                                      max_seconds=max_seconds, keep_order=bool(clips))

    progress("plan")
    if plan_override is not None:
        plan = plan_mod.from_dict(plan_override, source_duration=info.duration, max_seconds=max_seconds,
                                  keep_order=bool(clips))
    else:
        plan = editor.make_plan(job_dir=job.path, settings=settings, instruction=instruction, info=info,
                                words=words, interval=meta["contact_interval"], max_seconds=max_seconds,
                                previous=previous if feedback else None, feedback=feedback,
                                uploaded_music=uploaded is not None, tracks=tracks, clips=clips)
    if plan_override is None and previous is not None and plan.music == previous.music and plan.music_start is None:
        plan.music_start = previous.music_start          # a re-edit keeps the chosen part of the same track
    track, track_name = pick_music(plan, uploaded, settings, upload_name(job))
    if not track:
        plan.music, plan.music_start = "", None
    job.write_json("plan.json", plan.to_dict())
    t_plan = time.monotonic()

    progress("cut")
    inputs, pieces = cut_list(job, meta, plan)
    duration = media.cut_pieces(inputs, job.file("edit.mp4"), pieces, progress=_within(progress, "cut"))
    bed = None
    music_from = 0.0
    if track:
        start = plan.music_start
        if start is None and plan.music == music_mod.UPLOADED:
            start = upload_start(job)                    # a time sent with the track ("1:20")
        music_from = music_mod.resolve_start(track, start, duration)
        speech = []
        if info.has_audio and plan.original_volume > 0.05:   # duck only under speech that is heard
            speech = [piece for w in words for piece in plan.map_span(w.start, w.end)]
        bed = music_mod.prepare_track(track, job.file("music.m4a"), duration=duration, level=plan.music_volume,
                                      speech=music_mod.speech_spans(speech), start=music_from)
    project = job.file("hf")
    overlay = settings.render_mode != "full"
    compose.write_project(project, plan=plan, words=words, edit_mp4=job.file("edit.mp4"), duration=duration,
                          vendor_dir=settings.vendor_dir, assets_dir=settings.assets_dir, brand=settings.brand,
                          music=bed, overlay=overlay)
    errors = render.lint(project, settings)
    if errors:
        log.warning("lint reported %d error(s); rendering anyway", len(errors))
    t_render = time.monotonic()
    progress("render")
    if overlay:      # Chrome paints only the graphics; ffmpeg lays them on the footage and encodes once
        frames = job.file("overlay")
        try:
            render.render_overlay(project, frames, settings, lambda f: progress("render", 0.75 * f))
            final = media.composite(job.file("edit.mp4"), frames, job.file("draft.mp4"), duration=duration,
                                    footage_volume=plan.original_volume, music=bed,
                                    progress=lambda f: progress("render", 0.75 + 0.25 * f))
        finally:
            shutil.rmtree(frames, ignore_errors=True)
            job.file("edit.mp4").unlink(missing_ok=True)   # every draft cuts afresh; the near-lossless cut is big
    else:
        render.render(project, job.file("rendered.mp4"), settings, _within(progress, "render"))
        final = media.finalize(job.file("rendered.mp4"), job.file("draft.mp4"))
        job.file("rendered.mp4").unlink(missing_ok=True)

    summary = {
        "job": job.id,
        "draft": str(job.file("draft.mp4")),
        "duration": round(final.duration, 2),
        "width": final.width,
        "height": final.height,
        "size_mb": round(job.file("draft.mp4").stat().st_size / 1e6, 1),
        "caption": plan.full_caption(),
        "summary": plan.summary,
        "music": track_name,
        "music_from": round(music_from, 1),
        "segments": [asdict(s) for s in plan.segments],
        "timing": {"plan": round(t_plan - t0, 1), "cut+compose": round(t_render - t_plan, 1),
                   "render": round(time.monotonic() - t_render, 1)},
    }
    job.write_json("draft.json", summary)
    return summary


def cut_list(job: Job, meta: dict, plan: EditPlan) -> tuple[list, list[media.Piece]]:
    """The plan's segments → input files + pieces to cut. With several clips a segment is timeline time:
    it is taken from the clip it falls in (split where it crosses into the next clip), and a vertical
    clip always fills the frame while a horizontal one follows the plan's framing and focus."""
    if not meta.get("clips"):
        info = _info(meta)
        inputs = [(job.file(meta["source"]), info.has_audio, (info.width, info.height))]
        return inputs, [media.Piece(0, s.start, s.end, plan.framing,
                                    plan.crop_focus if s.focus is None else s.focus, s.transition)
                        for s in plan.segments]
    clips = meta["clips"]
    infos = [_info(c) for c in clips]
    inputs = [(job.file(c["file"]), i.has_audio, (i.width, i.height)) for c, i in zip(clips, infos)]
    pieces = []
    for s in plan.segments:
        for k, (c, i) in enumerate(zip(clips, infos)):
            lo = c["offset"]
            a, b = max(s.start, lo), min(s.end, lo + i.duration)
            if b - a < 0.04:
                continue
            framing = plan.framing if i.orientation == "landscape" else "crop"
            focus = plan.crop_focus if s.focus is None else s.focus
            first = a <= s.start + 0.04                  # the transition belongs to the start of the shot
            pieces.append(media.Piece(k, round(a - lo, 3), round(b - lo, 3), framing,
                                      focus if i.orientation == "landscape" else 0.5,
                                      s.transition if first else "cut"))
    return inputs, pieces


UPLOAD_STEM = "music_upload"        # the owner's track for this job: jobs/<id>/music_upload.<ext>


def uploaded_music(job: Job) -> Path | None:
    files = [p for p in job.path.glob(f"{UPLOAD_STEM}.*") if p.suffix.lower() in music_mod.AUDIO_EXTENSIONS]
    return files[0] if files else None


def upload_name(job: Job) -> str:
    try:
        return str(job.read_json(f"{UPLOAD_STEM}.json").get("name") or "")
    except (OSError, ValueError):
        return ""


def upload_start(job: Job) -> float | None:
    try:
        return plan_mod.music_start(job.read_json(f"{UPLOAD_STEM}.json").get("start"))
    except (OSError, ValueError, AttributeError):
        return None


def job_track(job: Job, settings: config.Settings) -> tuple[Path | None, str]:
    """The track the draft uses now (plan.json) → (file, name); (None, "") without music."""
    try:
        music = str(job.read_json("plan.json").get("music") or "")
    except (OSError, ValueError, AttributeError):
        return None, ""
    return pick_music(SimpleNamespace(music=music), uploaded_music(job), settings, upload_name(job))


def pick_music(plan: EditPlan, uploaded: Path | None, settings: config.Settings,
               uploaded_name: str = "") -> tuple[Path | None, str]:
    """The plan's music choice → (audio file, name for the owner). Unknown names mean no music."""
    if not plan.music:
        return None, ""
    if plan.music == music_mod.UPLOADED:
        if uploaded is None:
            log.warning("plan asks for an uploaded track, but there is none")
            return None, ""
        return uploaded, uploaded_name or uploaded.stem
    track = music_mod.find(settings.music_dir, plan.music)
    if track is None:
        log.warning("plan asks for an unknown track %r", plan.music)
        return None, ""
    return track.path, track.name


# ------------------------------------------------------------------------------- CLI
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="pipeline.run", description="Turn a riding clip into a captioned reel.")
    ap.add_argument("source", nargs="+", help="video file or link (several: one reel from all of them)")
    ap.add_argument("--prompt", default="", help='instruction, e.g. "ריל של 20 שניות עם כתוביות"')
    ap.add_argument("--out", type=Path, help="where to copy the finished reel (default: jobs/out/<job>.mp4)")
    ap.add_argument("--music", type=Path, help="music file to mix under the footage")
    ap.add_argument("--music-start", help='where in the music to start: seconds, "1:20" or "loudest"')
    ap.add_argument("--language", help="speech language for whisper (default he; 'auto' to detect)")
    ap.add_argument("--max-seconds", type=float, help="upper limit for the reel length")
    ap.add_argument("--editor", choices=["claude", "auto"], help="claude = AI edit (default), auto = no AI")
    ap.add_argument("--plan", type=Path, help="use this plan.json instead of asking the editor")
    ap.add_argument("--transcript", type=Path, help="reuse a transcript.json instead of running whisper")
    ap.add_argument("--keep", action="store_true", help="keep the job folder (for debugging)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s", datefmt="%H:%M:%S")
    settings = config.load()
    if args.editor:
        settings = config.Settings(**{**settings.__dict__, "editor": args.editor})

    try:
        with temporary_job(settings.jobs_dir, keep=args.keep) as job:
            if len(args.source) > 1:
                prepare_many(job, args.source, settings, language=args.language)
            else:
                prepare(job, args.source[0], settings, language=args.language, transcript=args.transcript)
            if args.music and args.music_start:
                start = args.music_start
                if ":" in start:
                    m, sec = start.split(":", 1)
                    start = int(m) * 60 + float(sec)
                job.write_json(f"{UPLOAD_STEM}.json", {"name": args.music.stem, "start": start})
            override = json.loads(args.plan.read_text(encoding="utf-8")) if args.plan else None
            result = draft(job, settings, instruction=args.prompt, music=args.music,
                           max_seconds=args.max_seconds, plan_override=override)
            out = args.out or settings.jobs_dir / "out" / f"{job.id}.mp4"
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(job.file("draft.mp4"), out)
            out.with_suffix(".json").write_text(
                json.dumps({**result, "draft": str(out), "plan": job.read_json("plan.json")},
                           ensure_ascii=False, indent=2), encoding="utf-8")
            result["draft"] = str(out)
            if args.keep:
                result["job_dir"] = str(job.path)
    except PipelineError as exc:
        log.error("%s", exc)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
