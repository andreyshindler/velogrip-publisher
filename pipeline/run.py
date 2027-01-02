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
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Callable

from . import actions, beats, compose, config, download, editor, media, memory, render, transcribe
from . import music as music_mod
from . import plan as plan_mod
from .jobs import Job, temporary_job
from .media import MediaInfo, MemoryShort, PipelineError
from .plan import EditPlan

log = logging.getLogger("pipeline")

# progress(stage) when a stage starts, progress(stage, fraction 0..1) while it runs (when the tool reports it).
# Stages: download, transcribe, frames, plan, cut, render.
Progress = Callable[..., None]


def _noop(_stage: str, _fraction: float | None = None) -> None:
    pass


def _within(progress: Progress, stage: str) -> Callable[[float], None]:
    return lambda fraction: progress(stage, fraction)


def _part(report: Callable[[float], None], start: float, end: float) -> Callable[[float], None]:
    """A piece of a step's bar."""
    return lambda fraction: report(start + (end - start) * fraction)


def also_spoken(meta: dict) -> list[list[str]]:
    """Languages of single sentences beside the clip's main one."""
    return [c.get("also", []) for c in meta["clips"]] if meta.get("clips") else [meta.get("also", [])]


def languages(meta: dict) -> list[str]:
    """The speech language of every clip (a job prepared before this was recorded: none)."""
    return [c.get("language", "") for c in meta["clips"]] if meta.get("clips") else [meta.get("language", "")]


SPEECH_ENGINE = 2        # raised when transcription changes enough to redo it on a re-edit (2: a language per sentence)


def _hear(job: Job, settings: config.Settings, src: Path, info: MediaInfo, language: str | None,
          report: Callable[[float], None]) -> tuple[list, str, list[str]]:
    """The words of one recording, its main language and the other languages in it."""
    wav = job.file("audio.wav")
    media.extract_audio(src, wav)
    spoken, also = language or settings.language, []
    spans, said = [(0.0, info.duration, spoken)], []
    if language is None:                              # sentence by sentence
        said = transcribe.sentence_languages([wav], settings, _part(report, 0, DETECT_SHARE))[0]
        spoken = transcribe.base_language(said, settings.language)
        spans = transcribe.language_spans(info.duration, said, spoken)
        also = sorted({code for *_, code in spans} - {spoken})
    words = transcribe.transcribe_spans(wav, spans, settings, _part(report, DETECT_SHARE, 1), said)
    wav.unlink(missing_ok=True)
    return words, spoken, also


def _hear_many(job: Job, settings: config.Settings, clips: list[dict], infos: list[MediaInfo], language: str | None,
               report: Callable[[float], None]) -> list:
    """The words of several clips on one timeline; notes each clip's languages in `clips`."""
    wav = job.file("audio.wav")
    media.timeline_audio([(job.file(c["file"]), i.duration, i.has_audio) for c, i in zip(clips, infos)], wav)
    said: list = [[] for _ in clips]
    if language is None:                             # sentence by sentence, in every clip with sound
        wavs = []
        for n, (c, i) in enumerate(zip(clips, infos)):
            wavs.append(job.file(f"speech_{n}.wav") if i.has_audio else None)
            if i.has_audio:
                media.extract_audio(job.file(c["file"]), wavs[-1])
        said = transcribe.sentence_languages(wavs, settings, _part(report, 0, DETECT_SHARE))
        for part in filter(None, wavs):
            part.unlink(missing_ok=True)
    spans = []
    for c, i, sentences in zip(clips, infos, said):
        c["language"] = language or transcribe.base_language(sentences, settings.language)
        if not i.has_audio:
            continue
        own = transcribe.language_spans(i.duration, sentences, c["language"])
        c["also"] = sorted({code for *_, code in own} - {c["language"]})
        spans += [(c["offset"] + a, c["offset"] + b, code) for a, b, code in own]
    sentences = [(c["offset"] + a, c["offset"] + b, code) for c, own in zip(clips, said) for a, b, code in own]
    words = transcribe.transcribe_spans(wav, spans, settings, _part(report, DETECT_SHARE, 1), sentences)
    wav.unlink(missing_ok=True)
    return words


def speech_outdated(job: Job) -> bool:
    """True when the job was transcribed by an older version and its sound can be transcribed again."""
    if not job.file("meta.json").exists():
        return False
    meta = job.read_json("meta.json")
    clips = meta.get("clips") or []
    if meta.get("speech", 0) >= SPEECH_ENGINE or "also" in meta or any("also" in c for c in clips):
        return False
    files = [c.get("file") for c in clips] if clips else [meta.get("source")]
    return (bool(meta.get("info", {}).get("has_audio")) and all(files)
            and all(job.file(name).exists() for name in files))


def retranscribe(job: Job, settings: config.Settings, *, progress: Progress = _noop) -> None:
    """Transcribe a prepared job again (the footage and the frame grids stay)."""
    meta = job.read_json("meta.json")
    progress("transcribe")
    report = _within(progress, "transcribe")
    if meta.get("clips"):
        words = _hear_many(job, settings, meta["clips"], [_info(c) for c in meta["clips"]], None, report)
    else:
        words, meta["language"], meta["also"] = _hear(job, settings, job.file(meta["source"]), _info(meta), None,
                                                      report)
    meta.update(words=len(words), speech=SPEECH_ENGINE)
    transcribe.save(words, job.file("transcript.json"))
    job.write_json("meta.json", meta)


def prepare(job: Job, source: str, settings: config.Settings, *, language: str | None = None,
            transcript: Path | None = None, speech: bool = True, progress: Progress = _noop) -> dict:
    """Download/copy the footage, probe it, transcribe it, make the frame grid. Saved in the job folder.
    speech=False: the owner said nobody speaks in it, so it is not transcribed (the longest step)."""
    t0 = time.monotonic()
    progress("download")
    src = download.fetch(source, job.path, _within(progress, "download"))
    info = media.probe(src)
    if info.duration > 15 * 60:
        raise PipelineError(f"the video is {info.duration / 60:.0f} minutes long; send at most 15 minutes")

    spoken, also = language or settings.language, []
    if transcript is not None:                       # tests / re-runs: reuse a transcript
        words = transcribe.load(transcript)
    elif info.has_audio and speech:
        progress("transcribe")
        words, spoken, also = _hear(job, settings, src, info, language, _within(progress, "transcribe"))
    else:
        words = []
    transcribe.save(words, job.file("transcript.json"))

    progress("frames")
    interval = media.contact_sheet(src, job.file("contact.jpg"), info.duration, shake=job.file("shake.trf"))
    meta = {"source": src.name, "info": info.to_dict(), "contact_interval": interval, "language": spoken,
            "also": also, "shake": _shake(job, info), "speech": SPEECH_ENGINE, "silent": not speech,
            "words": len(words), "prepare_seconds": round(time.monotonic() - t0, 1)}
    job.write_json("meta.json", meta)
    log.info("prepared %s: %.1fs %s, %d words", src.name, info.duration, info.orientation, len(words))
    return meta


DETECT_SHARE = 0.15      # of the transcription step's bar: telling the languages comes first
MAX_CLIPS = 10
SHEET_FRAMES = 36                   # frames over all the contact sheets of a several-clip job


def prepare_many(job: Job, sources: list[str], settings: config.Settings, *, language: str | None = None,
                 speech: bool = True, progress: Progress = _noop) -> dict:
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

    for c in clips:
        c["language"] = language or settings.language
    if speech and any(i.has_audio for i in infos):
        progress("transcribe")
        words = _hear_many(job, settings, clips, infos, language, _within(progress, "transcribe"))
    else:
        words = []
    transcribe.save(words, job.file("transcript.json"))

    progress("frames")
    for n, (c, info) in enumerate(zip(clips, infos), 1):
        budget = max(4, min(30, round(SHEET_FRAMES * info.duration / offset)))
        c["sheet"] = f"contact_{n}.jpg"
        c["interval"] = media.contact_sheet(job.file(c["file"]), job.file(c["sheet"]), info.duration, budget,
                                            offset=c["offset"], tag=f"C{n} ", shake=job.file("shake.trf"))
        c["shake"] = _shake(job, info)
        progress("frames", n / len(clips))
    first = infos[0]
    smallest = min(infos, key=lambda i: min(i.width, i.height))
    combined = MediaInfo(duration=round(offset, 3), width=smallest.width, height=smallest.height, fps=first.fps,
                         has_audio=any(i.has_audio for i in infos), video_codec=first.video_codec,
                         pix_fmt=first.pix_fmt, audio_codec=first.audio_codec)
    meta = {"source": None, "clips": clips, "info": combined.to_dict(),
            "contact_interval": min(c["interval"] for c in clips), "speech": SPEECH_ENGINE, "silent": not speech,
            "words": len(words), "prepare_seconds": round(time.monotonic() - t0, 1)}
    job.write_json("meta.json", meta)
    log.info("prepared %d clips, %.1fs together, %d words", len(clips), offset, len(words))
    return meta


def _shake(job: Job, info: MediaInfo) -> list[float]:
    """The camera shake of every second of the clip whose frame grid was just made, in percent of the reel's
    width (the 9:16 window of a horizontal clip enlarges it); [] when unknown."""
    moves = job.file("shake.trf")
    if not moves.exists():
        return []
    levels = media.shake_levels(moves)
    moves.unlink()
    wider = max(1.0, info.width / (info.height * media.WIDTH / media.HEIGHT))
    return [round(level * wider, 2) for level in levels]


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
          order: str = "auto", template: str = "", pattern: str = "", plan_only: bool = False,
          progress: Progress = _noop) -> dict:
    """Plan (or re-plan) the edit and render draft.mp4. Returns a summary for the bot / CLI.
    plan_only: stop once plan.json is written (the owner approves the shots before the render)."""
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
        bar = song_bar(uploaded, music_mod.resolve_start(uploaded, upload_start(job), 30.0)) if uploaded else 0.0
        plan = editor.make_plan(job_dir=job.path, settings=settings, instruction=instruction, info=info,
                                words=words, interval=meta["contact_interval"], max_seconds=max_seconds,
                                previous=previous if feedback else None, feedback=feedback,
                                uploaded_music=uploaded is not None, tracks=tracks, clips=clips,
                                order=resolve_order(order, meta, words), template=template, pattern=pattern,
                                language=meta.get("language", ""), also=meta.get("also", []),
                                shake=meta.get("shake"), silent=bool(meta.get("silent")), bar=bar)
    quiet_effects(plan, words)
    if plan_override is None and previous is not None and plan.music == previous.music and plan.music_start is None:
        plan.music_start = previous.music_start          # a re-edit keeps the chosen part of the same track
    track, track_name = pick_music(plan, uploaded, settings, upload_name(job))
    if not track:
        plan.music, plan.music_start = "", None
    music_from, synced = 0.0, Synced()
    instagram = upload_info(job).get("instagram") if track and plan.music == music_mod.UPLOADED else None
    if track:
        if instagram:                                    # Instagram always plays it from its first second
            plan.music_start = 0.0
        start = plan.music_start
        if start is None and plan.music == music_mod.UPLOADED:
            start = upload_start(job)                    # a time sent with the track ("1:20")
        footage = [(offset, i.duration, name) for offset, i, name in _sources(meta)]
        synced = cuts_on_beat(plan, track, start, words, info.duration, max_seconds,
                              lambda times: actions.find(job.path, settings, footage, times),
                              fixed=bool(instagram))
        music_from = synced.start
    job.write_json("plan.json", plan.to_dict())
    on_beat = {"on_beat": (synced.on, synced.cuts), "strong": synced.strong,
               "hits": synced.hits, "hits_strong": synced.hits_strong,
               "drop": synced.drop if beats.mark_drop(plan, synced.drop) else None}      # not in the plan
    t_plan = time.monotonic()
    if plan_only:
        return {"job": job.id, "plan_only": True, "duration": round(plan.duration, 1), "summary": plan.summary,
                "music": track_name, **on_beat, "segments": [asdict(s) for s in plan.segments]}

    progress("cut")
    inputs, pieces = cut_list(job, meta, plan)
    log.info("cutting %d shots, %d of them stabilized", len(plan.segments), sum(s.stabilize for s in plan.segments))
    with memory.room(memory.CUT, "the cut"):
        duration = media.cut_pieces(inputs, job.file("edit.mp4"), pieces, progress=_within(progress, "cut"))
        if settings.voice_clean and info.has_audio and plan.original_volume > 0.01:
            media.clean_voice(job.file("edit.mp4"), speech=any(plan.map_span(w.start, w.end) for w in words))
    bed, attach = None, None
    if instagram:                    # one volume from start to end: below the speech when there is any
        talk = info.has_audio and plan.original_volume > 0.05 and any(plan.map_span(w.start, w.end) for w in words)
        level = min(1.0, plan.music_volume) * (music_mod.DUCK if talk else 1)
        attach = {"audio_id": instagram, "audio_volume": max(1, round(100 * level)), "video_volume": 100}
        bed = music_mod.prepare_track(track, job.file("music.m4a"), duration=duration, level=level, speech=[],
                                      fade_in=0.05)
    elif track:
        speech = []
        if info.has_audio and plan.original_volume > 0.05:   # duck only under speech that is heard
            speech = [piece for w in words for piece in plan.map_span(w.start, w.end)]
        bed = music_mod.prepare_track(track, job.file("music.m4a"), duration=duration, level=plan.music_volume,
                                      speech=music_mod.speech_spans(speech), start=music_from,
                                      fade_in=0.05 if synced.strong else 0.4)
    project = job.file("hf")
    overlay = settings.render_mode != "full"
    compose.write_project(project, plan=plan, words=words, edit_mp4=job.file("edit.mp4"), duration=duration,
                          vendor_dir=settings.vendor_dir, assets_dir=settings.assets_dir, brand=settings.brand,
                          music=bed, overlay=overlay, arrows=arrow_points(meta, plan))
    errors = render.lint(project, settings)
    if errors:
        log.warning("lint reported %d error(s); rendering anyway", len(errors))
    t_render = time.monotonic()
    progress("render")
    # the last draft stays whole until the new one is: this may fail or be stopped at any moment
    made, silent = job.file("new_draft.mp4"), job.file("new_publish.mp4")

    def without_song() -> None:
        if attach:
            media.with_footage_sound(made, job.file("edit.mp4"), silent, duration=duration,
                                     volume=plan.original_volume)

    if overlay:      # Chrome paints only the graphics; ffmpeg lays them on the footage and encodes once
        frames = job.file("overlay")
        try:
            with memory.room(memory.RENDER, "the render"):
                render.render_overlay(project, frames, settings, lambda f: progress("render", 0.75 * f))
                final = media.composite(job.file("edit.mp4"), frames, made, duration=duration,
                                        footage_volume=plan.original_volume, music=bed,
                                        progress=lambda f: progress("render", 0.75 + 0.25 * f))
                without_song()
        finally:
            shutil.rmtree(frames, ignore_errors=True)
            job.file("edit.mp4").unlink(missing_ok=True)   # every draft cuts afresh; the near-lossless cut is big
    else:
        with memory.room(memory.RENDER, "the render"):
            render.render(project, job.file("rendered.mp4"), settings, _within(progress, "render"))
        final = media.finalize(job.file("rendered.mp4"), made)
        job.file("rendered.mp4").unlink(missing_ok=True)
        without_song()
    made.replace(job.file("draft.mp4"))
    if attach:
        silent.replace(job.file("publish.mp4"))
    else:
        job.file("publish.mp4").unlink(missing_ok=True)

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
        "instagram_audio": attach,                       # publish.mp4 goes up with this song (ig_audio.py)
        **on_beat,
        "segments": [asdict(s) for s in plan.segments],
        "timing": {"plan": round(t_plan - t0, 1), "cut+compose": round(t_render - t_plan, 1),
                   "render": round(time.monotonic() - t_render, 1)},
    }
    job.write_json("draft.json", summary)
    return summary


@dataclass
class Synced:
    """How a plan's cuts sit on its music."""
    start: float = 0.0                # where the music starts in the track, on a strong beat when there is one
    on: int = 0                       # cuts on a beat
    cuts: int = 0
    strong: int = 0                   # of them on the beat that opens a bar
    drop: float | None = None         # where the song drops, in reel time
    hits: int = 0                     # moments of action (landings) on a beat
    hits_strong: int = 0              # of them on the beat that opens a bar


def cuts_on_beat(plan: EditPlan, track: Path, asked: float | str | None, words: list, source_duration: float,
                 max_seconds: float, locate: Callable[[list[float]], list[float | None]] | None = None,
                 fixed: bool = False) -> Synced:
    """Starts the music on a strong beat and moves the plan's cuts to the song's beats. Nothing moves when the
    owner does not want it or the music has no clear beat. Shots that were already fitted to this part of this
    track stay as they are: the owner may have approved them.
    locate: the editor's rough times of the action → the exact ones (actions.find).
    fixed: the music has to start exactly where asked."""
    if not plan.beat_sync or len(plan.segments) < 2:
        plan.fitted = None
        return Synced(music_mod.resolve_start(track, asked, plan.duration))

    def shots() -> list:
        return [[s.start, s.end, s.speed, s.freeze] for s in plan.segments]

    song = [track.name, track.stat().st_size, asked]
    done, plan.fitted = plan.fitted, None
    if done and done.get("song") == song and done.get("shots") == shots():
        try:
            synced = Synced(**done["result"])
            plan.fitted = done
            return synced
        except (KeyError, TypeError):
            pass
    start = music_mod.resolve_start(track, asked, plan.duration)
    try:
        music = beats.hear(track, start, plan.duration)
    except MemoryShort:
        raise
    except PipelineError as exc:                         # a reel with its cuts as planned is fine too
        log.warning("no beats: %s", exc)
        return Synced(start)
    if not music.beats:
        return Synced(start)
    shift = 0.0 if fixed else beats.first_bar(music, start)
    music = music.moved(-shift)
    moments = [s for s in plan.segments if s.aim is not None] if locate else []
    for shot, exact in zip(moments, locate([s.action for s in moments]) if moments else []):
        shot.action = exact
    on, cuts, strong = beats.snap(plan, music, words, source_duration=source_duration, max_seconds=max_seconds)
    log.info("%d of %d cuts are on a beat, %d of them on a strong one; the music starts at %.2f s", on, cuts, strong,
             start + shift)
    hits, hits_strong = beats.actions_on(plan, music) if moments else (0, 0)
    if moments:
        log.info("%d of %d action moments found to the frame, %d of them on a beat, %d on a strong one",
                 sum(s.action is not None for s in moments), len(moments), hits, hits_strong)
    synced = Synced(round(start + shift, 3), on, cuts, strong, music.drop, hits, hits_strong)
    plan.fitted = {"song": song, "shots": shots(), "result": asdict(synced)}
    return synced


def has_rhythm(job: Job, settings: config.Settings) -> bool | None:
    """Will the cuts fall on the strong beats of the planned reel's song? None when that is not known."""
    plan = load_plan(job, settings)
    track, _ = job_track(job, settings)
    if track is None or not plan.beat_sync or len(plan.segments) < 2:
        return None
    start = plan.music_start
    if start is None and plan.music == music_mod.UPLOADED:
        start = upload_start(job)
    try:
        return bool(beats.hear(track, music_mod.resolve_start(track, start, plan.duration), plan.duration).bars)
    except (PipelineError, OSError) as exc:
        log.warning("no rhythm check: %s", exc)
        return None


def song_bar(track: Path, start: float) -> float:
    """Seconds a bar of the track lasts, for the editor to plan the shots by; 0 when that is not clear."""
    try:
        return beats.hear(track, start, 2 * beats.LISTEN - 8).bar
    except PipelineError as exc:
        log.warning("no bars for the editor: %s", exc)
        return 0.0


def resolve_order(order: str, meta: dict, words: list) -> str:
    """"auto": the footage order is kept when someone speaks; several silent clips are the editor's to arrange."""
    if order in ("sent", "editor"):
        return order
    return "editor" if meta.get("clips") and not words else "sent"


def quiet_effects(plan: EditPlan, words: list) -> None:
    """Slow motion is silent: a shot with speech in it keeps its normal speed."""
    for s in plan.segments:
        if s.speed != 1.0 and not s.teaser and any(s.start < (w.start + w.end) / 2 < s.end for w in words):
            s.speed = 1.0


def _sources(meta: dict) -> list[tuple[float, MediaInfo, str]]:
    """(timeline offset, info, file name) of the footage: one clip or several."""
    if meta.get("clips"):
        return [(c["offset"], _info(c), c["file"]) for c in meta["clips"]]
    return [(0.0, _info(meta), meta["source"])]


def segment_pieces(meta: dict, plan: EditPlan, s: plan_mod.Segment) -> list[media.Piece]:
    """One segment → the piece(s) to cut. With several clips a segment is timeline time: it is taken from
    the clip it falls in (split where it crosses into the next one), and a vertical clip always fills the
    frame while a horizontal one follows the plan's framing and focus."""
    sources, several = _sources(meta), bool(meta.get("clips"))

    def look(k: int) -> tuple[str, float]:
        focus = plan.crop_focus if s.focus is None else s.focus
        if several and sources[k][1].orientation != "landscape":
            return "crop", 0.5
        return plan.framing, focus

    parts = []
    for k, (lo, i, _) in enumerate(sources):
        a, b = (max(s.start, lo), min(s.end, lo + i.duration)) if several else (s.start, s.end)
        if b - a >= 0.04:
            parts.append((k, lo, a, b))
    pieces = []
    for n, (k, lo, a, b) in enumerate(parts):
        picture = None
        if s.picture is not None:                        # B-roll: the picture from elsewhere, this sound
            at = s.picture + (a - s.start)
            found = next(((j, o, i) for j, (o, i, _) in enumerate(sources) if o <= at < o + i.duration), None)
            if found:
                j, o, i = found
                start = min(at - o, i.duration - (b - a))
                if start >= 0:
                    picture = (j, round(start, 3), *look(j))
        framing, focus = look(k)
        pieces.append(media.Piece(k, round(a - lo, 3), round(b - lo, 3), framing, focus,
                                  s.transition if n == 0 else "cut",           # it starts the shot
                                  s.speed, s.freeze if n == len(parts) - 1 else 0.0, s.mute, s.stabilize, picture))
    return pieces


def cut_list(job: Job, meta: dict, plan: EditPlan) -> tuple[list, list[media.Piece]]:
    """The plan's segments → input files + pieces to cut."""
    inputs = [(job.file(name), i.has_audio, (i.width, i.height)) for _, i, name in _sources(meta)]
    pieces = [piece for s in plan.segments for piece in segment_pieces(meta, plan, s)]
    if plan.outro and pieces:                            # the sign-off card sits on the held last frame
        pieces[-1] = replace(pieces[-1], freeze=pieces[-1].freeze + plan_mod.OUTRO_SECONDS)
    return inputs, pieces


def _arrow_point(meta: dict, plan: EditPlan, s: plan_mod.Segment) -> tuple[float, float] | None:
    pieces = segment_pieces(meta, plan, s)
    if not s.arrow or not pieces:
        return None
    piece, sources = pieces[-1], _sources(meta)
    index, framing, focus = piece.input, piece.framing, piece.focus
    if piece.picture:
        index, _, framing, focus = piece.picture
    info = sources[index][1]
    return media.reel_point(s.arrow[0], s.arrow[1], framing, focus, (info.width, info.height))


def arrow_points(meta: dict, plan: EditPlan) -> dict[int, tuple[float, float]]:
    """segment number → where its arrow points in the reel."""
    points = {i: _arrow_point(meta, plan, s) for i, s in enumerate(plan.segments) if s.arrow}
    return {i: point for i, point in points.items() if point}


def load_plan(job: Job, settings: config.Settings) -> EditPlan:
    meta = job.read_json("meta.json")
    return plan_mod.from_dict(job.read_json("plan.json"), source_duration=_info(meta).duration,
                              max_seconds=settings.max_seconds, keep_order=bool(meta.get("clips")))


def storyboard(job: Job, settings: config.Settings) -> tuple[list[dict], Path]:
    """The planned shots for the owner to check before the render: what each one is, and one picture of
    them all (numbered, framed as in the reel)."""
    meta = job.read_json("meta.json")
    plan = load_plan(job, settings)
    words = transcribe.load(job.file("transcript.json"))
    sources = _sources(meta)
    folder = job.file("storyboard")
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir()
    shots, frames = [], []
    for n, s in enumerate(plan.segments, 1):
        pieces = segment_pieces(meta, plan, s)
        if not pieces:
            continue
        piece = pieces[-1] if s.freeze else pieces[0]
        index, framing, focus = piece.input, piece.framing, piece.focus
        at = piece.end - 0.05 if s.freeze else (piece.start + piece.end) / 2
        if piece.picture:
            index, start, framing, focus = piece.picture
            at = start + (piece.end - piece.start) / 2
        info = sources[index][1]
        out = folder / f"shot{n:02d}.jpg"
        media.frame(job.file(sources[index][2]), out, at, framing=framing, focus=focus,
                    source=(info.width, info.height), label=str(n), arrow=_arrow_point(meta, plan, s))
        frames.append(out)
        said = "" if s.mute else " ".join(w.text for w in words if s.start <= (w.start + w.end) / 2 < s.end)
        shots.append({"n": n, "seconds": round(s.reel_length, 1), "clip": index + 1 if meta.get("clips") else None,
                      "text": said, "teaser": s.teaser, "slow": s.speed != 1.0, "freeze": bool(s.freeze),
                      "arrow": bool(s.arrow), "steady": s.stabilize, "badge": s.badge, "card": s.card, "broll": s.picture is not None})
    image = job.file("storyboard.jpg")
    media.grid(frames, image)
    shutil.rmtree(folder, ignore_errors=True)
    return shots, image


def reordered(job: Job, settings: config.Settings, numbers: list[int]) -> dict:
    """The saved plan with its shots in the owner's order; a number left out removes that shot."""
    plan = load_plan(job, settings)
    count = len(plan.segments)
    if not numbers or len(set(numbers)) != len(numbers) or not all(1 <= n <= count for n in numbers):
        raise ValueError(f"numbers from 1 to {count}, each once")
    data = plan.to_dict()
    data["segments"] = [data["segments"][n - 1] for n in numbers]
    data["order"] = "manual"
    plan_mod.from_dict(data, source_duration=_info(job.read_json("meta.json")).duration,
                       max_seconds=settings.max_seconds)          # still a usable reel?
    return data


def without_effects(job: Job, settings: config.Settings) -> dict:
    """The saved plan as plain cuts: no teaser, B-roll, slow motion, holds, arrows, marks, cards or outro."""
    data = load_plan(job, settings).to_dict()
    plain = {"transition": "cut", "speed": 1.0, "freeze": 0.0, "picture": None, "badge": "", "card": "",
             "arrow": None}
    data["segments"] = [dict(s, **plain) for s in data["segments"] if not s["teaser"]]
    data["outro"] = False
    plan_mod.from_dict(data, source_duration=_info(job.read_json("meta.json")).duration,
                       max_seconds=settings.max_seconds)
    return data


def cover_choices(job: Job) -> tuple[list[float], Path]:
    """Four moments of the finished draft to pick the cover picture from."""
    duration = float(job.read_json("draft.json").get("duration") or 10)
    times = [round(min(t, max(0.0, duration - 0.1)), 1) for t in (1.0, duration * 0.3, duration * 0.55, duration * 0.8)]
    frames = []
    for n, at in enumerate(times, 1):
        frames.append(job.file(f"cover{n}.jpg"))
        media.frame(job.file("draft.mp4"), frames[-1], at, label=str(n))
    image = job.file("covers.jpg")
    media.grid(frames, image)
    for f in frames:
        f.unlink(missing_ok=True)
    return times, image


UPLOAD_STEM = "music_upload"        # the owner's track for this job: jobs/<id>/music_upload.<ext>


def uploaded_music(job: Job) -> Path | None:
    files = [p for p in job.path.glob(f"{UPLOAD_STEM}.*") if p.suffix.lower() in music_mod.AUDIO_EXTENSIONS]
    return files[0] if files else None


def upload_info(job: Job) -> dict:
    """What is known about the owner's track: "name", "start" (the chosen part), "instagram" (the id of a song of
    Instagram's own), "waiting" (the reel was already being made when it came: bot/app.py)."""
    try:
        data = job.read_json(f"{UPLOAD_STEM}.json")
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def upload_name(job: Job) -> str:
    return str(upload_info(job).get("name") or "")


def upload_start(job: Job) -> float | None:
    return plan_mod.music_start(upload_info(job).get("start"))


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
    ap.add_argument("--order", choices=["auto", "sent", "editor"], default="auto",
                    help="keep the footage order, or let the editor decide (auto: keep it when someone speaks)")
    ap.add_argument("--template", default="", help="lesson, mistake, action, tip or free")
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
                           max_seconds=args.max_seconds, plan_override=override, order=args.order,
                           template=args.template)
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
