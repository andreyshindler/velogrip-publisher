"""Cuts on the beat, and taking the camera shake out of a shot."""

import array
import math
import random
import shutil
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

from pipeline import beats, editor, media, music, plan as plan_mod, run as pipeline_run
from pipeline.plan import EditPlan, Segment
from pipeline.transcribe import Word

FFMPEG = shutil.which("ffmpeg") is not None


def drum(path: Path, bpm: float, first: float, seconds: float = 24.0, hits: bool = True) -> list[float]:
    """Kick, snare and hi-hat with known beat times, over noise."""
    rate, rng = 22050, random.Random(1)
    out = [rng.gauss(0, 300) for _ in range(int(seconds * rate))]
    times = []
    k = 0
    while hits and first + k * 60 / bpm < seconds - 0.3:
        t = first + k * 60 / bpm
        times.append(t)
        for i in range(int(0.1 * rate)):
            fade = math.exp(-i / (0.03 * rate))
            hit = math.sin(2 * math.pi * 60 * i / rate) * 16000 if k % 2 == 0 else rng.gauss(0, 7000)
            out[int(t * rate) + i] += hit * fade
        half = int((t + 30 / bpm) * rate)
        for i in range(half, min(half + 600, len(out))):
            out[i] += rng.gauss(0, 1800)
        k += 1
    with wave.open(str(path), "wb") as f:
        f.setnchannels(1), f.setsampwidth(2), f.setframerate(rate)
        f.writeframes(array.array("h", (int(max(-32000, min(32000, v))) for v in out)).tobytes())
    return times


@unittest.skipUnless(FFMPEG, "needs ffmpeg")
class FindBeats(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)

    def test_known_tempos(self):
        for bpm, first in ((92, 0.13), (120, 0.31), (140, 0.05)):
            times = drum(self.dir / "a.wav", bpm, first)
            found = beats.find(self.dir / "a.wav", 0, 23)
            self.assertGreater(len(found), 0.9 * len(times), bpm)
            off = [min(abs(b - t) for t in times) for b in found[1:-1]]
            self.assertLess(max(off), 0.03, bpm)

    def test_from_the_middle_and_around_the_end(self):
        """The times count from where the music starts, and the song starts over like in prepare_track."""
        times = drum(self.dir / "a.wav", 120, 0.25)            # 24 s is a whole number of beats
        found = beats.find(self.dir / "a.wav", 14.0, 20)
        wanted = [t - 14 for t in times + [t + 24 for t in times] if 0.3 < t - 14 < 19.5 and abs(t - 24) > 0.6]
        for t in wanted:
            self.assertLess(min(abs(b - t) for b in found), 0.03, t)

    def test_no_rhythm(self):
        drum(self.dir / "a.wav", 120, 0.2, hits=False)
        self.assertEqual(beats.find(self.dir / "a.wav", 0, 23), [])
        self.assertEqual(beats.find(self.dir / "a.wav", 0, 2), [])


def half_seconds(until: float = 60) -> list[float]:
    return [i / 2 for i in range(int(until * 2) + 1)]


class Snap(unittest.TestCase):
    def snap(self, segments, words=(), source=100.0, limit=60.0, **more):
        plan = EditPlan(segments=segments, **more)
        result = beats.snap(plan, half_seconds(), list(words), source_duration=source, max_seconds=limit)
        return plan, result

    def ends(self, plan):
        return [round(end, 3) for _, _, end in plan.timeline()]

    def test_every_cut_lands_on_a_beat(self):
        plan, result = self.snap([Segment(10, 12.1), Segment(20, 21.3), Segment(30, 32.2), Segment(40, 41.7)])
        self.assertEqual(result, (3, 3))
        self.assertEqual(self.ends(plan)[:3], [2.0, 3.5, 5.5])
        self.assertEqual(plan.segments[3], Segment(40, 41.7), "the end of the reel is no cut")
        again = [s for s in plan.segments]
        beats.snap(plan, half_seconds(), [], source_duration=100, max_seconds=60)
        self.assertEqual(plan.segments, again, "on the beat already: stays")

    def test_small_moves_do_not_add_up(self):
        plan, _ = self.snap([Segment(10 * i, 10 * i + 1.2) for i in range(1, 9)])
        for n, end in enumerate(self.ends(plan)[:-1], 1):
            self.assertLessEqual(abs(end - 1.2 * n), 0.25 + 1e-6)

    def test_slow_music_uses_halfway_points(self):
        plan = EditPlan(segments=[Segment(10 * i, 10 * i + 1.45) for i in range(1, 12)])
        on, cuts = beats.snap(plan, list(range(40)), [], source_duration=200, max_seconds=60)
        self.assertEqual(on, cuts)
        for n, end in enumerate(self.ends(plan)[:-1], 1):
            self.assertLessEqual(abs(end - 1.45 * n), 0.5)

    def test_speech_is_never_cut(self):
        words = [Word(10.2, 12.0, "שלום"), Word(20.1, 20.3, "יד")]
        plan, result = self.snap([Segment(10, 12.1), Segment(20, 22.3), Segment(30, 33)], words)
        self.assertEqual(plan.segments[0], Segment(10, 12.1), "a word up to the cut: nothing moves")
        self.assertEqual(plan.segments[1], Segment(20, 22.4), "the quiet end of the next shot does")
        self.assertEqual(result, (1, 2))

    def test_words_next_to_a_shot_stay_out(self):
        plan, _ = self.snap([Segment(10, 11.8), Segment(30, 33)], [Word(12.1, 12.6, "מילה")])
        self.assertEqual(plan.segments[0], Segment(9.8, 11.8), "grows at its start, away from the word")

    def test_other_shots_and_clips_are_not_shown_again(self):
        plan, _ = self.snap([Segment(10, 11.8), Segment(11.85, 13.9), Segment(40, 44)], cuts=[9.9, 14.0])
        self.assertEqual(plan.segments[0], Segment(10, 11.5), "no room to grow: shorter")
        reread = plan_mod.from_dict(plan.to_dict(), source_duration=100, max_seconds=60)
        self.assertEqual(len(reread.segments), 3, "the shots are still apart")

    def test_slow_motion_freeze_and_picture(self):
        plan, result = self.snap([Segment(10, 11.1, speed=0.5), Segment(20, 21, freeze=0.8),
                                  Segment(30, 31.8, picture=50.0), Segment(60, 63)])
        self.assertEqual(plan.segments[0], Segment(10, 11.0, speed=0.5))
        self.assertEqual(plan.segments[1], Segment(20, 21, freeze=1.0))
        self.assertEqual(plan.segments[2], Segment(30, 31.5, picture=50.0), "over another picture only shorter")
        self.assertEqual(result, (3, 3))

    def test_length_limit_and_sign_off(self):
        plan, _ = self.snap([Segment(10, 12), Segment(20, 21.9)], limit=5.75, outro=True)
        self.assertEqual(self.ends(plan), [2.0, 3.5])
        self.assertLessEqual(plan.duration, 5.75)

    def test_off_and_without_a_beat(self):
        plan = EditPlan(segments=[Segment(10, 12.1), Segment(20, 23)])
        with mock.patch.object(beats, "find", return_value=[]) as find:
            self.assertEqual(pipeline_run.cuts_on_beat(plan, Path("x"), 0, [], 60, 60), (0, 0))
            plan.beat_sync = False
            pipeline_run.cuts_on_beat(plan, Path("x"), 0, [], 60, 60)
        self.assertEqual(find.call_count, 1)
        with mock.patch.object(beats, "find", side_effect=media.PipelineError("broken file")):
            plan.beat_sync = True
            self.assertEqual(pipeline_run.cuts_on_beat(plan, Path("x"), 0, [], 60, 60), (0, 0))

    def test_plan_fields(self):
        raw = {"segments": [{"start": 0, "end": 4, "stabilize": True},
                            {"start": 5, "end": 9, "stabilize": True, "arrow": {"x": 0.5, "y": 0.5}, "freeze": 1}]}
        plan = plan_mod.from_dict(raw, source_duration=20, max_seconds=60)
        self.assertEqual([s.stabilize for s in plan.segments], [True, False], "an arrow needs the picture still")
        self.assertTrue(plan.beat_sync)
        off = plan_mod.from_dict(dict(plan.to_dict(), beat_sync=False), source_duration=20, max_seconds=60)
        self.assertFalse(off.beat_sync)
        self.assertTrue(off.segments[0].stabilize)


class ShakeNote(unittest.TestCase):
    def test_what_the_editor_reads(self):
        note = editor.shake_note([(0.0, [0.2, 1.0, 1.1, 0.3]), (4.0, [6.0, 0.7])])
        self.assertIn("1–3s shaky, 4–5s very shaky, 5–6s shaky.", note)
        self.assertEqual(editor.shake_note([(0.0, [0.2, 0.1])]), ".")
        self.assertEqual(editor.shake_note([(0.0, [])]), ".", "an older job was not measured")

    def test_shaky_shots_are_stabilized(self):
        levels = [(0.0, [0.2, 0.2, 1.5, 1.5]), (4.0, [9.0, 9.0, 1.0, 1.0])]
        items = [{"start": 0, "end": 2}, {"start": 2, "end": 4, "stabilize": "auto"}, {"start": 4, "end": 6}, {"start": 6.2, "end": 7.9},
                 {"start": 2, "end": 4, "stabilize": "off"}, {"start": 0, "end": 1.5, "picture": 6.0},
                 {"start": 0, "end": 2, "stabilize": "on"}, {"start": "x"}]
        editor.steady_shots(items, levels)
        self.assertEqual([i.get("stabilize") for i in items], [False, True, False, True, False, True, True, None])

    def test_a_revision_keeps_what_was_decided(self):
        before = EditPlan(segments=[Segment(2, 4), Segment(6, 8, stabilize=True)])
        items = [{"start": 2, "end": 3.8}, {"start": 6, "end": 8}, {"start": 9, "end": 10}]
        editor.steady_shots(items, [(0.0, [1.5] * 12)], before)
        self.assertEqual([i["stabilize"] for i in items], [False, True, True], "the last one is new")

    def test_wide_footage_shakes_more_in_the_reel(self):
        job = mock.Mock()
        job.file.return_value.exists.return_value = True
        with mock.patch.object(media, "shake_levels", return_value=[1.0]):
            tall, wide = (pipeline_run._shake(job, media.MediaInfo(10, w, h, 30, True, "h264", "yuv420p", "aac"))
                          for w, h in ((1080, 1920), (1920, 1080)))
        self.assertEqual((tall, wide), ([1.0], [3.16]))

    def test_in_the_brief(self):
        info = media.MediaInfo(10, 1080, 1920, 30, True, "h264", "yuv420p", "aac")
        clips = [{"offset": 0.0, "interval": 1, "sheet": "contact_1.jpg", "shake": [2.0], "info": info.to_dict()}]
        for more in ({"shake": [2.0]}, {"clips": clips}):
            text = editor.build_prompt(instruction="", info=info, words=[], interval=1, max_seconds=30, **more)
            self.assertIn("0–1s shaky", text)
            self.assertIn("`beat_sync`", text)


@unittest.skipUnless(FFMPEG, "needs ffmpeg")
class Steady(unittest.TestCase):
    """A picture with fine detail, filmed with a known shake."""

    @classmethod
    def setUpClass(cls):
        found = media.run(["ffmpeg", "-hide_banner", "-filters"]).stdout
        if "vidstabdetect" not in found:
            raise unittest.SkipTest("this ffmpeg has no vid.stab")
        cls.dir = Path(tempfile.mkdtemp())
        cls.addClassCleanup(shutil.rmtree, cls.dir)
        for name, size, amount in (("tall", (540, 960), 8), ("wide", (960, 540), 8), ("calm", (540, 960), 0)):
            w, h = size
            media.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i",
                       f"mandelbrot=size={w + 100}x{h + 100}:rate=30:end_scale=2:start_scale=2.01", "-t", "3", "-vf",
                       f"crop={w}:{h}:x='50+{amount}*sin(11*t)+{amount / 2}*sin(31*t)':y='50+{amount}*sin(13*t+1)'",
                       "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-pix_fmt", "yuv420p",
                       cls.dir / f"{name}.mp4"])

    def shake(self, name: str) -> float:
        media.contact_sheet(self.dir / f"{name}.mp4", self.dir / "sheet.jpg", 3, shake=self.dir / "shake.trf")
        self.assertTrue((self.dir / "sheet.jpg").stat().st_size)
        levels = media.shake_levels(self.dir / "shake.trf")
        self.assertIn(len(levels), (2, 3))
        return max(levels)

    def test_shake_is_measured_and_taken_out(self):
        self.assertLess(self.shake("calm"), editor.SHAKY)
        before = self.shake("tall")
        self.assertGreater(before, editor.SHAKY)
        seen = []
        media.cut_pieces([(self.dir / "tall.mp4", False, (540, 960))], self.dir / "out.mp4",
                         [media.Piece(0, 0.0, 2.9, stabilize=True, transition="flash"), media.Piece(0, 1.0, 1.6)], progress=seen.append)
        info = media.probe(self.dir / "out.mp4")
        self.assertEqual((info.width, info.height, round(info.duration, 1)), (1080, 1920, 3.5))
        self.assertEqual(seen, sorted(seen), "the bar only goes forward")
        media.cut_pieces([(self.dir / "tall.mp4", False, (540, 960))], self.dir / "one.mp4",
                         [media.Piece(0, 0.0, 2.9, stabilize=True)])
        self.assertLess(self.shake("one"), before / 2)

    def test_wide_picture_on_a_blurred_background(self):
        media.cut_pieces([(self.dir / "wide.mp4", False, (960, 540))], self.dir / "fit.mp4",
                         [media.Piece(0, 0.0, 2.0, "fit", stabilize=True, freeze=0.5, speed=0.5)])
        info = media.probe(self.dir / "fit.mp4")
        self.assertEqual((info.width, info.height, round(info.duration, 1)), (1080, 1920, 4.5))

    def test_a_failure_leaves_the_shot_as_filmed(self):
        real = media.run

        for step in ("vidstabdetect", "vidstabtransform"):
            def broken(cmd, **more):
                if any(step in str(c) for c in cmd):
                    raise media.PipelineError("no")
                return real(cmd, **more)
            with self.subTest(step), mock.patch.object(media, "run", broken), self.assertLogs(media.log, "WARNING"):
                out = self.dir / "failed.mp4"
                media.cut_pieces([(self.dir / "tall.mp4", False, (540, 960))], out,
                                 [media.Piece(0, 0.0, 1.0, stabilize=True)])
                self.assertAlmostEqual(media.probe(out).duration, 1.0, delta=0.05)


if __name__ == "__main__":
    unittest.main()
