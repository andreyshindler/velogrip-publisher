"""What the edit screen does: the actions behind bot/web.py's API, and the preview videos made for it."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime

from telegram.ext import Application

from pipeline import memory
from pipeline import vocab as vocab_lib
from pipeline import workbench
from pipeline.jobs import Job

from . import app as bot
from . import prefs, texts, web
from .state import DRAFT, PUBLISHING, QUEUED, REVIEW, SCHEDULED, JobState
from .timeparse import describe

log = logging.getLogger("bot.editing")

CAPTION_MAX = 2200        # Instagram's limit
ASK_MAX = 1500
EDITABLE = (DRAFT, SCHEDULED, REVIEW)


# ------------------------------------------------------------------------------- preview videos
def want_preview(app: Application, job_id: str) -> dict:
    """Start making the job's preview video unless it is being made. → {"fraction", "failed"}"""
    previews = app.bot_data.setdefault("previews", {})
    current = previews.get(job_id)
    if current and not current["task"].done():
        return current
    current = previews[job_id] = {"fraction": 0.0, "failed": False}
    current["task"] = asyncio.get_running_loop().create_task(_make_preview(app, job_id, current))
    return current


async def _make_preview(app: Application, job_id: str, current: dict) -> None:
    lock = app.bot_data.setdefault("preview_lock", asyncio.Lock())
    memory.on_wait.set(None)                       # not the step the status message shows
    async with lock:                               # one at a time
        try:
            job = Job.open(bot._jobs_dir(app), job_id)
            began = time.monotonic()
            await asyncio.to_thread(workbench.build_proxy, job, bot._ps(app),
                                    lambda f: current.update(fraction=f))
            log.info("%s: preview ready (%.0fs)", job_id, time.monotonic() - began)
        except FileNotFoundError:                  # the reel was deleted or published meanwhile
            current["failed"] = True
        except Exception as exc:
            current["failed"] = True
            log.warning("no preview for %s: %s", job_id, exc)


# ------------------------------------------------------------------------------- the page's requests
class Actions:
    def __init__(self, app: Application):
        self.app = app
        self.jobs_dir = bot._jobs_dir(app)
        self.settings = bot._ps(app)
        self.applying = asyncio.Lock()

    def _load(self, job_id: str) -> tuple[JobState, Job]:
        state = JobState.load(self.jobs_dir, job_id)
        if state is None or state.chat_id not in bot._bs(self.app).allowed_users:
            raise web.Refused("gone")
        return state, Job.open(self.jobs_dir, job_id)

    def _version(self, state: JobState, job: Job) -> str:
        return workbench.version(job, state.revisions, state.caption, state.cover)

    def _editable(self, job_id: str, body: dict) -> tuple[JobState, Job]:
        """The job, when the page still shows what it really is now."""
        state, job = self._load(job_id)
        if state.status not in EDITABLE:
            raise web.Refused("busy")
        if body.get("version") != self._version(state, job):
            raise web.Refused("changed")
        return state, job

    async def open(self, job_id: str, body: dict) -> dict:
        state, job = self._load(job_id)
        answer = await self.status(job_id, body)
        if state.status not in EDITABLE:
            return answer
        try:
            shown = await asyncio.to_thread(workbench.snapshot, job, self.settings)
        except (OSError, ValueError, KeyError) as exc:
            log.warning("cannot open %s in the edit screen: %s", job_id, exc)
            raise web.Refused("no_plan") from exc
        if shown["proxy"] is None and body.get("retry") is not False:
            want_preview(self.app, job_id)
        caption = state.caption
        if state.status == REVIEW:                 # the text planned with these shots
            caption = bot.pipeline.load_plan(job, self.settings).full_caption()
        return {**answer, **shown, "version": self._version(state, job), "caption": caption, "cover": state.cover,
                "caption_max": CAPTION_MAX, "ask_max": ASK_MAX, "number": state.revisions + 1,
                "media": web.media_base(bot._bs(self.app).token, job_id)}

    async def trouble(self, job_id: str, body: dict) -> dict:
        """Something did not work on the owner's phone: into the log, where it can be found."""
        what = re.sub(r"[^A-Za-z0-9 =.:-]", "", str(body.get("what") or ""))[:120]
        log.warning("edit screen: trouble on the phone for %s: %s", job_id, what)
        return {}

    async def status(self, job_id: str, body: dict) -> dict:
        state = JobState.load(self.jobs_dir, job_id)
        link = self.app.bot_data.get("published", {}).get(job_id)
        if state is None and link is not None:
            return {"status": "published", "link": link}
        state, job = self._load(job_id)
        working = self.app.bot_data.get("tracker")
        draft = job.file("draft.mp4")
        answer = {"status": state.status, "draft": int(draft.stat().st_mtime) if draft.exists() else 0,
                  "percent": round(100 * working[1].overall()) if working and working[0] == job_id else 0}
        if state.scheduled_at:
            tz = bot._bs(self.app).timezone
            answer["scheduled"] = describe(datetime.fromtimestamp(state.scheduled_at, tz), tz)
        making = self.app.bot_data.get("previews", {}).get(job_id)
        if making:
            answer["preview"] = {"percent": round(100 * making["fraction"]), "failed": making["failed"],
                                 "done": making["task"].done()}
        return answer

    async def apply(self, job_id: str, body: dict) -> dict:
        """Save the owner's changes. Text and cover are saved at once; anything in the video renders it again."""
        async with self.applying:
            return await self._apply(job_id, body)

    async def _apply(self, job_id: str, body: dict) -> dict:
        app, jobs_dir = self.app, self.jobs_dir
        state, job = self._editable(job_id, body)
        caption, ask, cover = body.get("caption"), body.get("ask") or "", body.get("cover")
        if (not isinstance(ask, str) or len(ask) > ASK_MAX
                or (caption is not None and (not isinstance(caption, str) or len(caption) > CAPTION_MAX))
                or (cover is not None and (isinstance(cover, bool) or not isinstance(cover, (int, float))
                                           or not 0 <= cover <= 600))):
            raise web.Refused("bad")
        ask = ask.strip()
        try:
            plan, changed, fixes = await asyncio.to_thread(workbench.apply, job, self.settings, body)
        except workbench.EditError as exc:
            raise web.Refused(str(exc)) from exc
        state, job = self._editable(job_id, body)      # nothing else touched it meanwhile
        review = state.status == REVIEW
        parts = [name for name, there in (
            ("the video", changed), (f"{len(fixes)} caption line(s)", fixes), ("a request to the editor", ask),
            ("post text", caption is not None and caption.strip() != state.caption.strip()),
            ("cover", cover is not None and cover != state.cover)) if there]
        log.info("%s: edit screen changes: %s", job_id, ", ".join(parts) or "none")
        if review or ask:                              # the post's text travels with the plan
            if caption is not None:
                plan["ig_caption"], plan["hashtags"] = caption.strip(), []
        if caption is not None and not review:
            state.caption = caption.strip()
        awaiting = app.bot_data["awaiting"]
        if awaiting.get(state.chat_id, ("", ""))[1] == job_id:   # the chat's open question is settled here
            awaiting.pop(state.chat_id)
        if fixes:
            old, new = [a for a, _ in fixes], [b or "-" for _, b in fixes]
            await asyncio.to_thread(vocab_lib.learn, old, new)

        render = changed or review or bool(ask)
        if not render:
            if cover is not None:
                state.cover = round(float(cover), 2)
            state.save(jobs_dir)
            log.info("done %s → saved, nothing to render", job_id)
            return {"render": False, **await self.open(job_id, body)}

        bot.cancel_schedule(app, job_id)
        state.status, state.scheduled_at = QUEUED, None
        if review:
            await bot.remove_buttons(app.bot, state.chat_id, state.board_message_id)
        if ask:                                        # the AI editor starts from the owner's own changes
            bot._keep_plan(job)
            job.write_json("plan.json", plan)
            task = bot.Task(job_id, state.chat_id, "revise", feedback=ask)
        elif review:
            if bot.take_waiting_music(app, job):
                plan["music"], plan["music_start"] = bot.music_lib.UPLOADED, None
                await app.bot.send_message(state.chat_id, texts.MUSIC_INTO_REEL)
            job.write_json("plan.json", plan)
            task = bot.Task(job_id, state.chat_id, "render", cover=cover)
        else:
            task = bot.Task(job_id, state.chat_id, "revise", plan=plan, cover=cover)
        state.save(jobs_dir)
        await bot.enqueue(app, task)
        return {"render": True, **await self.status(job_id, body)}

    async def publish(self, job_id: str, body: dict) -> dict:
        """Publish the draft now, or at `when` ("2027-01-02T19:00", the owner's time)."""
        async with self.applying:                      # not while changes are being saved
            return await self._publish(job_id, body)

    async def _publish(self, job_id: str, body: dict) -> dict:
        state, _ = self._editable(job_id, body)
        if state.status == REVIEW:
            raise web.Refused("busy")
        when = body.get("when")
        if when is None:
            state.status = PUBLISHING                  # before anything else can start
            state.save(self.jobs_dir)
            self.app.create_task(bot.do_publish(self.app, job_id))
            return await self.status(job_id, body)
        tz = bot._bs(self.app).timezone
        try:
            at = datetime.strptime(when, "%Y-%m-%dT%H:%M").replace(tzinfo=tz)
        except (TypeError, ValueError) as exc:
            raise web.Refused("when") from exc
        if at <= datetime.now(tz):
            raise web.Refused("when")
        state.status, state.scheduled_at = SCHEDULED, at.timestamp()
        state.save(self.jobs_dir)
        bot.schedule(self.app, job_id, at)
        await self.app.bot.send_message(state.chat_id, texts.SCHEDULED.format(when=describe(at, tz)),
                                        reply_markup=bot.draft_keyboard(job_id, scheduled=True))
        return await self.status(job_id, body)

    async def unschedule(self, job_id: str, body: dict) -> dict:
        state, _ = self._load(job_id)
        if state.status != SCHEDULED:
            raise web.Refused("changed")
        bot.cancel_schedule(self.app, job_id)
        state.status, state.scheduled_at = DRAFT, None
        state.save(self.jobs_dir)
        log.info("%s: the schedule was cancelled", job_id)
        await self.app.bot.send_message(state.chat_id, texts.UNSCHEDULED, reply_markup=bot.draft_keyboard(job_id))
        return await self.status(job_id, body)

    async def delete(self, job_id: str, body: dict) -> dict:
        async with self.applying:                      # not while changes are being saved
            state, _ = self._editable(job_id, body)
            await bot.delete_reel(self.app, state)
        await self.app.bot.send_message(state.chat_id, texts.DELETED)
        return {"status": "deleted"}


# ------------------------------------------------------------------------------- is it connected?
async def watch(app: Application) -> None:
    """Turns the edit screen's buttons on once EDITOR_URL reaches the bot, and off when it stops doing so."""
    now = web.was_reached() or await web.reachable()
    if now != web.live:
        log.info("edit screen %s: %s", "connected" if now else "NOT reachable", web.url())
    web.live = now
    if now and not prefs.load().get("editor_announced"):
        prefs.save(editor_announced=True)
        for owner in bot._bs(app).allowed_users:
            await app.bot.send_message(owner, texts.EDITOR_READY)
