"""✖️ while a reel is being made: the running tool is really killed, and nothing the owner sent is lost."""

import asyncio
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from pipeline import media, memory, stop
from pipeline import run as pipeline_run
from tests.test_storyboard import OWNER, ReelCase


def alive(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
    except OSError:
        return False


class Tools(unittest.TestCase):
    def setUp(self):
        self.event = threading.Event()
        token = stop.flag.set(self.event)
        self.addCleanup(stop.flag.reset, token)

    def started_then_stopped(self, **kw):
        """A tool with a child in its own session, as headless Chrome is."""
        with tempfile.TemporaryDirectory() as tmp:
            pids = Path(tmp) / "pids"
            code = ("import os,subprocess,sys,time; c=subprocess.Popen(['sleep','60'],start_new_session=True);"
                    f"open({str(pids)!r}+'.t','w').write(f'{{os.getpid()}} {{c.pid}}');"
                    f"os.rename({str(pids)!r}+'.t',{str(pids)!r}); time.sleep(60)")

            def press():
                while not pids.exists():
                    time.sleep(0.05)
                self.event.set()
            threading.Thread(target=press, daemon=True).start()
            began = time.monotonic()
            with self.assertRaises(stop.Stopped):
                media.run([sys.executable, "-c", code], **kw)
            self.assertLess(time.monotonic() - began, 10)
            time.sleep(0.1)
            self.assertEqual([alive(int(p)) for p in pids.read_text().split()], [False, False])

    def test_a_running_tool_and_its_children_are_killed(self):
        self.started_then_stopped()

    def test_also_one_that_reports_progress(self):
        self.started_then_stopped(on_line=lambda line: False)

    def test_nothing_starts_after_it(self):
        self.event.set()
        with self.assertRaises(stop.Stopped):
            media.run(["true"])

    def test_waiting_for_memory_ends(self):
        self.event.set()
        with mock.patch.object(memory, "_take", lambda need: (None, 0)), mock.patch.object(memory, "POLL", 0.01), \
                self.assertRaises(stop.Stopped):
            with memory.room(100, "a step"):
                pass

    def test_a_tool_that_ends_by_itself(self):
        self.assertEqual(media.run(["cat"], input_text="שלום").stdout, "שלום")
        with self.assertRaises(media.PipelineError):
            media.run(["sleep", "5"], timeout=0.2)


class Button(ReelCase):
    async def working(self, name, kw=None):
        """From here on this part of the pipeline works until it is stopped."""
        def endless(job, *args, **kwargs):
            self.began.set()
            for _ in range(1000):
                stop.check()
                time.sleep(0.01)
            raise AssertionError("not stopped")
        self.began = threading.Event()
        patch = mock.patch.object(pipeline_run, name, endless)
        patch.start()
        return patch

    async def pressed(self, mark):
        """✖️ on the newest status message, once the work has begun."""
        await asyncio.to_thread(self.began.wait, 10)
        _, (_, status, _) = await self.wait(lambda m, f, _: '"st:' in (f.get("reply_markup") or ""), mark)
        self.press(status, "st:")
        return status

    async def test_a_new_reel_goes_back_to_the_patterns(self):
        song = self.clip.with_name("song.mp3")
        song.write_bytes(b"ID3 song")
        patch = await self.working("prepare")
        self.fake.send_video(OWNER, self.clip, caption="ריל")
        await asyncio.to_thread(self.fake.choose, OWNER, "tip", 0)
        await asyncio.to_thread(self.began.wait, 10)
        self.fake.send_audio(OWNER, song, title="Flow")
        await self.said('"Flow" בריל הזה')
        mark = 0
        await self.pressed(mark)
        asked = await self.said("הסרטון שמור אצלי")
        patch.stop()
        job, state = self.state()
        self.assertEqual(state["status"], "choosing")
        self.assertTrue(Path(state["sources"][0]).exists())
        self.assertTrue((job / "music_upload.mp3").exists())

        mark = len(self.fake.calls)                       # … and another pattern starts it again
        self.press(asked, "tpl:", ":action")
        board = await self.board(mark)
        self.assertIn("Flow", board["text"])
        self.assertEqual(self.drafts[-1]["template"], "action")

    async def test_a_render_goes_back_to_the_shots(self):
        board = await self.new_board()
        patch = await self.working("draft")
        mark = len(self.fake.calls)
        self.press(board, "sb:", ":ok")
        await self.pressed(mark)
        await self.said("תכנון השוטים נשמר", mark)
        again = await self.board(mark)
        patch.stop()
        mark = len(self.fake.calls)
        self.press(again, "sb:", ":ok")
        await self.video(mark)

    async def test_a_change_keeps_the_draft(self):
        board = await self.new_board()
        mark = len(self.fake.calls)
        self.press(board, "sb:", ":ok")
        draft = await self.video(mark)
        await asyncio.sleep(0.5)
        plan = self.plan()
        patch = await self.working("draft")
        mark = len(self.fake.calls)
        self.fake.send_text(OWNER, "תקצר", reply_to=draft["_mid"])
        await asyncio.to_thread(self.began.wait, 10)
        self.fake.send_text(OWNER, "/cancel")                            # the command does the same
        await self.said("הטיוטה הקודמת נשארה", mark)
        patch.stop()
        job, state = self.state()
        self.assertEqual((state["status"], self.plan()), ("draft", plan))
        self.assertFalse((job / "plan_prev.json").exists())

    async def test_one_that_waits_for_its_turn(self):
        patch = await self.working("prepare")
        self.fake.send_video(OWNER, self.clip)
        await asyncio.to_thread(self.fake.choose, OWNER, "tip", 0)
        await asyncio.to_thread(self.began.wait, 10)
        mark = len(self.fake.calls)
        self.fake.send_video(OWNER, self.clip)
        await asyncio.to_thread(self.fake.choose, OWNER, "action", mark)
        queued = await self.said("בתור, מקום 2", mark)
        self.press(queued, "st:")
        await self.said("הסרטון שמור אצלי", mark)
        self.assertIsNotNone(self.app.bot_data["busy"], "the first one goes on")
        mark = len(self.fake.calls)
        self.fake.send_text(OWNER, "/cancel")
        await self.said("הסרטון שמור אצלי", mark)
        for _ in range(50):
            if self.app.bot_data["busy"] is None:
                break
            await asyncio.sleep(0.05)
        patch.stop()
        statuses = [json.loads(p.read_text())["status"] for p in self.jobs.glob("*/state.json")]
        self.assertEqual(statuses, ["choosing", "choosing"])
        mark = len(self.fake.calls)                       # the button of something that ended
        self.press(queued, "st:")
        await self.wait(lambda m, f, _: m == "answerCallbackQuery" and "כבר הסתיים" in f.get("text", ""), mark)


if __name__ == "__main__":
    unittest.main()
