"""The Telegram bot.

Flow: video (or link) + instruction → queue (one job at a time) → pipeline.prepare + draft → draft video with
buttons → ✅ publish / 🕒 schedule / ✏️ caption / 🔁 re-edit / 🗑️ delete. The job folder is deleted after
publishing or deleting, and unapproved drafts are swept after DRAFT_TTL_HOURS.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import os
import re
import shutil
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from telegram import (InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message, ReplyParameters,
                      Update)
from telegram.constants import ChatType
from telegram.error import BadRequest, RetryAfter, TelegramError
from telegram.ext import (Application, ApplicationBuilder, ApplicationHandlerStop, CallbackQueryHandler, Defaults,
                          CommandHandler, ContextTypes, MessageHandler, TypeHandler, filters)

from pipeline import config as pipeline_config
from pipeline import ig_audio
from pipeline import insights
from pipeline import download as pipeline_download
from pipeline import media
from pipeline import memory
from pipeline import templates
from pipeline import music as music_lib
from pipeline import reference
from pipeline import run as pipeline
from pipeline import stop
from pipeline import transcribe as transcribe_lib
from pipeline import vocab as vocab_lib
from pipeline.jobs import Job
from pipeline.publish import HASHTAG, HASHTAG_LIMIT, IGConfig, PublishError, account, publish_reel

from . import deploy, logs, prefs, reports, texts, web
from .progress import NEW, PLAN, PLAN_NEW, RENDER, REVISE, STYLE, Timings, Tracker, clock
from .config import BotSettings, load
from .state import (CHOOSING, DRAFT, FAILED, PUBLISHING, QUEUED, REVIEW, SCHEDULED, WORKING, JobState,
                    all_states)
from .timeparse import ScheduleError, describe, parse_when

log = logging.getLogger("bot")

URL = re.compile(r"https?://\S+")
MUSIC_WORD = re.compile(r"^\s*(?:מוזיקה|שיר)\b[\s:,-]*")
# A bare link to one of these is a song, not footage for a reel
MUSIC_LINK = re.compile(r"https?://(?:[\w-]+\.)?(?:pixabay\.com/(?:[a-z]{2}/)?(?:music|sound-effects)/|cdn\.pixabay\.com/(?:download/)?audio/"
                        r"|soundcloud\.com/|on\.soundcloud\.com/|music\.youtube\.com/)"
                        r"|https?://\S+\.(?:mp3|m4a|wav|flac|ogg|opus|aac)(?:[?#]\S*)?$", re.I)
LIBRARY_WORD = re.compile(r"^\s*ל?ספרי(?:י)?ה\b[\s:,-]*")
# where in a song to start: "1:20", "מ-1:20", "45", "45 שניות"; or the strongest part
MUSIC_AT = re.compile(r"^\s*(?:(?:מ|מדקה|מהדקה|from)[\s-]*)?(?:(\d{1,2}):([0-5]\d)|(\d{1,4})(?:\s*(?:שניות|שנ'|s|sec))?)\s*$",
                      re.IGNORECASE)
MUSIC_LOUDEST = re.compile(r"^\s*(?:ה?חלק ה?(?:הכי )?חזק|ה?פזמון|ה?דרופ|loudest|chorus|drop|🔥)\s*$", re.IGNORECASE)
MULTI_WORD = re.compile(r"^\s*(?:כמה|הרבה|מספר)\s+(?:סרטונים|קליפים|סרטים)\b[\s:,-]*")
DONE_WORD = re.compile(r"^\s*(?:סיימתי|סיים|זהו|ערוך|תערוך|done)\s*[.!]*\s*$", re.IGNORECASE)
ALBUM_WAIT = 2.5           # seconds after an album's last video before its job starts
MUSIC_FROM_TOP = re.compile(r"^\s*(?:מ?ה?התחלה|start|0)\s*$", re.IGNORECASE)
STYLE_WORD = re.compile(r"^\s*סגנון\b[\s:,-]*")
JOB_ID = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{6}$")
TELEGRAM_VIDEO_LIMIT = 49_000_000   # the cloud Bot API refuses uploads over 50 MB
CAPTION_LIMIT = 1024


@dataclass
class Task:
    job_id: str
    chat_id: int
    kind: str                 # "new" | "revise" | "render" (approved shots) | "style" (analyse a reference reel)
    source: str = ""
    feedback: str = ""
    status_message_id: int | None = None
    music: str | None = None  # revise: only swap the music ("" none, "uploaded", a library name), no new AI plan
    music_start: float | str | None = None   # revise: only change where the music starts (s or "loudest")
    sources: list[str] = field(default_factory=list)   # new: several clips for one reel
    captions: list[str] | None = None   # revise: only the caption text, row for row, no new AI plan
    plan: dict | None = None            # revise: the plan as changed in the edit screen, no new AI plan
    cover: float | None = None          # revise / render: the cover chosen with it (second of the new draft)
    stop: threading.Event = field(default_factory=threading.Event, repr=False, compare=False)   # ✖️ was pressed

    @property
    def music_only(self) -> bool:
        return self.music is not None or self.music_start is not None

    @property
    def quick(self) -> bool:
        """Same edit with one thing changed by the owner: no AI plan, the IG caption is kept."""
        return self.music_only or self.captions is not None or self.plan is not None

    def __str__(self) -> str:
        """For the log: what is being done, without the owner's words."""
        what = ({"new": f"new reel, {len(self.sources) or 1} clip(s)", "render": "render the approved shots",
                 "style": "style analysis"}.get(self.kind)
                or ("changes from the edit screen" if self.plan is not None else
                    "caption text" if self.captions is not None else
                    "music" if self.music_only else "re-edit by the AI editor"))
        return f"{self.job_id}: {what}"


# ------------------------------------------------------------------------------- helpers
def _bs(ctx_or_app) -> BotSettings:
    return ctx_or_app.bot_data["settings"]


def _ps(ctx_or_app) -> pipeline_config.Settings:
    return ctx_or_app.bot_data["pipeline"]


def _jobs_dir(ctx_or_app) -> Path:
    return _ps(ctx_or_app).jobs_dir


def draft_keyboard(job_id: str, scheduled: bool = False) -> InlineKeyboardMarkup:
    first = ([InlineKeyboardButton(texts.BTN_PUBLISH, callback_data=f"pub:{job_id}"),
              InlineKeyboardButton(texts.BTN_UNSCHEDULE, callback_data=f"unsch:{job_id}")] if scheduled else
             [InlineKeyboardButton(texts.BTN_PUBLISH, callback_data=f"pub:{job_id}"),
              InlineKeyboardButton(texts.BTN_SCHEDULE, callback_data=f"sch:{job_id}")])
    if web.live:                       # captions, music, cover and post text are all in the edit screen
        return InlineKeyboardMarkup([
            [web.button(job_id)], first,
            [InlineKeyboardButton(texts.BTN_REEDIT_WORDS, callback_data=f"re:{job_id}"),
             InlineKeyboardButton(texts.BTN_DELETE, callback_data=f"del:{job_id}")]])
    return InlineKeyboardMarkup([
        first,
        [InlineKeyboardButton(texts.BTN_CAPTION, callback_data=f"cap:{job_id}"),
         InlineKeyboardButton(texts.BTN_REEDIT, callback_data=f"re:{job_id}")],
        [InlineKeyboardButton(texts.BTN_MUSIC, callback_data=f"mus:{job_id}"),
         InlineKeyboardButton(texts.BTN_SUBS, callback_data=f"subs:{job_id}")],
        [InlineKeyboardButton(texts.BTN_COVER, callback_data=f"cov:{job_id}"),
         InlineKeyboardButton(texts.BTN_DELETE, callback_data=f"del:{job_id}")],
    ])


def confirm_keyboard(job_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(texts.BTN_YES, callback_data=f"yes:{job_id}"),
                                  InlineKeyboardButton(texts.BTN_NO, callback_data=f"no:{job_id}")]])


def reply_to(message_id: int | None) -> ReplyParameters | None:
    """Thread a message under the draft, and still send it if the draft message was deleted."""
    return ReplyParameters(message_id, allow_sending_without_reply=True) if message_id else None


MIN_SHORT_SIDE = 1080   # below 1080p the 1080x1920 reel is an upscale; vertical 9:16 crops of landscape even more


def low_resolution_warning(meta: dict) -> str | None:
    """A note for the owner when the footage that arrived is below 1080p (often Telegram's compression)."""
    info = meta.get("info") or {}
    width, height = int(info.get("width") or 0), int(info.get("height") or 0)
    if not width or not height or min(width, height) >= MIN_SHORT_SIDE:
        return None
    return texts.LOW_RES.format(width=width, height=height)


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


def at_time(seconds: float) -> str:
    s = int(round(seconds))
    return f"{s // 60}:{s % 60:02d}"


def music_offset(text: str, from_top: bool = False) -> float | str | None:
    """"1:20" → 80, "45" → 45, "פזמון" → "loudest"; with from_top also "מההתחלה" → 0. Else None."""
    if MUSIC_LOUDEST.match(text):
        return music_lib.LOUDEST
    if from_top and MUSIC_FROM_TOP.match(text):
        return 0.0
    m = MUSIC_AT.match(text)
    if not m:
        return None
    if m.group(1):
        return float(int(m.group(1)) * 60 + int(m.group(2)))
    return float(m.group(3))


def part_label(start: float | str) -> str:
    return texts.LOUDEST_LABEL if start == music_lib.LOUDEST else texts.MUSIC_FROM.format(at=at_time(float(start))).strip(" ()")


def steps_line(durations: dict[str, float]) -> str:
    """Where the time went, e.g. "תכנון 1:20 · חיתוך 0:40 · רינדור 2:30" (steps of 5 s or more)."""
    return " · ".join(f"{texts.STEP_NAMES[s]} {clock(t)}" for s, t in durations.items()
                      if s in texts.STEP_NAMES and t >= 5)


def draft_text(state: JobState, result: dict) -> str:
    rev = f" {state.revisions + 1}" if state.revisions else ""
    made = texts.MADE_IN.format(elapsed=result["made_in"]) if result.get("made_in") else ""
    if made and result.get("steps"):
        made += f" ({result['steps']})"
    summary = result.get("summary") or ""
    if result.get("music"):
        part = texts.MUSIC_FROM.format(at=at_time(result["music_from"])) if result.get("music_from", 0) >= 0.5 else ""
        summary = f"{summary}\n{texts.DRAFT_MUSIC.format(name=result['music'], part=part)}".strip()
        on, cuts = result.get("on_beat") or (0, 0)
        if on:
            strong = result.get("strong") or 0
            summary += "\n" + texts.DRAFT_BEAT.format(on=on, cuts=cuts)
            if strong:
                summary += texts.DRAFT_STRONG.format(strong=strong)
        if result.get("hits"):
            hits, strong = result["hits"], result.get("hits_strong") or 0
            summary += "\n" + (texts.DRAFT_HIT if hits == 1 else texts.DRAFT_HITS.format(hits=hits))
            if strong:
                summary += (texts.DRAFT_HIT_STRONG if hits == 1 else texts.DRAFT_STRONG.format(strong=strong))
        if result.get("drop"):
            summary += "\n" + texts.DRAFT_DROP.format(at=at_time(result["drop"]))
    if result.get("speech"):
        summary = f"{summary}\n{result['speech']}".strip()
    head = texts.DRAFT.format(rev=rev, duration=result.get("duration", 0), made=made,
                              summary=summary, caption="")
    return head + clip(state.caption or "(ריק)", CAPTION_LIMIT - len(head))


def stop_keyboard(job_id: str) -> InlineKeyboardMarkup:
    """✖️ under the message that says how the work goes."""
    return InlineKeyboardMarkup([[InlineKeyboardButton(texts.BTN_STOP, callback_data=f"st:{job_id}")]])


async def set_status(bot, chat_id: int, message_id: int | None, text: str,
                     keyboard: InlineKeyboardMarkup | None = None) -> float:
    """Edits the status message; returns how many seconds Telegram asked to wait (0 when it did not)."""
    if message_id is None:
        return 0.0
    try:
        await bot.edit_message_text(text, chat_id=chat_id, message_id=message_id, reply_markup=keyboard)
    except RetryAfter as exc:
        wait = exc.retry_after
        return float(wait.total_seconds() if hasattr(wait, "total_seconds") else wait)
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            log.debug("status edit failed: %s", exc)
    except TelegramError as exc:
        log.debug("status edit failed: %s", exc)
    return 0.0


async def remove_buttons(bot, chat_id: int, message_id: int | None) -> None:
    if message_id is None:
        return
    try:
        await bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=None)
    except TelegramError:
        pass


def _progress(app: Application, chat_id: int, message_id: int | None):
    """A callback the pipeline thread can call; it edits the status message on the bot's event loop."""
    loop = asyncio.get_running_loop()

    def report(stage: str) -> None:
        text = texts.STAGES.get(stage)
        if text:
            asyncio.run_coroutine_threadsafe(set_status(app.bot, chat_id, message_id, text), loop)
    return report


PROGRESS_EVERY = 2.0   # seconds between redraws of the progress message (Telegram allows ~1 edit/s per chat)


def _seconds(durations: dict[str, float]) -> str:
    return ", ".join(f"{step} {t:.0f}s" for step, t in durations.items())


def _tracked(app: Application, task: Task, stages: tuple[str, ...]):
    """A Tracker plus the callback the pipeline thread calls; a new step is logged and drawn at once."""
    tracker = Tracker(stages, expected=Timings().load())
    loop = asyncio.get_running_loop()

    def report(stage: str, fraction: float | None = None) -> None:
        if tracker.update(stage, fraction) and not task.stop.is_set():
            log.info("%s: step %s", task.job_id, stage)
            asyncio.run_coroutine_threadsafe(set_status(app.bot, task.chat_id, task.status_message_id, tracker.text(),
                                                        stop_keyboard(task.job_id)), loop)
    return tracker, report


async def _redraw(app: Application, task: Task, tracker: Tracker) -> None:
    """Keeps the percentage and the clock moving while a step runs."""
    last = None
    wait = PROGRESS_EVERY
    while True:
        await asyncio.sleep(wait)
        if task.stop.is_set():                 # "stopping…" stays until it has stopped
            return
        text = tracker.text()
        wait = PROGRESS_EVERY
        if text != last:                       # flood control: back off
            wait += await set_status(app.bot, task.chat_id, task.status_message_id, text, stop_keyboard(task.job_id))
            last = text


async def enqueue(app: Application, task: Task, reply_to: Message | None = None) -> None:
    queue: asyncio.Queue = app.bot_data["queue"]
    ahead = queue.qsize() + (1 if app.bot_data.get("busy") else 0)
    text = texts.QUEUED.format(pos=ahead + 1) if ahead else texts.QUEUED_FIRST
    keyboard = stop_keyboard(task.job_id)
    status = await (reply_to.reply_text(text, reply_markup=keyboard) if reply_to else
                    app.bot.send_message(task.chat_id, text, reply_markup=keyboard))
    task.status_message_id = status.message_id
    app.bot_data["tasks"][task.job_id] = task
    log.info("queued %s (%d ahead)", task, ahead)
    await queue.put(task)


def _telegram_copy(draft: Path) -> Path:
    """The cloud Bot API takes at most 50 MB: send a lighter preview; Instagram still gets the full file."""
    if draft.stat().st_size <= TELEGRAM_VIDEO_LIMIT:
        return draft
    preview = draft.with_name("preview.mp4")
    media.run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", draft, "-vf", "scale=720:1280",
               "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-c:a", "aac", "-b:a", "128k",
               "-movflags", "+faststart", preview])
    return preview


async def send_draft(app: Application, state: JobState, result: dict) -> None:
    job = Job.open(_jobs_dir(app), state.job_id)
    path = job.file("draft.mp4")
    if not _bs(app).local_mode:
        path = await asyncio.to_thread(_telegram_copy, path)
    result = {**result, "speech": speech_note(job, _ps(app).language)}
    with path.open("rb") as fh:
        msg = await app.bot.send_video(
            state.chat_id, video=fh, caption=draft_text(state, result), supports_streaming=True,
            width=result.get("width"), height=result.get("height"), duration=int(result.get("duration") or 0),
            reply_markup=draft_keyboard(state.job_id), read_timeout=300, write_timeout=600)
    old = state.draft_message_id
    state.draft_message_id = msg.message_id
    state.save(_jobs_dir(app))
    await remove_buttons(app.bot, state.chat_id, old)   # only the newest draft has live buttons
    start_preview(app, state.job_id)


def start_preview(app: Application, job_id: str) -> None:
    """Get the edit screen's preview video ready while the owner looks at the draft or the shots."""
    if web.live:
        from . import editing
        editing.want_preview(app, job_id)


# ------------------------------------------------------------------------------- worker
async def worker(app: Application) -> None:
    queue: asyncio.Queue = app.bot_data["queue"]
    while True:
        task: Task = await queue.get()
        if task.stop.is_set():                 # stopped while it waited, and taken care of then
            queue.task_done()
            continue
        app.bot_data["busy"] = task
        stop.flag.set(task.stop)
        log.info("started %s", task)
        try:
            await (run_style(app, task) if task.kind == "style" else run_task(app, task))
        except (Exception, stop.Stopped):  # never let one job kill the worker
            log.exception("task %s failed", task.job_id)
        finally:
            app.bot_data["busy"] = None
            app.bot_data["tasks"].pop(task.job_id, None)
            queue.task_done()


def _stages(task: Task, preview: bool) -> tuple[str, ...]:
    if task.kind == "new":
        return PLAN_NEW if preview else NEW
    if task.kind == "render":
        return RENDER
    return PLAN if preview else REVISE


def _unheard(stages: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(s for s in stages if s != "transcribe")


def _keep_plan(job: Job) -> None:
    """Before a draft is re-planned: remember its plan, for when the new one is cancelled."""
    if job.file("draft.mp4").exists() and not job.file("plan_prev.json").exists() and job.file("plan.json").exists():
        shutil.copyfile(job.file("plan.json"), job.file("plan_prev.json"))


def _restore_plan(job: Job) -> None:
    if job.file("plan_prev.json").exists():
        job.file("plan_prev.json").replace(job.file("plan.json"))


async def run_task(app: Application, task: Task) -> None:
    jobs_dir = _jobs_dir(app)
    state = JobState.load(jobs_dir, task.job_id)
    if state is None:          # deleted while waiting in the queue
        log.info("%s: deleted before its turn", task.job_id)
        return
    job = Job.open(jobs_dir, task.job_id)
    state.status = WORKING
    state.save(jobs_dir)
    preview = task.kind in ("new", "revise") and not task.quick and prefs.preview()
    # a re-edit of a reel heard by an older version: transcribe it again, so it gets what is better now
    rehear = (task.kind == "revise" and not task.quick
              and pipeline.speech_outdated(job))
    stages = (("transcribe",) if rehear else ()) + _stages(task, preview)
    if state.silent:
        stages = _unheard(stages)
    tracker, progress = _tracked(app, task, stages)
    app.bot_data["tracker"] = (task.job_id, tracker)          # the edit screen shows it too
    redraw = asyncio.create_task(_redraw(app, task, tracker))
    memory.on_wait.set(tracker.waiting)
    ps = _ps(app)
    if task.kind == "render":
        use_waiting_song(job)
    song = _song_mark(job)                     # one that comes later than this is not in what is made now
    own = state.pattern
    if state.template == templates.CUSTOM and not own:       # chosen before patterns had names
        own = (prefs.find_pattern(prefs.FIRST_ID) or {}).get("text", "")
    plan_kw = dict(instruction=state.instruction, order=state.order, template=state.template,
                   pattern=own, plan_only=preview, progress=progress)
    try:
        try:
            if task.kind == "new":
                if task.sources:
                    meta = await asyncio.to_thread(pipeline.prepare_many, job, task.sources, ps,
                                                   speech=not state.silent, progress=progress)
                else:
                    meta = await asyncio.to_thread(pipeline.prepare, job, task.source, ps,
                                                   speech=not state.silent, progress=progress)
                warning = low_resolution_warning(meta)
                if warning:
                    try:
                        await app.bot.send_message(task.chat_id, warning)
                    except TelegramError as exc:
                        log.warning("low-resolution note not sent: %s", exc)
                result = await asyncio.to_thread(pipeline.draft, job, ps, **plan_kw)
            elif task.kind == "render":              # the shots the owner approved
                result = await asyncio.to_thread(pipeline.draft, job, ps, instruction=state.instruction,
                                                 plan_override=job.read_json("plan.json"), progress=progress)
            elif task.plan is not None:              # the owner's own changes from the edit screen
                _keep_plan(job)
                result = await asyncio.to_thread(pipeline.draft, job, ps, instruction=state.instruction,
                                                 plan_override=task.plan, progress=progress)
            elif task.captions is not None:          # same edit, the owner's caption text: no new AI plan
                _keep_plan(job)
                plan = pipeline.with_caption_rows(job, ps, task.captions)
                result = await asyncio.to_thread(pipeline.draft, job, ps, instruction=state.instruction,
                                                 plan_override=plan, progress=progress)
            elif task.music_only:                    # same edit, other music / part of it: no new AI plan
                _keep_plan(job)
                plan = job.read_json("plan.json")
                if task.music is not None:
                    plan["music"], plan["music_start"] = task.music, None   # a new track starts at its default
                if task.music_start is not None:
                    plan["music_start"] = task.music_start
                result = await asyncio.to_thread(pipeline.draft, job, ps, instruction=state.instruction,
                                                 plan_override=plan, progress=progress)
            else:
                if preview:
                    _keep_plan(job)
                feedback = task.feedback
                if rehear:
                    try:
                        await asyncio.to_thread(pipeline.retranscribe, job, ps, progress=progress)
                        feedback = f"{feedback}\n{texts.TRANSCRIPT_REDONE}".strip()
                    except media.MemoryShort:          # say so: the old transcript would look like a fix that failed
                        raise
                    except Exception:                  # the old transcript still makes a reel
                        log.exception("transcribing %s again failed", task.job_id)
                result = await asyncio.to_thread(pipeline.draft, job, ps, feedback=feedback, **plan_kw)
        finally:
            redraw.cancel()
            stop.flag.set(None)                # what is sent from here on is not part of the job's work
    except stop.Stopped:
        await stopped(app, task, state, job)
        return
    except Exception as exc:
        log.exception("pipeline failed for %s", task.job_id)
        if isinstance(exc, media.MemoryShort):
            if task.kind == "new":
                await back_to_choosing(app, task, state, job, texts.NEW_OUT_OF_MEMORY)
                return
            exc = texts.OUT_OF_MEMORY
        await task_failed(app, task, state, job, clip(str(exc), 800))
        return

    if JobState.load(jobs_dir, task.job_id) is None:   # deleted while rendering
        log.info("%s: deleted while it was being made", task.job_id)
        return
    if preview:                                       # stop here: the owner checks the shots
        state.took = tracker.durations()
        Timings().learn(state.took)
        use_waiting_song(job)
        await send_board(app, state)
        if task.kind == "new":                 # later 🎵 under the shots has the same songs
            await suggest(app, state)
        log.info("done %s → shots sent for approval (%s)", task, _seconds(state.took))
    else:
        if state.draft_message_id is not None:
            state.revisions += 1
        if not task.quick:                     # a music swap / text fix keeps the caption, also one the owner edited
            state.caption = result.get("caption", "")
        state.status, state.cover = DRAFT, None
        if task.cover is not None:
            state.cover = round(min(task.cover, max(0.0, float(result.get("duration") or 0) - 0.1)), 2)
        took = worked = tracker.durations()
        if not task.quick:                     # a music swap / text fix skips the AI plan: not a usual job
            Timings().learn(took)              # the next progress bar is paced by how long this one took
        if task.kind == "render":              # "made in" counts the planning before the approval too
            took = {**state.took, **took}
            result["made_in"] = clock(sum(took.values()))
        else:
            result["made_in"] = clock(time.monotonic() - tracker.started)
        result["steps"] = steps_line(took)
        board, state.board_message_id, state.took = state.board_message_id, None, {}
        state.save(jobs_dir)
        job.file("plan_prev.json").unlink(missing_ok=True)
        await remove_buttons(app.bot, state.chat_id, board)
        await send_draft(app, state, result)
        if _song_waits(job) and (_song_mark(job) != song or _plan_music(job) != music_lib.UPLOADED):
            await offer_song(app, state, job)
        elif task.kind == "new":               # without the storyboard nobody asked about music yet
            await suggest(app, state)
        _settled(job)
        log.info("done %s → draft %d sent, %.1fs of video, %.0f MB (%s)", task, state.revisions + 1,
                 float(result.get("duration") or 0), job.file("draft.mp4").stat().st_size / 1e6, _seconds(worked))
    try:
        await app.bot.delete_message(task.chat_id, task.status_message_id)
    except TelegramError:
        pass


async def suggest(app: Application, state: JobState) -> None:
    try:
        await suggest_music(app, state)
    except Exception as exc:                   # only a suggestion: the reel itself was sent
        log.warning("no music suggestion for %s: %s", state.job_id, exc)


async def stopped(app: Application, task: Task, state: JobState, job: Job) -> None:
    """✖️ while it was being made: one step back, nothing the owner sent is lost."""
    log.info("stopped %s", task)
    if task.kind == "new":
        await back_to_choosing(app, task, state, job, texts.STOPPED_NEW)
        return
    if task.kind == "revise" and job.file("draft.mp4").exists():
        _restore_plan(job)
        state.status = DRAFT
        state.save(_jobs_dir(app))
        await set_status(app.bot, task.chat_id, task.status_message_id, texts.STOPPED_DRAFT)
        if _song_waits(job):
            await offer_song(app, state, job)
        return
    await set_status(app.bot, task.chat_id, task.status_message_id, texts.STOPPED_BOARD)
    await send_board(app, state)


async def stop_task(app: Application, task: Task) -> None:
    """The step that runs now is killed (pipeline/stop.py) and run_task does the rest; one that waits for its turn
    ends here."""
    log.info("stopping %s", task)
    task.stop.set()
    if app.bot_data.get("busy") is task:
        await set_status(app.bot, task.chat_id, task.status_message_id, texts.STOPPING)
        return
    app.bot_data["tasks"].pop(task.job_id, None)
    job, state = Job.open(_jobs_dir(app), task.job_id), JobState.load(_jobs_dir(app), task.job_id)
    if task.kind == "style":
        job.cleanup()
        await set_status(app.bot, task.chat_id, task.status_message_id, texts.STOPPED_STYLE)
    elif state is not None:
        await stopped(app, task, state, job)


async def on_stop_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    task = context.bot_data["tasks"].get((query.data or "").partition(":")[2])
    if task is None or task.status_message_id != query.message.message_id:
        await query.answer(texts.NOTHING_RUNS)
        await remove_buttons(context.bot, query.message.chat_id, query.message.message_id)
        return
    await query.answer(texts.STOPPING)
    if not task.stop.is_set():
        await stop_task(context.application, task)


async def back_to_choosing(app: Application, task: Task, state: JobState, job: Job, why: str) -> None:
    """A new reel that was not planned: the footage stays, and the pattern question is asked again."""
    sources = task.sources or [task.source]
    stems = [f"clip_{i}" for i in range(len(sources))] if task.sources else ["source"]
    kept = []
    for source, stem in zip(sources, stems):       # the pipeline renamed what it took into the job folder
        files = [p for p in job.path.glob(f"{stem}.*") if p.suffix not in (".part", ".ytdl", ".json", ".wav")]
        kept.append(str(files[0]) if files else source)
    state.status, state.sources = CHOOSING, kept
    state.save(_jobs_dir(app))
    await app.bot.send_message(task.chat_id, why,
                               reply_markup=choose_keyboard(state, pipeline.uploaded_music(job) is not None))
    try:
        await app.bot.delete_message(task.chat_id, task.status_message_id)
    except TelegramError:
        pass


async def task_failed(app: Application, task: Task, state: JobState, job: Job, error: str) -> None:
    jobs_dir = _jobs_dir(app)
    if task.kind == "new":
        song = discard(app, job)
        await set_status(app.bot, task.chat_id, task.status_message_id,
                         texts.PIPELINE_FAILED.format(error=error) + song)
    elif task.kind == "render":                    # the plan is still good: back to the storyboard
        await set_status(app.bot, task.chat_id, task.status_message_id, texts.RENDER_FAILED_BACK.format(error=error))
        await send_board(app, state)
    elif job.file("draft.mp4").exists():
        _restore_plan(job)
        state.status = DRAFT
        state.save(jobs_dir)
        await set_status(app.bot, task.chat_id, task.status_message_id, texts.REVISE_FAILED.format(error=error))
    else:                                          # a change to a storyboard that has no draft yet
        await set_status(app.bot, task.chat_id, task.status_message_id, texts.PIPELINE_FAILED.format(error=error))
        await send_board(app, state)


# ------------------------------------------------------------------------------- storyboard
def board_keyboard(job_id: str, plan, fixed_song: bool = False) -> InlineKeyboardMarkup:
    """fixed_song: a song from Instagram, which always plays from its start."""
    titles = [[InlineKeyboardButton(f"{'✓' if title == plan.hook else '🔤'} {title}", callback_data=f"hk:{job_id}:{n}")]
              for n, title in enumerate(plan.hooks)]
    part = [[*([part_button(job_id)] if plan.music and not fixed_song else []),
             InlineKeyboardButton(texts.BTN_OTHER_SONG if plan.music else texts.BTN_MUSIC,
                                  callback_data=f"mus:{job_id}")]]
    if web.live:
        return InlineKeyboardMarkup([
            *titles,
            [web.button(job_id)],
            [InlineKeyboardButton(texts.BTN_BOARD_OK, callback_data=f"sb:{job_id}:ok"),
             InlineKeyboardButton(texts.BTN_BOARD_PLAIN, callback_data=f"sb:{job_id}:fx")],
            *part,
            [InlineKeyboardButton(texts.BTN_CANCEL_COLLECT, callback_data=f"sb:{job_id}:x")],
        ])
    return InlineKeyboardMarkup([
        *titles,
        [InlineKeyboardButton(texts.BTN_BOARD_OK, callback_data=f"sb:{job_id}:ok")],
        [InlineKeyboardButton(texts.BTN_BOARD_ORDER, callback_data=f"sb:{job_id}:ord"),
         InlineKeyboardButton(texts.BTN_BOARD_PLAIN, callback_data=f"sb:{job_id}:fx")],
        *part,
        [InlineKeyboardButton(texts.BTN_CANCEL_COLLECT, callback_data=f"sb:{job_id}:x")],
    ])


def shot_line(shot: dict) -> str:
    tags = [texts.SHOT_TAGS[k] for k in ("teaser", "broll", "slow", "freeze", "arrow", "steady") if shot.get(k)]
    if shot.get("badge"):
        tags.append(texts.SHOT_TAGS[shot["badge"]])
    if shot.get("card"):
        tags.append(texts.SHOT_CARD.format(card=shot["card"]))
    return texts.SHOT.format(
        n=shot["n"], tags=" · ".join(tags) + " · " if tags else "", seconds=shot["seconds"],
        clip=texts.SHOT_CLIP.format(n=shot["clip"]) if shot.get("clip") else "",
        said=f"\"{clip(shot['text'], 90)}\"" if shot.get("text") else texts.SHOT_SILENT)


def speech_note(job: Job, main: str) -> str:
    """Which clips were heard in another language than the owner's, so a wrong guess is seen at once."""
    if not job.file("meta.json").exists():
        return ""
    meta = job.read_json("meta.json")
    if meta.get("silent"):
        return texts.SPEECH_SKIPPED
    spoken, also = pipeline.languages(meta), pipeline.also_spoken(meta)
    rows = []
    for code in sorted({c for c in spoken if c} | {c for more in also for c in more}):
        if code == main:
            continue
        name = texts.SPEECH_NAMES.get(code, code)
        whole = [n for n, c in enumerate(spoken, 1) if c == code]            # clips mostly in it
        some = [n for n, more in enumerate(also, 1) if code in more]         # clips with sentences in it
        for numbers, every, one in ((whole, texts.SPEECH_CLIPS, texts.SPEECH),
                                    (some, texts.SPEECH_SOME_CLIPS, texts.SPEECH_SOME)):
            if numbers:
                rows.append(every.format(language=name, clips=", ".join(map(str, numbers))) if meta.get("clips")
                            else one.format(language=name))
    return "\n".join(rows)


def board_text(plan, shots: list[dict], draft_number: int | None, speech: str = "") -> str:
    rev = f" (לטיוטה {draft_number})" if draft_number else ""
    count = texts.BOARD_ONE if len(shots) == 1 else texts.BOARD_MANY.format(n=len(shots))
    lines = [texts.BOARD_HEAD.format(rev=rev, duration=plan.duration, count=count)]
    if plan.summary:
        lines.append(clip(plan.summary, 500))
    if plan.hooks:
        lines.append(texts.BOARD_HOOKS)
    elif plan.hook:
        lines.append(texts.BOARD_HOOK.format(hook=plan.hook))
    if speech:
        lines.append(speech)
    lines.append("")
    lines += [shot_line(shot) for shot in shots]
    if plan.outro:
        lines.append(texts.BOARD_OUTRO)
    return clip("\n".join(lines), 4000 - len(texts.BOARD_FOOT)) + "\n\n" + texts.BOARD_FOOT


def song_line(job: Job, ps, plan) -> str:
    """The song of a reel that is not made yet, and the part of it that will play; "" without one."""
    track, name = pipeline.job_track(job, ps)
    if track is None:
        return ""
    start = plan.music_start
    if start is None and plan.music == music_lib.UPLOADED:
        start = pipeline.upload_start(job)
    return texts.DRAFT_MUSIC.format(name=name, part=f" ({part_label(start)})" if start else "")


def _fixed_song(job: Job, choice: str) -> bool:
    return choice == music_lib.UPLOADED and bool(pipeline.upload_info(job).get("instagram"))


async def send_board(app: Application, state: JobState, note: str = "") -> None:
    """Shows the planned shots and waits (status REVIEW) for ✅ or a change."""
    jobs_dir = _jobs_dir(app)
    job = Job.open(jobs_dir, state.job_id)
    ps = _ps(app)
    state.status = REVIEW
    state.save(jobs_dir)
    shots, image = await asyncio.to_thread(pipeline.storyboard, job, ps)
    plan = pipeline.load_plan(job, ps)
    if note:
        await app.bot.send_message(state.chat_id, note)
    with image.open("rb") as fh:
        await app.bot.send_photo(state.chat_id, photo=fh, read_timeout=120, write_timeout=300)
    number = state.revisions + 2 if state.draft_message_id else None
    speech = speech_note(job, ps.language)
    music = song_line(job, ps, plan)
    msg = await app.bot.send_message(
        state.chat_id, board_text(plan, shots, number, "\n".join(filter(None, (speech, music)))),
        reply_markup=board_keyboard(state.job_id, plan, _fixed_song(job, plan.music)))
    fresh = JobState.load(jobs_dir, state.job_id)    # a button may have been pressed while we were sending
    if fresh is None:
        return
    old, fresh.board_message_id = fresh.board_message_id, msg.message_id
    state.board_message_id = msg.message_id
    fresh.save(jobs_dir)
    await remove_buttons(app.bot, state.chat_id, old)
    start_preview(app, state.job_id)


# ------------------------------------------------------------------------------- choosing the pattern
def part_button(place: str) -> InlineKeyboardButton:
    """✂️: which part of the song plays. `place` is a job, or the song that waits for one (song_place)."""
    return InlineKeyboardButton(texts.BTN_MUSIC_PART, callback_data=f"mcut:{place}")


def has_own_song(jobs_dir: Path, job_id: str) -> bool:
    return pipeline.uploaded_music(Job.open(jobs_dir, job_id)) is not None


def choose_keyboard(state: JobState, has_song: bool) -> InlineKeyboardMarkup:
    def button(name: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(texts.TEMPLATE_NAMES[name], callback_data=f"tpl:{state.job_id}:{name}")

    names = list(templates.TEMPLATES)
    rows = [[button(n) for n in names[i:i + 2]] for i in range(0, len(names) - 1, 2)]   # "free" goes last
    last = [InlineKeyboardButton(pattern_label(p), callback_data=f"tpl:{state.job_id}:{p['id']}")
            for p in prefs.patterns()] + [button("free")]
    rows += [last[i:i + 2] for i in range(0, len(last), 2)]
    if len(state.sources) > 1:
        rows.append([InlineKeyboardButton(("✓ " if state.order == key else "") + name,
                                          callback_data=f"ord:{state.job_id}:{key}")
                     for key, name in texts.ORDER_NAMES.items()])
    choices = [(True, texts.BTN_SILENT)]
    if any(p.get("silent") for p in prefs.patterns()):       # then "with speech" is a choice too
        choices = [(True, texts.BTN_SILENT_SHORT), (False, texts.BTN_SPEECH)]
    rows.append([InlineKeyboardButton(("✓ " if state.silent is value else "") + name,
                                      callback_data=f"sil:{state.job_id}:{'-' if state.silent is value else int(value)}")
                 for value, name in choices])
    if has_song:
        rows.append([part_button(state.job_id)])
    rows.append([InlineKeyboardButton(texts.BTN_CANCEL_COLLECT, callback_data=f"tpl:{state.job_id}:cancel")])
    return InlineKeyboardMarkup(rows)


async def offer(app: Application, job_id: str, sources: list[str], reply_to_msg: Message) -> None:
    """The footage is here: ask which pattern (and order) before working on it."""
    jobs_dir = _jobs_dir(app)
    state = JobState.load(jobs_dir, job_id)
    if state is None:
        return
    state.status, state.sources = CHOOSING, list(sources)
    state.save(jobs_dir)
    text = texts.CHOOSE + (texts.CHOOSE_ORDER if len(sources) > 1 else "")
    job = Job.open(jobs_dir, job_id)
    if pipeline.uploaded_music(job) is not None:
        text += texts.CHOOSE_SONG.format(name=pipeline.upload_name(job))
    await reply_to_msg.reply_text(text, reply_markup=choose_keyboard(state, has_own_song(jobs_dir, job_id)))


async def on_plan_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Pattern, order and no speech (tpl, ord, sil), the storyboard and its titles (sb, hk) and the cover picture
    (cov, cvs)."""
    query = update.callback_query
    action, job_id, choice = ((query.data or "").split(":", 2) + [""])[:3]
    jobs_dir = _jobs_dir(context)
    state = JobState.load(jobs_dir, job_id)
    if state is None:
        await query.answer(texts.GONE, show_alert=True)
        await remove_buttons(context.bot, query.message.chat_id, query.message.message_id)
        return
    wanted = {"tpl": (CHOOSING,), "ord": (CHOOSING,), "sil": (CHOOSING,), "sb": (REVIEW,), "hk": (REVIEW,),
              "cov": (DRAFT, SCHEDULED), "cvs": (DRAFT, SCHEDULED)}[action]
    if state.status not in wanted:
        busy = state.status in (QUEUED, WORKING, PUBLISHING)
        await query.answer(texts.BUSY if busy else texts.IN_REVIEW if state.status in (CHOOSING, REVIEW) else texts.GONE,
                           show_alert=True)
        return
    # an older storyboard (message ids only grow, so a newer one than the saved id is the one just sent)
    if action in ("sb", "hk") and query.message.message_id < (state.board_message_id or 0):
        await query.answer(texts.BOARD_OLD, show_alert=True)
        await remove_buttons(context.bot, query.message.chat_id, query.message.message_id)
        return
    await query.answer()
    chat_id, app = query.message.chat_id, context.application
    awaiting = context.bot_data["awaiting"]
    job = Job.open(jobs_dir, job_id)

    if action == "ord":
        if choice in texts.ORDER_NAMES and choice != state.order:
            state.order = choice
            state.save(jobs_dir)
            await query.edit_message_reply_markup(reply_markup=choose_keyboard(state, has_own_song(jobs_dir, job_id)))
    elif action == "sil":
        silent = {"1": True, "0": False}.get(choice)         # "-": pressed again, so as the pattern says
        if state.silent is not silent:
            state.silent = silent
            state.save(jobs_dir)
            await query.edit_message_reply_markup(reply_markup=choose_keyboard(state, has_own_song(jobs_dir, job_id)))
    elif action == "tpl":
        if choice == "cancel":
            await query.edit_message_text(texts.BOARD_CANCELLED + discard(context, job))
            return
        own = None if choice in templates.TEMPLATES else prefs.find_pattern(choice)
        if own is None and choice not in templates.TEMPLATES:       # deleted since the question was asked
            await query.message.reply_text(texts.PATTERN_GONE,
                                           reply_markup=choose_keyboard(state, has_own_song(jobs_dir, job_id)))
            return
        sources, state.sources = state.sources, []
        remember = bool(own and state.silent and not own.get("silent"))
        if remember:
            prefs.change_pattern(own["id"], silent=True)
            log.info("pattern %s: no speech from now on", own["id"])
        if state.silent is None:
            state.silent = bool(own and own.get("silent"))
        state.template, state.pattern = (templates.CUSTOM, own["text"]) if own else (choice, "")
        state.status = QUEUED
        state.save(jobs_dir)
        after = ""
        if prefs.preview():
            after = (texts.CHOSEN_NEXT if pipeline.uploaded_music(job) is None else
                     texts.CHOSEN_NEXT_SONG.format(name=pipeline.upload_name(job)))
        await query.edit_message_text(texts.CHOSEN.format(name=f"📌 {own['name']}" if own
                                                          else texts.TEMPLATE_NAMES[choice])
                                      + (texts.CHOSEN_SILENT if state.silent else "")
                                      + (texts.SILENT_REMEMBERED if remember else "") + after)
        task = (Task(job_id, chat_id, "new", source=sources[0]) if len(sources) == 1 else
                Task(job_id, chat_id, "new", sources=sources))
        await enqueue(app, task, query.message)
    elif action == "sb":
        await board_action(context, state, job, choice, query)
    elif action == "hk":
        plan = pipeline.load_plan(job, _ps(context))
        if choice.isdigit() and int(choice) < len(plan.hooks) and plan.hook != plan.hooks[int(choice)]:
            plan.hook = plan.hooks[int(choice)]
            job.write_json("plan.json", dict(job.read_json("plan.json"), hook=plan.hook, hooks=plan.hooks))
            await query.edit_message_reply_markup(
                reply_markup=board_keyboard(job_id, plan, _fixed_song(job, plan.music)))
    elif action == "cov":
        times, image = await asyncio.to_thread(pipeline.cover_choices, job)
        with image.open("rb") as fh:
            await context.bot.send_photo(chat_id, photo=fh, read_timeout=120, write_timeout=300)
        awaiting[chat_id] = ("cover", job_id)
        await query.message.reply_text(texts.COVER_ASK, reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton(str(n), callback_data=f"cvs:{job_id}:{at}") for n, at in enumerate(times, 1)]]))
    elif action == "cvs":
        state.cover = float(choice)
        state.save(jobs_dir)
        awaiting.pop(chat_id, None)
        await query.edit_message_text(texts.COVER_SET.format(at=at_time(state.cover)))


async def board_action(context, state: JobState, job: Job, choice: str, query) -> None:
    jobs_dir, app, chat_id = _jobs_dir(context), context.application, query.message.chat_id
    awaiting = context.bot_data["awaiting"]
    if choice == "ok":
        awaiting.pop(chat_id, None)
        state.status = QUEUED
        state.save(jobs_dir)
        for message_id in {query.message.message_id, state.board_message_id}:     # ✅ is under the song too
            await remove_buttons(context.bot, chat_id, message_id)
        await enqueue(app, Task(state.job_id, chat_id, "render"), query.message)
    elif choice == "ord":
        count = len(pipeline.load_plan(job, _ps(context)).segments)
        awaiting[chat_id] = ("order", state.job_id)
        await query.message.reply_text(texts.ASK_ORDER.format(count=count))
    elif choice == "fx":
        try:
            job.write_json("plan.json", pipeline.without_effects(job, _ps(context)))
        except ValueError as exc:
            log.warning("plain plan for %s: %s", state.job_id, exc)
            await query.message.reply_text(texts.ORDER_TOO_SHORT)
            return
        await send_board(app, state)
    elif choice == "x":
        awaiting.pop(chat_id, None)
        await remove_buttons(context.bot, chat_id, query.message.message_id)
        if job.file("draft.mp4").exists():        # a re-edit: the draft stays as it was
            _restore_plan(job)
            state.status, state.board_message_id, state.took = DRAFT, None, {}
            state.save(jobs_dir)
            await query.message.reply_text(texts.BOARD_BACK, reply_markup=draft_keyboard(state.job_id))
        else:
            await query.message.reply_text(texts.BOARD_CANCELLED + discard(context, job))


async def run_style(app: Application, task: Task) -> None:
    """Analyse a reference reel and send back its frame sheets, cut rhythm and transcript, and a pattern
    written from them to save."""
    job = Job.open(_jobs_dir(app), task.job_id)
    writes = _ps(app).editor == "claude"
    tracker, progress = _tracked(app, task, STYLE if writes else STYLE[:-1])
    proposal, problem = None, ""
    redraw = asyncio.create_task(_redraw(app, task, tracker))
    memory.on_wait.set(tracker.waiting)
    try:
        try:
            ref = await asyncio.to_thread(reference.analyze, job.path, task.source, _ps(app), progress)
            if writes:
                progress("pattern")
                try:
                    proposal = await asyncio.to_thread(reference.write_pattern, job.path, ref, _ps(app), task.feedback)
                except Exception as exc:                    # the analysis is still worth sending
                    log.exception("no pattern from %s", task.job_id)
                    problem = texts.OUT_OF_MEMORY if isinstance(exc, media.MemoryShort) else clip(str(exc), 500)
        finally:
            redraw.cancel()
    except stop.Stopped:
        log.info("stopped %s", task)
        await set_status(app.bot, task.chat_id, task.status_message_id, texts.STOPPED_STYLE)
        job.cleanup()
        return
    except Exception as exc:
        log.exception("style analysis failed for %s", task.job_id)
        error = texts.OUT_OF_MEMORY if isinstance(exc, media.MemoryShort) else clip(str(exc), 700)
        if "instagram" in task.source.lower():
            error += texts.STYLE_LOGIN
        await set_status(app.bot, task.chat_id, task.status_message_id, texts.STYLE_FAILED.format(error=error))
        job.cleanup()
        return
    try:
        await send_style(app, task.chat_id, ref)
        if proposal:
            await propose_pattern(app, task.chat_id, proposal)
        elif problem:
            await app.bot.send_message(task.chat_id, texts.PATTERN_NOT_WRITTEN.format(error=problem))
        log.info("done %s → %s (%s)", task, "pattern proposed" if proposal else "analysis sent, no pattern",
                 _seconds(tracker.durations()))
        try:
            await app.bot.delete_message(task.chat_id, task.status_message_id)
        except TelegramError:
            pass
    finally:
        job.cleanup()


def style_report(ref: reference.Reference) -> str:
    info = ref.info
    cuts = (texts.STYLE_CUTS.format(times=", ".join(f"{t:g}" for t in ref.cuts)) if ref.cuts
            else texts.STYLE_NO_CUTS)
    if not info.has_audio:
        audio = texts.STYLE_AUDIO_NONE
    elif not ref.words:
        audio = texts.STYLE_AUDIO_SILENT
    else:
        audio = texts.STYLE_AUDIO_WORDS.format(count=len(ref.words))
    return texts.STYLE_REPORT.format(
        duration=info.duration, width=info.width, height=info.height,
        orientation=texts.ORIENTATION.get(info.orientation, info.orientation), fps=info.fps,
        shots=ref.shots, average=ref.average_shot, cuts=clip(cuts, 1500), audio=audio,
        sheets=len(ref.sheets), interval=ref.interval)


async def send_style(app: Application, chat_id: int, ref: reference.Reference) -> None:
    await app.bot.send_message(chat_id, style_report(ref))
    transcript = ref.transcript()
    if transcript:
        await app.bot.send_message(chat_id, texts.STYLE_TRANSCRIPT.format(text=clip(transcript, 3800)))
    for i, sheet in enumerate(ref.sheets, 1):
        with sheet.open("rb") as fh:   # as a file, not a photo: Telegram would shrink the sheet
            await app.bot.send_document(chat_id, document=fh, filename=f"style_{i}.jpg",
                                        caption=f"🖼️ {i}/{len(ref.sheets)}", read_timeout=120, write_timeout=300)


# ------------------------------------------------------------------------------- the owner's patterns
def _pattern_button(text: str, action: str, pattern_id: str = "") -> InlineKeyboardButton:
    return InlineKeyboardButton(text, callback_data=f"pt:{action}:{pattern_id}")


async def propose_pattern(app: Application, chat_id: int, found: reference.Pattern) -> None:
    kept = prefs.propose(found.name, found.text, found.silent)
    text = texts.PATTERN_PROPOSED.format(name=kept["name"], text=_pattern_text(kept))
    if found.missing:
        text += texts.PATTERN_MISSING.format(items="\n".join(f"• {clip(m, 150)}" for m in found.missing))
    await app.bot.send_message(chat_id, text, reply_markup=InlineKeyboardMarkup([
        [_pattern_button(texts.BTN_PATTERN_SAVE, "save", kept["id"]),
         _pattern_button(texts.BTN_PATTERN_SAVE_AS, "name", kept["id"])],
        [_pattern_button(texts.BTN_PATTERN_NO, "no", kept["id"])]]))


def pattern_label(pattern: dict) -> str:
    return f"📌 {pattern['name']}" + (" 🔇" if pattern.get("silent") else "")


def _pattern_text(pattern: dict) -> str:
    return pattern["text"] + (texts.PATTERN_SILENT if pattern.get("silent") else "")


def pattern_keyboard(pattern: dict) -> InlineKeyboardMarkup:
    pattern_id, silent = pattern["id"], pattern.get("silent")
    return InlineKeyboardMarkup([
        [_pattern_button(texts.BTN_PATTERN_RENAME, "name", pattern_id),
         _pattern_button(texts.BTN_PATTERN_TEXT, "text", pattern_id),
         _pattern_button(texts.BTN_PATTERN_DELETE, "del", pattern_id)],
        [_pattern_button(texts.BTN_PATTERN_SILENT.format(on="כן" if silent else "לא"), "loud" if silent else "mute",
                         pattern_id)],
        [_pattern_button(texts.BTN_PATTERN_LIST, "list")]])


def pattern_list() -> tuple[str, InlineKeyboardMarkup | None]:
    own = prefs.patterns()
    if not own:
        return texts.PATTERN_NONE, None
    buttons = [_pattern_button(pattern_label(p), "show", p["id"]) for p in own]
    return texts.PATTERN_LIST, InlineKeyboardMarkup([buttons[i:i + 2] for i in range(0, len(buttons), 2)])


def _keep_pattern(name: str, text: str, pattern_id: str = "", silent: bool = False) -> tuple[str, InlineKeyboardMarkup | None]:
    """Save a pattern → what to tell the owner."""
    saved = prefs.add_pattern(name, text, pattern_id, silent)
    if saved is None:
        return texts.PATTERN_FULL.format(n=prefs.MAX_PATTERNS), None
    prefs.drop_proposed(saved["id"])
    log.info("pattern %s saved (%d now)", saved["id"], len(prefs.patterns()))
    return _pattern_saved(saved)


def _pattern_saved(saved: dict) -> tuple[str, InlineKeyboardMarkup]:
    return (texts.PATTERN_SAVED.format(name=pattern_label(saved).removeprefix("📌 "), text=_pattern_text(saved)),
            pattern_keyboard(saved))


async def on_pattern_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """pt:<action>:<id>: a proposed pattern (save, name, no) and the saved ones (list, show, name, text, del, and
    mute / loud: nobody speaks in its reels)."""
    query = update.callback_query
    _, action, pattern_id = ((query.data or "").split(":", 2) + ["", ""])[:3]
    chat_id, awaiting = query.message.chat_id, context.bot_data["awaiting"]
    saved, proposed = prefs.find_pattern(pattern_id), prefs.find_proposed(pattern_id)
    known = {"list": True, "save": proposed, "no": proposed, "name": saved or proposed}.get(action, saved)
    if not known:
        await query.answer(texts.PATTERN_GONE, show_alert=True)
        await remove_buttons(context.bot, chat_id, query.message.message_id)
        return
    await query.answer()
    if action == "save":
        text, keyboard = _keep_pattern(proposed["name"], proposed["text"], pattern_id,
                                       bool(proposed.get("silent")))
        if keyboard is None:                           # full: the proposal keeps its buttons
            await query.message.reply_text(text)
        else:
            await query.edit_message_text(text, reply_markup=keyboard)
    elif action == "no":
        prefs.drop_proposed(pattern_id)
        await query.edit_message_text(texts.PATTERN_REFUSED)
    elif action == "list":
        text, keyboard = pattern_list()
        await query.edit_message_text(text, reply_markup=keyboard)
    elif action in ("show", "mute", "loud"):
        if action != "show":
            if bool(saved.get("silent")) == (action == "mute"):       # pressed twice: nothing to redraw
                return
            saved = prefs.change_pattern(pattern_id, silent=action == "mute")
            log.info("pattern %s: %s", pattern_id, "no speech from now on" if saved["silent"] else "with speech again")
        await query.edit_message_text(texts.PATTERN_SHOW.format(name=saved["name"], text=_pattern_text(saved)),
                                      reply_markup=pattern_keyboard(saved))
    elif action == "name":
        awaiting[chat_id] = ("pattern_name", pattern_id)
        await query.message.reply_text(texts.PATTERN_ASK_NAME.format(n=prefs.NAME_LENGTH))
    elif action == "text":
        awaiting[chat_id] = ("pattern_text", pattern_id)
        await query.message.reply_text(texts.PATTERN_ASK_TEXT)
        await context.bot.send_message(chat_id, saved["text"])
    elif action == "del":
        prefs.drop_pattern(pattern_id)
        log.info("pattern %s deleted (%d left)", pattern_id, len(prefs.patterns()))
        await query.edit_message_text(texts.PATTERN_DELETED.format(**saved))


async def pattern_answer(msg: Message, kind: str, pattern_id: str, text: str) -> None:
    """The new name or text the owner was asked for."""
    proposed = prefs.find_proposed(pattern_id)
    if kind == "pattern_name" and proposed and not prefs.find_pattern(pattern_id):
        answer, keyboard = _keep_pattern(text, proposed["text"], pattern_id, bool(proposed.get("silent")))
    else:
        changed = prefs.change_pattern(pattern_id, **{"name" if kind == "pattern_name" else "text": text})
        answer, keyboard = _pattern_saved(changed) if changed else (texts.PATTERN_GONE, None)
    await msg.reply_text(answer, reply_markup=keyboard)


# ------------------------------------------------------------------------------- publishing
def instagram_song(job: Job) -> dict | None:
    """The song of Instagram's that the draft was made with (run.draft), for Instagram to add when it is published."""
    try:
        return job.read_json("draft.json").get("instagram_audio") or None
    except (OSError, ValueError, AttributeError):
        return None


async def do_publish(app: Application, job_id: str, *, note: str = "") -> None:
    jobs_dir = _jobs_dir(app)
    state = JobState.load(jobs_dir, job_id)
    if state is None:
        return
    cancel_schedule(app, job_id)
    state.status = PUBLISHING
    state.scheduled_at = None
    state.save(jobs_dir)
    job = Job.open(jobs_dir, job_id)
    log.info("publishing %s", job_id)
    status = await app.bot.send_message(state.chat_id, (note + "\n" if note else "") + texts.STAGES["container"],
                                        reply_parameters=reply_to(state.draft_message_id))
    progress = _progress(app, state.chat_id, status.message_id)
    try:
        cfg = IGConfig.from_env()
        video, song = job.file("draft.mp4"), instagram_song(job)
        if song:                              # Instagram adds the song itself: send the reel without it
            video = job.file("publish.mp4")
        res = await asyncio.to_thread(publish_reel, cfg, video, state.caption, progress=progress,
                                      cover=state.cover, audio=song)
    except Exception as exc:
        log.exception("publish failed for %s", job_id)
        state.status = DRAFT
        state.save(jobs_dir)
        await set_status(app.bot, state.chat_id, status.message_id,
                         texts.PUBLISH_FAILED.format(error=clip(str(exc), 800))
                         + (texts.PUBLISH_FAILED_SONG if instagram_song(job) else ""))
        await remove_buttons(app.bot, state.chat_id, state.draft_message_id)
        await app.bot.send_message(state.chat_id, "👇", reply_markup=draft_keyboard(job_id))
        return
    log.info("done %s → published", job_id)
    remember_reel(state, job, res)
    job.cleanup()   # published: nothing to keep
    app.bot_data.setdefault("published", {})[job_id] = res.get("permalink") or ""    # for the edit screen
    await set_status(app.bot, state.chat_id, status.message_id,
                     texts.PUBLISHED.format(link=res.get("permalink") or "(הלינק לא זמין עדיין)"))
    await remove_buttons(app.bot, state.chat_id, state.draft_message_id)


# ------------------------------------------------------------------------------- how the published reels do
def remember_reel(state: JobState, job: Job, published: dict) -> None:
    """What the reel was made of, for its report: the job's folder is about to be deleted."""
    try:
        def read(name: str) -> dict:
            try:
                return job.read_json(name)
            except (OSError, ValueError):
                return {}
        plan, draft = read("plan.json"), read("draft.json")
        own = next((p["name"] for p in prefs.patterns() if p["text"] == state.pattern), None) if state.pattern else None
        reports.add({
            "id": published["media_id"], "link": published.get("permalink") or "", "at": time.time(),
            "title": plan.get("hook") or reports.title_of(state.caption),
            "template": f"📌 {own}" if own else texts.TEMPLATE_NAMES.get(state.template, texts.TEMPLATE_NAMES["free"]),
            "seconds": draft.get("duration") or 0, "shots": len(plan.get("segments") or []),
            "song": bool(draft.get("music") or draft.get("instagram_audio")),
            "speech": not read("meta.json").get("silent")})
    except Exception:                     # it is published; only its report would know less
        log.exception("the published reel was not added to the reports")


def _read_numbers(reel: dict) -> dict | None:
    """Its numbers now; None when it is not on Instagram any more."""
    cfg = IGConfig.from_env()
    try:
        found = insights.metrics(cfg, reel["id"])
    except insights.NoAccess:
        raise
    except PublishError as exc:
        if exc.code == insights.BAD_REQUEST and not insights.exists(cfg, reel["id"]):
            log.info("reel %s is not on Instagram any more", reel["id"])
            return None
        raise
    log.info("numbers of reel %s (%.1f days): %s", reel["id"], (time.time() - reel["at"]) / reports.DAY, found)
    return {**found, "read": time.time()}


async def collect_numbers(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Hourly: the numbers that are due, and a report on a reel that is 3 days old."""
    app = context.application
    try:
        reports.merge(await asyncio.to_thread(lambda: insights.recent(IGConfig.from_env())))
        for reel in reports.load():
            for day in reports.due(reel):
                try:
                    found = await asyncio.to_thread(_read_numbers, reel)
                except insights.NoAccess:
                    raise
                except PublishError as exc:        # only this one: tried again in an hour
                    log.warning("the numbers of reel %s were not read: %s", reel["id"], exc)
                    continue
                await numbers_open(app, True)
                if found is None:
                    reports.update(reel["id"], gone=True)
                elif day:
                    reports.update(reel["id"], checks={str(day): found})
                else:
                    reports.update(reel["id"], now=found)
    except insights.NoAccess as exc:
        log.warning("Instagram does not let the bot read numbers: %s", exc)
        await numbers_open(app, False)
    except (PublishError, OSError) as exc:
        log.warning("the reels' numbers were not read: %s", exc)
    await send_reports(app)


async def numbers_open(app: Application, allowed: bool) -> None:
    """Tell the owner once that the permission is missing, and once that it works."""
    if prefs.load().get("numbers") == allowed:
        return
    prefs.save(numbers=allowed)
    for chat_id in _bs(app).allowed_users:
        await app.bot.send_message(chat_id, texts.NUMBERS_OPEN if allowed else texts.NUMBERS_CLOSED)


async def send_reports(app: Application) -> None:
    if not 9 <= datetime.now(_bs(app).timezone).hour < 21:
        return                            # in the morning
    reels = reports.load()
    for reel in reels:
        if reel.get("reported") or reel.get("gone") or not reports.at_first(reel):
            continue
        reports.update(reel["id"], reported=True)
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(texts.BTN_OPEN_REEL, url=reel["link"])]]) \
            if reel.get("link") else None
        text = reports.report(reel, [e for e in reels if e is not reel and not e.get("gone")])
        for chat_id in _bs(app).allowed_users:
            await app.bot.send_message(chat_id, text, reply_markup=keyboard)
        log.info("sent the report of reel %s", reel["id"])


async def cmd_report(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """All the latest reels, with the numbers of this moment."""
    msg = await update.effective_message.reply_text(texts.REPORT_READING)
    note = ""
    try:
        reports.merge(await asyncio.to_thread(lambda: insights.recent(IGConfig.from_env())))
        shown = [e for e in reports.load() if not e.get("gone")][:10]
        if shown:                         # the first alone: without permission one question is enough
            async def read(some: list[dict]) -> list:
                return await asyncio.gather(*(asyncio.to_thread(_read_numbers, e) for e in some),
                                            return_exceptions=True)
            first = await read(shown[:1])
            if isinstance(first[0], insights.NoAccess):
                raise first[0]
            worked = False
            for reel, found in zip(shown, first + await read(shown[1:])):
                if isinstance(found, BaseException):
                    log.warning("no numbers of reel %s: %s", reel["id"], found)
                elif found is None:
                    reports.update(reel["id"], gone=True)
                else:
                    reports.update(reel["id"], now=found)
                    worked = True
            if worked:
                prefs.save(numbers=True)
    except insights.NoAccess:
        prefs.save(numbers=False)
        await msg.edit_text(texts.NUMBERS_CLOSED)
        return
    except (PublishError, OSError) as exc:
        log.warning("the reels' numbers were not read: %s", exc)
        note = "\n\n" + texts.REPORT_OLD.format(error=html.escape(clip(str(exc), 300)))
    await msg.edit_text(reports.summary(reports.load(), html.escape, _bs(context).timezone) + note, parse_mode="HTML")


def cancel_schedule(app: Application, job_id: str) -> None:
    if app.job_queue:
        for j in app.job_queue.get_jobs_by_name(f"publish:{job_id}"):
            j.schedule_removal()


async def _scheduled_publish(context: ContextTypes.DEFAULT_TYPE) -> None:
    await do_publish(context.application, context.job.data)


def schedule(app: Application, job_id: str, when: datetime) -> None:
    cancel_schedule(app, job_id)
    app.job_queue.run_once(_scheduled_publish, when=when, data=job_id, name=f"publish:{job_id}")
    log.info("%s: scheduled for %s", job_id, when.isoformat(timespec="minutes"))


# ------------------------------------------------------------------------------- handlers
async def only_owner(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs before every handler. Only the owner, only in a private chat; everything else is dropped
    without a reply (strangers do not even learn the bot works). Added to a group or channel → leave it."""
    chat, user = update.effective_chat, update.effective_user
    if chat is not None and chat.type != ChatType.PRIVATE:
        log.warning("ignored update from %s chat %s; leaving it", chat.type, chat.id)
        try:
            await context.bot.leave_chat(chat.id)
        except TelegramError:
            pass
        raise ApplicationHandlerStop
    if user is None or user.id not in _bs(context).allowed_users:
        log.warning("ignored update from user %s", user.id if user else "?")
        raise ApplicationHandlerStop
    log.info("owner: %s", describe_update(update))


def describe_update(update: Update) -> str:
    """What the owner sent or pressed, for the log: the kind and the size, never the words."""
    query, msg = update.callback_query, update.effective_message
    if query is not None:
        return f"button {clip(query.data or '?', 64)}"
    if msg is None:
        return "update without a message"
    text = msg.text or ""
    if text.startswith("/"):
        return f"command {clip(text.split()[0], 40)}"
    if text:
        what = f"text, {len(text)} characters"
    else:
        what = "a message of another kind"
        for kind in ("video", "voice", "audio", "document", "photo"):
            found = getattr(msg, kind, None)
            if found:
                size = getattr(found[-1] if kind == "photo" else found, "file_size", None) or 0
                what = f"{kind}, {size / 1e6:.1f} MB"
                break
    return what + (" (a reply)" if msg.reply_to_message else "")


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(texts.HELP)


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    gone = context.bot_data["awaiting"].pop(update.effective_chat.id, None)
    if drop_collect(context, update.effective_chat.id):
        await update.effective_message.reply_text(texts.COLLECT_CANCELLED)
        return
    busy = context.bot_data.get("busy")
    if not gone and busy is not None and not busy.stop.is_set():       # nothing else to cancel: the work itself
        await stop_task(context.application, busy)
        await update.effective_message.reply_text(texts.STOPPING)
        return
    await update.effective_message.reply_text(texts.CANCELLED if gone else texts.NOTHING_TO_CANCEL)


async def cmd_pattern(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/pattern <text> adds one of the owner's own reel patterns, /pattern lists them (see, change, delete)."""
    msg = update.effective_message
    _, *rest = (msg.text or "").split(maxsplit=1)
    if rest and rest[0].strip() not in ("מחק", "delete"):
        text, keyboard = _keep_pattern(prefs.FIRST_NAME, rest[0])
    else:
        text, keyboard = pattern_list()
    await msg.reply_text(text, reply_markup=keyboard)


async def cmd_preview(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    on = not prefs.preview()
    prefs.save(preview=on)
    await update.effective_message.reply_text(texts.PREVIEW_ON if on else texts.PREVIEW_OFF)


async def cmd_igcheck(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Is the Instagram token still good? Reads the account and the quota, publishes nothing."""
    msg = update.effective_message
    try:
        info = await asyncio.to_thread(lambda: account(IGConfig.from_env()))
    except Exception as exc:
        await msg.reply_text(texts.IG_FAILED.format(error=clip(str(exc), 600)))
        return
    try:
        n = len(await asyncio.to_thread(_instagram_songs, ""))
        songs = texts.IG_OK_SONGS.format(n=n) if n else texts.IG_EMPTY_SONGS
    except PublishError as exc:
        songs = texts.IG_NO_SONGS.format(error=clip(str(exc), 300))
    try:
        reels = await asyncio.to_thread(lambda: insights.recent(IGConfig.from_env()))
        if reels:
            await asyncio.to_thread(_read_numbers, reels[0])
            songs += texts.IG_OK_NUMBERS
    except PublishError as exc:
        songs += texts.IG_NO_NUMBERS if isinstance(exc, insights.NoAccess) else \
            texts.IG_FAILED_NUMBERS.format(error=clip(str(exc), 300))
    await msg.reply_text(texts.IG_OK.format(username=info.get("username"), count=info.get("media_count"),
                                            used=info.get("quota_used"), total=info.get("quota_total")) + songs)


async def cmd_style(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    link = URL.search(msg.text or "")
    if not link:
        await msg.reply_text(texts.STYLE_NEED_LINK)
        return
    await enqueue_style(context, msg, link.group(0), note=(msg.text or "").partition(" ")[2])


async def enqueue_style(context: ContextTypes.DEFAULT_TYPE, msg: Message, source: str, job: Job | None = None,
                        note: str = "") -> None:
    """note: what the owner wrote with the reference, i.e. what they like in it."""
    note = clip(" ".join(URL.sub(" ", STYLE_WORD.sub("", note)).split()), 500)
    job = job or Job.create(_jobs_dir(context))     # no state.json: nothing to approve, swept if left over
    await enqueue(context.application, Task(job.id, msg.chat_id, "style", source=source, feedback=note), msg)


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    tz = _bs(context).timezone
    lines = []
    busy: Task | None = context.bot_data.get("busy")
    if busy:
        lines.append(f"⚙️ עובד עכשיו על {busy.job_id}")
    queued = context.bot_data["queue"].qsize()
    if queued:
        lines.append(f"⏳ בתור: {queued}")
    for st in all_states(_jobs_dir(context)):
        if st.status == SCHEDULED and st.scheduled_at:
            lines.append(f"🕒 {st.job_id}: {describe(datetime.fromtimestamp(st.scheduled_at, tz), tz)}")
        elif st.status == DRAFT:
            lines.append(f"🎬 {st.job_id}: טיוטה מחכה לאישור")
        elif st.status == REVIEW:
            lines.append(f"📋 {st.job_id}: תכנון שוטים מחכה לאישור")
        elif st.status == CHOOSING:
            lines.append(f"❓ {st.job_id}: מחכה לבחירת תבנית")
    await update.effective_message.reply_text("\n".join(lines) or texts.STATUS_EMPTY)


async def fetch_telegram_file(context: ContextTypes.DEFAULT_TYPE, file_id: str, target: Path) -> None:
    tg_file = await context.bot.get_file(file_id, read_timeout=300)
    saved = Path(tg_file.file_path or "")
    if _bs(context).local_mode and saved.is_absolute():
        # Local Bot API server: the file is already on the shared volume. Take it from there
        # (a clear error if it cannot be read, instead of an HTTP 404) and free the server's copy.
        await asyncio.to_thread(shutil.copyfile, saved, target)
        try:
            saved.unlink(missing_ok=True)
            log.info("took a file of %.1f MB from the Bot API server and deleted its copy there",
                     target.stat().st_size / 1e6)
        except OSError:
            log.warning("could not delete %s on the Bot API server volume", saved)
    else:
        await tg_file.download_to_drive(target, read_timeout=600)


async def on_video(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    video = msg.video or msg.document
    limit = _bs(context).max_download_mb
    if (video.file_size or 0) > limit * 1_000_000:
        await msg.reply_text(texts.TOO_BIG.format(limit=limit))
        return
    style = bool(STYLE_WORD.match(msg.caption or ""))
    if not style and (msg.chat_id in _collect(context) or msg.media_group_id):
        await add_clip(context, msg, video)
        return
    job = Job.create(_jobs_dir(context))
    if not style:
        JobState(job.id, msg.chat_id, instruction=(msg.caption or "").strip()).save(_jobs_dir(context))
    ext = Path(getattr(video, "file_name", None) or "clip.mp4").suffix.lower() or ".mp4"
    target = job.file(f"upload{ext}")
    try:
        await fetch_telegram_file(context, video.file_id, target)
    except (TelegramError, OSError) as exc:
        job.cleanup()
        if "too big" in str(exc).lower():
            await msg.reply_text(texts.TOO_BIG.format(limit=limit))
        else:
            await msg.reply_text(texts.DOWNLOAD_FAILED.format(error=exc))
        return
    if style:
        await enqueue_style(context, msg, str(target), job, note=msg.caption or "")
        return
    if pipeline.uploaded_music(job) is None:       # not one that was sent while the videos came in
        take_next_music(context, job)
    await offer(context.application, job.id, [str(target)], msg)


async def revise_with(context, state: JobState, msg: Message, feedback: str) -> None:
    """Re-edit a draft, or re-plan the shots waiting for approval, with the owner's words (as after 🔁)."""
    if state.status not in (DRAFT, SCHEDULED, REVIEW):
        await msg.reply_text(texts.BUSY)
        return
    jobs_dir = _jobs_dir(context)
    cancel_schedule(context.application, state.job_id)
    state.status, state.scheduled_at = QUEUED, None
    state.save(jobs_dir)
    await enqueue(context.application, Task(state.job_id, msg.chat_id, "revise", feedback=feedback), msg)


async def on_loose_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """"זה תיקון לטיוטה?" → the draft chosen gets the text as feedback."""
    query = update.callback_query
    await query.answer()
    text = context.bot_data.setdefault("loose", {}).pop(query.message.chat_id, None)
    state = JobState.load(_jobs_dir(context), (query.data or "").partition(":")[2])
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except TelegramError:
        pass
    if state is None:
        await query.message.reply_text(texts.GONE)
        return
    if not text:
        await query.message.reply_text(texts.LOOSE_GONE)
        return
    await revise_with(context, state, query.message, text)


# ------------------------------------------------------------------------------- several clips, one reel
def _collect(context) -> dict:
    """chat → clips being gathered after "כמה סרטונים" / /multi: {"job_id", "sources"}."""
    return context.bot_data.setdefault("collect", {})


def _albums(context) -> dict:
    """media_group_id → an album's clips arriving one message at a time."""
    return context.bot_data.setdefault("albums", {})


def collect_keyboard(job_id: str, n: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(texts.BTN_EDIT_ALL.format(n=n), callback_data=f"mmgo:{job_id}"),
                                  InlineKeyboardButton(texts.BTN_CANCEL_COLLECT, callback_data=f"mmx:{job_id}")]])


async def cmd_multi(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    await start_collect(context, msg, " ".join((msg.text or "").split()[1:]))


async def start_collect(context, msg: Message, instruction: str) -> None:
    current = _collect(context).get(msg.chat_id)
    if current:
        await msg.reply_text(texts.COLLECT_ALREADY.format(n=len(current["sources"])),
                             reply_markup=collect_keyboard(current["job_id"], len(current["sources"])))
        return
    jobs_dir = _jobs_dir(context)
    job = Job.create(jobs_dir)
    JobState(job.id, msg.chat_id, instruction=instruction).save(jobs_dir)
    _collect(context)[msg.chat_id] = {"job_id": job.id, "sources": []}
    await msg.reply_text(texts.COLLECT_START, reply_markup=collect_keyboard(job.id, 0))


def drop_collect(context, chat_id: int) -> bool:
    current = _collect(context).pop(chat_id, None)
    if not current:
        return False
    jobs_dir = _jobs_dir(context)
    if JobState.load(jobs_dir, current["job_id"]):
        discard(context, Job.open(jobs_dir, current["job_id"]))
    return True


async def add_note(context, group: dict, msg: Message, text: str) -> None:
    """Text while gathering clips: (more of) the instruction for the reel."""
    if not text:
        return
    jobs_dir = _jobs_dir(context)
    state = JobState.load(jobs_dir, group["job_id"])
    if state is None:
        return
    state.instruction = f"{state.instruction}\n{text}".strip()
    state.save(jobs_dir)
    if group.get("album") is None:
        await msg.reply_text(texts.COLLECT_NOTE.format(text=clip(state.instruction, 500)),
                             reply_markup=collect_keyboard(group["job_id"], len(group["sources"])))


async def add_clip(context, msg: Message, video, link: str = "", note: str = "") -> None:
    """One more clip for a several-clip reel: from an album (starts by itself a moment after its last
    video) or while gathering after "כמה סרטונים" (starts on 🎬 / "סיימתי")."""
    jobs_dir = _jobs_dir(context)
    group = _collect(context).get(msg.chat_id)
    if group is None:                                    # an album outside gathering mode
        albums = _albums(context)
        group = albums.get(msg.media_group_id)
        if group is None:
            job = Job.create(jobs_dir)
            JobState(job.id, msg.chat_id).save(jobs_dir)
            group = {"job_id": job.id, "sources": [], "album": msg.media_group_id, "pending": 0,
                     "last": time.monotonic(), "first": msg}
            albums[msg.media_group_id] = group
            context.application.create_task(_start_album(context.application, msg.media_group_id))
    if len(group["sources"]) >= pipeline.MAX_CLIPS:
        if group.get("album") is None:
            await msg.reply_text(texts.COLLECT_TOO_MANY.format(max=pipeline.MAX_CLIPS),
                                 reply_markup=collect_keyboard(group["job_id"], len(group["sources"])))
        return
    await add_note(context, group, msg, note if link else (msg.caption or "").strip())
    if link:
        group["sources"].append(link)
    else:
        limit = _bs(context).max_download_mb
        if (video.file_size or 0) > limit * 1_000_000:
            await msg.reply_text(texts.TOO_BIG.format(limit=limit))
            return
        ext = Path(getattr(video, "file_name", None) or "clip.mp4").suffix.lower() or ".mp4"
        target = jobs_dir / group["job_id"] / f"upload_{msg.message_id}{ext}"
        group["pending"] = group.get("pending", 0) + 1
        try:
            await fetch_telegram_file(context, video.file_id, target)
        except (TelegramError, OSError) as exc:
            too_big = "too big" in str(exc).lower()
            await msg.reply_text(texts.TOO_BIG.format(limit=limit) if too_big else texts.DOWNLOAD_FAILED.format(error=exc))
            return
        finally:
            group["pending"] -= 1
            group["last"] = time.monotonic()
        group["sources"].append(str(target))
    if group.get("album") is None:
        n = len(group["sources"])
        await msg.reply_text(texts.COLLECT_GOT.format(n=n), reply_markup=collect_keyboard(group["job_id"], n))


async def _start_album(app: Application, album: str) -> None:
    albums = app.bot_data.setdefault("albums", {})
    while True:
        await asyncio.sleep(0.5)
        group = albums.get(album)
        if group is None:
            return
        if not group["pending"] and time.monotonic() - group["last"] >= ALBUM_WAIT:
            break
    albums.pop(album, None)
    first: Message = group["first"]
    if not group["sources"]:
        discard(app, Job.open(_jobs_dir(app), group["job_id"]))
        return
    if len(group["sources"]) > 1:
        await first.reply_text(texts.ALBUM_GOT.format(n=len(group["sources"])))
    await start_clips(app, group["job_id"], group["sources"], first)


async def finish_collect(context, chat_id: int, reply_to: Message) -> None:
    group = _collect(context).get(chat_id)
    if group is None:
        return
    if not group["sources"]:
        await reply_to.reply_text(texts.COLLECT_EMPTY, reply_markup=collect_keyboard(group["job_id"], 0))
        return
    _collect(context).pop(chat_id, None)
    await start_clips(context.application, group["job_id"], group["sources"], reply_to)


async def start_clips(app: Application, job_id: str, sources: list[str], reply_to: Message) -> None:
    jobs_dir = _jobs_dir(app)
    job = Job.open(jobs_dir, job_id)
    if pipeline.uploaded_music(job) is None:       # not one that was sent while the videos came in
        take_next_music(app, job)
    await offer(app, job_id, sources, reply_to)


async def on_collect_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    action, _, job_id = (query.data or "").partition(":")
    group = _collect(context).get(query.message.chat_id)
    await query.answer()
    if group is None or group["job_id"] != job_id:
        await query.edit_message_reply_markup(reply_markup=None)
        return
    if action == "mmx":
        drop_collect(context, query.message.chat_id)
        await query.edit_message_text(texts.COLLECT_CANCELLED)
        return
    if group["sources"]:
        await query.edit_message_reply_markup(reply_markup=None)
    await finish_collect(context, query.message.chat_id, query.message)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    await handle_text(context, msg, (msg.text or "").strip())


VOICE_MAX_SECONDS = 180


async def on_voice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A voice message is the same as typing its words: whisper turns it into text, the bot shows what it
    heard, then treats it like a text message (an answer the bot waits for, a reply to a draft, ...)."""
    msg = update.effective_message
    voice = msg.voice
    length = voice.duration or 0
    length = length.total_seconds() if hasattr(length, "total_seconds") else length   # PTB: int now, timedelta later
    if length > VOICE_MAX_SECONDS:
        await msg.reply_text(texts.VOICE_TOO_LONG.format(minutes=VOICE_MAX_SECONDS // 60))
        return
    note = await msg.reply_text(texts.VOICE_LISTENING)
    folder = _jobs_dir(context) / "voice"
    folder.mkdir(parents=True, exist_ok=True)
    src = folder / f"{msg.chat_id}_{msg.message_id}.ogg"
    try:
        await fetch_telegram_file(context, voice.file_id, src)
        loop = asyncio.get_running_loop()
        memory.on_wait.set(lambda on: asyncio.run_coroutine_threadsafe(
            set_status(context.bot, msg.chat_id, note.message_id,
                       texts.WAITING_MEMORY if on else texts.VOICE_LISTENING), loop) and None)
        async with context.bot_data.setdefault("voice_lock", asyncio.Lock()):   # one at a time beside the pipeline
            text = await asyncio.to_thread(transcribe_lib.speech_to_text, src, _ps(context))
    except Exception as exc:
        log.warning("voice message not transcribed: %s", exc)
        error = texts.OUT_OF_MEMORY if isinstance(exc, media.MemoryShort) else clip(str(exc), 300)
        await note.edit_text(texts.VOICE_FAILED.format(error=error))
        return
    finally:
        src.unlink(missing_ok=True)
    if not text:
        await note.edit_text(texts.VOICE_EMPTY)
        return
    await note.edit_text(texts.VOICE_HEARD.format(text=clip(text, 3500)))
    await handle_text(context, msg, text, spoken=True)


async def on_dictated_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A voice message while a caption was expected: the caption, or what to change in the reel?"""
    query = update.callback_query
    await query.answer()
    _, choice, job_id = (query.data or "::").split(":", 2)
    held = context.bot_data.setdefault("dictated", {}).pop(query.message.chat_id, None)
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except TelegramError:
        pass
    state = JobState.load(_jobs_dir(context), job_id)
    if state is None:
        await query.message.reply_text(texts.GONE)
    elif held is None or held[0] != job_id:
        await query.message.reply_text(texts.LOOSE_GONE)
    elif choice == "re":
        await revise_with(context, state, query.message, held[1])
    else:
        await save_caption(context, state, query.message, held[1])


async def save_caption(context, state: JobState, msg: Message, caption: str) -> None:
    state.caption = caption
    state.save(_jobs_dir(context))
    many = len(HASHTAG.findall(caption)) > HASHTAG_LIMIT
    await msg.reply_text(texts.CAPTION_SAVED.format(caption=clip(caption, 3500))
                         + (texts.CAPTION_TAGS.format(n=HASHTAG_LIMIT) if many else ""),
                         reply_markup=draft_keyboard(state.job_id, state.status == SCHEDULED))


async def handle_text(context: ContextTypes.DEFAULT_TYPE, msg: Message, text: str, spoken: bool = False) -> None:
    """What the owner wrote (or said, see on_voice)."""
    jobs_dir = _jobs_dir(context)
    pending = context.bot_data["awaiting"].pop(msg.chat_id, None)
    if pending and pending[0] == "cover" and music_offset(text) is None:
        pending = None                       # not a time: the owner moved on from the cover question
    if pending and pending[0] == "music_start":
        place, state, track, name = find_song(context, pending[1])
        pending = (pending[0], place)
        if state is None or part_is_free(jobs_dir, state):   # nothing rendered yet: only remember the part
            start = music_offset(text, from_top=True)
            if start is not None:
                if track is None:
                    await msg.reply_text(texts.MUSIC_NOTHING_WAITING)
                    return
                set_song_part(context, state, track, name, start)
                await msg.reply_text(texts.MUSIC_PART_SET.format(part=part_label(start), name=name))
                return
            if re.fullmatch(r"\s*[\d:.,]+\s*", text):    # a time, written in a way that is not clear
                context.bot_data["awaiting"][msg.chat_id] = pending
                await msg.reply_text(texts.MUSIC_PART_BAD)
                return
            pending = None                               # the owner moved on: the reel's instruction, for example
    if pending:
        kind, job_id = pending
        if kind.startswith("pattern_"):                    # about a pattern, not a reel
            await pattern_answer(msg, kind, job_id, text)
            return
        state = JobState.load(jobs_dir, job_id)
        if state is None:
            await msg.reply_text(texts.GONE)
            return
        if kind == "caption" and spoken:       # dictating an Instagram caption is rare, an instruction is not
            context.bot_data.setdefault("dictated", {})[msg.chat_id] = (job_id, text)
            await msg.reply_text(texts.VOICE_CAPTION_OR_EDIT, reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(texts.BTN_DICTATED_EDIT, callback_data=f"vc:re:{job_id}")],
                [InlineKeyboardButton(texts.BTN_DICTATED_CAPTION, callback_data=f"vc:cap:{job_id}")]]))
        elif kind == "caption":
            await save_caption(context, state, msg, text)
        elif kind == "subs":
            rows = [row for row in text.splitlines() if row.strip()]
            try:
                job = Job.open(jobs_dir, job_id)
                before = pipeline.caption_rows(job, _ps(context))
                pipeline.with_caption_rows(job, _ps(context), rows)
            except ValueError as exc:
                want = re.search(r"expected (\d+)", str(exc))
                context.bot_data["awaiting"][msg.chat_id] = pending   # ask again
                await msg.reply_text(texts.SUBS_COUNT.format(want=want.group(1) if want else "?", got=len(rows)))
                return
            if state.status not in (DRAFT, SCHEDULED):
                await msg.reply_text(texts.BUSY)
                return
            cancel_schedule(context.application, job_id)
            state.status, state.scheduled_at = QUEUED, None
            state.save(jobs_dir)
            learned = await asyncio.to_thread(vocab_lib.learn, before, rows)   # next time whisper hears them
            if learned:
                await msg.reply_text(texts.VOCAB_LEARNED.format(words=", ".join(learned)))
            await enqueue(context.application, Task(job_id, msg.chat_id, "revise", captions=rows), msg)
        elif kind == "feedback":
            cancel_schedule(context.application, job_id)
            state.status, state.scheduled_at = QUEUED, None
            state.save(jobs_dir)
            await enqueue(context.application, Task(job_id, msg.chat_id, "revise", feedback=text), msg)
        elif kind == "music_start":
            start = music_offset(text, from_top=True)
            if start is None:
                context.bot_data["awaiting"][msg.chat_id] = pending   # ask again
                await msg.reply_text(texts.MUSIC_PART_BAD)
                return
            if state.status not in (DRAFT, SCHEDULED):
                await msg.reply_text(texts.BUSY)
                return
            cancel_schedule(context.application, job_id)
            state.status, state.scheduled_at = QUEUED, None
            state.save(jobs_dir)
            status = await msg.reply_text(texts.MUSIC_PART_CHOSEN.format(part=part_label(start)))
            await enqueue(context.application, Task(job_id, msg.chat_id, "revise", music_start=start), status)
        elif kind == "order":
            if state.status != REVIEW:
                await msg.reply_text(texts.BUSY)
                return
            job = Job.open(jobs_dir, job_id)
            count = len(pipeline.load_plan(job, _ps(context)).segments)
            numbers = [int(n) for n in re.findall(r"\d+", text)] if not re.search(r"[^\d\s,.\->→]", text) else []
            if not numbers or len(set(numbers)) != len(numbers) or not all(1 <= n <= count for n in numbers):
                context.bot_data["awaiting"][msg.chat_id] = pending   # ask again
                await msg.reply_text(texts.ORDER_BAD.format(count=count))
                return
            try:
                job.write_json("plan.json", pipeline.reordered(job, _ps(context), numbers))
            except ValueError:
                context.bot_data["awaiting"][msg.chat_id] = pending
                await msg.reply_text(texts.ORDER_TOO_SHORT)
                return
            await send_board(context.application, state)
        elif kind == "cover":
            if state.status not in (DRAFT, SCHEDULED):
                await msg.reply_text(texts.BUSY)
                return
            duration = float(Job.open(jobs_dir, job_id).read_json("draft.json").get("duration") or 0)
            try:
                at = float(music_offset(text))
            except (TypeError, ValueError):
                at = -1.0
            if not 0 <= at <= duration:
                context.bot_data["awaiting"][msg.chat_id] = pending   # ask again
                await msg.reply_text(texts.COVER_BAD.format(duration=duration))
                return
            state.cover = min(at, max(0.0, duration - 0.1))
            state.save(jobs_dir)
            await msg.reply_text(texts.COVER_SET.format(at=at_time(state.cover)))
        elif kind == "schedule":
            tz = _bs(context).timezone
            try:
                when = parse_when(text, datetime.now(tz), tz)
            except ScheduleError as exc:
                context.bot_data["awaiting"][msg.chat_id] = pending   # ask again
                await msg.reply_text(f"🤔 {exc}")
                return
            state.status, state.scheduled_at = SCHEDULED, when.timestamp()
            state.save(jobs_dir)
            schedule(context.application, job_id, when)
            await msg.reply_text(texts.SCHEDULED.format(when=describe(when, tz)),
                                 reply_markup=draft_keyboard(job_id, scheduled=True))
        return

    replied = msg.reply_to_message
    state = _draft_for(jobs_dir, replied.message_id, boards=True) if replied and not URL.search(text) else None
    if state is not None:                                # a reply to a draft or a storyboard: what to change
        await revise_with(context, state, msg, text)
        return
    collecting = _collect(context).get(msg.chat_id)
    if collecting and DONE_WORD.match(text):
        await finish_collect(context, msg.chat_id, msg)
        return
    if not collecting and MULTI_WORD.match(text):
        await start_collect(context, msg, text[MULTI_WORD.match(text).end():].strip())
        return
    link = URL.search(text)
    music_word = MUSIC_WORD.match(text)
    if (LIBRARY_WORD.match(text) or (music_word and (not link or link.start() == music_word.end()))
            or (link and not STYLE_WORD.match(text) and MUSIC_LINK.match(link.group(0)))):
        # "מוזיקה <link>" is a song; "מוזיקה אנרגטית, ריל קצר <link>" is a reel from a link (below)
        if link:
            await on_music_link(context, msg, text, link.group(0))
        else:
            await msg.reply_text(texts.MUSIC_NEED_LINK)
        return
    if STYLE_WORD.match(text):
        if link:
            await enqueue_style(context, msg, link.group(0), note=text)
        else:
            await msg.reply_text(texts.STYLE_NEED_LINK)
        return
    if collecting:                                       # a link is one more clip; other text is the instruction
        if link:
            await add_clip(context, msg, None, link=link.group(0), note=(text[:link.start()] + text[link.end():]).strip())
        else:
            await add_note(context, collecting, msg, text)
        return
    if not link:
        choosing = _newest(jobs_dir, msg.chat_id, CHOOSING)
        if choosing is not None:                         # the video is waiting for a pattern: more instruction
            choosing.instruction = f"{choosing.instruction}\n{text}".strip()
            choosing.save(jobs_dir)
            await msg.reply_text(texts.NOTE_ADDED.format(text=clip(choosing.instruction, 500)),
                                 reply_markup=choose_keyboard(choosing, has_own_song(jobs_dir, choosing.job_id)))
            return
        board = _newest(jobs_dir, msg.chat_id, REVIEW)
        drafts = open_drafts(jobs_dir)
        if board is not None and not drafts and len(text) >= 4:    # only one thing it can be about
            await revise_with(context, board, msg, text)
            return
        drafts = ([board] if board else []) + drafts
        if drafts and len(text) >= 4:                    # probably meant for a draft (🔁 not pressed)
            context.bot_data.setdefault("loose", {})[msg.chat_id] = text
            tz = _bs(context).timezone
            await msg.reply_text(texts.LOOSE_WHICH, reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton(draft_label(st, tz), callback_data=f"fb:{st.job_id}")] for st in drafts[:5]]))
            return
        await msg.reply_text(texts.NOT_VIDEO)
        return
    job = Job.create(jobs_dir)
    instruction = (text[:link.start()] + text[link.end():]).strip()
    JobState(job.id, msg.chat_id, instruction=instruction).save(jobs_dir)
    if pipeline.uploaded_music(job) is None:       # not one that was sent while the videos came in
        take_next_music(context, job)
    await offer(context.application, job.id, [link.group(0)], msg)


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    action, _, job_id = (query.data or "").partition(":")
    jobs_dir = _jobs_dir(context)
    state = JobState.load(jobs_dir, job_id)
    if state is None:
        await query.answer(texts.GONE, show_alert=True)
        await remove_buttons(context.bot, query.message.chat_id, query.message.message_id)
        return
    if state.status in (QUEUED, WORKING, PUBLISHING) and action not in ("no",):
        await query.answer(texts.BUSY, show_alert=True)
        return
    if state.status in (CHOOSING, REVIEW) and action not in ("no", "del"):    # an old draft's buttons
        await query.answer(texts.IN_REVIEW, show_alert=True)
        return
    await query.answer()
    chat_id = query.message.chat_id
    awaiting = context.bot_data["awaiting"]

    if action == "pub":
        await query.message.reply_text(texts.CONFIRM.format(caption=clip(state.caption, 3500)),
                                       reply_markup=confirm_keyboard(job_id))
    elif action == "yes":
        await query.message.delete()
        context.application.create_task(do_publish(context.application, job_id))
    elif action == "no":
        await query.message.delete()
    elif action == "cap":
        awaiting[chat_id] = ("caption", job_id)
        await query.message.reply_text(texts.ASK_CAPTION)
        await context.bot.send_message(chat_id, state.caption or "(ריק)")
    elif action == "subs":
        try:
            rows = pipeline.caption_rows(Job.open(jobs_dir, job_id), _ps(context))
        except Exception as exc:                          # an old draft without a plan, a broken file
            log.warning("caption rows for %s: %s", job_id, exc)
            rows = []
        if not rows:
            await query.message.reply_text(texts.SUBS_SILENT if state.silent else texts.SUBS_NONE)
            return
        awaiting[chat_id] = ("subs", job_id)
        await query.message.reply_text(texts.SUBS_ASK.format(n=len(rows)))
        await context.bot.send_message(chat_id, "<pre>" + html.escape(clip("\n".join(rows), 3800)) + "</pre>",
                                       parse_mode="HTML")
    elif action == "re":
        awaiting[chat_id] = ("feedback", job_id)
        await query.message.reply_text(texts.ASK_FEEDBACK)
    elif action == "sch":
        awaiting[chat_id] = ("schedule", job_id)
        await query.message.reply_text(texts.ASK_SCHEDULE)
    elif action == "unsch":
        cancel_schedule(context.application, job_id)
        state.status, state.scheduled_at = DRAFT, None
        state.save(jobs_dir)
        await query.message.reply_text(texts.UNSCHEDULED, reply_markup=draft_keyboard(job_id))
    elif action == "del":
        await delete_reel(context.application, state)
        await remove_buttons(context.bot, chat_id, query.message.message_id)
        await query.message.reply_text(texts.DELETED)


# ------------------------------------------------------------------------------- music
def _music_dir(context) -> Path:
    return _ps(context).music_dir


def _audio_ext(audio) -> str:
    ext = Path(getattr(audio, "file_name", None) or "").suffix.lower()
    if ext in music_lib.AUDIO_EXTENSIONS:
        return ext
    mime = (getattr(audio, "mime_type", None) or "").lower()
    return {"audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/aac": ".aac", "audio/wav": ".wav",
            "audio/x-wav": ".wav", "audio/ogg": ".ogg", "audio/flac": ".flac"}.get(mime, ".mp3")


def _audio_title(audio) -> str:
    title = " - ".join(x for x in (getattr(audio, "performer", None), getattr(audio, "title", None)) if x)
    return title or Path(getattr(audio, "file_name", None) or "").stem or "מוזיקה"


def _clear(folder: Path, stem: str) -> None:
    for old in folder.glob(f"{stem}.*"):
        old.unlink(missing_ok=True)


def _next_info(folder: Path) -> dict:
    try:
        data = json.loads((folder / "next.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _next_track(context) -> tuple[Path | None, str]:
    folder = _music_dir(context) / "next"
    files = [p for p in folder.glob("next.*") if p.suffix.lower() in music_lib.AUDIO_EXTENSIONS] \
        if folder.is_dir() else []
    if not files:
        return None, ""
    return files[0], _next_info(folder).get("name") or files[0].stem


def take_next_music(context, job: Job) -> bool:
    """The track waiting in music/next becomes this job's own track (the next reel, or a draft picked
    from the buttons under "קיבלתי את השיר")."""
    track, name = _next_track(context)
    if track is None:
        return False
    try:
        put_song(job, track, {**_next_info(track.parent), "name": name}, waiting=True)
        (track.parent / "next.json").unlink(missing_ok=True)
    except OSError as exc:
        log.warning("could not attach the waiting music: %s", exc)
        return False
    return True


def _song_mark(job: Job) -> tuple | None:
    """Changes when another song comes into the job."""
    song = pipeline.uploaded_music(job)
    return (song.name, song.stat().st_mtime_ns) if song else None


def _song_waits(job: Job) -> bool:
    """A song came while the reel was being made, and nothing was planned or rendered with it yet."""
    return bool(pipeline.upload_info(job).get("waiting")) and pipeline.uploaded_music(job) is not None


def _settled(job: Job) -> None:
    info = pipeline.upload_info(job)
    if info.pop("waiting", None):
        job.write_json(f"{pipeline.UPLOAD_STEM}.json", info)


def put_song(job: Job, song: Path, info: dict, waiting: bool) -> None:
    """The file becomes the reel's own track. In one step: the pipeline may be looking for it right now."""
    ready = job.file(f".song{song.suffix.lower()}")
    shutil.move(str(song), ready)
    _clear(job.path, pipeline.UPLOAD_STEM)
    job.write_json(f"{pipeline.UPLOAD_STEM}.json", {**{k: v for k, v in info.items() if k != "waiting"},
                                                    **({"waiting": True} if waiting else {})})
    ready.replace(job.file(f"{pipeline.UPLOAD_STEM}{ready.suffix}"))


def song_to_next(context, job: Job) -> str:
    """The reel's own track goes back to wait for the next reel. → its name, "" when it has none"""
    song, info = pipeline.uploaded_music(job), pipeline.upload_info(job)
    if song is None:
        return ""
    folder = _music_dir(context) / "next"
    folder.mkdir(parents=True, exist_ok=True)
    _clear(folder, "next")
    info.pop("waiting", None)
    info.setdefault("name", song.stem)
    (folder / "next.json").write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
    shutil.move(str(song), folder / f"next{song.suffix}")
    job.file(f"{pipeline.UPLOAD_STEM}.json").unlink(missing_ok=True)
    return info["name"]


def discard(context, job: Job) -> str:
    """Delete a reel that never became a draft; a song sent for it waits for the next one, unless another does.
    → what to tell the owner about the song"""
    name = ""
    try:
        if not job.file("draft.mp4").exists() and _next_track(context)[0] is None:
            name = song_to_next(context, job)
    except OSError as exc:
        log.warning("the song of %s is lost: %s", job.id, exc)
    job.cleanup()
    return texts.SONG_WAITS.format(name=name) if name else ""


def takes_song(st: JobState) -> bool:
    """True while another part of the song needs no new render: nothing was rendered yet."""
    if st.status in (CHOOSING, REVIEW):
        return True
    return (prefs.preview() and st.status in (QUEUED, WORKING)
            and st.draft_message_id is None and st.board_message_id is None)


def part_is_free(jobs_dir: Path, st: JobState) -> bool:
    return takes_song(st) or (st.status in (QUEUED, WORKING) and _song_waits(Job.open(jobs_dir, st.job_id)))


def reel_in_the_making(jobs_dir: Path, chat_id: int) -> JobState | None:
    """The newest reel the owner is busy with: a song sent now is for it."""
    found = [st for st in all_states(jobs_dir)
             if st.chat_id == chat_id and st.status in (CHOOSING, REVIEW, QUEUED, WORKING)]
    return max(found, key=lambda st: st.created, default=None)


def set_plan_music(job: Job, choice: str) -> None:
    """The music of a reel that is planned and not rendered."""
    job.write_json("plan.json", dict(job.read_json("plan.json"), music=choice, music_start=None))


def use_waiting_song(job: Job) -> None:
    """A song sent for this reel is in it, whatever the editor planned."""
    if _song_waits(job) and _plan_music(job) != music_lib.UPLOADED:
        set_plan_music(job, music_lib.UPLOADED)
    _settled(job)


def open_drafts(jobs_dir: Path) -> list[JobState]:
    """Drafts the owner can still change, newest first."""
    states = [st for st in all_states(jobs_dir) if st.status in (DRAFT, SCHEDULED)]
    return sorted(states, key=lambda st: st.created, reverse=True)


def draft_label(st: JobState, tz) -> str:
    when = datetime.fromtimestamp(st.created, tz).strftime("%d/%m %H:%M")
    what = clip(st.instruction or st.caption or texts.NO_INSTRUCTION, 28).replace("\n", " ")
    mark = "🕒 " if st.status == SCHEDULED else "📋 " if st.status == REVIEW else "🎬 "
    return f"{mark}{when} · {what}"


def where_keyboard(drafts: list[JobState], tz, name: str, instagram: bool = False) -> InlineKeyboardMarkup:
    """Under "קיבלתי את השיר": which part of it, and which draft gets it (or the next reel, or the library)."""
    rows = [] if instagram else [[part_button(song_place(name))]]
    rows += [[InlineKeyboardButton(draft_label(st, tz), callback_data=f"mt:{st.job_id}")] for st in drafts[:8]]
    rows.append([InlineKeyboardButton(texts.BTN_NEXT_REEL, callback_data="mk"),
                 *([] if instagram else [InlineKeyboardButton(texts.BTN_TO_LIBRARY, callback_data="ml")])])
    rows.append([InlineKeyboardButton(texts.BTN_DROP_TRACK, callback_data="mc")])
    return InlineKeyboardMarkup(rows)


def _draft_for(jobs_dir: Path, message_id: int, boards: bool = False) -> JobState | None:
    """The job whose draft (or, with boards, storyboard) is that message."""
    return next((st for st in all_states(jobs_dir)
                 if st.draft_message_id == message_id or (boards and st.board_message_id == message_id)), None)


def _newest(jobs_dir: Path, chat_id: int, status: str) -> JobState | None:
    found = [st for st in all_states(jobs_dir) if st.chat_id == chat_id and st.status == status]
    return max(found, key=lambda st: st.created, default=None)


async def on_audio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """An audio file: into the library ("ספרייה <name>"), onto a draft (as a reply to it), or for the next reel."""
    msg = update.effective_message
    audio = msg.audio or msg.document
    limit = _bs(context).max_download_mb
    if (audio.file_size or 0) > limit * 1_000_000:
        await msg.reply_text(texts.TOO_BIG.format(limit=limit))
        return
    ext = _audio_ext(audio)

    async def fetch(folder: Path) -> tuple[Path, str]:
        tmp = folder / f".incoming{ext}"
        await fetch_telegram_file(context, audio.file_id, tmp)
        return tmp, _audio_title(audio)
    await store_music(context, msg, (msg.caption or "").strip(), fetch)


async def on_music_link(context: ContextTypes.DEFAULT_TYPE, msg: Message, text: str, url: str) -> None:
    """"מוזיקה <link>" / "ספרייה <name> <link>": the server downloads only the audio, then as for a file."""
    status = await msg.reply_text(texts.MUSIC_DOWNLOADING)

    async def fetch(folder: Path) -> tuple[Path, str]:
        return await asyncio.to_thread(pipeline_download.fetch_audio, url, folder)
    words = MUSIC_WORD.match(text)
    rest = text[words.end():] if words else text
    ok = await store_music(context, msg, rest.replace(url, " ").strip(), fetch, link=url)
    if ok:
        try:
            await status.delete()
        except TelegramError:
            pass


def _track_info(name: str, start: float | str | None) -> dict:
    return {"name": name} if start is None else {"name": name, "start": start}


async def store_music(context: ContextTypes.DEFAULT_TYPE, msg: Message, caption: str, fetch,
                      link: str = "") -> bool:
    """Where a track goes: the library (caption "ספרייה <name>"), the draft the message replies to
    (re-edited with it), or the next reel. A reel's track lives in its job folder and goes with it."""
    jobs_dir = _jobs_dir(context)
    library = LIBRARY_WORD.match(caption)
    start = None if library else music_offset(caption)      # "1:20" / "פזמון": which part of the song
    if start is not None:
        caption = ""
    replied = msg.reply_to_message
    state = _draft_for(jobs_dir, replied.message_id, boards=True) if replied and not library else None
    if replied and not library and state is None:
        await msg.reply_text(texts.MUSIC_NOT_A_DRAFT)
        return False
    if state is not None and state.status == PUBLISHING:
        await msg.reply_text(texts.BUSY)
        return False
    if state is None and not library:
        state = reel_in_the_making(jobs_dir, msg.chat_id)

    folder = _music_dir(context) / ("library" if library else "next")
    try:
        folder.mkdir(parents=True, exist_ok=True)
        tmp, title = await fetch(folder)
    except (TelegramError, OSError) as exc:
        await msg.reply_text(texts.DOWNLOAD_FAILED.format(error=exc))
        return False
    except media.PipelineError as exc:
        hint = texts.MUSIC_LINK_PIXABAY if "pixabay" in link.lower() else ""
        await msg.reply_text(texts.MUSIC_LINK_FAILED.format(error=clip(str(exc), 600), hint=hint))
        return False
    title = title or "מוזיקה"
    info = _track_info(title, start)
    if state is not None:
        state = JobState.load(jobs_dir, state.job_id)        # it went on while the song was coming
        if state is None and replied:
            tmp.unlink(missing_ok=True)
            await msg.reply_text(texts.GONE)
            return False
    if state is not None and state.status != PUBLISHING:
        try:
            await give_song(context, state, tmp, info, msg, asked=replied is not None, feedback=caption)
        except OSError as exc:
            await msg.reply_text(texts.DOWNLOAD_FAILED.format(error=exc))
            return False
        return True
    stem = (music_lib.safe_name(caption[library.end():] or title) or "מוזיקה") if library else "next"
    try:
        _clear(folder, stem)
        tmp.replace(folder / f"{stem}{tmp.suffix.lower()}")
    except OSError as exc:
        await msg.reply_text(texts.DOWNLOAD_FAILED.format(error=exc))
        return False
    if library:
        await msg.reply_text(texts.MUSIC_SAVED_LIBRARY.format(name=stem))
        return True
    (folder / "next.json").write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
    drafts = open_drafts(jobs_dir)
    await msg.reply_text((texts.MUSIC_WHERE if drafts else texts.MUSIC_SAVED_NEXT).format(name=title, part=_part(info)),
                         reply_markup=where_keyboard(drafts, _bs(context).timezone, title))
    return True


def _part(info: dict) -> str:
    return "" if info.get("start") is None else f" ({part_label(info['start'])})"


async def give_song(context, state: JobState, song: Path, info: dict, msg: Message, *, asked: bool,
                    feedback: str = "") -> None:
    """The song joins this reel, whatever stage it is in. Only a draft needs a new render (asked: the owner chose
    that draft; otherwise the bot asks). feedback: words sent with the song, for the editor."""
    jobs_dir = _jobs_dir(context)
    job = Job.open(jobs_dir, state.job_id)
    put_song(job, song, info, waiting=state.status != REVIEW)
    log.info("%s: a song joined it (%s)", state.job_id, state.status)
    if state.no_music:
        state.no_music = False
        state.save(jobs_dir)
    if state.status in (DRAFT, SCHEDULED) or (state.status == REVIEW and asked and feedback):
        if not asked:
            await offer_song(context.application, state, job)
            return
        _settled(job)
        cancel_schedule(context.application, state.job_id)
        state.status, state.scheduled_at = QUEUED, None
        state.save(jobs_dir)
        task = (Task(state.job_id, msg.chat_id, "revise", feedback=feedback) if feedback else
                Task(state.job_id, msg.chat_id, "revise", music=music_lib.UPLOADED))
        await enqueue(context.application, task, msg)
        return
    if state.status == REVIEW:                       # planned, not rendered: no work now
        set_plan_music(job, music_lib.UPLOADED)
    await say_song(context.application, state, job, str(info["name"]), _part(info))


async def offer_song(app: Application, state: JobState, job: Job) -> None:
    """The reel was rendered without the song that came for it: one press adds it."""
    _settled(job)
    await app.bot.send_message(state.chat_id, texts.SONG_TOO_LATE.format(name=pipeline.upload_name(job)),
                               reply_markup=InlineKeyboardMarkup([
                                   [InlineKeyboardButton(texts.BTN_SONG_ADD, callback_data=f"mu:{state.job_id}")],
                                   [InlineKeyboardButton(texts.BTN_NOT_THIS_REEL, callback_data=f"mk:{state.job_id}")]]))


async def say_song(app: Application, state: JobState, job: Job, name: str, part: str = "") -> None:
    """Which song the reel that is being made has now, and what can be done about it."""
    job_id, review = state.job_id, state.status == REVIEW
    own = pipeline.uploaded_music(job) is not None and (not review or _plan_music(job) == music_lib.UPLOADED)
    instagram = own and pipeline.upload_info(job).get("instagram")
    text = texts.SONG_IN.format(name=name, part=part)
    if instagram:
        text += texts.SONG_IN_INSTAGRAM
    elif state.status == CHOOSING:
        text += texts.SONG_IN_CHOOSE
    rows = [[InlineKeyboardButton(texts.BTN_BOARD_OK, callback_data=f"sb:{job_id}:ok")]] if review else []
    more = [] if instagram else [part_button(job_id)]
    if review:
        more.append(InlineKeyboardButton(texts.BTN_OTHER_SONG, callback_data=f"mus:{job_id}"))
    rows.append(more) if more else None
    if own:
        rows.append([InlineKeyboardButton(texts.BTN_NOT_THIS_REEL, callback_data=f"mk:{job_id}")])
    elif review:
        rows.append([InlineKeyboardButton(texts.BTN_NO_MUSIC, callback_data=f"mn:{job_id}")])
    keyboard = InlineKeyboardMarkup(rows)
    msg = await app.bot.send_message(state.chat_id, text, reply_markup=keyboard)
    if review:
        task = asyncio.get_running_loop().create_task(_say_rhythm(app, job, msg, text, keyboard))
        app.bot_data.setdefault("listening", set()).add(task)
        task.add_done_callback(app.bot_data["listening"].discard)


async def _say_rhythm(app: Application, job: Job, msg: Message, text: str, keyboard: InlineKeyboardMarkup) -> None:
    """Listens to the song meanwhile and adds whether the cuts can follow it."""
    song = _plan_music(job), _song_mark(job)
    memory.on_wait.set(None)
    try:
        clear = await asyncio.to_thread(pipeline.has_rhythm, job, _ps(app))
        if clear is None or song != (_plan_music(job), _song_mark(job)):
            return
        await app.bot.edit_message_text(text + (texts.SONG_RHYTHM if clear else texts.SONG_NO_RHYTHM),
                                        chat_id=msg.chat_id, message_id=msg.message_id, reply_markup=keyboard)
    except TelegramError as exc:
        log.debug("rhythm note: %s", exc)
    except Exception as exc:                         # the reel was deleted meanwhile, a song that cannot be read
        log.warning("no rhythm note for %s: %s", job.id, exc)


# ------------------------------------------------------------------------------- what music would fit
def like_this(idea: dict | None) -> InlineKeyboardButton | None:
    """Pixabay, searched for music like the editor suggests."""
    search = (idea or {}).get("search")
    return InlineKeyboardButton(texts.BTN_LIKE_THIS, url=f"https://pixabay.com/music/search/{quote(search)}/") if search else None


def instagram_button(job_id: str) -> list[list[InlineKeyboardButton]]:
    return [[InlineKeyboardButton(texts.BTN_INSTAGRAM, callback_data=f"ig:{job_id}")]] if instagram_ready() else []


async def suggest_music(app: Application, state: JobState) -> None:
    """The video is planned (or made) without music: say what would fit, with songs one press away."""
    job = Job.open(_jobs_dir(app), state.job_id)
    plan = pipeline.load_plan(job, _ps(app))
    idea = plan.song_idea
    if plan.music or not idea or state.no_music:
        return
    job_id, rows = state.job_id, []
    tracks = music_lib.library(_music_dir(app))
    for i, t in enumerate(tracks[:MAX_MENU_TRACKS]):
        if t.name.casefold() == idea["track"].casefold():
            rows.append([InlineKeyboardButton(f"✅ {t.name}", callback_data=f"ms:{job_id}:{i}:{_tag(t.name)}"),
                         InlineKeyboardButton(texts.BTN_LISTEN, callback_data=f"mp:{i}:{_tag(t.name)}")])
    rows += instagram_button(job_id)
    like = like_this(idea)
    if like:
        rows.append([like])
    last = [InlineKeyboardButton(texts.BTN_NO_MUSIC, callback_data=f"mn:{job_id}")]
    if tracks:
        last.insert(0, InlineKeyboardButton(texts.BTN_LIBRARY, callback_data=f"mus:{job_id}"))
    rows.append(last)
    await app.bot.send_message(state.chat_id, texts.SONG_IDEA.format(mood=idea["mood"] or idea["search"])
                               + (texts.SONG_IDEA_PIXABAY if like else texts.SONG_IDEA_SEND),
                               reply_markup=InlineKeyboardMarkup(rows))


# ------------------------------------------------------------------------------- songs from Instagram
IG_SONGS = 8


def instagram_ready() -> bool:
    """Off once Instagram said this account may not use its songs; /igcheck asks again."""
    return bool(os.environ.get("IG_ACCESS_TOKEN")) and prefs.load().get("ig_audio") is not False


def _instagram_songs(words: str) -> list[ig_audio.Song]:
    """Blocking. Also remembers whether the account may do this."""
    try:
        found = ig_audio.search(IGConfig.from_env(), words)
    except PublishError as exc:
        reason = str(exc)
        if re.search(r"error \(4\d\d\)", reason) and "limit" not in reason.lower():
            prefs.save(ig_audio=False)
        raise
    if prefs.load().get("ig_audio") is not True:
        prefs.save(ig_audio=True)
    return found


async def on_instagram_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """ig:<job> songs like the editor suggests, igt:<job> what is trending, igp:<n>:<tag> listen,
    igs:<n>:<tag>:<job> this one."""
    query = update.callback_query
    action, *rest = (query.data or "").split(":")
    chat_id, shown = query.message.chat_id, context.bot_data.setdefault("ig_songs", {})
    jobs_dir = _jobs_dir(context)
    song = None
    if action in ("igp", "igs"):
        songs = shown.get(chat_id) or []
        n = int(rest[0]) if rest and rest[0].isdigit() else -1
        song = songs[n] if 0 <= n < len(songs) and rest[1:2] == [_tag(songs[n].id)] else None
        if song is None:
            await query.answer(texts.IG_SONGS_STALE, show_alert=True)
            return
    job_id = rest[-1] if action != "igp" and rest else ""
    state = JobState.load(jobs_dir, job_id) if job_id else None
    if action != "igp" and (state is None or state.status == PUBLISHING):
        await query.answer(texts.GONE if state is None else texts.BUSY, show_alert=True)
        return
    await query.answer()
    if song is None:
        idea = None
        try:
            idea = pipeline.load_plan(Job.open(jobs_dir, job_id), _ps(context)).song_idea
        except (OSError, ValueError, KeyError):           # not planned yet
            pass
        words = (idea or {}).get("search", "") if action == "ig" else ""
        try:
            found = await asyncio.to_thread(_instagram_songs, words)
            if words and not found:
                words, found = "", await asyncio.to_thread(_instagram_songs, "")
        except PublishError as exc:
            log.warning("no songs from Instagram: %s", exc)
            await query.message.reply_text(texts.IG_SONGS_FAILED.format(error=clip(str(exc), 300)))
            return
        if not found:
            await query.message.reply_text(texts.IG_SONGS_NONE)
            return
        shown[chat_id] = found = found[:IG_SONGS]
        rows = [[InlineKeyboardButton(f"✅ {clip(s.name, 40)}", callback_data=f"igs:{n}:{_tag(s.id)}:{job_id}"),
                 InlineKeyboardButton(texts.BTN_LISTEN, callback_data=f"igp:{n}:{_tag(s.id)}")]
                for n, s in enumerate(found)]
        if words:
            rows.append([InlineKeyboardButton(texts.BTN_TRENDING, callback_data=f"igt:{job_id}")])
        rows.append([InlineKeyboardButton(texts.BTN_CLOSE, callback_data="mx")])
        await query.message.reply_text((texts.IG_SONGS_LIKE if words else texts.IG_SONGS_TRENDING) + texts.IG_SONGS_NOTE,
                                       reply_markup=InlineKeyboardMarkup(rows))
        return
    folder = _music_dir(context) / "next"
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f".instagram_{query.message.message_id}.mp3"
    try:
        await asyncio.to_thread(ig_audio.fetch, song, tmp)
        if action == "igp":
            with tmp.open("rb") as fh:
                await context.bot.send_audio(chat_id, audio=fh, title=song.title, performer=song.artist,
                                             filename="song.mp3", read_timeout=120, write_timeout=300)
            return
        state = JobState.load(jobs_dir, job_id)
        if state is None or state.status == PUBLISHING:
            await query.message.reply_text(texts.GONE if state is None else texts.BUSY)
            return
        await _close_choice(query)
        await give_song(context, state, tmp, {"name": song.name, "instagram": song.id},
                        query.message, asked=True)
    except (PublishError, OSError, TelegramError) as exc:
        log.warning("Instagram song %s: %s", song.id, exc)
        await query.message.reply_text(texts.IG_SONG_FAILED.format(error=clip(str(exc), 300)))
    finally:
        tmp.unlink(missing_ok=True)


async def cmd_vocab(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/vocab: the words the transcription learned. /vocab <words, comma separated> adds, /vocab מחק <word>."""
    msg = update.effective_message
    rest = (msg.text or "").partition(" ")[2].strip()
    if rest.startswith(("מחק ", "delete ")):
        word = rest.split(maxsplit=1)[1].strip()
        removed = await asyncio.to_thread(vocab_lib.remove, word)
        await msg.reply_text((texts.VOCAB_REMOVED if removed else texts.VOCAB_NOT_FOUND).format(word=word))
        return
    if rest:
        words = [w.strip() for w in re.split(r"[,\n]", rest) if w.strip()]
        await asyncio.to_thread(vocab_lib.add, words)
        await msg.reply_text(texts.VOCAB_ADDED.format(words=", ".join(words)))
        return
    data = await asyncio.to_thread(vocab_lib.load)
    fixes = "\n".join(f"• {a} ← {b}" for a, b in data["fixes"][:10]) or "—"
    await msg.reply_text(texts.VOCAB_LIST.format(words=", ".join(data["words"]) or "—",
                                                 coaching=", ".join(vocab_lib.COACHING), fixes=fixes))


async def cmd_music(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/music: the library and the track waiting for the next reel. /music מחק <name>, /music בטל."""
    msg = update.effective_message
    args = (msg.text or "").split(maxsplit=2)[1:]
    root = _music_dir(context)
    if args and args[0] in ("מחק", "delete") and len(args) > 1:
        track = music_lib.find(root, args[1])
        if track is None:
            await msg.reply_text(texts.MUSIC_NOT_FOUND.format(name=args[1]))
        else:
            track.path.unlink(missing_ok=True)
            log.info("deleted from the music library: %s", track.name)
            await msg.reply_text(texts.MUSIC_DELETED.format(name=track.name))
        return
    if args and args[0] in ("בטל", "cancel"):
        _clear(root / "next", "next")
        log.info("deleted the song that waited for the next reel")
        await msg.reply_text(texts.MUSIC_NEXT_CLEARED)
        return
    tracks = music_lib.library(root)
    lines = [texts.MUSIC_LIBRARY_HEAD if tracks else texts.MUSIC_LIBRARY_EMPTY]
    lines += [f"• {t.name}" for t in tracks]
    nxt = root / "next" / "next.json"
    if nxt.exists():
        try:
            lines.append(texts.MUSIC_NEXT.format(name=json.loads(nxt.read_text(encoding="utf-8")).get("name", "")))
        except (OSError, ValueError):
            pass
    lines.append(texts.MUSIC_HOWTO)
    await msg.reply_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(categories_keyboard()))


# ------------------------------------------------------------------------------- music menu (draft button)
def _tag(name: str) -> str:
    """Short check that a button still means the same track (callback data holds an index, ≤ 64 bytes)."""
    return hashlib.sha1(name.encode()).hexdigest()[:4]


def categories_keyboard() -> list[list[InlineKeyboardButton]]:
    buttons = [InlineKeyboardButton(label, url=f"https://pixabay.com/music/search/{quote(query)}/")
               for label, query in texts.MUSIC_CATEGORIES]
    return [buttons[i:i + 2] for i in range(0, len(buttons), 2)]


def music_menu(job_id: str, tracks: list, has_upload: bool, has_music: bool = False,
               idea: dict | None = None) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(texts.BTN_MUSIC_PART, callback_data=f"mcut:{job_id}")]] if has_music else []
    for i, t in enumerate(tracks[:MAX_MENU_TRACKS]):
        tag = _tag(t.name)
        rows.append([InlineKeyboardButton(f"✅ {t.name}", callback_data=f"ms:{job_id}:{i}:{tag}"),
                     InlineKeyboardButton(texts.BTN_LISTEN, callback_data=f"mp:{i}:{tag}")])
    extra = [InlineKeyboardButton(texts.BTN_NO_MUSIC, callback_data=f"mn:{job_id}")]
    if has_upload:
        extra.insert(0, InlineKeyboardButton(texts.BTN_MY_TRACK, callback_data=f"mu:{job_id}"))
    rows.append(extra)
    rows += instagram_button(job_id)
    if like_this(idea):
        rows.append([like_this(idea)])
    rows += categories_keyboard()
    rows.append([InlineKeyboardButton(texts.BTN_CLOSE, callback_data="mx")])
    return InlineKeyboardMarkup(rows)


MAX_MENU_TRACKS = 30


def part_keyboard(job_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(texts.BTN_PREVIEWS, callback_data=f"mprev:{job_id}"),
         InlineKeyboardButton(texts.BTN_FULL_SONG, callback_data=f"mfull:{job_id}")],
        [InlineKeyboardButton(texts.BTN_FROM_TOP, callback_data=f"mpt:{job_id}:0"),
         InlineKeyboardButton(texts.BTN_LOUDEST, callback_data=f"mpt:{job_id}:L")],
        [InlineKeyboardButton(at_time(s), callback_data=f"mpt:{job_id}:{s}") for s in (30, 60, 90)],
        [InlineKeyboardButton(texts.BTN_CLOSE, callback_data="mx")],
    ])


USUAL_REEL = 20.0                # seconds of song in a piece to listen to, while the reel's length is not known


def song_place(name: str) -> str:
    """Stands for a job id in the ✂️ buttons of a song that waits for a reel; the tag keeps an old button off
    the next song."""
    return f"next-{_tag(name)}"


def find_song(context, place: str) -> tuple[str, JobState | None, Path | None, str]:
    """The song of a ✂️ button → (place, its job or None while it waits, the file, its name). A song that
    waited when the button was sent may have joined a reel since: then the place is that job."""
    jobs_dir = _jobs_dir(context)
    if place.startswith("next-"):
        track, name = _next_track(context)
        if track is not None and song_place(name) == place:
            return place, None, track, name
        took = [st for st in all_states(jobs_dir) if has_own_song(jobs_dir, st.job_id)
                and song_place(pipeline.upload_name(Job.open(jobs_dir, st.job_id))) == place]
        if not took:
            return place, None, None, ""
        place = max(took, key=lambda st: st.created).job_id
    state = JobState.load(jobs_dir, place)
    if state is None:
        return place, None, None, ""
    job = Job.open(jobs_dir, place)
    if job.file("plan.json").exists():
        return (place, state, *pipeline.job_track(job, _ps(context)))
    return place, state, pipeline.uploaded_music(job), pipeline.upload_name(job)


def set_song_part(context, state: JobState | None, track: Path, name: str, start: float | str) -> None:
    """Where the song starts, for a reel that is not rendered yet (or for the song that waits for one)."""
    if state is None:
        info = {**_next_info(track.parent), "name": name, "start": start}
        (track.parent / "next.json").write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
        return
    job = Job.open(_jobs_dir(context), state.job_id)
    if track == pipeline.uploaded_music(job):
        job.write_json(f"{pipeline.UPLOAD_STEM}.json", {**pipeline.upload_info(job), **_track_info(name, start)})
    if state.status == REVIEW:
        job.write_json("plan.json", dict(job.read_json("plan.json"), music_start=start))


async def song_part(context, query, action: str, place: str, state: JobState | None, track: Path, name: str,
                    value: str) -> None:
    """✂️ before anything is rendered: ask for the part, let the owner listen, remember the choice."""
    chat_id, awaiting = query.message.chat_id, context.bot_data["awaiting"]
    await query.answer()
    if action == "mcut":
        awaiting[chat_id] = ("music_start", place)
        await query.message.reply_text(texts.MUSIC_PART_ASK, reply_markup=part_keyboard(place))
    elif action == "mpt":
        start = music_lib.LOUDEST if value == "L" else music_offset(value, from_top=True)
        if start is None:
            return
        if awaiting.get(chat_id, ("",))[0] == "music_start":
            awaiting.pop(chat_id, None)
        set_song_part(context, state, track, name, start)
        await _close_choice(query)
        await context.bot.send_message(chat_id, texts.MUSIC_PART_SET.format(part=part_label(start), name=name))
    else:
        length, folder = USUAL_REEL, track.parent / "previews"
        if state is not None and state.status == REVIEW:
            length = pipeline.load_plan(Job.open(_jobs_dir(context), place), _ps(context)).duration
        if state is not None:
            folder = Job.open(_jobs_dir(context), place).file("previews")
        await send_song_parts(context, chat_id, place, track, name, folder, length, full=action == "mfull")


async def _close_choice(query) -> None:
    """A part was chosen: a piece to listen to stays without its button, the question goes away."""
    try:
        if query.message.audio:
            await query.edit_message_reply_markup(reply_markup=None)
        else:
            await query.message.delete()
    except TelegramError:
        pass


async def send_song_parts(context, chat_id: int, place: str, track: Path, name: str, folder: Path, duration: float,
                          full: bool) -> None:
    """🎧: the whole song (the owner types a time), or reel-long pieces of it, each with ✅."""
    context.bot_data["awaiting"][chat_id] = ("music_start", place)   # a typed time still works
    if full:
        with track.open("rb") as fh:
            await context.bot.send_audio(chat_id, audio=fh, title=name, filename=f"{name}{track.suffix}",
                                         caption=texts.MUSIC_FULL_CAPTION, read_timeout=120, write_timeout=300)
        return
    status = await context.bot.send_message(chat_id, texts.MUSIC_PREVIEWS_MAKING)
    try:
        items = await asyncio.to_thread(music_lib.previews, track, folder, duration)
        n = 0
        for item in items:
            if item.loudest:
                head = texts.PREVIEW_LOUDEST
            else:
                n += 1
                head = texts.PREVIEW_PIECE.format(n=n)
            label = f"{head} · {at_time(item.start)}–{at_time(item.end)}"
            keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(
                texts.BTN_THIS_PART, callback_data=f"mpt:{place}:{int(item.start)}")]])
            with item.path.open("rb") as fh:
                await context.bot.send_audio(chat_id, audio=fh, title=label, performer=name, caption=label,
                                             filename=f"part{int(item.start)}.mp3", reply_markup=keyboard,
                                             read_timeout=120, write_timeout=300)
    except (media.PipelineError, OSError) as exc:
        await status.edit_text(texts.MUSIC_PREVIEWS_FAILED.format(error=clip(str(exc), 500)))
        return
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    await status.edit_text(texts.MUSIC_PREVIEWS_DONE)


def _plan_music(job: Job) -> str:
    try:
        return str(job.read_json("plan.json").get("music") or "")
    except (OSError, ValueError, AttributeError):
        return ""


async def song_out(context, query, job_id: str) -> None:
    """"לא לריל הזה": the reel gives its song back, and the owner says where it goes."""
    jobs_dir = _jobs_dir(context)
    state = JobState.load(jobs_dir, job_id)
    job = Job.open(jobs_dir, job_id) if state else None
    song = pipeline.uploaded_music(job) if job else None
    if song is None:
        await query.answer(texts.MUSIC_NOTHING_WAITING, show_alert=True)
        return
    planned = _plan_music(job) == music_lib.UPLOADED
    if state.status not in (CHOOSING, REVIEW) and not _song_waits(job) and (planned or state.status not in (DRAFT, SCHEDULED)):
        await query.answer(texts.SONG_USED, show_alert=True)
        return
    await query.answer()
    instagram = bool(pipeline.upload_info(job).get("instagram"))
    name = song_to_next(context, job)
    if state.status == REVIEW and planned:
        set_plan_music(job, "")
    log.info("%s: its song goes elsewhere", job_id)
    drafts = [st for st in open_drafts(jobs_dir) if st.job_id != job_id]
    await query.edit_message_text((texts.MUSIC_WHERE if drafts else texts.MUSIC_KEPT_NEXT).format(name=name, part=""),
                                  reply_markup=where_keyboard(drafts, _bs(context).timezone, name, instagram))


async def on_music_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    action, *rest = (query.data or "").split(":")
    root = _music_dir(context)
    tracks = music_lib.library(root)

    def track_at(i: str, tag: str):
        try:
            t = tracks[int(i)]
        except (ValueError, IndexError):
            return None
        return t if _tag(t.name) == tag else None

    if action == "mx":
        awaiting = context.bot_data["awaiting"]
        if awaiting.get(query.message.chat_id, ("",))[0] == "music_start":
            awaiting.pop(query.message.chat_id, None)
        await query.answer()
        await query.message.delete()
        return
    if action == "mp":                                   # ▶️ listen
        track = track_at(*rest[:2]) if len(rest) >= 2 else None
        if track is None:
            await query.answer(texts.MUSIC_MENU_STALE, show_alert=True)
            return
        await query.answer()
        with track.path.open("rb") as fh:
            await context.bot.send_audio(query.message.chat_id, audio=fh, title=track.name,
                                         filename=track.path.name, read_timeout=120, write_timeout=300)
        return

    if action == "mk" and rest:                          # not in this reel
        await song_out(context, query, rest[0])
        return
    if action in ("mk", "ml", "mc"):                     # the waiting track: keep / library / drop
        track, name = _next_track(context)
        await query.answer()
        if track is None:
            await query.edit_message_text(texts.MUSIC_NOTHING_WAITING)
            return
        if action == "mk":                       # it waits already: say so, and take the other choices away
            await query.edit_message_text(texts.MUSIC_KEPT_NEXT.format(name=name),
                                          reply_markup=InlineKeyboardMarkup([[part_button(song_place(name))]]))
        elif action == "mc":
            _clear(track.parent, "next")
            log.info("deleted the song that waited for the next reel")
            await query.edit_message_text(texts.MUSIC_NEXT_CLEARED)
        else:
            lib = root / "library"
            lib.mkdir(parents=True, exist_ok=True)
            stem = music_lib.safe_name(name) or "מוזיקה"
            _clear(lib, stem)
            shutil.move(str(track), lib / f"{stem}{track.suffix.lower()}")
            log.info("saved to the music library: %s", stem)
            (track.parent / "next.json").unlink(missing_ok=True)
            await query.edit_message_text(texts.MUSIC_SAVED_LIBRARY.format(name=stem))
        return

    job_id = rest[0] if rest else ""
    jobs_dir = _jobs_dir(context)
    if action in ("mcut", "mprev", "mfull", "mpt"):
        job_id, state, track, name = find_song(context, job_id)
        if state is None and track is None:
            await query.answer(texts.MUSIC_NOTHING_WAITING if job_id.startswith("next-") else texts.GONE, show_alert=True)
            return
        where = track.parent / "next.json" if state is None and track else None
        if where and _next_info(track.parent).get("instagram") or state and _fixed_song(
                Job.open(jobs_dir, job_id), _plan_music(Job.open(jobs_dir, job_id))):
            await query.answer(texts.MUSIC_PART_FIXED, show_alert=True)
            return
        if track is not None and (state is None or part_is_free(jobs_dir, state)):
            await song_part(context, query, action, job_id, state, track, name, rest[1] if len(rest) > 1 else "")
            return
    state = JobState.load(jobs_dir, job_id)
    if state is None:
        await query.answer(texts.GONE, show_alert=True)
        return
    if state.status not in (DRAFT, SCHEDULED, REVIEW):
        await query.answer(texts.BUSY, show_alert=True)
        return
    job = Job.open(jobs_dir, job_id)
    review = state.status == REVIEW                      # planned, not rendered: a choice only changes the plan
    if action == "mus":                                  # open the menu
        await query.answer()
        idea = None
        try:
            idea = pipeline.load_plan(job, _ps(context)).song_idea
        except (OSError, ValueError, KeyError):
            pass
        await query.message.reply_text(texts.MUSIC_MENU if tracks else texts.MUSIC_MENU_EMPTY,
                                       reply_markup=music_menu(job_id, tracks, pipeline.uploaded_music(job) is not None,
                                                               has_music=bool(_plan_music(job))
                                                               and not _fixed_song(job, _plan_music(job)), idea=idea),
                                       reply_parameters=None if review else reply_to(state.draft_message_id))
        return
    if action == "mcut":                                 # ✂️ which part of the song
        await query.answer()
        if not _plan_music(job):
            await query.edit_message_text(texts.MUSIC_PART_NONE)
            return
        context.bot_data["awaiting"][query.message.chat_id] = ("music_start", job_id)
        await query.edit_message_text(texts.MUSIC_PART_ASK, reply_markup=part_keyboard(job_id))
        return
    if action in ("mprev", "mfull"):                     # 🎧 listen, then choose
        await query.answer()
        if track is None:
            await query.message.reply_text(texts.MUSIC_PART_NONE)
            return
        try:
            length = float(job.read_json("draft.json").get("duration") or USUAL_REEL)
        except (OSError, ValueError, AttributeError):
            length = USUAL_REEL
        await send_song_parts(context, query.message.chat_id, job_id, track, name, job.file("previews"), length,
                              full=action == "mfull")
        return
    start = None
    choice: str | None = None
    if action == "mpt":
        start = music_lib.LOUDEST if rest[1:2] == ["L"] else music_offset(rest[1] if len(rest) > 1 else "", from_top=True)
        if start is None:
            await query.answer()
            return
        awaiting = context.bot_data["awaiting"]
        if awaiting.get(query.message.chat_id, ("",))[0] == "music_start":
            awaiting.pop(query.message.chat_id, None)
        label = part_label(start)
    elif action == "ms":
        track = track_at(*rest[1:3]) if len(rest) >= 3 else None
        if track is None:
            await query.answer(texts.MUSIC_MENU_STALE, show_alert=True)
            return
        choice, label = track.name, track.name
    elif action == "mu":
        if pipeline.uploaded_music(job) is None:         # it went to another reel since
            await query.answer(texts.MUSIC_NOTHING_WAITING, show_alert=True)
            return
        choice, label = music_lib.UPLOADED, pipeline.upload_name(job) or texts.BTN_MY_TRACK
    elif action == "mt":                                 # the waiting track → this draft
        track, label = _next_track(context)
        if track is None or not take_next_music(context, job):
            await query.answer()
            await query.edit_message_text(texts.MUSIC_NOTHING_WAITING)
            return
        choice = music_lib.UPLOADED
    elif action == "mn":
        choice, label = "", texts.BTN_NO_MUSIC
    else:
        await query.answer()
        return
    await query.answer()
    await _close_choice(query)
    if choice is not None:
        _settled(job)
        state.no_music = not choice
    if review:
        state.save(jobs_dir)
        set_plan_music(job, choice or "")
        if choice:
            await say_song(context.application, state, job, label)
        else:
            await context.bot.send_message(query.message.chat_id, texts.SONG_NONE, reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton(texts.BTN_BOARD_OK, callback_data=f"sb:{job_id}:ok"),
                  InlineKeyboardButton(texts.BTN_AFTER_ALL, callback_data=f"mus:{job_id}")]]))
        return
    cancel_schedule(context.application, job_id)
    state.status, state.scheduled_at = QUEUED, None
    state.save(jobs_dir)
    text = texts.MUSIC_PART_CHOSEN.format(part=label) if start is not None else texts.MUSIC_CHOSEN.format(name=label)
    status = await context.bot.send_message(query.message.chat_id, text, reply_parameters=reply_to(state.draft_message_id))
    await enqueue(context.application, Task(job_id, query.message.chat_id, "revise", music=choice, music_start=start),
                  status)


# ------------------------------------------------------------------------------- deploy
async def cmd_version(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(texts.VERSION.format(version=deploy.version()))


async def cmd_deploy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not deploy.installed():
        await msg.reply_text(texts.DEPLOY_NOT_INSTALLED)
        return
    if deploy.in_progress():
        await msg.reply_text(texts.DEPLOY_RUNNING)
        return
    busy = context.bot_data.get("busy") or context.bot_data["queue"].qsize()
    await msg.reply_text(
        texts.DEPLOY_CONFIRM.format(version=deploy.version(), busy=texts.DEPLOY_BUSY_WARNING if busy else ""),
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(texts.BTN_DEPLOY, callback_data="deploy:go"),
                                            InlineKeyboardButton(texts.BTN_NO, callback_data="deploy:no")]]))


async def on_deploy_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    if query.data != "deploy:go":
        await query.message.delete()
        return
    if deploy.in_progress():
        await query.edit_message_text(texts.DEPLOY_RUNNING)
        return
    deploy.request(query.message.chat_id, query.message.message_id)
    await query.edit_message_text(texts.DEPLOY_STARTED)


async def report_deploy(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs every few seconds: tell the owner how the last deploy went (also after the bot restarted)."""
    result = deploy.unreported_result()
    if result is None:
        return
    if result.get("status") == "updated":
        text = (texts.DEPLOY_AUTO if result.get("trigger") == "auto" else texts.DEPLOY_OK).format(old=result.get("old"), new=result.get("new"),
                                      commits="\n".join(f"• {c}" for c in result.get("commits", [])))
    elif result.get("status") == "uptodate":
        text = texts.DEPLOY_UPTODATE.format(old=result.get("old"))
    else:
        log = "\n".join(result.get("log_tail", [])[-12:])
        text = texts.DEPLOY_FAILED.format(message=result.get("message"), old=result.get("old") or "?",
                                          log=clip(log, 2500))
    chats = [result["chat_id"]] if result.get("chat_id") else sorted(_bs(context).allowed_users)
    try:
        for chat in chats:
            await context.bot.send_message(chat, clip(text, 4000),
                                           reply_parameters=reply_to(result.get("message_id")))
    except TelegramError as exc:
        log.warning("deploy report failed: %s", exc)
        return
    deploy.mark_reported(result)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("handler error", exc_info=context.error)


# ------------------------------------------------------------------------------- housekeeping
async def sweep(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Delete drafts nobody approved, and leftover job folders (crashed runs, CLI --keep)."""
    app = context.application
    jobs_dir = _jobs_dir(app)
    ttl = _bs(app).draft_ttl_hours * 3600
    now = time.time()
    if not jobs_dir.is_dir():
        return
    for entry in jobs_dir.iterdir():
        if not (entry.is_dir() and JOB_ID.match(entry.name)):
            continue                      # leave jobs/in and jobs/out alone
        st = JobState.load(jobs_dir, entry.name)
        if st is None:
            if now - entry.stat().st_mtime > ttl:
                Job(entry).cleanup()
        elif st.status in (DRAFT, FAILED, REVIEW, CHOOSING) and now - st.updated > ttl:
            await remove_buttons(app.bot, st.chat_id, st.draft_message_id)
            await remove_buttons(app.bot, st.chat_id, st.board_message_id)
            Job(entry).cleanup()
            log.info("%s: that was an old draft nobody approved", st.job_id)


async def recover(app: Application) -> None:
    """After a restart: re-arm schedules, publish missed ones, and tell the owner about interrupted work."""
    jobs_dir = _jobs_dir(app)
    tz = _bs(app).timezone
    for st in all_states(jobs_dir):
        job = Job.open(jobs_dir, st.job_id)
        try:
            if st.status == SCHEDULED and st.scheduled_at:
                when = datetime.fromtimestamp(st.scheduled_at, tz)
                if st.scheduled_at <= time.time():
                    app.create_task(do_publish(app, st.job_id,
                                               note=texts.SCHEDULE_MISSED.format(when=describe(when, tz))))
                else:
                    schedule(app, st.job_id, when)
            elif st.status in (QUEUED, WORKING):
                if job.file("draft.mp4").exists():   # an interrupted re-edit: the old draft is still good
                    _restore_plan(job)
                    st.status = DRAFT
                    st.save(jobs_dir)
                    await app.bot.send_message(st.chat_id, texts.RESTARTED_DRAFT,
                                               reply_parameters=reply_to(st.draft_message_id),
                                               reply_markup=draft_keyboard(st.job_id))
                    if _song_waits(job):
                        await offer_song(app, st, job)
                elif job.file("plan.json").exists() and job.file("meta.json").exists():
                    use_waiting_song(job)
                    await send_board(app, st, note=texts.RESTARTED_BOARD)    # planned, not rendered yet
                else:
                    await app.bot.send_message(st.chat_id, texts.RESTARTED_LOST + discard(app, job))
            elif st.status == PUBLISHING:
                st.status = DRAFT
                st.save(jobs_dir)
                await app.bot.send_message(st.chat_id, texts.RESTARTED_PUBLISHING,
                                           reply_parameters=reply_to(st.draft_message_id),
                                           reply_markup=draft_keyboard(st.job_id))
        except Exception as exc:          # one broken job must not stop the bot from starting
            log.warning("recover %s: %s", st.job_id, exc)


async def pin_reminder(app: Application, chat_id: int) -> bool:
    """Telegram does not tell a bot that its chat was opened: a pinned line is what the owner sees each time."""
    try:
        msg = await app.bot.send_message(chat_id, texts.UPLOAD_REMINDER)
        await app.bot.pin_chat_message(chat_id, msg.message_id, disable_notification=True)
    except TelegramError as exc:
        log.warning("reminder not pinned: %s", exc)
        return False
    return True


async def first_reminder(app: Application) -> None:
    """Pinned once; after that only /reminder, so an owner who unpins it is left in peace."""
    if prefs.load().get("reminder_pinned"):
        return
    for chat_id in _bs(app).allowed_users:
        if await pin_reminder(app, chat_id):
            try:
                prefs.save(reminder_pinned=True)
            except OSError as exc:
                log.warning("reminder state not saved: %s", exc)


async def cmd_edit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """The open reels, each with a button to the edit screen."""
    if not web.live:
        await update.effective_message.reply_text(texts.EDITOR_OFF)
        return
    text, keyboard = reel_list(context)
    await update.effective_message.reply_text(text, reply_markup=keyboard)


def reel_list(context, removing: bool = False) -> tuple[str, InlineKeyboardMarkup | None]:
    """The reels waiting for the owner, as buttons that open the edit screen, or that delete one."""
    boards = [st for st in all_states(_jobs_dir(context)) if st.status == REVIEW]
    reels = sorted(boards, key=lambda st: st.created, reverse=True) + open_drafts(_jobs_dir(context))
    if not reels:
        return texts.EDITOR_NOTHING, None
    tz = _bs(context).timezone
    if removing:
        rows = [[InlineKeyboardButton("🗑️ " + draft_label(st, tz), callback_data=f"rm:{st.job_id}")] for st in reels[:8]]
        return texts.REMOVE_WHICH, InlineKeyboardMarkup(
            rows + [[InlineKeyboardButton(texts.BTN_BACK, callback_data="rmback")]])
    rows = [[web.button(st.job_id, draft_label(st, tz))] for st in reels[:8]]
    return texts.EDITOR_WHICH, InlineKeyboardMarkup(
        rows + [[InlineKeyboardButton(texts.BTN_REMOVE_LIST, callback_data="rmlist")]])


async def delete_reel(app: Application, state: JobState) -> None:
    """Delete a reel for good: its files, its schedule, and the buttons and question it has in the chat."""
    cancel_schedule(app, state.job_id)
    awaiting = app.bot_data["awaiting"]
    if awaiting.get(state.chat_id, ("", ""))[1] == state.job_id:
        awaiting.pop(state.chat_id)
    Job.open(_jobs_dir(app), state.job_id).cleanup()
    log.info("%s: the owner deleted this reel", state.job_id)
    for message_id in {state.draft_message_id, state.board_message_id}:
        await remove_buttons(app.bot, state.chat_id, message_id)


async def on_remove_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Deleting from /edit: the list, "sure?", and back to the list, all in the same message."""
    query = update.callback_query
    action, _, job_id = (query.data or "").partition(":")
    note = None
    if job_id:
        state = JobState.load(_jobs_dir(context), job_id)
        if state is None:
            note = texts.GONE
        elif state.status in (QUEUED, WORKING, PUBLISHING):
            note = texts.BUSY
        elif action == "rm":
            await query.answer()
            tz = _bs(context).timezone
            extra = ""
            if state.status == SCHEDULED and state.scheduled_at:
                extra = texts.REMOVE_SCHEDULED.format(when=describe(datetime.fromtimestamp(state.scheduled_at, tz), tz))
            elif state.status == REVIEW and Job.open(_jobs_dir(context), job_id).file("draft.mp4").exists():
                extra = texts.REMOVE_BOTH
            await query.edit_message_text(
                texts.REMOVE_SURE.format(label=draft_label(state, tz), extra=extra),
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton(texts.BTN_REMOVE_YES, callback_data=f"rmyes:{job_id}"),
                    InlineKeyboardButton(texts.BTN_BACK, callback_data="rmlist")]]))
            return
        else:
            await delete_reel(context.application, state)
            note = texts.REMOVED
    await query.answer(note)
    text, keyboard = reel_list(context, removing=action != "rmback")
    try:
        await query.edit_message_text(text, reply_markup=keyboard)
    except BadRequest as exc:                            # a second press: the message already shows this
        log.debug("list not redrawn: %s", exc)


async def start_editor(app: Application) -> None:
    """The edit screen's web server. The bot works without it, so a failure here is only logged."""
    web.live = False
    if not web.url():
        return
    from . import editing
    try:
        server = web.Server(_bs(app), _jobs_dir(app), _ps(app).music_dir, editing.Actions(app))
        await server.start(int(os.environ.get("EDITOR_PORT", "8080")))
    except (OSError, ValueError) as exc:
        log.error("the edit screen could not start: %s", exc)
        return
    app.bot_data["editor"] = server

    async def check(_context) -> None:
        await editing.watch(app)
    app.job_queue.run_repeating(check, interval=60, first=1, name="editor-check")


async def cmd_reminder(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await pin_reminder(context.application, update.effective_chat.id)


async def post_init(app: Application) -> None:
    app.bot_data.update(queue=asyncio.Queue(), busy=None, tasks={}, awaiting={})
    await app.bot.set_my_commands([("help", "איך זה עובד"), ("status", "מה בעבודה ומה מתוזמן"),
                                   ("edit", "מסך העריכה של הרילס הפתוחים"),
                                   ("multi", "ריל אחד מכמה סרטונים"),
                                   ("vocab", "מילים שהתמלול למד"),
                                   ("pattern", "התבניות שלך לרילס"),
                                   ("preview", "אישור שוטים לפני רינדור: כן/לא"),
                                   ("report", "איך הרילס שפורסמו מצליחים"),
                                   ("igcheck", "בדיקת החיבור לאינסטגרם"),
                                   ("reminder", "תזכורת: לשלוח כקובץ"),
                                   ("style", "תבנית מריל לדוגמה"),
                                   ("music", "ספריית המוזיקה"),
                                   ("cancel", "ביטול הפעולה שמחכה לתשובה"),
                                   ("deploy", "עדכון הבוט לגרסה האחרונה"), ("version", "הגרסה שרצה")])
    await start_editor(app)
    await recover(app)
    await first_reminder(app)
    # a plain asyncio task: Application.stop() would wait forever for an app.create_task() loop
    app.bot_data["worker"] = asyncio.get_running_loop().create_task(worker(app))
    app.job_queue.run_repeating(sweep, interval=3600, first=60, name="sweep")
    app.job_queue.run_repeating(collect_numbers, interval=3600, first=90, name="numbers")
    app.job_queue.run_repeating(report_deploy, interval=5, first=1, name="deploy-report")
    log.info("bot ready (version %s, local Bot API: %s)", deploy.version(), _bs(app).local_mode)


async def post_stop(app: Application) -> None:
    task = app.bot_data.get("worker")
    if task:
        task.cancel()
    if app.bot_data.get("editor"):
        await app.bot_data["editor"].stop()


def build_app(settings: BotSettings, ps: pipeline_config.Settings) -> Application:
    # no link previews: the help's example links otherwise pull in an Instagram card
    builder = (ApplicationBuilder().token(settings.token).post_init(post_init).post_stop(post_stop)
               .defaults(Defaults(link_preview_options=LinkPreviewOptions(is_disabled=True)))
               .connect_timeout(30).read_timeout(60).write_timeout(600).media_write_timeout(600)
               .get_updates_read_timeout(60))
    if settings.api_url:
        builder = builder.base_url(f"{settings.api_url}/bot").base_file_url(f"{settings.api_url}/file/bot")
    if settings.local_mode:
        builder = builder.local_mode(True)
    app = builder.build()
    app.bot_data.update(settings=settings, pipeline=ps)
    app.add_handler(TypeHandler(Update, only_owner), group=-1)
    app.add_handler(CommandHandler(["start", "help"], cmd_help))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("style", cmd_style))
    app.add_handler(CommandHandler("music", cmd_music))
    app.add_handler(CommandHandler("deploy", cmd_deploy))
    app.add_handler(CommandHandler("version", cmd_version))
    app.add_handler(CallbackQueryHandler(on_deploy_button, pattern=r"^deploy:"))
    app.add_handler(CallbackQueryHandler(on_music_button, pattern=r"^(mus|ms|mp|mn|mu|mx|mt|mk|ml|mc|mcut|mpt|mprev|mfull)(:|$)"))
    app.add_handler(MessageHandler(filters.VIDEO | filters.Document.VIDEO, on_video))
    app.add_handler(CommandHandler("multi", cmd_multi))
    app.add_handler(CommandHandler("vocab", cmd_vocab))
    app.add_handler(CallbackQueryHandler(on_collect_button, pattern=r"^(mmgo|mmx):"))
    app.add_handler(CallbackQueryHandler(on_loose_button, pattern=r"^fb:"))
    app.add_handler(CallbackQueryHandler(on_remove_button, pattern=r"^(rm:|rmyes:|rmlist$|rmback$)"))
    app.add_handler(CallbackQueryHandler(on_dictated_button, pattern=r"^vc:"))
    app.add_handler(CallbackQueryHandler(on_plan_button, pattern=r"^(tpl|ord|sil|sb|hk|cov|cvs):"))
    app.add_handler(CallbackQueryHandler(on_stop_button, pattern=r"^st:"))
    app.add_handler(CallbackQueryHandler(on_instagram_button, pattern=r"^(ig|igt|igp|igs):"))
    app.add_handler(CommandHandler("pattern", cmd_pattern))
    app.add_handler(CallbackQueryHandler(on_pattern_button, pattern=r"^pt:"))
    app.add_handler(CommandHandler("preview", cmd_preview))
    app.add_handler(CommandHandler("igcheck", cmd_igcheck))
    app.add_handler(CommandHandler("report", cmd_report))
    app.add_handler(CommandHandler("reminder", cmd_reminder))
    app.add_handler(CommandHandler("edit", cmd_edit))
    app.add_handler(MessageHandler(filters.AUDIO | filters.Document.AUDIO, on_audio))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(MessageHandler(filters.VOICE, on_voice))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_error_handler(on_error)
    return app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format=logs.FORMAT)
    logs.keep()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)  # deploy-report runs every 5 s
    try:
        settings = load()
        ps = pipeline_config.load()
        ps.jobs_dir.mkdir(parents=True, exist_ok=True)
        build_app(settings, ps).run_polling(allowed_updates=["message", "callback_query", "my_chat_member"],
                                            drop_pending_updates=False)
    except Exception:
        log.exception("the bot stopped")                 # in the log file too, for the next one to tell about
        raise
