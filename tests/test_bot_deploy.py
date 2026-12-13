"""/deploy and /version in the bot, and reporting deploy results written by deploy/deploy.sh."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path

from tests.fake_services import FakeServices

OWNER = 42


class DeployBotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = FakeServices.start()
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.state = root / "run" / "deploy"
        self.state.mkdir(parents=True)
        os.environ.update(TELEGRAM_BOT_TOKEN="123:fake", TELEGRAM_ALLOWED_USER_ID=str(OWNER),
                          TELEGRAM_API_URL=self.fake.url, TELEGRAM_LOCAL_MODE="0",
                          JOBS_DIR=str(root / "jobs"), RUN_DIR=str(root / "run"), APP_VERSION="abc1234")
        from bot import config as bot_config
        from bot.app import build_app, post_init
        from pipeline import config as pipeline_config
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

    async def said(self, part, after=0):
        return await asyncio.to_thread(self.fake.wait_for, lambda m, f, _: part in (f.get("text") or ""), 20, after)

    async def test_deploy_flow(self):
        self.fake.send_text(OWNER, "/version")
        await self.said("abc1234")

        mark = len(self.fake.calls)
        self.fake.send_text(OWNER, "/deploy")
        await self.said("sudo deploy/install.sh", mark)            # not installed yet

        (self.state / "installed").write_text("x")
        mark = len(self.fake.calls)
        self.fake.send_text(OWNER, "/deploy")
        _, (_, confirm, _) = await self.said("לעדכן את הבוט", mark)
        self.assertIn("abc1234", confirm["text"])
        self.fake.press(OWNER, "deploy:go", confirm["_mid"])
        await self.said("deploy התחיל", mark)
        req = json.loads((self.state / "request.json").read_text())
        self.assertEqual(req["chat_id"], OWNER)

        mark = len(self.fake.calls)
        self.fake.send_text(OWNER, "/deploy")
        await self.said("כבר רץ", mark)                             # second request while one is pending

        # deploy.sh finished (the bot restarted meanwhile in real life)
        (self.state / "request.json").unlink()
        (self.state / "result.json").write_text(json.dumps({
            **req, "status": "updated", "ok": True, "old": "abc1234", "new": "def5678",
            "commits": ["def5678 Add deploy"], "log_tail": []}))
        mark = len(self.fake.calls)
        _, (_, report, _) = await self.said("deploy הצליח", mark)
        self.assertIn("def5678 Add deploy", report["text"])
        for _ in range(50):   # marked as reported right after the message is sent
            if (self.state / "reported").exists():
                break
            await asyncio.sleep(0.1)
        self.assertEqual((self.state / "reported").read_text(), req["request_id"])

        # an automatic deploy after a merge, with no request: goes to the owner
        (self.state / "result.json").write_text(json.dumps({
            "request_id": "auto-1", "trigger": "auto", "status": "failed", "ok": False, "old": "def5678",
            "new": "0badbad", "message": "the image build failed", "commits": [], "log_tail": ["boom"]}))
        mark = len(self.fake.calls)
        _, (_, failed, _) = await self.said("deploy נכשל", mark)
        self.assertEqual(int(failed["chat_id"]), OWNER)
        self.assertIn("boom", failed["text"])

        await asyncio.sleep(6)                                       # reported once, not every tick
        self.assertEqual(sum("deploy נכשל" in t for t in self.fake.bot_texts()), 1)


if __name__ == "__main__":
    unittest.main()
