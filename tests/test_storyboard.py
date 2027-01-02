"""The pattern choice, the shots shown for approval (reorder, strip effects, cancel) and the cover picture.
The pipeline's slow parts (prepare, the AI plan, rendering, pictures) are replaced; the plan handling is real."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pipeline import plan as plan_mod
from pipeline import run as pipeline_run
from tests.fake_services import FakeServices

OWNER = 42
INFO = {"duration": 60.0, "width": 1080, "height": 1920, "fps": 30.0, "has_audio": True,
        "video_codec": "h264", "pix_fmt": "yuv420p", "audio_codec": "aac"}
SEGMENTS = [{"start": 40, "end": 42, "teaser": True}, {"start": 1, "end": 8, "card": "מבט קדימה"},
            {"start": 20, "end": 26, "badge": "check"}]


class Storyboard(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = FakeServices.start()
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.jobs = root / "jobs"
        self.env = mock.patch.dict(os.environ, dict(
            TELEGRAM_BOT_TOKEN="123:fake", TELEGRAM_ALLOWED_USER_ID=str(OWNER), TELEGRAM_API_URL=self.fake.url,
            TELEGRAM_LOCAL_MODE="0", JOBS_DIR=str(self.jobs), RUN_DIR=str(root / "run"),
            MUSIC_DIR=str(root / "music"), IG_ACCESS_TOKEN="fake", IG_USER_ID="1",
            IG_GRAPH_URL=f"{self.fake.url}/graph", IG_RUPLOAD_URL=f"{self.fake.url}/rupload"))
        self.env.start()
        self.clip = root / "clip.mp4"
        self.clip.write_bytes(b"\x00\x00\x00 ftypmp42 fake video")
        self.drafts: list[dict] = []          # the keyword arguments of every pipeline.draft call
        self.extra: dict = {}                 # what else the editor puts in the plan
        self.heard: list[bool] = []           # `speech` of every pipeline.prepare call
        self.error = None

        def fake_prepare(job, source, settings, speech=True, progress=None):
            self.heard.append(speech)
            meta = {"source": Path(source).name, "info": INFO, "speech": pipeline_run.SPEECH_ENGINE,
                    "silent": not speech}
            job.write_json("meta.json", meta)
            job.write_json("transcript.json", [])
            return meta

        def fake_draft(job, settings, **kw):
            self.drafts.append(kw)
            if self.error:
                raise RuntimeError(self.error)
            data = kw.get("plan_override") or {"segments": SEGMENTS, "order": "sent", "outro": True,
                                               "summary": "שלושה שוטים", **self.extra}
            job.write_json("plan.json", data)
            if kw.get("plan_only"):
                return {"plan_only": True}
            job.file("draft.mp4").write_bytes(b"mp4" * 100)
            job.write_json("draft.json", {"duration": 16.8})
            return {"duration": 16.8, "width": 1080, "height": 1920, "caption": "כיתוב מהעורך", "summary": "ok"}

        def fake_storyboard(job, settings):
            plan = pipeline_run.load_plan(job, settings)
            image = job.file("storyboard.jpg")
            image.write_bytes(b"jpg")
            return [{"n": n, "seconds": round(s.reel_length, 1), "clip": None, "text": "", "teaser": s.teaser,
                     "badge": s.badge, "card": s.card} for n, s in enumerate(plan.segments, 1)], image

        def fake_covers(job):
            image = job.file("covers.jpg")
            image.write_bytes(b"jpg")
            return [1.0, 5.0, 9.0, 13.0], image

        from bot import app as bot_app
        from bot import config as bot_config
        from pipeline import config as pipeline_config
        self.bot_app = bot_app
        self.patches = [mock.patch.object(pipeline_run, name, fn) for name, fn in (
            ("prepare", fake_prepare), ("draft", fake_draft), ("storyboard", fake_storyboard),
            ("cover_choices", fake_covers))]
        for p in self.patches:
            p.start()
        self.app = bot_app.build_app(bot_config.load(), pipeline_config.load())
        await self.app.initialize()
        await self.app.start()
        await bot_app.post_init(self.app)
        await self.app.updater.start_polling(poll_interval=0.05, timeout=1)

    async def asyncTearDown(self):
        await self.app.updater.stop()
        await self.app.stop()
        await self.bot_app.post_stop(self.app)
        await self.app.shutdown()
        for p in self.patches:
            p.stop()
        self.env.stop()
        self.fake.stop()
        self.tmp.cleanup()

    # ---- helpers
    async def wait(self, predicate, after=0):
        return await asyncio.to_thread(self.fake.wait_for, predicate, 20, after)

    async def said(self, part, after=0):
        _, (_, fields, _) = await self.wait(lambda m, f, _: part in (f.get("text") or f.get("caption") or ""), after)
        return fields

    def buttons(self, fields):
        return [b for row in json.loads(fields["reply_markup"])["inline_keyboard"] for b in row]

    def labels(self, fields):
        return "|".join(b["text"] for b in self.buttons(fields))

    async def board(self, after=0):
        return await self.said("תכנון הריל", after)

    async def video(self, after=0):
        _, (_, fields, _) = await self.wait(lambda m, f, _: m == "sendVideo", after)
        return fields

    def press(self, fields, prefix, suffix=""):
        data = [b["callback_data"] for row in json.loads(fields["reply_markup"])["inline_keyboard"] for b in row]
        found = next(d for d in data if d.startswith(prefix) and d.endswith(suffix))
        self.fake.press(OWNER, found, fields["_mid"])

    def state(self):
        job = next(p for p in self.jobs.iterdir() if (p / "state.json").exists())
        return job, json.loads((job / "state.json").read_text())

    def plan(self):
        return json.loads((self.state()[0] / "plan.json").read_text())

    async def new_board(self, template="lesson", caption="ריל"):
        mark = len(self.fake.calls)
        self.fake.send_video(OWNER, self.clip, caption=caption)
        await asyncio.to_thread(self.fake.choose, OWNER, template, mark)
        return await self.board(mark)

    # ---- tests
    async def test_template_board_then_render(self):
        board = await self.new_board("lesson")
        self.assertEqual((self.drafts[0]["template"], self.drafts[0]["order"], self.drafts[0]["plan_only"]),
                         ("lesson", "auto", True))
        for part in ("3 שוטים", "⚡ טיזר", "💬 מבט קדימה", "✅ נכון", "ונפגש בשבילים"):
            self.assertIn(part, board["text"])
        self.assertTrue(any(m == "sendPhoto" for m, _, _ in self.fake.calls))
        self.assertEqual(self.state()[1]["status"], "review")

        mark = len(self.fake.calls)
        self.press(board, "sb:", ":ok")
        draft = await self.video(mark)
        self.assertIn("טיוטה · ", draft["caption"])                 # the first draft, not "טיוטה 2"
        self.assertIn("כיתוב מהעורך", draft["caption"])
        self.assertEqual(self.drafts[1]["plan_override"]["segments"], SEGMENTS)
        state = self.state()[1]
        self.assertEqual((state["status"], state["board_message_id"]), ("draft", None))

    async def test_reorder_and_remove(self):
        board = await self.new_board()
        self.press(board, "sb:", ":ord")
        await self.said("כתוב את מספרי השוטים")
        self.fake.send_text(OWNER, "4 1")
        await self.said("כתוב מספרים בין 1 ל-3")
        mark = len(self.fake.calls)
        self.fake.send_text(OWNER, "3, 2")
        board = await self.board(mark)
        plan = self.plan()
        self.assertEqual([s["start"] for s in plan["segments"]], [20, 1])
        self.assertEqual(plan["order"], "manual")
        self.assertIn("2 שוטים", board["text"])

    async def test_without_effects(self):
        board = await self.new_board()
        mark = len(self.fake.calls)
        self.press(board, "sb:", ":fx")
        await self.board(mark)
        plan = self.plan()
        self.assertEqual([s["start"] for s in plan["segments"]], [1, 20])      # the teaser is gone
        self.assertFalse(plan["outro"])
        self.assertEqual({(s["card"], s["badge"]) for s in plan["segments"]}, {("", "")})

    async def test_cancel_a_new_reel(self):
        board = await self.new_board()
        self.press(board, "sb:", ":x")
        await self.said("בוטל, הסרטון נמחק")
        self.assertEqual([p for p in self.jobs.iterdir() if p.is_dir()], [])

    async def test_text_while_reviewing_plans_again_and_cancel_keeps_the_draft(self):
        board = await self.new_board()
        first, mark = board, len(self.fake.calls)
        self.fake.send_text(OWNER, "תקצר את ההתחלה")                    # the only thing it can be about
        board = await self.board(mark)
        self.assertEqual(self.drafts[-1]["feedback"], "תקצר את ההתחלה")
        self.assertTrue(self.drafts[-1]["plan_only"])

        await asyncio.sleep(0.5)
        mark = len(self.fake.calls)
        self.press(first, "sb:", ":ok")                                  # the old storyboard's button
        await self.wait(lambda m, f, _: m == "answerCallbackQuery" and "תכנון ישן" in f.get("text", ""), mark)
        self.press(board, "sb:", ":ok")
        draft = await self.video(mark)
        await asyncio.sleep(0.5)                                         # the job ends a moment after the video

        mark = len(self.fake.calls)                                     # a re-edit of the draft, then ✖️
        before = self.plan()
        self.fake.send_text(OWNER, "בלי הטיזר", reply_to=draft["_mid"])
        board = await self.board(mark)
        self.assertIn("לטיוטה 2", board["text"])
        job = self.state()[0]
        job.joinpath("plan.json").write_text(json.dumps(dict(before, summary="אחר")))
        mark = len(self.fake.calls)
        self.press(draft, "pub:")                                       # the old draft waits
        await self.wait(lambda m, f, _: m == "answerCallbackQuery" and "תכנון" in f.get("text", ""), mark)
        self.press(board, "sb:", ":x")
        await self.said("הטיוטה הקודמת עדיין כאן", mark)
        self.assertEqual(self.plan(), before)
        self.assertEqual(self.state()[1]["status"], "draft")

    async def test_failed_render_goes_back_to_the_board(self):
        board = await self.new_board()
        self.error = "ffmpeg broke"
        mark = len(self.fake.calls)
        self.press(board, "sb:", ":ok")
        await self.said("הרינדור נכשל", mark)
        await self.board(mark)
        self.assertEqual(self.state()[1]["status"], "review")

    async def test_preview_off_renders_straight_away(self):
        self.fake.send_text(OWNER, "/preview")
        await self.said("בלי אישור שוטים")
        mark = len(self.fake.calls)
        self.fake.send_video(OWNER, self.clip)
        await asyncio.to_thread(self.fake.choose, OWNER, "free", mark)
        await self.video(mark)
        self.assertFalse(self.drafts[0]["plan_only"])
        self.assertFalse(any(m == "sendPhoto" for m, _, _ in self.fake.calls))

    async def test_own_pattern_and_a_note_before_choosing(self):
        self.fake.send_text(OWNER, "/pattern קפיצה ואז הסבר")
        await self.said("נשמר")
        mark = len(self.fake.calls)
        self.fake.send_video(OWNER, self.clip)
        asked = await self.said("איזו תבנית", mark)
        self.assertIn("📌 שלי", json.dumps(json.loads(asked["reply_markup"]), ensure_ascii=False))
        self.fake.send_text(OWNER, "ריל על פניות")
        note = await self.said("ריל על פניות", mark)
        self.press(note, "tpl:", ":custom")
        await self.board(mark)
        self.assertEqual((self.drafts[0]["template"], self.drafts[0]["pattern"], self.drafts[0]["instruction"]),
                         ("custom", "קפיצה ואז הסבר", "ריל על פניות"))

    async def test_a_named_pattern_is_kept_with_the_reel(self):
        from bot import prefs
        prefs.add_pattern("שלי", "ראשונה")
        second = prefs.add_pattern("פתיחה חזקה", "שנייה")
        mark = len(self.fake.calls)
        self.fake.send_video(OWNER, self.clip)
        asked = await self.said("איזו תבנית", mark)
        self.press(asked, "tpl:", second["id"])
        chosen = await self.said("📌 פתיחה חזקה", mark)
        self.assertNotIn("reply_markup", chosen)
        await self.board(mark)
        prefs.drop_pattern(second["id"])                       # deleted: this reel still knows what it follows
        mark = len(self.fake.calls)
        self.fake.send_text(OWNER, "תקצר את ההתחלה")
        await self.board(mark)
        self.assertEqual([(d["template"], d["pattern"]) for d in self.drafts], [("custom", "שנייה")] * 2)
        mark = len(self.fake.calls)
        self.press(asked, "tpl:", second["id"])                # the old question does nothing any more
        await self.wait(lambda m, f, _: m == "answerCallbackQuery", mark)
        self.assertEqual(len(self.drafts), 2)

    async def test_a_pattern_deleted_before_it_was_chosen(self):
        from bot import prefs
        own = prefs.add_pattern("זמנית", "x")
        mark = len(self.fake.calls)
        self.fake.send_video(OWNER, self.clip)
        asked = await self.said("איזו תבנית", mark)
        prefs.drop_pattern(own["id"])
        self.press(asked, "tpl:", own["id"])
        again = await self.said("כבר לא קיימת", mark)
        self.assertNotIn("זמנית", json.dumps(json.loads(again["reply_markup"]), ensure_ascii=False))
        self.press(again, "tpl:", ":lesson")
        await self.board(mark)
        self.assertEqual(self.drafts[0]["template"], "lesson")

    async def test_no_speech_skips_the_transcription(self):
        mark = len(self.fake.calls)
        self.fake.send_video(OWNER, self.clip)
        asked = await self.said("איזו תבנית", mark)
        self.assertNotIn("איזה חלק מהשיר", self.labels(asked), "there is no song")
        for choice, shown in (("1", "✓ 🔇 בלי דיבור"), ("0", "🔇 בלי דיבור"), ("1", "✓ 🔇 בלי דיבור")):
            mark = len(self.fake.calls)
            self.fake.press(OWNER, f"sil:{self.state()[1]['job_id']}:{choice}", asked["_mid"])
            _, (_, redrawn, _) = await self.wait(lambda m, f, _: m == "editMessageReplyMarkup", mark)
            self.assertTrue(any(b.startswith(shown) for b in self.labels(redrawn).split("|")), self.labels(redrawn))
        self.press(asked, "tpl:", ":lesson")
        await self.said("📚 שיעור · 🔇 בלי דיבור", mark)
        board = await self.board(mark)
        self.assertEqual(self.heard, [False])
        self.assertIn("🔇 בלי תמלול ובלי כתוביות", board["text"])
        self.press(board, "sb:", ":ok")
        draft = await self.video(mark)
        self.press(draft, "subs:")
        await self.said("לא תומלל", mark)

    async def choose_own(self, silent=None):
        """Sends a clip, presses 🔇 / 🗣️ if asked to, and chooses the owner's first pattern → what the bot said."""
        from bot import prefs
        mark = len(self.fake.calls)
        self.fake.send_video(OWNER, self.clip)
        asked = await self.said("איזו תבנית", mark)
        if silent is not None:
            self.press(asked, "sil:", ":1" if silent else ":0")
            await self.wait(lambda m, f, _: m == "editMessageReplyMarkup", mark)
        self.press(asked, "tpl:", prefs.patterns()[0]["id"])
        chosen = await self.said("🎬 תבנית: 📌", mark)
        board = await self.board(mark)
        self.press(board, "sb:", ":x")
        await self.said("בוטל", mark)
        return self.labels(asked), chosen["text"]

    async def test_a_pattern_remembers_that_nobody_speaks(self):
        from bot import prefs
        prefs.add_pattern("קצב", "קלוזאפים מהירים")
        labels, said = await self.choose_own(silent=True)
        self.assertNotIn("עם דיבור", labels)
        self.assertIn("אזכור", said)
        self.assertTrue(prefs.patterns()[0]["silent"])
        labels, said = await self.choose_own()                       # one press is enough from now on
        self.assertIn("📌 קצב 🔇", labels)
        self.assertIn("🗣️ עם דיבור", labels)
        self.assertIn("🔇 בלי דיבור", said)
        self.assertNotIn("אזכור", said)
        await self.choose_own(silent=False)                          # this reel only
        self.assertTrue(prefs.patterns()[0]["silent"])
        self.assertEqual(self.heard, [False, False, True])

    async def test_speech_is_transcribed_unless_told(self):
        await self.new_board()
        self.assertEqual(self.heard, [True])

    async def test_part_of_the_song_before_there_is_a_draft(self):
        song = Path(self.tmp.name) / "song.mp3"
        song.write_bytes(b"ID3 song")
        self.fake.send_audio(OWNER, song, title="Flow")
        got = await self.said("קיבלתי את")
        where = next(b["callback_data"] for b in self.buttons(got) if "איזה חלק" in b["text"])
        self.fake.press(OWNER, where, got["_mid"])
        await self.said("מאיפה להתחיל")
        self.fake.send_text(OWNER, "1:20")                               # while the song waits for a reel
        await self.said("נבחר: מ-1:20")
        mark = len(self.fake.calls)
        self.fake.send_video(OWNER, self.clip)                            # the song goes with the clip
        asked = await self.said("איזו תבנית", mark)
        job = self.state()[0]
        kept = lambda: json.loads(job.joinpath("music_upload.json").read_text())
        self.assertEqual(kept(), {"name": "Flow", "start": 80.0})
        self.assertIn("איזה חלק מהשיר", self.labels(asked))
        self.fake.press(OWNER, where.replace("mcut", "mpt") + ":30", got["_mid"])   # the song's old buttons
        await self.said("נבחר: מ-0:30", mark)
        self.assertEqual(kept()["start"], 30.0)
        self.press(asked, "mcut:")
        await self.said("מאיפה להתחיל", mark)
        self.fake.send_text(OWNER, "ריל על פניות")                       # not a time: the reel's instruction
        await self.said("📝 ההנחיה: ריל על פניות", mark)

        with mock.patch.dict(self.extra, music="uploaded"):
            self.press(asked, "tpl:", ":lesson")
            board = await self.board(mark)
        self.assertIn("🎵 מוזיקה: Flow (מ-0:30)", board["text"])
        mark = len(self.fake.calls)
        self.press(board, "mcut:")
        part = await self.said("מאיפה להתחיל", mark)
        self.press(part, "mpt:", ":L")
        await self.said("נבחר: החלק הכי חזק", mark)
        self.assertEqual((kept()["start"], self.plan()["music_start"]), ("loudest", "loudest"))
        self.assertEqual(len(self.drafts), 1, "nothing was made again")
        self.press(board, "sb:", ":ok")
        await self.video(mark)
        self.assertEqual(self.drafts[-1]["plan_override"]["music_start"], "loudest")

    async def test_an_old_songs_button_leaves_the_next_song_alone(self):
        song = Path(self.tmp.name) / "song.mp3"
        song.write_bytes(b"ID3 song")
        self.fake.send_audio(OWNER, song, title="Flow")
        old = await self.said("קיבלתי את")
        mark = len(self.fake.calls)
        self.fake.send_audio(OWNER, song, title="Other")
        await self.said("Other", mark)
        self.press(old, "mcut:")
        await self.wait(lambda m, f, _: m == "answerCallbackQuery" and "אין שיר שמחכה" in f.get("text", ""), mark)

    async def test_cover_is_published(self):
        board = await self.new_board()
        mark = len(self.fake.calls)
        self.press(board, "sb:", ":ok")
        draft = await self.video(mark)
        self.press(draft, "cov:")
        ask = await self.said("השער בפרופיל", mark)
        self.press(ask, "cvs:", ":9.0")
        await self.said("השנייה 0:09", mark)
        self.assertEqual(self.state()[1]["cover"], 9.0)

        self.press(draft, "cov:")
        await asyncio.sleep(0.5)
        self.fake.send_text(OWNER, "99")
        await self.said("בין 0 ל-17", mark)
        self.fake.send_text(OWNER, "12")
        await self.said("השנייה 0:12", mark)

        with mock.patch.object(self.bot_app, "publish_reel",
                               mock.Mock(return_value={"permalink": "https://x/reel/1"})) as publish:
            self.press(draft, "pub:")
            confirm = await self.said("לפרסם עכשיו", mark)
            self.press(confirm, "yes:")
            await self.said("פורסם", mark)
        self.assertEqual(publish.call_args.kwargs["cover"], 12.0)

    async def test_a_song_sent_while_reviewing_goes_into_this_reel(self):
        board = await self.new_board()
        song = self.clip.with_name("song.mp3")
        song.write_bytes(b"ID3 song")
        mark = len(self.fake.calls)
        self.fake.send_audio(OWNER, song)
        said = await self.said("ייכנס לריל שבהכנה", mark)
        self.assertIn("✅ לרנדר", said["text"])
        self.press(board, "sb:", ":ok")
        await self.said("השיר נכנס לריל הזה", mark)
        await self.video(mark)
        self.assertEqual(self.drafts[-1]["plan_override"]["music"], "uploaded")
        self.assertTrue((self.state()[0] / "music_upload.mp3").exists())

    async def test_a_song_kept_for_the_next_reel_stays_out_of_this_one(self):
        board = await self.new_board()
        song = self.clip.with_name("song.mp3")
        song.write_bytes(b"ID3 song")
        mark = len(self.fake.calls)
        self.fake.send_audio(OWNER, song)
        asked = await self.said("ייכנס לריל שבהכנה", mark)
        self.press(asked, "mk")
        await self.said("לריל הבא שתשלח", mark)
        self.press(board, "sb:", ":ok")
        await self.video(mark)
        self.assertNotIn("music", self.drafts[-1]["plan_override"])
        job = self.state()[0]
        self.assertFalse((job / "music_upload.mp3").exists())

        mark = len(self.fake.calls)                       # … and the next video gets it
        self.fake.send_video(OWNER, self.clip)
        await asyncio.to_thread(self.fake.choose, OWNER, "free", mark)
        await self.board(mark)
        newest = max((p for p in self.jobs.iterdir() if p.is_dir()), key=lambda p: (p / "music_upload.mp3").exists())
        self.assertTrue((newest / "music_upload.mp3").exists())

    async def test_upload_reminder_is_pinned_once(self):
        def pins():
            return [f for m, f, _ in self.fake.calls if m == "pinChatMessage"]

        def reminders():
            return [f for f in self.fake.calls if "Select from Gallery" in (f[1].get("text") or "")]

        self.assertEqual((len(pins()), len(reminders())), (1, 1))       # at the first start
        await self.bot_app.first_reminder(self.app)                     # the next start
        self.assertEqual(len(pins()), 1)
        self.fake.send_text(OWNER, "/reminder")
        await self.wait(lambda m, f, _: m == "pinChatMessage" and len(pins()) == 2)

    async def test_a_re_edit_of_an_old_reel_transcribes_it_again(self):
        board = await self.new_board()
        job = self.state()[0]
        meta = json.loads((job / "meta.json").read_text())
        del meta["speech"]                                    # prepared before the update
        meta["info"] = {**meta["info"], "has_audio": True}
        (job / "meta.json").write_text(json.dumps(meta))
        (job / meta["source"]).write_bytes(b"video")
        with mock.patch.object(pipeline_run, "retranscribe") as again:
            mark = len(self.fake.calls)
            self.fake.send_text(OWNER, "תוסיף כתוביות ברוסית")
            await self.board(mark)
        self.assertEqual(again.call_count, 1)
        self.assertIn("transcript was made again", self.drafts[-1]["feedback"])
        with mock.patch.object(pipeline_run, "retranscribe", side_effect=RuntimeError("no model")):
            mark = len(self.fake.calls)
            self.fake.send_text(OWNER, "תקצר")
            await self.board(mark)                            # still re-plans, with the old transcript
        self.assertEqual(self.drafts[-1]["feedback"], "תקצר")

    async def test_no_memory_for_a_new_reel_keeps_the_footage(self):
        from pipeline.media import MemoryShort

        def short(job, source, settings, speech=True, progress=None):
            Path(source).replace(job.file("source.mp4"))       # the pipeline renames the upload first
            raise MemoryShort("not enough memory")
        with mock.patch.object(pipeline_run, "prepare", short):
            mark = len(self.fake.calls)
            self.fake.send_video(OWNER, self.clip, caption="ריל")
            await asyncio.to_thread(self.fake.choose, OWNER, "lesson", mark)
            again = await self.said("הסרטון שמור אצלי", mark)
        job, state = self.state()
        self.assertEqual((state["status"], state["sources"]), ("choosing", [str(job / "source.mp4")]))
        self.assertTrue((job / "source.mp4").exists())
        mark = len(self.fake.calls)
        self.press(again, "tpl:", ":lesson")
        await self.board(mark)

    async def test_no_memory_for_a_re_edit_keeps_the_draft(self):
        from pipeline.media import MemoryShort
        board = await self.new_board()
        mark = len(self.fake.calls)
        self.press(board, "sb:", ":ok")
        video = await self.video(mark)
        with mock.patch.object(pipeline_run, "draft", side_effect=MemoryShort("killed")):
            mark = len(self.fake.calls)
            self.fake.send_text(OWNER, "תקצר", reply_to=video["_mid"])
            await self.said("אין מספיק זיכרון", mark)
        self.assertEqual(self.state()[1]["status"], "draft")

    async def test_igcheck(self):
        self.fake.send_text(OWNER, "/igcheck")
        await self.said("@velogripmtb")


class Plans(unittest.TestCase):
    """The effects in a plan: what survives, how long it lasts, what is heard."""

    def build(self, segments, **extra):
        return plan_mod.from_dict({"segments": segments, **extra}, source_duration=60, max_seconds=90)

    def test_teaser_first_then_source_order(self):
        plan = self.build([{"start": 40, "end": 45, "teaser": True}, {"start": 20, "end": 26},
                           {"start": 1, "end": 8}, {"start": 39, "end": 46}])
        self.assertEqual([(s.start, s.end, s.teaser) for s in plan.segments],
                         [(40, 42.5, True), (1, 8, False), (20, 26, False), (39, 46, False)])
        self.assertIsNone(plan.to_output(0.5))
        self.assertAlmostEqual(plan.to_output(41), 2.5 + 7 + 6 + 2)      # heard in its own place, not in the teaser

    def test_slow_motion_freeze_and_outro_lengths(self):
        plan = self.build([{"start": 0, "end": 4, "speed": 0.5}, {"start": 10, "end": 14, "freeze": 1.5}], outro=True)
        self.assertAlmostEqual(plan.duration, 8 + 5.5 + plan_mod.OUTRO_SECONDS)
        self.assertEqual(plan.map_span(1, 2), [])                        # slow motion is silent
        self.assertEqual(plan.map_span(11, 12), [(9.0, 10.0)])

    def test_maximum_length_counts_screen_time(self):
        plan = plan_mod.from_dict({"segments": [{"start": 0, "end": 10, "speed": 0.5}, {"start": 20, "end": 40}],
                                   "outro": True}, source_duration=60, max_seconds=30)
        self.assertLessEqual(plan.duration, 30.01)

    def test_bad_values_are_dropped(self):
        seg = self.build([{"start": 0, "end": 5, "speed": "fast", "freeze": 99, "badge": "star", "arrow": [1],
                           "picture": -3, "card": "א" * 90}]).segments[0]
        self.assertEqual((seg.speed, seg.freeze, seg.badge, seg.arrow, seg.picture, len(seg.card)),
                         (1.0, plan_mod.MAX_FREEZE, "", None, None, 40))

    def test_a_shot_never_spans_two_clips(self):
        for order in ("sent", "editor"):
            plan = self.build([{"start": 0, "end": 7.5}, {"start": 7.5, "end": 15.5}, {"start": 15.5, "end": 21}],
                              cuts=[7.5, 15.5], order=order)
            self.assertEqual(len(plan.segments), 3, order)
        plan = self.build([{"start": 5, "end": 12, "freeze": 1, "card": "x", "transition": "zoom"}], cuts=[7.5])
        first, second = plan.segments
        self.assertEqual((first.end, second.start, first.freeze, second.freeze), (7.5, 7.5, 0.0, 1.0))
        self.assertEqual((first.card, second.card, first.transition, second.transition), ("x", "", "zoom", "cut"))
        again = plan_mod.from_dict(plan.to_dict(), source_duration=60, max_seconds=90)
        self.assertEqual(again.segments, plan.segments)

    def test_auto_order(self):
        one, many = {"info": INFO}, {"clips": [1, 2]}
        self.assertEqual(pipeline_run.resolve_order("auto", many, ["word"]), "sent")
        self.assertEqual(pipeline_run.resolve_order("auto", many, []), "editor")
        self.assertEqual(pipeline_run.resolve_order("auto", one, []), "sent")
        self.assertEqual(pipeline_run.resolve_order("editor", one, ["word"]), "editor")

    def test_pieces_for_broll_and_outro(self):
        meta = {"clips": [{"file": "a.mp4", "offset": 0.0, "info": dict(INFO, duration=10.0)},
                          {"file": "b.mp4", "offset": 10.0, "info": dict(INFO, duration=20.0, width=1920, height=1080)}]}
        plan = plan_mod.from_dict({"segments": [{"start": 2, "end": 6, "picture": 15, "arrow": {"x": 0.5, "y": 0.5},
                                                 "freeze": 1}], "outro": True, "framing": "fit"},
                                  source_duration=30, max_seconds=90)
        job = mock.Mock(file=lambda name: Path(name))
        _, pieces = pipeline_run.cut_list(job, meta, plan)
        self.assertEqual((pieces[0].input, pieces[0].picture[0], pieces[0].picture[1]), (0, 1, 5.0))
        self.assertEqual(pieces[0].picture[2], "fit")                     # the horizontal clip's framing
        self.assertAlmostEqual(pieces[0].freeze, 1 + plan_mod.OUTRO_SECONDS)
        self.assertAlmostEqual(sum(p.length for p in pieces), plan.duration)
        x, y = pipeline_run.arrow_points(meta, plan)[0]
        self.assertAlmostEqual(x, 0.5)
        self.assertAlmostEqual(y, 0.5)


if __name__ == "__main__":
    unittest.main()
