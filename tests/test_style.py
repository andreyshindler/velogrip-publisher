"""Style analysis of a reference reel: "סגנון <link>", /style <link>, or a video captioned "סגנון".
The bot sends back the report, the transcript, the frame sheets as files and a pattern written from them, which
the owner can save under a name; nothing of the reference is kept."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pipeline import reference
from pipeline.media import MediaInfo, PipelineError
from pipeline.transcribe import Word
from tests.fake_services import FakeServices

OWNER = 42


class Helpers(unittest.TestCase):
    def test_merge_cuts(self):
        self.assertEqual(reference.merge_cuts([3.0, 0.1, 3.1, 4.5, 7.0]), [3.0, 4.5, 7.0])

    def test_sheet_interval(self):
        self.assertEqual(reference.sheet_interval(15), 0.5)
        self.assertEqual(reference.sheet_interval(60), 0.5)     # 120 frames = 4 sheets
        self.assertEqual(reference.sheet_interval(90), 1.0)
        self.assertEqual(reference.sheet_interval(180), 1.5)


class WritePattern(unittest.TestCase):
    def test_the_ai_gets_the_facts_and_only_the_job_folder(self):
        from pipeline import config, editor
        seen = {}

        def fake_run(cmd, **kw):
            seen.update(cmd=cmd, **kw)
            return mock.Mock(returncode=0, stderr="", stdout=json.dumps({"structured_output": {
                "name": " קצר ", "pattern": " 1. קפיצה ", "missing": ["רחפן", ""]}}))
        info = MediaInfo(duration=12.0, width=1080, height=1920, fps=30, has_audio=True, video_codec="h264",
                         pix_fmt="yuv420p", audio_codec="aac")
        ref = reference.Reference(info=info, interval=0.5, sheets=[Path("sheet_01.jpg")], cuts=[2.0, 4.5],
                                  words=[Word(1.0, 1.4, "{hey}")])
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(editor, "run", fake_run), \
                mock.patch.object(editor.memory, "room"):
            got = reference.write_pattern(Path(tmp), ref, config.load(), "הפתיחה")
        self.assertEqual((got.name, got.text, got.missing), ("קצר", "1. קפיצה", ["רחפן"]))
        for part in ("3 shot(s)", "2, 4.5", "`sheet_01.jpg`", "{hey}", "הפתיחה", "5–90 s"):
            self.assertIn(part, seen["input_text"])
        self.assertNotIn("--allowedTools", seen["cmd"], "a stranger's video: no reading outside the job folder")


class Patterns(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, RUN_DIR=tmp.name)
        env.start()
        self.addCleanup(env.stop)

    def test_the_single_pattern_of_before_is_kept(self):
        from bot import prefs
        prefs.save(pattern="קפיצה ואז הסבר")
        self.assertEqual(prefs.find_pattern("custom")["text"], "קפיצה ואז הסבר")
        prefs.add_pattern("שלי", "אחרת")
        self.assertEqual([(p["name"], p["text"]) for p in prefs.patterns()],
                         [("שלי", "קפיצה ואז הסבר"), ("שלי 2", "אחרת")])
        prefs.drop_pattern("custom")
        self.assertEqual([p["name"] for p in prefs.patterns()], ["שלי 2"])

    def test_limits(self):
        from bot import prefs
        for n in range(prefs.MAX_PATTERNS):
            self.assertLessEqual(len(prefs.add_pattern("שם ארוך מאוד לתבנית אחת ויחידה", "x")["name"]), prefs.NAME_LENGTH)
        self.assertIsNone(prefs.add_pattern("עוד", "x"))
        self.assertEqual(len({p["name"] for p in prefs.patterns()}), prefs.MAX_PATTERNS)


class StyleBot(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = FakeServices.start()
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.jobs = root / "jobs"
        (root / "run" / "deploy").mkdir(parents=True)
        (root / "run" / "deploy" / "installed").write_text("x")
        os.environ.update(TELEGRAM_BOT_TOKEN="123:fake", TELEGRAM_ALLOWED_USER_ID=str(OWNER),
                          TELEGRAM_API_URL=self.fake.url, TELEGRAM_LOCAL_MODE="0",
                          JOBS_DIR=str(self.jobs), RUN_DIR=str(root / "run"))
        from bot import app as bot_app
        from bot import config as bot_config
        from pipeline import config as pipeline_config
        self.bot_app = bot_app
        self.sources = []
        self.error = None

        def fake_analyze(job_dir, source, settings, progress):
            self.sources.append(source)
            self.job_dirs.append(job_dir)
            progress("download")
            if self.error:
                raise PipelineError(self.error)
            sheets = []
            for i in (1, 2):
                sheet = job_dir / f"sheet_{i:02d}.jpg"
                sheet.write_bytes(b"jpg")
                sheets.append(sheet)
            info = MediaInfo(duration=12.0, width=1080, height=1920, fps=30, has_audio=True,
                             video_codec="h264", pix_fmt="yuv420p", audio_codec="aac")
            return reference.Reference(info=info, interval=0.5, sheets=sheets, cuts=[2.0, 4.5, 8.25],
                                       words=[Word(1.0, 1.4, "יאללה"), Word(1.5, 2.0, "בוא")])
        self.job_dirs = []
        self.patch = mock.patch.object(reference, "analyze", fake_analyze)
        self.patch.start()
        self.notes, self.unwritten, self.silent = [], None, False

        def fake_write(job_dir, ref, settings, note=""):
            self.notes.append(note)
            if self.unwritten:
                raise PipelineError(self.unwritten)
            return reference.Pattern("פתיחה בקפיצה", "1. הרגע הכי חזק\n2. הסבר קצר", ["מסך מפוצל"], self.silent)
        self.patch_write = mock.patch.object(reference, "write_pattern", fake_write)
        self.patch_write.start()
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
        self.patch.stop()
        self.patch_write.stop()
        self.fake.stop()
        self.tmp.cleanup()

    async def wait(self, predicate, after=0):
        return await asyncio.to_thread(self.fake.wait_for, predicate, 10, after)

    async def said(self, part, after=0):
        return await self.wait(lambda m, f, _: part in (f.get("text") or ""), after)

    def documents(self):
        return [f for m, f, _ in self.fake.calls if m == "sendDocument"]

    async def gone(self, path):
        for _ in range(50):
            if not path.exists():
                return
            await asyncio.sleep(0.05)
        self.fail(f"{path} was not deleted")

    async def finished(self):
        """The bot deletes its status message last."""
        await self.wait(lambda m, f, _: m == "deleteMessage")

    async def test_style_link(self):
        self.fake.send_text(OWNER, "סגנון https://www.instagram.com/reel/abc/")
        await self.said("ניתוח סגנון")
        await self.said("יאללה בוא")
        await self.finished()
        self.assertEqual(self.sources, ["https://www.instagram.com/reel/abc/"])
        report = next(t for t in self.fake.bot_texts() if "ניתוח סגנון" in t)
        self.assertIn("4 שוטים", report)
        self.assertIn("2, 4.5, 8.25", report)
        self.assertIn("לאורך", report)
        self.assertEqual([d.get("caption") for d in self.documents()], ["🖼️ 1/2", "🖼️ 2/2"])
        await self.gone(self.job_dirs[0])
        self.assertFalse(any(self.jobs.glob("*/state.json")), "a style job is not a draft")

    def press(self, call, action):
        """Press the pt:<action> button of a message the bot sent or edited (what `said` returned)."""
        fields = call[1][1]
        data = [b["callback_data"] for row in json.loads(fields["reply_markup"])["inline_keyboard"] for b in row]
        self.fake.press(OWNER, next(d for d in data if d.startswith(f"pt:{action}:")),
                        int(fields.get("_mid") or fields["message_id"]))

    def saved(self):
        from bot import prefs
        return [(p["name"], p["text"]) for p in prefs.patterns()]

    async def test_pattern_is_proposed_and_saved(self):
        self.fake.send_text(OWNER, "סגנון הפתיחה והקצב https://www.instagram.com/reel/abc/")
        proposal = await self.said("תבנית מוצעת")
        self.assertEqual(self.notes, ["הפתיחה והקצב"])
        self.assertIn("• מסך מפוצל", proposal[1][1]["text"])
        self.assertEqual(self.saved(), [], "nothing is saved before the owner says so")
        mark = len(self.fake.calls)
        self.press(proposal, "save")
        card = await self.said("📌 נשמר", mark)
        self.assertEqual(self.saved(), [("פתיחה בקפיצה", "1. הרגע הכי חזק\n2. הסבר קצר")])
        mark = len(self.fake.calls)                       # rename it, change its text, delete it
        self.press(card, "name")
        await self.said("איך לקרוא", mark)
        self.fake.send_text(OWNER, "פתיחה חזקה")
        await self.said("פתיחה חזקה", mark)
        mark = len(self.fake.calls)
        self.press(card, "text")
        await self.said("הנוסח החדש", mark)
        self.fake.send_text(OWNER, "1. רק הסבר")
        await self.said("רק הסבר", mark)
        self.assertEqual(self.saved(), [("פתיחה חזקה", "1. רק הסבר")])
        mark = len(self.fake.calls)
        self.press(card, "del")
        gone = await self.said("נמחקה", mark)
        self.assertIn("/pattern 1. רק הסבר", gone[1][1]["text"], "the text stays in the chat, to add it again")
        self.assertEqual(self.saved(), [])

    async def test_a_pattern_without_speech(self):
        from bot import prefs
        self.silent = True
        self.fake.send_text(OWNER, "סגנון https://youtu.be/1")
        proposal = await self.said("תבנית מוצעת")
        self.assertIn("🔇 בלי דיבור", proposal[1][1]["text"])
        self.press(proposal, "save")
        card = await self.said("📌 נשמר")
        self.assertIn('"📌 פתיחה בקפיצה 🔇"', card[1][1]["text"])
        self.assertTrue(prefs.patterns()[0]["silent"])
        for action, now in (("loud", False), ("mute", True)):
            mark = len(self.fake.calls)
            self.press(card, action)
            card = await self.said("📌 פתיחה בקפיצה", mark)
            self.assertEqual((prefs.patterns()[0]["silent"], "🔇" in card[1][1]["text"]), (now, now))
        prefs.change_pattern(prefs.patterns()[0]["id"], text="נוסח אחר")
        self.assertTrue(prefs.patterns()[0]["silent"], "other changes keep it")

    async def test_pattern_saved_under_another_name_or_refused(self):
        self.fake.send_text(OWNER, "סגנון https://youtu.be/1")
        proposal = await self.said("תבנית מוצעת")
        mark = len(self.fake.calls)
        self.press(proposal, "name")
        await self.said("איך לקרוא", mark)
        self.fake.send_text(OWNER, "בוקר")
        await self.said("📌 נשמר", mark)
        mark = len(self.fake.calls)
        self.fake.send_text(OWNER, "סגנון https://youtu.be/2")
        proposal = await self.said("תבנית מוצעת", mark)
        self.press(proposal, "no")
        await self.said("לא נשמר", mark)
        self.assertEqual([name for name, _ in self.saved()], ["בוקר"])

    async def test_analysis_is_sent_when_no_pattern_was_written(self):
        self.unwritten = "claude failed"
        self.fake.send_text(OWNER, "סגנון https://youtu.be/1")
        await self.said("ניתוח סגנון")
        text = (await self.said("לא הצלחתי לכתוב"))[1][1]["text"]
        self.assertIn("claude failed", text)

    async def test_style_command(self):
        self.fake.send_text(OWNER, "/style https://youtu.be/xyz")
        await self.said("ניתוח סגנון")
        self.assertEqual(self.sources, ["https://youtu.be/xyz"])

    async def test_style_without_link(self):
        self.fake.send_text(OWNER, "סגנון")
        await self.said("יחד עם לינק")
        self.fake.send_text(OWNER, "/style")
        await self.said("יחד עם לינק", after=len(self.fake.calls))
        self.assertEqual(self.sources, [])

    async def test_style_video_file(self):
        clip = Path(self.tmp.name) / "ref.mp4"
        clip.write_bytes(b"video")
        self.fake.send_video(OWNER, clip, caption="סגנון")
        await self.said("ניתוח סגנון")
        self.assertTrue(self.sources[0].endswith("upload.mp4"), self.sources)
        self.assertFalse(any(self.jobs.glob("*/state.json")))

    async def test_instagram_failure_explains_login(self):
        self.error = "ERROR: [Instagram] abc: login required"
        self.fake.send_text(OWNER, "סגנון https://www.instagram.com/reel/abc/")
        await self.said("לא הצלחתי לנתח")
        text = next(t for t in self.fake.bot_texts() if "לא הצלחתי לנתח" in t)
        self.assertIn("login required", text)
        self.assertIn("דורש התחברות", text)
        self.assertEqual(self.documents(), [])
        await self.gone(self.job_dirs[0])

    async def test_plain_link_still_makes_a_reel(self):
        started = []

        async def fake_enqueue(app, task, reply_to):
            started.append(task)
            await reply_to.reply_text("queued")
        with mock.patch.object(self.bot_app, "enqueue", fake_enqueue):
            self.fake.send_text(OWNER, "ריל קצר https://youtu.be/xyz")
            await asyncio.to_thread(self.fake.choose, OWNER)
            await self.said("queued")
        self.assertEqual(started[0].kind, "new")
        self.assertEqual(self.sources, [])


if __name__ == "__main__":
    unittest.main()
