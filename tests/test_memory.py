"""Heavy steps wait for free memory instead of freezing the server."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bot import texts
from bot.progress import Tracker
from pipeline import media, memory


class Room(unittest.TestCase):
    def setUp(self):
        self.free = [5000]                       # what the server reports, the last value repeats
        patches = [mock.patch.object(memory, "available", lambda: self.free.pop(0) if len(self.free) > 1 else self.free[0]),
                   mock.patch.object(memory, "POLL", 0.01), mock.patch.dict(memory._started, clear=True)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.seen = []
        token = memory.on_wait.set(self.seen.append)
        self.addCleanup(memory.on_wait.reset, token)

    def test_enough_memory_goes_straight_on(self):
        with memory.room(1100, "x"):
            pass
        self.assertEqual(self.seen, [])

    def test_waits_until_it_frees_up(self):
        self.free = [1499, 800, 1500]
        with memory.room(1100, "x"):
            self.assertEqual(self.seen, [True, False])

    def test_gives_up(self):
        self.free = [1000]
        with mock.patch.dict(os.environ, MEMORY_WAIT_MINUTES="0.001"), self.assertRaises(media.MemoryShort):
            with memory.room(1100, "x"):
                self.fail("ran without memory")
        self.assertEqual(self.seen, [True, False])
        self.assertEqual(memory._started, {})

    def test_a_step_that_just_started_is_counted(self):
        self.free = [2500]                       # whisper for the reel has started but not loaded its model yet
        with memory.room(1100, "reel"):
            self.assertIsNone(memory._take(1100)[0])
            with mock.patch.object(memory, "SETTLE", 0):
                self.assertIsNotNone(memory._take(1100)[0])

    def test_released_after_a_failure(self):
        with self.assertRaises(ValueError):
            with memory.room(1100, "x"):
                raise ValueError
        self.assertEqual(memory._started, {})

    def test_unknown_memory_does_not_block(self):
        self.free = [None]
        with memory.room(1100, "x"):
            pass


class Reading(unittest.TestCase):
    def test_meminfo(self):
        with tempfile.TemporaryDirectory() as tmp:
            info = Path(tmp) / "meminfo"
            info.write_text("MemTotal:  8388608 kB\nMemFree:  100 kB\nMemAvailable:  2097152 kB\n")
            with mock.patch.object(memory, "MEMINFO", info):
                self.assertEqual(memory.available(), 2048)
            with mock.patch.object(memory, "MEMINFO", Path(tmp) / "none"):
                self.assertIsNone(memory.available())

    def test_a_tool_the_system_killed(self):
        kill = [sys.executable, "-c", "import os; os.kill(os.getpid(), 9)"]
        for on_line in (None, lambda line: False):
            with self.assertRaises(media.MemoryShort):
                media.run(kill, on_line=on_line)
        with self.assertRaises(media.PipelineError) as caught:       # our own timeout is not that
            media.run([sys.executable, "-c", "import time; time.sleep(9)"], timeout=0.3, on_line=lambda line: False)
        self.assertNotIsInstance(caught.exception, media.MemoryShort)


class Shown(unittest.TestCase):
    def test_the_bot_says_it_waits_and_does_not_learn_the_wait(self):
        now = [0.0]
        tracker = Tracker(("cut", "render"), now=lambda: now[0])
        tracker.update("cut", 0.5)
        now[0] = 10.0
        tracker.waiting(True)
        now[0] = 100.0
        self.assertIn(texts.WAITING_MEMORY, tracker.text())
        tracker.waiting(False)
        self.assertNotIn(texts.WAITING_MEMORY, tracker.text())
        now[0] = 105.0
        self.assertEqual(tracker.durations(), {"cut": 15.0})


if __name__ == "__main__":
    unittest.main()
