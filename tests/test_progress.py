"""Progress: parsing what the tools print, streaming command output, and the bot's progress message."""
import math
import re
import sys
import tempfile
import unittest
from pathlib import Path

from bot import progress as bp
from pipeline import media, render, transcribe


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class TrackerTests(unittest.TestCase):
    def test_overall_moves_forward_through_steps(self):
        clock = FakeClock()
        tr = bp.Tracker(bp.NEW, now=clock)
        self.assertEqual(tr.overall(), 0.0)
        self.assertTrue(tr.update("download"))
        self.assertFalse(tr.update("download", 0.5))
        a = tr.overall()
        tr.update("transcribe", 0.5)
        b = tr.overall()
        tr.update("render", 0.9)
        c = tr.overall()
        self.assertLess(a, b)
        self.assertLess(b, c)
        self.assertLess(c, 1.0)                      # 100% only when the draft arrives

    def test_never_goes_backwards(self):
        tr = bp.Tracker(bp.REVISE, now=FakeClock())
        tr.update("render", 0.8)
        high = tr.overall()
        tr.update("render", 0.2)                     # a tool restarting its own count
        self.assertEqual(tr.overall(), high)

    def test_unknown_stage_is_ignored(self):
        tr = bp.Tracker(bp.REVISE, now=FakeClock())
        self.assertFalse(tr.update("transcribe", 0.5))
        self.assertIsNone(tr.stage)

    def test_text(self):
        clock = FakeClock()
        tr = bp.Tracker(bp.NEW, now=clock)
        tr.update("render")
        tr.update("render", 0.5)
        clock.t += 135
        text = tr.text()
        lines = text.splitlines()
        self.assertIn("50%", lines[0])                       # the step's own percentage
        self.assertRegex(lines[1], r"^[▰▱]{20} \d+%$")       # overall bar
        self.assertIn("6 מתוך 6", lines[2])
        self.assertIn("2:15", lines[2])
        self.assertIn("נותרו כ-", lines[2])

    def test_step_without_progress_shows_no_step_percent(self):
        tr = bp.Tracker(bp.NEW, now=FakeClock())
        tr.update("plan")
        self.assertNotIn("%", tr.text().splitlines()[0])

    def test_new_step_resets_fraction(self):
        tr = bp.Tracker(bp.NEW, now=FakeClock())
        tr.update("transcribe", 1.0)
        tr.update("frames")
        self.assertIsNone(tr.fraction)

    def test_bar(self):
        self.assertEqual(bp.bar(0), "▱" * 20)
        self.assertEqual(bp.bar(1), "▰" * 20)
        self.assertEqual(bp.bar(0.46), "▰" * 9 + "▱" * 11)


def percent(text):
    return int(text.splitlines()[1].split()[-1].rstrip("%"))


def left(text):
    m = re.search(r"נותרו כ-(\d+):(\d\d)", text)
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


class LiveTests(unittest.TestCase):
    """The message should move a little on every redraw, not stand still and then jump."""
    EVERY = 2.0

    def test_silent_step_moves_with_time(self):
        clock = FakeClock()
        tr = bp.Tracker(bp.REVISE, now=clock, expected={"plan": 60, "cut": 30, "render": 120})
        tr.update("plan")                               # the AI plan reports nothing
        seen = []
        for _ in range(25):
            clock.t += self.EVERY
            seen.append(percent(tr.text()))
        self.assertEqual(seen, sorted(seen))
        self.assertGreater(seen[-1], seen[0])
        self.assertLess(max(b - a for a, b in zip(seen, seen[1:])), 4)

    def test_late_step_slows_but_never_stops_below_the_next(self):
        self.assertAlmostEqual(bp.by_time(30, 60), 0.45)
        self.assertAlmostEqual(bp.by_time(60, 60), 0.9)
        self.assertLess(bp.by_time(600, 60), 0.99)
        self.assertLess(bp.by_time(120, 60), bp.by_time(180, 60))

    def test_jump_is_spread_over_redraws(self):
        clock = FakeClock()
        tr = bp.Tracker(bp.REVISE, now=clock, expected={"plan": 60, "cut": 30, "render": 120})
        tr.update("render", 0.0)
        clock.t += self.EVERY
        before = percent(tr.text())
        tr.update("render", 0.6)                        # the tool reports a big step at once
        seen = []
        for _ in range(6):
            clock.t += self.EVERY
            seen.append(percent(tr.text()))
        self.assertLess(seen[0] - before, 0.85 * (seen[-1] - before))
        self.assertEqual(seen, sorted(seen))
        self.assertEqual(seen[-1], math.floor(tr.overall() * 100))

    def test_time_left_counts_down(self):
        clock = FakeClock()
        tr = bp.Tracker(bp.REVISE, now=clock, expected={"plan": 40, "cut": 30, "render": 100})
        tr.update("plan")
        values = []
        for _ in range(10):
            clock.t += self.EVERY
            values.append(left(tr.text()))
        values = [v for v in values if v is not None]
        self.assertTrue(values)
        self.assertEqual(values, sorted(values, reverse=True))
        self.assertLessEqual(values[0], 175)
        self.assertGreater(values[-1], 100)

    def test_time_left_from_tool_pace(self):
        clock = FakeClock()
        tr = bp.Tracker(bp.REVISE, now=clock, expected={"plan": 40, "cut": 30, "render": 100})
        tr.update("render")
        clock.t += 50
        tr.update("render", 0.5)                        # half done after 50 s → about 50 s left
        rest = tr.remaining()
        self.assertAlmostEqual(rest, 50, delta=1)

    def test_clock_face_turns(self):
        clock = FakeClock()
        tr = bp.Tracker(bp.REVISE, now=clock)
        tr.update("plan")
        faces = {tr.text().splitlines()[2][0] for _ in range(3)}
        self.assertEqual(len(faces), 3)

    def test_step_durations(self):
        clock = FakeClock()
        tr = bp.Tracker(bp.REVISE, now=clock)
        tr.update("plan")
        clock.t += 30
        tr.update("cut")
        clock.t += 10
        tr.update("render")
        clock.t += 90
        self.assertEqual(tr.durations(), {"plan": 30, "cut": 10, "render": 90})


class StepsLine(unittest.TestCase):
    def test_where_the_time_went(self):
        from bot.app import steps_line
        self.assertEqual(steps_line({"plan": 80, "cut": 3, "render": 150.4}), "תכנון 1:20 · רינדור 2:30")
        self.assertEqual(steps_line({}), "")


class TimingsTests(unittest.TestCase):
    def test_learns_a_moving_average_and_survives_a_bad_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = bp.Timings(Path(tmp) / "run" / "progress.json")
            self.assertEqual(t.load(), bp.DEFAULT_SECONDS)
            t.learn({"plan": 100.0, "nonsense": 5})
            plan = t.load()["plan"]
            self.assertGreater(plan, bp.DEFAULT_SECONDS["plan"])
            self.assertLess(plan, 100)
            self.assertNotIn("nonsense", t.load())
            for _ in range(15):
                t.learn({"plan": 100.0})
            self.assertAlmostEqual(t.load()["plan"], 100, delta=1)
            t.path.write_text("{broken")
            self.assertEqual(t.load(), bp.DEFAULT_SECONDS)

    def test_unwritable_place_is_ignored(self):
        t = bp.Timings(Path("/proc/no/such/progress.json"))
        t.learn({"plan": 10.0})
        self.assertEqual(t.load(), bp.DEFAULT_SECONDS)


class ToolOutputTests(unittest.TestCase):
    def test_render_lines(self):
        seen = []
        self.assertTrue(render._render_line('@hf-progress {"code":"capture","done":4,"total":420,"pct":26}', seen.append))
        self.assertTrue(render._render_line("  ██████░░░░░░░░░░░░░░░░░░░  26%  Streaming frame 4/420", seen.append))
        self.assertTrue(render._render_line("@hf-progress not json", seen.append))
        self.assertFalse(render._render_line("[ERROR] chrome crashed", seen.append))
        self.assertEqual(seen, [0.26])

    def test_whisper_progress(self):
        m = transcribe._PROGRESS.search("whisper_print_progress_callback: progress =  44%")
        self.assertEqual(m.group(1), "44")

    def test_ffmpeg_progress(self):
        seen = []
        on_line = media.ffmpeg_progress(10.0, seen.append)
        self.assertTrue(on_line("out_time_us=5000000"))
        self.assertTrue(on_line("out_time_us=N/A"))
        self.assertTrue(on_line("progress=continue"))
        self.assertFalse(on_line("Error while filtering: Invalid argument"))
        self.assertEqual(seen, [0.5])
        self.assertIsNone(media.ffmpeg_progress(0, seen.append))
        self.assertIsNone(media.ffmpeg_progress(10, None))


class StreamTests(unittest.TestCase):
    SCRIPT = ("import sys\n"
              "sys.stdout.write('progress = 10%\\r'); sys.stdout.flush()\n"
              "sys.stderr.write('progress = 60%\\n'); sys.stderr.flush()\n"
              "print('real problem here', file=sys.stderr)\n"
              "sys.exit(int(sys.argv[1]))\n")

    def on_line(self, seen):
        def handle(line):
            m = transcribe._PROGRESS.search(line)
            if m:
                seen.append(int(m.group(1)))
            return bool(m)
        return handle

    def test_lines_reach_callback_and_success(self):
        seen = []
        media.run([sys.executable, "-c", self.SCRIPT, "0"], on_line=self.on_line(seen))
        self.assertEqual(seen, [10, 60])

    def test_failure_tail_leaves_out_progress(self):
        seen = []
        with self.assertRaises(media.PipelineError) as ctx:
            media.run([sys.executable, "-c", self.SCRIPT, "3"], on_line=self.on_line(seen))
        self.assertIn("real problem here", str(ctx.exception))
        self.assertNotIn("progress =", str(ctx.exception))
        self.assertIn("exit 3", str(ctx.exception))

    def test_timeout(self):
        with self.assertRaises(media.PipelineError) as ctx:
            media.run([sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.5, on_line=lambda _l: False)
        self.assertIn("timed out", str(ctx.exception))

    def test_broken_callback_does_not_break_the_job(self):
        def boom(_line):
            raise ValueError("display bug")
        media.run([sys.executable, "-c", self.SCRIPT, "0"], on_line=boom)


if __name__ == "__main__":
    unittest.main()
