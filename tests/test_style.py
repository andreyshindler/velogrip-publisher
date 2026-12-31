"""Style analysis of a reference reel: "סגנון <link>", /style <link>, or a video captioned "סגנון".
The bot sends back the report, the transcript and the frame sheets as files, and keeps nothing."""

import asyncio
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
