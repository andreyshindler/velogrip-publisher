"""Only the owner, only in a private chat. Strangers get no reply and can do nothing; groups are left."""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path

from tests.fake_services import FakeServices

OWNER, STRANGER = 42, 7
JOB = "20261213-100000-aaaaaa"


class ConfigTests(unittest.TestCase):
    def load(self, ids):
        os.environ.update(TELEGRAM_BOT_TOKEN="123:fake", TELEGRAM_ALLOWED_USER_ID=ids)
        from bot import config
        return config.load()

    def test_exactly_one_owner(self):
        self.assertEqual(self.load(" 42 ").allowed_users, {42})
        for bad in ("", "abc", "42,7", "42 7"):
            with self.assertRaises(SystemExit, msg=bad):
                self.load(bad)


class AuthTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = FakeServices.start()
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.jobs, self.deploy = root / "jobs", root / "run" / "deploy"
        self.deploy.mkdir(parents=True)
        (self.deploy / "installed").write_text("x")
        os.environ.update(TELEGRAM_BOT_TOKEN="123:fake", TELEGRAM_ALLOWED_USER_ID=str(OWNER),
                          TELEGRAM_API_URL=self.fake.url, TELEGRAM_LOCAL_MODE="0",
                          JOBS_DIR=str(self.jobs), RUN_DIR=str(root / "run"),
                          IG_ACCESS_TOKEN="fake", IG_USER_ID="1",
                          IG_GRAPH_URL=f"{self.fake.url}/graph", IG_RUPLOAD_URL=f"{self.fake.url}/rupload")
        from bot import config as bot_config
        from bot.app import build_app, post_init
        from bot.state import DRAFT, JobState
        from pipeline import config as pipeline_config
        (self.jobs / JOB).mkdir(parents=True)                      # an owner's draft a stranger could target
        (self.jobs / JOB / "draft.mp4").write_bytes(b"\0" * 1000)
        JobState(JOB, OWNER, status=DRAFT, caption="x").save(self.jobs)
        self.app = build_app(bot_config.load(), pipeline_config.load())
        await self.app.initialize()
        await self.app.start()
        await post_init(self.app)
        await self.app.updater.start_polling(poll_interval=0.05, timeout=1)

    async def asyncTearDown(self):
        from bot.app import post_stop
        await self.app.updater.stop()
        await self.app.stop()
        await post_stop(self.app)
        await self.app.shutdown()
        self.fake.stop()
        self.tmp.cleanup()

    async def test_strangers_and_groups(self):
        mark = len(self.fake.calls)
        f = self.fake
        f.send_text(STRANGER, "/start")
        f.send_text(STRANGER, "/status")
        f.send_text(STRANGER, "/deploy")
        f.send_text(STRANGER, "תעשה ריל https://youtu.be/x")
        f.send_video(STRANGER, Path(__file__), caption="ריל")
        f.press(STRANGER, "deploy:go", 1)
        f.press(STRANGER, f"pub:{JOB}", 1)
        f.press(STRANGER, f"yes:{JOB}", 1)
        f.press(STRANGER, f"del:{JOB}", 1)
        f.added_to_group(STRANGER, -100123)
        f.send_text(OWNER, "/status", chat={"id": -100555, "type": "group", "title": "G"})
        f.send_text(OWNER, "/start")                               # the owner, privately: answered
        await asyncio.to_thread(f.wait_for, lambda m, fl, _: "שלום! אני הבוט" in fl.get("text", ""), 20, mark)
        await asyncio.sleep(1)

        calls = f.calls[mark:]
        replies = [(m, fl.get("chat_id")) for m, fl, _ in calls
                   if m not in ("leaveChat", "getUpdates", "setMyCommands", "deleteWebhook", "getMe")]
        self.assertEqual(replies, [("sendMessage", str(OWNER))], replies)   # only the owner's /start
        help_msg = next(fl for m, fl, _ in calls if m == "sendMessage")
        self.assertIn('"is_disabled": true', help_msg.get("link_preview_options", ""))   # no Instagram card
        left = sorted(fl["chat_id"] for m, fl, _ in calls if m == "leaveChat")
        self.assertEqual(left, ["-100123", "-100555"])
        self.assertFalse((self.deploy / "request.json").exists())          # no deploy
        self.assertTrue((self.jobs / JOB / "draft.mp4").exists())          # not deleted
        self.assertEqual(f.ig["containers"], {})                           # not published
        self.assertEqual(sorted(p.name for p in self.jobs.iterdir()), [JOB])   # no new jobs


if __name__ == "__main__":
    unittest.main()
