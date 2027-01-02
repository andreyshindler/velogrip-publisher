"""The edit screen: who may use it (Telegram's signature), what it shows, and what its changes do to the reel.
Rendering and the preview video are replaced; the web server, the plan handling and the bot are real."""

import asyncio
import hashlib
import hmac
import json
import os
import socket
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

import httpx

from bot import web
from pipeline import config as pipeline_config
from pipeline import plan as plan_mod
from pipeline import run as pipeline_run
from pipeline import workbench
from pipeline.jobs import Job
from tests import test_storyboard

OWNER, TOKEN = test_storyboard.OWNER, "123:fake"
SAID = [(1.0, 1.5, "מבט"), (1.5, 2.0, "קדימה"), (2.0, 2.6, "תמיד"), (8.3, 8.8, "עוד"), (8.8, 9.3, "משהו"),
        (20.5, 21.0, "משקל"), (21.0, 21.6, "אחורה")]


def signed(user=OWNER, token=TOKEN, age=0, **extra) -> str:
    """initData as Telegram makes it."""
    fields = {"auth_date": str(int(time.time()) - age), "query_id": "AAE", "user": json.dumps({"id": user}), **extra}
    text = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    return urlencode({**fields, "hash": hmac.new(secret, text.encode(), hashlib.sha256).hexdigest()})


class Signatures(unittest.TestCase):
    owner = frozenset({OWNER})

    def check(self, raw):
        return web.check_init_data(raw, TOKEN, self.owner)

    def test_only_telegrams_fresh_signature_for_the_owner(self):
        self.assertEqual(self.check(signed()), OWNER)
        self.assertEqual(self.check(signed(signature="abc")), OWNER)      # a field Telegram added later
        self.assertIsNone(self.check(signed(user=7)))                     # signed, but somebody else
        self.assertIsNone(self.check(signed(token="999:other")))          # another bot's signature
        self.assertIsNone(self.check(signed(age=13 * 3600)))
        self.assertIsNone(self.check(signed(age=-3600)))
        self.assertIsNone(self.check(signed().replace("%3A+42", "%3A+43")))
        for raw in ("", "hash=", "x" * 9000, "user=%7B%22id%22%3A42%7D", signed() + "&user=%7B%22id%22%3A42%7D",
                    "hash=é"):
            self.assertIsNone(self.check(raw), raw[:40])

    def test_media_addresses_are_for_one_job_and_a_while(self):
        job, other = "20270101-120000-abcdef", "20270101-120000-abcdee"
        pass_ = web.media_base(TOKEN, job).split("/")[2]
        self.assertTrue(web.media_allowed(TOKEN, job, pass_))
        self.assertFalse(web.media_allowed(TOKEN, other, pass_))
        self.assertFalse(web.media_allowed("999:other", job, pass_))
        expires, _, sig = pass_.partition("-")
        self.assertFalse(web.media_allowed(TOKEN, job, f"{int(expires) + 1}-{sig}"))
        with mock.patch("time.time", return_value=time.time() + 13 * 3600):
            self.assertFalse(web.media_allowed(TOKEN, job, pass_))
        for bad in ("", "-", "x-y", f"{expires}-", "²-a"):
            self.assertFalse(web.media_allowed(TOKEN, job, bad))


class Workbench(unittest.TestCase):
    """The plan behind the page: one 60 s clip, a teaser and two talking shots."""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {"MUSIC_DIR": self.tmp.name + "/music", "JOBS_DIR": self.tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.settings = pipeline_config.load()
        self.job = Job.create(Path(self.tmp.name))
        self.job.write_json("meta.json", {"source": "source.mp4", "info": test_storyboard.INFO})
        self.job.write_json("transcript.json", [{"start": a, "end": b, "text": w} for a, b, w in SAID])
        self.plan()

    def plan(self, **extra):
        self.job.write_json("plan.json", {"segments": test_storyboard.SEGMENTS, "order": "sent", **extra})

    def apply(self, **edit):
        return workbench.apply(self.job, self.settings, edit)

    def shots(self, *order, **times):
        rows = {s["id"]: {k: s[k] for k in ("id", "start", "end")} for s in self.shown()["shots"]}
        for key, (start, end) in times.items():
            rows[int(key[1:])].update(start=start, end=end)
        return [rows[n] for n in order]

    def shown(self):
        return workbench.snapshot(self.job, self.settings)

    def test_the_part_chosen_before_there_is_a_draft(self):
        self.plan(music="uploaded")
        self.job.file("music_upload.mp3").write_bytes(b"ID3 song")
        for start in (80.0, "loudest"):
            self.job.write_json("music_upload.json", {"name": "Flow", "start": start})
            self.assertEqual(self.shown()["music"]["start"], start)
        self.job.write_json("draft.json", {"music_from": 12.5})       # what really plays in the draft
        self.assertEqual(self.shown()["music"]["start"], 12.5)

    def test_what_the_page_gets(self):
        shown = self.shown()
        self.assertEqual([(s["start"], s["end"], s["mute"]) for s in shown["shots"]],
                         [(40, 42, True), (1, 8, False), (20, 26, False)])
        self.assertEqual((shown["shots"][1]["lo"], shown["shots"][1]["hi"]), (0, 11))   # 3 s around it, in the clip
        self.assertEqual([(ln["text"], bool(ln.get("extra"))) for ln in shown["lines"]],
                         [("מבט קדימה תמיד", False), ("עוד משהו", True), ("משקל אחורה", False)])
        self.assertEqual(shown["lines"][0]["words"][1], (1.5, 2.0, "קדימה"))
        self.assertIsNone(shown["proxy"])
        json.dumps(shown)

    def test_no_change_is_no_change(self):
        plan, changed, fixes = self.apply(shots=self.shots(0, 1, 2), lines={}, hook="", music={})
        self.assertEqual((changed, fixes), (False, []))
        self.assertEqual(plan["order"], "sent")
        self.assertIsNone(plan["caption_lines"])

    def test_order_removal_and_length(self):
        plan, changed, _ = self.apply(shots=self.shots(2, 1, s1=(1, 7.5)))
        self.assertTrue(changed)
        self.assertEqual(plan["order"], "manual")
        self.assertEqual([(s["start"], s["end"]) for s in plan["segments"]], [(20, 26), (1, 7.5)])
        self.assertEqual(plan["segments"][0]["badge"], "check")
        again = plan_mod.from_dict(plan, source_duration=60, max_seconds=90)          # what the draft does with it
        self.assertEqual([s.start for s in again.segments], [20, 1])
        self.assertTrue(again.hand_timed, "the music may move the owner's cuts only a little")
        plan, _, _ = self.apply(shots=self.shots(2, 1))
        self.assertFalse(plan["hand_timed"], "another order only")

    def test_fixed_caption_keeps_the_others_and_their_times(self):
        plan, changed, fixes = self.apply(lines={"0": "מבט קדימה  תמיד!", "2": ""})
        self.assertTrue(changed)
        self.assertEqual(fixes, [("מבט קדימה תמיד", "מבט קדימה תמיד!"), ("משקל אחורה", "")])
        self.assertEqual(plan["caption_lines"], [{"start": 1.0, "end": 2.6, "text": "מבט קדימה תמיד!"}])
        self.assertTrue(plan["captions"])

    def test_a_longer_shot_brings_the_caption_of_what_is_now_heard(self):
        self.plan(caption_lines=[{"start": 1, "end": 2.6, "text": "מבט קדימה תמיד"},
                                 {"start": 20.5, "end": 21.6, "text": "משקל אחורה"}])
        plan, _, _ = self.apply(shots=self.shots(0, 1, 2, s1=(1, 9.5)))
        self.assertEqual([ln["text"] for ln in plan["caption_lines"]], ["מבט קדימה תמיד", "עוד משהו", "משקל אחורה"])
        plan, _, _ = self.apply(shots=self.shots(1, 2))                  # and not when it is not heard
        self.assertEqual(len(plan["caption_lines"]), 2)

    def test_a_reel_without_captions_stays_so(self):
        self.plan(captions=False)
        self.assertEqual(self.shown()["lines"], [])
        plan, _, _ = self.apply(shots=self.shots(2, 1))
        self.assertFalse(plan["captions"])

    def test_broll_moves_with_its_sound(self):
        self.job.write_json("plan.json", {"order": "sent", "segments": [{"start": 1, "end": 8, "picture": 30}]})
        plan, _, _ = self.apply(shots=self.shots(0, s0=(2.5, 8)))
        self.assertEqual(plan["segments"][0]["picture"], 31.5)

    def test_music(self):
        library = Path(self.tmp.name) / "music" / "library"
        library.mkdir(parents=True)
        (library / "אנרגטי.mp3").write_bytes(b"x")
        plan, changed, _ = self.apply(music={"choice": "אנרגטי", "volume": 0.8, "start": "loudest"})
        self.assertTrue(changed)
        self.assertEqual((plan["music"], plan["music_volume"], plan["music_start"]), ("אנרגטי", 0.8, "loudest"))
        self.assertTrue(plan["beat_sync"])
        plan, changed, _ = self.apply(music={"beat": False})
        self.assertEqual((changed, plan["beat_sync"]), (True, False))
        self.assertFalse(self.apply(music={"beat": True})[1], "that is how it was")
        for bad in ({"choice": "../secret"}, {"choice": "uploaded"}, {"volume": "x"}, {"start": float("nan")}, [],
                    {"beat": 1}):
            with self.assertRaises(workbench.EditError):
                self.apply(music=bad)

    def test_what_is_refused(self):
        for error, shots in (("empty", []), ("bad", [{"id": 9, "start": 1, "end": 5}]), ("bad", [{"id": 1}]),
                             ("bad", self.shots(1, 1)), ("bad", [{"id": True, "start": 1, "end": 5}]),
                             ("short_shot", self.shots(0, 1, s1=(1, 1.2))), ("too_short", self.shots(0)),
                             ("too_long", self.shots(0, 1, 2, s1=(0, 60), s2=(0, 60)))):
            with self.subTest(error), self.assertRaises(workbench.EditError) as caught:
                with mock.patch.object(plan_mod, "_in_order", lambda segs, cuts: segs):   # overlaps are not the point
                    workbench.apply(self.job, replace(self.settings, max_seconds=40), {"shots": shots})
            self.assertEqual(str(caught.exception), error)

    def test_preview_windows(self):
        meta, plan = self.job.read_json("meta.json"), pipeline_run.load_plan(self.job, self.settings)
        self.assertEqual([(w["lo"], w["hi"], w["at"]) for w in workbench._windows(meta, plan)],
                         [(0, 11, 0), (17, 29, 11), (37, 45, 23)])

        def cut(inputs, out, pieces, progress=None, preview=False):
            self.assertTrue(preview)
            out.write_bytes(b"v")
            return 31.0
        with mock.patch.object(pipeline_run.media, "cut_pieces", side_effect=cut) as made:
            first = workbench.build_proxy(self.job, self.settings)
            self.assertEqual(workbench.build_proxy(self.job, self.settings), first)
            self.assertEqual(made.call_count, 1)
            self.assertEqual(self.shown()["shots"][0]["window"], 2)
            plan, _, _ = self.apply(shots=self.shots(2, 1, s1=(1, 9.5)))      # still inside the preview
            self.job.write_json("plan.json", plan)
            workbench.build_proxy(self.job, self.settings)
            self.assertEqual(made.call_count, 1)
            plan, _, _ = self.apply(shots=self.shots(0, 1, s1=(1, 11)))       # to its edge: a new one
            self.job.write_json("plan.json", plan)
            workbench.build_proxy(self.job, self.settings)
            self.assertEqual(made.call_count, 2)
        self.assertEqual(len(list(self.job.path.glob("proxy_*.mp4"))), 1)


class Screen(test_storyboard.Storyboard):
    """The page's requests against the running bot."""

    async def asyncSetUp(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.address = f"http://127.0.0.1:{port}/"
        more = mock.patch.dict(os.environ, EDITOR_URL=self.address, EDITOR_PORT=str(port))
        more.start()
        self.addCleanup(more.stop)
        self.made = []

        def proxy(job, settings, progress=None):
            self.made.append(job.id)
            return {}
        preview = mock.patch.object(workbench, "build_proxy", proxy)
        preview.start()
        self.addCleanup(preview.stop)
        self.addCleanup(setattr, web, "live", False)
        await super().asyncSetUp()
        self.http = httpx.AsyncClient(base_url=self.address, trust_env=False)
        self.addAsyncCleanup(self.http.aclose)
        await self.said("מסך העריכה מחובר")

    async def call(self, action, auth=None, want=200, **body):
        if "job" not in body:
            body["job"] = self.state()[0].name
        res = await self.http.post(f"api/{action}", json=body,
                                   headers={"Authorization": "tma " + (signed() if auth is None else auth)})
        self.assertEqual(res.status_code, want, res.text)
        return res.json()

    async def draft(self):
        mark = len(self.fake.calls)
        self.press(await self.new_board(), "sb:", ":ok")
        return await self.video(mark)

    def words(self):                                  # the fake pipeline prepares no transcript
        (self.state()[0] / "transcript.json").write_text(
            json.dumps([{"start": a, "end": b, "text": w} for a, b, w in SAID]))

    @staticmethod
    def buttons(fields):
        return [b for row in json.loads(fields["reply_markup"])["inline_keyboard"] for b in row]

    async def test_strangers_get_nothing(self):
        await self.draft()
        for auth in ("x", signed(user=7), signed(token="999:other")):
            for action in ("open", "status", "apply", "publish", "unschedule", "delete"):
                await self.call(action, auth=auth, want=401)
        self.assertEqual(self.state()[1]["status"], "draft")
        await self.call("open", job="../../etc", want=404)
        await self.call("open", job="20270101-120000-abcdef", want=404)
        job = self.state()[0].name
        for path in (f"m/{job}/9999999999-abc/draft", f"m/{job}/x/draft", "m/../app.py", "fonts/../../x.woff2",
                     "static/app.js", "../app.py"):
            self.assertIn((await self.http.get(path)).status_code, (403, 404), path)
        page = await self.http.get("")
        self.assertIn("frame-ancestors", page.headers["content-security-policy"])
        self.assertNotIn(TOKEN, page.text)

    async def test_buttons_open_the_screen(self):
        board = await self.new_board()
        job = self.state()[0].name
        self.assertEqual(self.buttons(board)[0]["web_app"]["url"], f"{self.address}?job={job}")
        mark = len(self.fake.calls)
        self.press_any(board, "sb:", ":ok")
        draft = await self.video(mark)
        self.assertEqual([next(iter(set(b) - {"text"})) for b in self.buttons(draft)],
                         ["web_app"] + ["callback_data"] * 4)
        self.assertEqual(set(self.made), {job})             # its preview was prepared in the meantime
        self.fake.send_text(OWNER, "/edit")
        which = await self.said("איזה ריל לערוך", mark)
        self.assertIn(job, self.buttons(which)[0]["web_app"]["url"])

    def press_any(self, fields, prefix, suffix=""):
        found = next(b["callback_data"] for b in self.buttons(fields)
                     if b.get("callback_data", "").startswith(prefix) and b["callback_data"].endswith(suffix))
        self.fake.press(OWNER, found, fields["_mid"])

    press = press_any

    async def settled(self, status="draft"):
        for _ in range(200):
            if self.state()[1]["status"] == status:
                return self.state()[1]
            await asyncio.sleep(0.05)
        self.fail(f"still {self.state()[1]['status']}")

    async def test_trouble_on_the_phone_is_logged(self):
        await self.draft()
        with self.assertLogs("bot.editing", level="WARNING") as logged:
            await self.call("trouble", what="song NotAllowedError error=0\nfake line <b>" + "x" * 300)
        self.assertEqual(len(logged.output), 1)
        self.assertIn("song NotAllowedError error=0fake line b", logged.output[0])
        self.assertNotIn("\n", logged.output[0])
        self.assertLess(len(logged.output[0]), 250)
        await self.call("trouble", auth="x", want=401, what="x")

    async def test_all_changes_in_one_render(self):
        await self.draft()
        self.words()
        shown = await self.call("open")
        edit = {"version": shown["version"], "caption": "טקסט שלי #mtb", "cover": 3.5, "hook": "כותרת",
                "lines": {"0": "מבט קדימה, תמיד"},
                "shots": [{k: s[k] for k in ("id", "start", "end")} for s in (shown["shots"][2], shown["shots"][1])]}
        before, mark = len(self.drafts), len(self.fake.calls)
        with self.assertLogs(level="INFO") as logged:
            answer = await self.call("apply", **edit)
            self.assertTrue(answer["render"])
            draft = await self.video(mark)
            await self.settled()
            for _ in range(100):
                if "done" in logged.output[-1]:
                    break
                await asyncio.sleep(0.05)
        said = "\n".join(logged.output)                     # the whole way is in the log, the owner's words are not
        for part in ("edit screen changes: the video, 1 caption line(s), post text, cover",
                     "queued", "started", f"{self.state()[0].name}: changes from the edit screen → draft 2 sent, 16.8s"):
            self.assertIn(part, said)
        for words in ("טקסט שלי", "מבט קדימה", "כותרת"):
            self.assertNotIn(words, said)
        self.assertIn("טיוטה 2", draft["caption"])
        self.assertIn("טקסט שלי", draft["caption"])
        self.assertEqual(len(self.drafts), before + 1)
        plan = self.drafts[-1]["plan_override"]
        self.assertEqual([s["start"] for s in plan["segments"]], [20, 1])
        self.assertEqual((plan["hook"], plan["caption_lines"][0]["text"]), ("כותרת", "מבט קדימה, תמיד"))
        state = await self.settled()
        self.assertEqual((state["cover"], state["caption"]), (3.5, "טקסט שלי #mtb"))
        self.assertFalse((self.state()[0] / "plan_prev.json").exists())
        await self.call("apply", **edit, want=409)          # the page is older than the reel now

    async def test_text_and_cover_are_saved_without_a_render(self):
        await self.draft()
        self.words()
        shown = await self.call("open")
        before = len(self.drafts)
        answer = await self.call("apply", version=shown["version"], caption="רק הטקסט", cover=2.0,
                                 shots=[{k: s[k] for k in ("id", "start", "end")} for s in shown["shots"]])
        self.assertFalse(answer["render"])
        self.assertNotEqual(answer["version"], shown["version"])
        state = self.state()[1]
        self.assertEqual((state["caption"], state["cover"], state["status"]), ("רק הטקסט", 2.0, "draft"))
        self.assertEqual(len(self.drafts), before)
        for bad in ({"caption": 5}, {"caption": "x" * 2201}, {"cover": "1"}, {"cover": -1}, {"ask": ["x"]}, {"lines": ["x"]}):
            await self.call("apply", version=answer["version"], want=409, **bad)

    async def test_a_failed_render_keeps_the_draft_and_its_plan(self):
        await self.draft()
        self.words()
        plan, shown = self.plan(), await self.call("open")
        self.error = "boom"
        mark = len(self.fake.calls)
        await self.call("apply", version=shown["version"], hook="אחרת")
        await self.said("boom", mark)
        await self.settled()
        self.assertEqual(self.plan(), plan)

    async def test_shots_are_edited_before_the_first_render(self):
        await self.new_board()
        self.words()
        shown = await self.call("open")
        self.assertEqual(shown["status"], "review")
        mark = len(self.fake.calls)
        await self.call("apply", version=shown["version"], caption="כיתוב חדש", cover=1.5,
                        shots=[{"id": 1, "start": 1, "end": 7}])
        await self.video(mark)
        self.assertEqual(self.drafts[-1]["plan_override"]["segments"][0]["end"], 7)
        self.assertEqual(self.drafts[-1]["plan_override"]["ig_caption"], "כיתוב חדש")
        self.assertEqual((await self.settled())["cover"], 1.5)

    async def test_a_request_to_the_editor_starts_from_the_owners_changes(self):
        await self.draft()
        self.words()
        plan, shown = self.plan(), await self.call("open")
        mark = len(self.fake.calls)
        seen = []
        real = pipeline_run.draft

        def spy(job, settings, **kw):
            seen.append(job.read_json("plan.json"))
            return real(job, settings, **kw)
        with mock.patch.object(pipeline_run, "draft", spy):
            await self.call("apply", version=shown["version"], ask="תוסיף הילוך איטי",
                            shots=[{"id": 1, "start": 1, "end": 8}])
            board = await self.board(mark)
        self.assertEqual(len(seen[0]["segments"]), 1)
        self.assertEqual(self.drafts[-1]["feedback"], "תוסיף הילוך איטי")
        self.press(board, "sb:", ":x")                      # cancelled: the draft is as it was before the screen
        await self.settled()
        self.assertEqual(self.plan(), plan)

    async def test_publish_schedule_and_busy(self):
        await self.draft()
        self.words()
        shown = await self.call("open")
        for when in ("2020-01-01T10:00", "tomorrow", 5):
            await self.call("publish", version=shown["version"], when=when, want=409)
        await self.call("publish", version="old", want=409)
        answer = await self.call("publish", version=shown["version"], when="2099-01-01T10:00")
        self.assertEqual(answer["status"], "scheduled")
        self.assertTrue(self.app.job_queue.get_jobs_by_name(f"publish:{self.state()[0].name}"))
        self.assertEqual((await self.call("unschedule"))["status"], "draft")
        job = self.state()[0].name
        mark = len(self.fake.calls)
        self.assertEqual((await self.call("publish", version=shown["version"]))["status"], "publishing")
        await self.said("פורסם", mark)
        done = await self.call("status", job=job)
        self.assertEqual(done["status"], "published")
        self.assertIn("instagram.com", done["link"])

    async def test_delete_from_the_list(self):
        draft = await self.draft()
        job, state = self.state()
        mark = len(self.fake.calls)
        self.press(draft, "re:")                            # an open question about this reel
        await self.said("מה לשנות", mark)
        mark = len(self.fake.calls)
        self.fake.send_text(OWNER, "/edit")
        self.press(await self.said("איזה ריל לערוך", mark), "rmlist")
        self.press(await self.said("איזה ריל למחוק", mark), "rm:")
        sure = await self.said("אי אפשר לשחזר", mark)
        self.assertTrue(job.exists())                       # nothing is deleted without the second press
        mark = len(self.fake.calls)
        self.press(sure, "rmlist")
        self.press(await self.said("איזה ריל למחוק", mark), "rmback")
        await self.said("איזה ריל לערוך", mark)
        self.assertTrue(job.exists())
        with self.assertLogs(level="INFO") as logged:
            self.press(sure, "rmyes:")
            await self.said("אין כרגע ריל פתוח", mark)
        said = "\n".join(logged.output)
        for part in (f"owner: button rmyes:{job.name}", f"{job.name}: job folder deleted (",
                     f"{job.name}: the owner deleted this reel"):
            self.assertIn(part, said)
        self.assertFalse(job.exists())
        self.assertEqual(self.app.bot_data["awaiting"], {})
        await self.wait(lambda m, f, _: m == "editMessageReplyMarkup" and int(f["message_id"]) == draft["_mid"], mark)
        mark = len(self.fake.calls)
        self.press(sure, "rmyes:")                          # an old message's button
        await self.wait(lambda m, f, _: m == "answerCallbackQuery" and "לא קיימת" in f.get("text", ""), mark)

    async def test_a_reel_being_made_is_not_deleted(self):
        await self.draft()
        mark = len(self.fake.calls)
        self.fake.send_text(OWNER, "/edit")
        self.press(await self.said("איזה ריל לערוך", mark), "rmlist")
        self.press(await self.said("איזה ריל למחוק", mark), "rm:")
        sure = await self.said("אי אפשר לשחזר", mark)
        job, state = self.state()
        (job / "state.json").write_text(json.dumps({**state, "status": "working"}))
        mark = len(self.fake.calls)
        self.press(sure, "rmyes:")
        await self.wait(lambda m, f, _: m == "answerCallbackQuery" and "עובד על זה" in f.get("text", ""), mark)
        self.assertTrue(job.exists())
        await self.call("delete", version="x", want=409)

    async def test_delete_from_the_screen(self):
        await self.draft()
        self.words()
        shown = await self.call("open")
        job = self.state()[0]
        await self.call("publish", version=shown["version"], when="2099-01-01T10:00")
        await self.call("delete", version="old", want=409)
        self.assertTrue(job.exists())
        mark = len(self.fake.calls)
        self.assertEqual((await self.call("delete", version=shown["version"]))["status"], "deleted")
        await self.said("הטיוטה נמחקה", mark)
        self.assertFalse(job.exists())
        self.assertFalse([j for j in self.app.job_queue.get_jobs_by_name(f"publish:{job.name}") if not j.removed])
        await self.call("open", job=job.name, want=404)

    async def test_an_open_chat_question_does_not_take_the_next_message(self):
        draft = await self.draft()
        self.words()
        mark = len(self.fake.calls)
        self.press(draft, "re:")
        await self.said("מה לשנות", mark)
        shown = await self.call("open")
        await self.call("apply", version=shown["version"], caption="מהמסך")
        self.assertEqual(self.app.bot_data["awaiting"], {})


class Connected(unittest.IsolatedAsyncioTestCase):
    """On the VPS the container cannot open its own public address, though the phone can."""

    async def test_a_request_through_the_address_connects_it(self):
        import tempfile
        from types import SimpleNamespace

        from bot import editing
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for patch in (mock.patch.dict(os.environ, RUN_DIR=tmp.name, EDITOR_URL="https://vps.example/reels/"),
                      mock.patch.object(web, "reachable", mock.AsyncMock(return_value=False)),
                      mock.patch.object(web, "live", False), mock.patch.object(web, "_arrived", "")):
            patch.start()
            self.addCleanup(patch.stop)
        settings = SimpleNamespace(token=TOKEN, allowed_users=frozenset({OWNER}))
        server = web.Server(settings, Path(tmp.name), Path(tmp.name), None)
        address = f"http://127.0.0.1:{await server.start(0, '127.0.0.1')}/health"
        self.addAsyncCleanup(server.stop)
        app = SimpleNamespace(bot_data={"settings": settings}, bot=SimpleNamespace(send_message=mock.AsyncMock()))
        async with httpx.AsyncClient(trust_env=False) as http:
            await http.get(address)                                     # from the VPS itself: proves nothing
            await editing.watch(app)
            self.assertFalse(web.live)
            await http.get(address, headers={"Host": "vps.example"})    # as nginx passes it on
        await editing.watch(app)
        await editing.watch(app)
        self.assertTrue(web.live)
        app.bot.send_message.assert_awaited_once()
        web.live, web._arrived = False, ""                              # a restart: still connected
        await editing.watch(app)
        self.assertTrue(web.live)
        with mock.patch.dict(os.environ, EDITOR_URL="https://other.example/reels/"):
            await editing.watch(app)                                    # another address has to prove itself
            self.assertFalse(web.live)


for name in [n for n in dir(test_storyboard.Storyboard) if n.startswith("test_")]:
    setattr(Screen, name, None)                             # those ran in test_storyboard, with the chat buttons


if __name__ == "__main__":
    unittest.main()
