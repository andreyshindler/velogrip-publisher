"""Reading the log from outside: only with the token, only the two logs, and without secrets in it."""

import logging
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx

from bot import logs, web

KEY = "k" * 40
BOT = "1234567890:" + "A" * 35
MEDIA = "1798852851-" + "b" * 64


class Logs(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run = Path(tmp.name)
        env = mock.patch.dict(os.environ, RUN_DIR=tmp.name, LOGS_TOKEN=KEY, IG_ACCESS_TOKEN="instagram-secret")
        env.start()
        self.addCleanup(env.stop)
        (self.run / "logs").mkdir()
        (self.run / "deploy").mkdir()
        (self.run / "deploy" / "deploy.log").write_text("== build abc1234\n")
        self.log = self.run / "logs" / "bot.log"
        self.log.write_text("".join(f"line {n}\n" for n in range(50, 100)))
        Path(f"{self.log}.1").write_text("".join(f"line {n}\n" for n in range(50)))
        server = web.Server(SimpleNamespace(token=BOT, allowed_users=frozenset({42})), self.run, self.run, None)
        address = f"http://127.0.0.1:{await server.start(0, '127.0.0.1')}"
        self.addAsyncCleanup(server.stop)
        self.http = httpx.AsyncClient(base_url=address, trust_env=False)
        self.addAsyncCleanup(self.http.aclose)

    async def get(self, want=200, key=KEY, **params):
        res = await self.http.get("/logs", params=params, headers={"X-Logs-Token": key} if key is not None else {})
        self.assertEqual(res.status_code, want, res.text)
        return res.text

    async def test_only_with_the_token(self):
        for key in (None, "", "k" * 39, "K" * 40, "é".encode()):
            self.assertNotIn("line", await self.get(401, key=key))
        for bad in ("", "short"):                            # not set, or too easy to guess: the address is not there
            with mock.patch.dict(os.environ, LOGS_TOKEN=bad):
                await self.get(404, key=bad)
        self.assertEqual((await self.http.post("/logs", headers={"X-Logs-Token": KEY})).status_code, 405)

    async def test_the_last_lines(self):
        self.assertEqual((await self.get(lines=2)).split("\n"), ["line 98", "line 99", ""])
        whole = (await self.get()).splitlines()              # also from before the file was rotated
        self.assertEqual((whole[0], whole[-1], len(whole)), ("line 0", "line 99", 100))
        self.assertIn("build abc1234", await self.get(name="deploy"))
        for bad in ({"name": "../../.env"}, {"name": "state"}, {"lines": "-1"}, {"lines": "x"}, {"lines": "²"}):
            await self.get(400, **bad)
        self.log.unlink()
        Path(f"{self.log}.1").unlink()
        self.assertEqual(await self.get(), "\n")

    async def test_every_message_is_described_without_its_words(self):
        from bot.app import describe_update

        def update(query=None, **message):
            kinds = dict.fromkeys(("text", "video", "voice", "audio", "document", "photo", "reply_to_message"))
            return SimpleNamespace(callback_query=query, effective_message=SimpleNamespace(**{**kinds, **message}))
        size = SimpleNamespace(file_size=12_340_000)
        for want, sent in (("command /music", update(text="/music מחק שיר סודי")),
                           ("text, 8 characters", update(text="סוד גדול")),
                           ("text, 8 characters (a reply)", update(text="סוד גדול", reply_to_message=object())),
                           ("video, 12.3 MB", update(video=size)), ("photo, 12.3 MB", update(photo=(size, size))),
                           ("a message of another kind", update()),
                           ("button del:1", update(query=SimpleNamespace(data="del:1")))):
            self.assertEqual(describe_update(sent), want)

    async def test_strangers_cannot_fill_the_log(self):
        with self.assertLogs("bot.web", "WARNING") as logged:
            for _ in range(30):
                await self.get(401, key="wrong")
        self.assertEqual(len(logged.output), 1)

    async def test_secrets_are_blanked(self):
        secrets = ["instagram-secret", KEY, BOT, "sk-ant-oat01-abc_DEF-1", "EAA" + "x1" * 20, MEDIA]
        self.log.write_text("\n".join([f"POST https://api.telegram.org/bot{BOT}/sendVideo", "token=instagram-secret",
                                       f"key {KEY}", "using sk-ant-oat01-abc_DEF-1", "EAA" + "x1" * 20,
                                       f"/m/20270101-120000-abcdef/{MEDIA}/draft", "?access_token=qwerty&x=1",
                                       "job 20270101-120000-abcdef failed"]))
        text = await self.get()
        for secret in (*secrets, "qwerty"):
            self.assertNotIn(secret, text)
        self.assertIn("job 20270101-120000-abcdef failed", text)

    async def test_the_log_is_written_to_the_file(self):
        root = logging.getLogger()
        before = list(root.handlers)
        try:
            logs.keep()
            logging.getLogger("bot").error("the render failed")
        finally:
            for handler in [h for h in root.handlers if h not in before]:
                root.removeHandler(handler)
                handler.close()
        self.assertIn("ERROR bot: the render failed", await self.get(lines=1))


if __name__ == "__main__":
    unittest.main()
