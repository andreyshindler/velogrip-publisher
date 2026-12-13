"""After a restart the bot publishes missed schedules, re-arms future ones and reports lost work."""

import asyncio
import os
import tempfile
import time
import unittest
from pathlib import Path

from tests.fake_services import FakeServices

OWNER = 42


class RecoverTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = FakeServices.start()
        self.tmp = tempfile.TemporaryDirectory()
        self.jobs = Path(self.tmp.name)
        os.environ.update(TELEGRAM_BOT_TOKEN="123:fake", TELEGRAM_ALLOWED_USER_ID=str(OWNER),
                          TELEGRAM_API_URL=self.fake.url, TELEGRAM_LOCAL_MODE="0", JOBS_DIR=str(self.jobs),
                          IG_ACCESS_TOKEN="fake", IG_USER_ID="1",
                          IG_GRAPH_URL=f"{self.fake.url}/graph", IG_RUPLOAD_URL=f"{self.fake.url}/rupload")

    async def asyncTearDown(self):
        self.fake.stop()
        self.tmp.cleanup()

    def _job(self, job_id: str, status: str, scheduled_at=None, draft=True):
        from bot.state import JobState
        (self.jobs / job_id).mkdir()
        if draft:
            (self.jobs / job_id / "draft.mp4").write_bytes(b"\0" * 2048)
        JobState(job_id, OWNER, status=status, caption="מתוזמן", draft_message_id=5,
                 scheduled_at=scheduled_at).save(self.jobs)

    async def test_recover(self):
        from bot import config as bot_config
        from bot.app import build_app, post_init, post_stop
        from pipeline import config as pipeline_config

        self._job("20261213-100000-aaaaaa", "scheduled", scheduled_at=time.time() - 600)   # missed
        self._job("20261213-100000-bbbbbb", "scheduled", scheduled_at=time.time() + 3600)  # future
        self._job("20261213-100000-cccccc", "working", draft=False)                        # lost
        self._job("20261213-100000-dddddd", "queued")                                      # re-edit cut short

        app = build_app(bot_config.load(), pipeline_config.load())
        await app.initialize()
        await app.start()
        await post_init(app)
        try:
            await asyncio.to_thread(self.fake.wait_for,
                                    lambda m, f, _: m == "editMessageText" and "פורסם" in f.get("text", ""), 60)
            texts = " | ".join(self.fake.bot_texts())
            self.assertIn("הבוט היה כבוי", texts)
            self.assertIn("והעבודה אבדה", texts)
            self.assertIn("הטיוטה הזו עדיין זמינה", texts)
            self.assertEqual(self.fake.ig["containers"]["c1"]["caption"], "מתוזמן")
            self.assertFalse((self.jobs / "20261213-100000-aaaaaa").exists())   # published → deleted
            self.assertFalse((self.jobs / "20261213-100000-cccccc").exists())   # lost → deleted
            self.assertEqual([j.name for j in app.job_queue.get_jobs_by_name("publish:20261213-100000-bbbbbb")],
                             ["publish:20261213-100000-bbbbbb"])
        finally:
            await app.stop()
            await post_stop(app)
            await app.shutdown()


if __name__ == "__main__":
    unittest.main()
