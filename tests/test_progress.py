"""Progress: parsing what the tools print, streaming command output, and the bot's progress message."""
import sys
import unittest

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
        self.assertRegex(lines[1], r"^[▰▱]{10} \d+%$")       # overall bar
        self.assertIn("6 מתוך 6", lines[2])
        self.assertIn("2:15", lines[2])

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
        self.assertEqual(bp.bar(0), "▱" * 10)
        self.assertEqual(bp.bar(1), "▰" * 10)
        self.assertEqual(bp.bar(0.46), "▰" * 5 + "▱" * 5)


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
