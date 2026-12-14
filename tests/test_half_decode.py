"""media.half_decode_ok: skip non-reference frames only when what is left is an even >= 30 fps."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pipeline import media


def info(codec="hevc", fps=59.94, duration=30.0):
    return media.MediaInfo(duration=duration, width=2160, height=3840, fps=fps, has_audio=True,
                           video_codec=codec, pix_fmt="yuv420p", audio_codec="aac")


def frames(step, start=0.0, count=30):
    out = "".join(f"{start + i * step:.6f},\n" for i in range(count))
    return subprocess.CompletedProcess([], 0, stdout=out, stderr="")


class HalfDecode(unittest.TestCase):
    def setUp(self):
        media._HALF_DECODE.clear()
        self.dir = tempfile.TemporaryDirectory()
        self.src = Path(self.dir.name) / "clip.mov"
        self.src.write_bytes(b"x")

    def tearDown(self):
        self.dir.cleanup()

    def check(self, probed, runs):
        with mock.patch.object(media, "probe", return_value=probed), \
                mock.patch.object(media, "run", side_effect=runs) as run:
            return media.half_decode_ok(self.src), run

    def test_even_30fps_is_ok(self):
        ok, run = self.check(info(), [frames(1 / 30)] * 3)
        self.assertTrue(ok)
        self.assertEqual(run.call_count, 3)
        self.assertIn("noref", run.call_args.args[0])

    def test_uneven_runs_say_no(self):
        uneven = subprocess.CompletedProcess([], 0, stdout="".join(
            f"{t:.6f}\n" for t in [i / 30 for i in range(15)] + [0.5 + 0.05 * i for i in range(10)]), stderr="")
        ok, _ = self.check(info(), [frames(1 / 30), uneven, frames(1 / 30)])
        self.assertFalse(ok)

    def test_too_few_frames_say_no(self):
        ok, _ = self.check(info(), [frames(1 / 30, count=10)] * 3)
        self.assertFalse(ok)

    def test_not_checked_for_30fps_or_h264(self):
        for probed in (info(fps=29.97), info(codec="h264")):
            media._HALF_DECODE.clear()
            ok, run = self.check(probed, [])
            self.assertFalse(ok)
            run.assert_not_called()

    def test_answer_is_cached(self):
        self.check(info(), [frames(1 / 30)] * 3)
        ok, run = self.check(info(), [])
        self.assertTrue(ok)
        run.assert_not_called()

    def test_failure_says_no(self):
        ok, _ = self.check(info(), media.PipelineError("ffprobe failed"))
        self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()
