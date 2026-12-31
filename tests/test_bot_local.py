"""With the local Bot API server (`--local`), getFile returns a path on the shared volume: the bot takes the
file from there (no HTTP download), frees the server's copy, and says clearly when it cannot read it."""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path

from tests.fake_services import FakeServices

OWNER = 42


class LocalServerFiles(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = FakeServices.start()
        self.fake.local_files = True
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.jobs, self.volume = root / "jobs", root / "volume"
        (root / "run" / "deploy").mkdir(parents=True)
        (root / "run" / "deploy" / "installed").write_text("x")
        self.volume.mkdir()
        os.environ.update(TELEGRAM_BOT_TOKEN="123:fake", TELEGRAM_ALLOWED_USER_ID=str(OWNER),
                          TELEGRAM_API_URL=self.fake.url, TELEGRAM_LOCAL_MODE="1",
                          JOBS_DIR=str(self.jobs), RUN_DIR=str(root / "run"))
        from bot import app as bot_app
        from bot import config as bot_config
        from pipeline import config as pipeline_config
        self.started = []

        async def fake_enqueue(app, task, reply_to):        # stop before the pipeline: only the download matters
            self.started.append(task)
            await reply_to.reply_text("queued")
        self.patch = (bot_app, bot_app.enqueue)
        bot_app.enqueue = fake_enqueue
        self.app = bot_app.build_app(bot_config.load(), pipeline_config.load())
        await self.app.initialize()
        await self.app.start()
        await bot_app.post_init(self.app)
        await self.app.updater.start_polling(poll_interval=0.05, timeout=1)

    async def asyncTearDown(self):
        from bot.app import post_stop
        await self.app.updater.stop()
        await self.app.stop()
        await post_stop(self.app)
        await self.app.shutdown()
        self.patch[0].enqueue = self.patch[1]
        os.environ["TELEGRAM_LOCAL_MODE"] = "0"
        self.fake.stop()
        self.tmp.cleanup()

    async def said(self, part, after=0):
        return await asyncio.to_thread(self.fake.wait_for, lambda m, f, _: part in (f.get("text") or ""), 10, after)

    async def test_takes_the_file_from_the_volume(self):
        saved = self.volume / "file_0.mp4"
        saved.write_bytes(b"video" * 1000)
        self.fake.send_video(OWNER, saved, caption="ריל")
        await asyncio.to_thread(self.fake.choose, OWNER)
        await self.said("queued")
        task = self.started[0]
        self.assertEqual(Path(task.source).read_bytes(), b"video" * 1000)
        self.assertFalse(saved.exists(), "the server's copy should be freed")
        self.assertFalse(any(m == "file" for m, _, _ in self.fake.calls))

    async def test_unreadable_file_is_reported(self):
        saved = self.volume / "file_1.mp4"
        saved.write_bytes(b"x")
        self.fake.send_video(OWNER, saved)
        saved.unlink()                                     # gone / unreadable by the time the bot looks
        await self.said("לא הצלחתי להוריד")
        self.assertEqual(self.started, [])
        self.assertEqual([p for p in self.jobs.iterdir() if p.is_dir()], [])   # job folder cleaned up


if __name__ == "__main__":
    unittest.main()
