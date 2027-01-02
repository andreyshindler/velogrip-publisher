"""Cuts on the beat, and taking the camera shake out of a shot."""

import array
import importlib.util
import json
import math
import random
import shutil
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

from pipeline import actions, beats, editor, media, music, plan as plan_mod, run as pipeline_run
from pipeline.beats import Music
from pipeline.plan import EditPlan, Segment
from pipeline.transcribe import Word

FFMPEG = shutil.which("ffmpeg") is not None
MODEL = importlib.util.find_spec("onnxruntime") is not None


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
        result = beats.snap(plan, Music(half_seconds()), list(words), source_duration=source, max_seconds=limit)
        return plan, result[:2]

    def ends(self, plan):
        return [round(end, 3) for _, _, end in plan.timeline()]

    def test_every_cut_lands_on_a_beat(self):
        plan, result = self.snap([Segment(10, 12.1), Segment(20, 21.3), Segment(30, 32.2), Segment(40, 41.7)])
        self.assertEqual(result, (3, 3))
        self.assertEqual(self.ends(plan)[:3], [2.0, 3.5, 5.5])
        self.assertEqual(plan.segments[3], Segment(40, 41.7), "the end of the reel is no cut")
        again = [s for s in plan.segments]
        beats.snap(plan, Music(half_seconds()), [], source_duration=100, max_seconds=60)
        self.assertEqual(plan.segments, again, "on the beat already: stays")

    def test_small_moves_do_not_add_up(self):
        plan, _ = self.snap([Segment(10 * i, 10 * i + 1.2) for i in range(1, 9)])
        for n, end in enumerate(self.ends(plan)[:-1], 1):
            self.assertLessEqual(abs(end - 1.2 * n), 0.25 + 1e-6)

    def test_slow_music_uses_halfway_points(self):
        plan = EditPlan(segments=[Segment(10 * i, 10 * i + 1.45) for i in range(1, 12)])
        on, cuts, _ = beats.snap(plan, Music([float(t) for t in range(40)]), [], source_duration=200, max_seconds=60)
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

    def test_plan_fields(self):
        raw = {"segments": [{"start": 0, "end": 4, "stabilize": True},
                            {"start": 5, "end": 9, "stabilize": True, "arrow": {"x": 0.5, "y": 0.5}, "freeze": 1}]}
        plan = plan_mod.from_dict(raw, source_duration=20, max_seconds=60)
        self.assertEqual([s.stabilize for s in plan.segments], [True, False], "an arrow needs the picture still")
        self.assertTrue(plan.beat_sync)
        off = plan_mod.from_dict(dict(plan.to_dict(), beat_sync=False), source_duration=20, max_seconds=60)
        self.assertFalse(off.beat_sync)
        self.assertTrue(off.segments[0].stabilize)
        self.assertEqual((plan.drop_effect, plan.hand_timed, plan.fitted), ("flash", False, None))
        odd = plan_mod.from_dict(dict(raw, drop_effect="boom", hand_timed="yes", fitted=[1]), source_duration=20,
                                 max_seconds=60)
        self.assertEqual((odd.drop_effect, odd.hand_timed, odd.fitted), ("flash", False, None))


def four_four(beat: float = 0.5, until: float = 60, first: int = 0, drop: float | None = None) -> Music:
    """Beats `beat` apart; every fourth one, from number `first`, opens a bar."""
    times = [round(i * beat, 3) for i in range(int(until / beat))]
    return Music(times, times[first::4], drop)


class Bars(unittest.TestCase):
    """Shots as long as the song's bars, with the cuts on the strong beats."""

    def snap(self, lengths, music, words=(), **more):
        plan = EditPlan(segments=[Segment(10 * i, 10 * i + n) for i, n in enumerate(lengths, 1)], **more)
        return plan, beats.snap(plan, music, list(words), source_duration=300, max_seconds=60)

    def test_shots_last_a_bar_or_two(self):
        plan, result = self.snap([1.8, 2.3, 3.7, 2.2, 1.7, 2.4], four_four())
        self.assertEqual([s.length for s in plan.segments[:-1]], [2.0, 2.0, 4.0, 2.0, 2.0])
        self.assertEqual(result, (5, 5, 5))

    def test_slow_song_uses_half_bars_and_a_fast_one_two(self):
        plan, result = self.snap([1.6, 1.7, 1.4, 1.5, 2], four_four(0.75))           # a bar is 3 s
        self.assertEqual([s.length for s in plan.segments[:-1]], [1.5] * 4)
        self.assertEqual(result, (4, 4, 2))
        plan, _ = self.snap([2.6, 2.5, 2.2, 2], four_four(0.3))                      # a bar is 1.2 s
        for shot in plan.segments[:-1]:
            self.assertAlmostEqual(shot.length, 2.4, places=2)

    def test_three_four(self):
        times = [round(i * 0.5, 3) for i in range(100)]
        plan, result = self.snap([1.4, 1.6, 1.7, 2], Music(times, times[::3]))
        self.assertEqual([s.length for s in plan.segments[:-1]], [1.5] * 3)
        self.assertEqual(result, (3, 3, 3))

    def test_the_reel_keeps_about_its_length(self):
        rnd = random.Random(4)
        for _ in range(30):
            lengths = [round(rnd.uniform(1, 3.4), 2) for _ in range(13)]
            plan, (on, cuts, _) = self.snap(lengths, four_four(0.45))
            self.assertEqual(on, cuts)
            self.assertLess(abs(plan.duration - sum(lengths)), 3.0)

    def test_speech_moves_nothing(self):
        plan, result = self.snap([2.3, 2.4, 2], four_four(), [Word(10, 12.3, "מילה"), Word(20, 22.4, "עוד")])
        self.assertEqual([s.length for s in plan.segments], [Segment(10, 12.3).length, Segment(20, 22.4).length, 2])
        self.assertEqual(result[0], 0)

    def test_shots_timed_by_hand_move_only_a_little(self):
        plan, result = self.snap([2.6, 1.4, 2], four_four(), hand_timed=True)
        self.assertEqual([round(s.length, 3) for s in plan.segments], [2.5, 1.5, 2])
        self.assertEqual(result, (2, 2, 1))

    def test_a_cut_lands_on_the_drop(self):
        plan, _ = self.snap([2, 2, 2.9, 2, 2], four_four(drop=6.0))
        self.assertIn(6.0, [end for _, _, end in plan.timeline()])
        self.assertTrue(beats.mark_drop(plan, 6.0))
        self.assertEqual([s.transition for s in plan.segments], ["cut", "cut", "cut", "flash", "cut"])
        self.assertFalse(beats.mark_drop(plan, 6.0), "has its effect already")
        self.assertFalse(beats.mark_drop(plan, 5.0), "no cut there")
        plan, _ = self.snap([2, 2, 2], four_four(drop=4.0), drop_effect="zoom")
        beats.mark_drop(plan, 4.0)
        self.assertEqual(plan.segments[2].transition, "zoom")
        plan, _ = self.snap([2, 2, 2], four_four(drop=4.0), drop_effect="none")
        self.assertFalse(beats.mark_drop(plan, 4.0))

    def test_the_first_bar(self):
        music = four_four(first=1)                                   # bars at 0.5, 2.5 …
        self.assertEqual(beats.first_bar(music, 30.0), 0.5)
        self.assertEqual(beats.first_bar(music.moved(-1.0), 30.0), -0.5)
        self.assertEqual(beats.first_bar(music.moved(-1.0), 0.0), 1.5, "nothing before the top of the song")
        self.assertEqual(beats.first_bar(Music(half_seconds()), 30.0), 0.0)
        self.assertEqual((music.bar, Music().bar), (2.0, 0.0))

    def test_bars_out_of_unsure_answers(self):
        sure = [0.9, 0.1, 0.0, 0.2] * 4 + [0.1, 0.1, 0.9, 0.0] * 5    # the song skips two beats after 16
        found = beats._bars([(float(i), v) for i, v in enumerate(sure)])
        self.assertEqual(found[:4] + found[-4:], [0, 4, 8, 12, 22, 26, 30, 34])
        self.assertEqual(beats._bars([(float(i), 0.3) for i in range(40)]), [], "nothing stands out")
        self.assertEqual(beats._bars([(float(i), 0.9 * (i % 3 == 1)) for i in range(30)])[:3], [1, 4, 7])

    def test_steady(self):
        even = [[i * 0.5, 0.5] for i in range(20)]
        self.assertEqual(len(beats._steady(even[:7] + even[8:])), 20, "a missed beat is filled in")
        self.assertEqual(beats._steady([[i * i * 0.1, 0.5] for i in range(20)]), [])
        self.assertEqual(beats._steady(even[:5]), [])

    def test_drop(self):
        bars = [2.0 * i for i in range(12)]
        quiet, loud = [-24.0, -40.0], [-16.0, -18.0]
        self.assertEqual(beats._drop(bars, [quiet] * 120 + [loud] * 120, 2.5, 20), 12.0)
        self.assertIsNone(beats._drop(bars, [quiet] * 120 + [loud] * 120, 13, 20), "outside the reel")
        self.assertIsNone(beats._drop(bars, [loud] * 240, 2.5, 20))
        self.assertIsNone(beats._drop(bars, [quiet] * 120 + [loud] * 8 + [quiet] * 112, 2.5, 20), "one hit")


class Action(unittest.TestCase):
    """The moment of action inside a shot falls on a strong beat."""

    def snap(self, segments, music=None, words=(), source=300.0, limit=60.0, **more):
        plan, music = EditPlan(segments=segments, **more), music or four_four()
        result = beats.snap(plan, music, list(words), source_duration=source, max_seconds=limit)
        return plan, result, beats.actions_on(plan, music)

    def hits(self, plan):
        return [round(start + s.hit, 2) for s, start, _ in plan.timeline() if s.hit is not None]

    def test_the_picture_moves_under_the_music(self):
        plan, result, on = self.snap([Segment(10, 12), Segment(20, 24, action=21.5), Segment(30, 32), Segment(40, 42)])
        self.assertEqual((result, on, self.hits(plan)), ((3, 3, 3), (1, 1), [4.0]))
        self.assertEqual((plan.segments[1].start, plan.segments[1].end), (19.5, 23.5))

    def test_a_short_shot_gets_a_bar_more(self):
        shots = [Segment(10 * i, 10 * i + 2) for i in range(1, 9)]
        shots[2].action = 31.2
        plan, result, on = self.snap(shots)
        self.assertEqual((result[2], on), (7, (1, 1)))
        self.assertEqual([round(s.length, 1) for s in plan.segments], [2, 2, 4, 2, 2, 2, 2, 2])

    def test_only_a_few_shots_get_longer(self):
        plan, _, on = self.snap([Segment(10 * i, 10 * i + 2, action=10 * i + 1.2) for i in range(1, 9)])
        self.assertLessEqual(plan.duration, 16 * 1.15 + 0.1)
        self.assertEqual(on[0], 8, "the others hit the middle of their bar")

    def test_the_last_shot_keeps_its_length(self):
        plan, _, on = self.snap([Segment(10, 12), Segment(20, 24, action=21.7)])
        self.assertEqual((on, plan.segments[1].length, self.hits(plan)), ((1, 1), 4.0, [4.0]))
        plan, _, on = self.snap([Segment(10, 12), Segment(20, 24, action=22.3)], source=24.1)
        self.assertEqual((on, plan.segments[1].length), ((1, 1), 3.75), "or ends a little earlier, at the clip's end")

    def test_a_moment_just_outside_its_shot(self):
        plan, _, on = self.snap([Segment(10, 12), Segment(20, 24, action=24.6), Segment(30, 32), Segment(40, 42)])
        self.assertEqual((on, self.hits(plan), plan.segments[1].start), ((1, 1), [4.0], 22.6))
        plan, _, on = self.snap([Segment(10, 12), Segment(20, 24, action=24.6), Segment(30, 32)], hand_timed=True)
        self.assertEqual((on, plan.segments[1].start), ((0, 0), 20), "the owner left it out")

    def test_slow_motion(self):
        plan, _, on = self.snap([Segment(10, 12), Segment(20, 22, speed=0.5, action=20.8), Segment(30, 32),
                                 Segment(40, 42)])
        self.assertEqual((on, self.hits(plan), plan.segments[1].reel_length), ((1, 1), [4.0], 4.0))
        self.assertEqual(plan.segments[1].start, 19.8)

    def test_speech_is_not_moved_but_the_pictures_over_it_are(self):
        talk = [Word(20.5, 23.0, "מילה")]
        plan, _, on = self.snap([Segment(10, 12), Segment(20, 24, action=21.5), Segment(30, 32)], words=talk)
        self.assertEqual((plan.segments[1].start, on), (20, (1, 0)), "on a beat by chance only")
        plan, _, on = self.snap([Segment(10, 12), Segment(20, 24, picture=50, action=51.4), Segment(30, 32)], words=talk)
        self.assertEqual((plan.segments[1].start, plan.segments[1].picture, on), (20, 49.4, (1, 1)))

    def test_stays_in_its_clip_and_out_of_other_shots(self):
        shots = [Segment(20.3, 24.3, action=21.8), Segment(24.5, 26.5), Segment(40, 42)]
        plan, _, _ = self.snap(shots, cuts=[20.0, 30.0])
        self.assertGreaterEqual(plan.segments[0].start, 20.0)
        self.assertLess(plan.segments[0].end, plan.segments[1].start)

    def test_shots_the_owner_timed_move_half_a_second_at_most(self):
        plan, _, on = self.snap([Segment(10, 12), Segment(20, 24, action=21.2), Segment(30, 32)], hand_timed=True)
        self.assertEqual((plan.segments[1].length, on[0]), (4, 1))
        self.assertLessEqual(abs(plan.segments[1].start - 20), 0.5)

    def test_random_plans(self):
        rnd = random.Random(3)
        for _ in range(300):
            at, shots, words = 0.0, [], []
            for _ in range(rnd.randint(2, 12)):
                at += rnd.uniform(0.1, 3)
                long = rnd.uniform(0.8, 5)
                shot = Segment(round(at, 3), round(at + long, 3), speed=rnd.choice([1, 1, 1, 0.5]))
                kind = rnd.random()
                if kind < 0.5:
                    shot.action = round(at + rnd.uniform(0, long), 3)
                elif kind < 0.7 and shot.speed == 1:
                    words.append(Word(at + 0.1, at + long - 0.1, "מילה"))
                shots.append(shot)
                at += long
            tune = four_four(rnd.uniform(0.3, 0.9), first=rnd.randint(0, 3))
            limit = sum(s.reel_length for s in shots) + 3
            plan, _, on = self.snap(shots, tune, words, source=at + 1, limit=limit)
            done = plan.segments
            self.assertLessEqual(plan.duration, limit + 0.01)
            self.assertTrue(0 <= done[0].start and done[-1].end <= at + 1)
            self.assertTrue(all(a.end + 0.05 < b.start for a, b in zip(done, done[1:])))
            for w in words:
                self.assertTrue(any(s.start <= w.start and w.end <= s.end for s in done))

    def test_reading_a_plan(self):
        raw = {"segments": [{"start": 0, "end": 4, "action": 2.5}, {"start": 5, "end": 8, "action": "soon"},
                            {"start": 9, "end": 12, "action": 99}, {"start": 13, "end": 16, "action": 20}]}
        plan = plan_mod.from_dict(raw, source_duration=30, max_seconds=60)
        self.assertEqual([s.action for s in plan.segments], [2.5, None, None, 20])
        self.assertEqual([s.hit for s in plan.segments], [2.5, None, None, None], "20 is not in the shot")
        joined = plan_mod.from_dict({"segments": [{"start": 0, "end": 2}, {"start": 2, "end": 4, "action": 3}]},
                                    source_duration=30, max_seconds=60)
        self.assertEqual([(s.start, s.end, s.hit) for s in joined.segments], [(0, 4, 3)])


class Looking(unittest.TestCase):
    """actions.find: the exact moment from a strip of frames."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.settings = mock.Mock(editor="claude")
        self.strip = mock.patch.object(media, "strip").start()
        self.ask = mock.patch.object(editor, "ask_claude").start()
        self.addCleanup(mock.patch.stopall)
        self.clips = [(0.0, 10.0, "a.mp4"), (10.0, 8.0, "b.mp4")]

    def find(self, *times):
        return actions.find(self.dir, self.settings, self.clips, list(times))

    def test_once_for_every_moment(self):
        self.ask.return_value = ({"moments": [{"strip": 1, "frame": 6}, {"strip": 2, "frame": None}]}, {})
        self.assertEqual(self.find(3.0, 17.8), [2.5, None])
        self.assertEqual([c.args[0].name for c in self.strip.call_args_list], ["a.mp4", "b.mp4"])
        self.assertEqual(self.strip.call_args_list[1].args[2], 6.0, "the strip stays inside the clip")
        self.assertEqual(self.find(3.0, 17.8, 2.5), [2.5, None, 2.5])
        self.assertEqual(self.ask.call_count, 1, "asked once; the exact time is known too")

    def test_nonsense_and_failures_are_no_moments(self):
        self.ask.return_value = ({"moments": [{"strip": 1, "frame": 400}, {"strip": 9, "frame": 1}, 5]}, {})
        self.assertEqual(self.find(3.0), [None])
        self.ask.side_effect = media.PipelineError("no tokens left")
        with self.assertLogs("pipeline.actions", "WARNING"):
            self.assertEqual(self.find(6.0), [None])
        self.assertEqual(len(json.loads((self.dir / "actions.json").read_text())), 1, "a failure is tried again")
        self.settings.editor = "auto"
        self.ask.reset_mock()
        self.assertEqual((self.find(8.0), self.ask.call_count), ([None], 0))

    def test_no_memory_waits_like_every_step(self):
        self.ask.side_effect = media.MemoryShort("full")
        with self.assertRaises(media.MemoryShort):
            self.find(3.0)


@unittest.skipUnless(FFMPEG, "ffmpeg is missing")
class SampledPictures(unittest.TestCase):
    def test_a_picture_shows_its_own_time(self):
        """A grey level that grows with time: what is seen at every time written on the editor's grid."""
        for interval in (1.0, 2.5, 1 / 12):
            raw = subprocess.run(
                ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=16x16:r=30:d=8,format=gray,"
                 "geq=lum='T*30'", "-vf", media.sampled(interval), "-pix_fmt", "gray", "-f", "rawvideo", "-"],
                capture_output=True, check=True).stdout
            seen = [raw[i * 256] / 30 for i in range(len(raw) // 256)]
            wanted = [n * interval for n in range(1 + int(7.9 / interval))]
            self.assertIn(len(seen) - len(wanted), (0, 1, 2))
            for t, time in zip(seen, wanted):
                self.assertAlmostEqual(t, time, delta=0.07)


class OnTheSong(unittest.TestCase):
    """run.cuts_on_beat: the start of the music, and shots that were fitted before."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.track = self.dir / "a.mp3"
        self.track.write_bytes(b"x" * 10)
        self.heard = mock.patch.object(beats, "hear", return_value=four_four(first=1, drop=6.5)).start()
        mock.patch.object(music, "track_seconds", return_value=100.0).start()
        self.addCleanup(mock.patch.stopall)

    def fit(self, plan, asked=20.0):
        return pipeline_run.cuts_on_beat(plan, self.track, asked, [], 100, 60)

    def plan(self, **more):
        return EditPlan(segments=[Segment(10, 12.1), Segment(20, 21.8), Segment(30, 32.2), Segment(40, 42)], **more)

    def test_the_music_starts_on_a_strong_beat(self):
        plan = self.plan()
        synced = self.fit(plan)
        self.assertEqual(synced, pipeline_run.Synced(20.5, 3, 3, 3, 6.0))
        self.assertEqual([s.length for s in plan.segments[:3]], [2.0, 2.0, 2.0])

    def test_the_action_is_looked_for_once(self):
        plan = EditPlan(segments=[Segment(10, 12), Segment(20, 24, action=21), Segment(30, 32)])
        locate = mock.Mock(return_value=[21.5])
        fit = lambda p: pipeline_run.cuts_on_beat(p, self.track, 20.0, [], 100, 60, locate)
        synced = fit(plan)
        self.assertEqual((synced.hits, synced.hits_strong, plan.segments[1].action), (1, 1, 21.5))
        again = plan_mod.from_dict(plan.to_dict(), source_duration=100, max_seconds=60)
        self.assertEqual(fit(again), synced)
        locate.assert_called_once_with([21])
        plan = EditPlan(segments=[Segment(10, 12), Segment(20, 24, action=21), Segment(30, 32)])
        locate.return_value = [None]
        self.assertEqual((fit(plan).hits, plan.segments[1].action), (0, None), "not found: left out")

    def test_approved_shots_stay(self):
        plan = self.plan()
        first = self.fit(plan)
        again = plan_mod.from_dict(plan.to_dict(), source_duration=100, max_seconds=60)
        self.assertEqual(self.fit(again), first)
        self.assertEqual(again.segments, plan.segments)
        self.assertEqual(self.heard.call_count, 1, "the song was heard already")
        self.fit(again, asked=40.0)
        self.assertEqual(self.heard.call_count, 2, "another part of the song")
        again.segments.pop(0)
        self.fit(again, asked=40.0)
        self.assertEqual(self.heard.call_count, 3, "other shots")
        self.track.write_bytes(b"another song")
        self.fit(again, asked=40.0)
        self.assertEqual(self.heard.call_count, 4, "another song")
        again.fitted["result"] = {"odd": 1}
        self.fit(again, asked=40.0)
        self.assertEqual(self.heard.call_count, 5, "a plan that cannot be read is heard afresh")

    def test_off_and_without_a_beat(self):
        plan = self.plan(beat_sync=False)
        self.assertEqual(self.fit(plan), pipeline_run.Synced(20.0))
        self.assertEqual(self.heard.call_count, 0)
        plan.beat_sync = True
        self.heard.return_value = Music()
        self.assertEqual(self.fit(plan), pipeline_run.Synced(20.0))
        self.heard.side_effect = media.PipelineError("broken file")
        self.assertEqual(self.fit(plan), pipeline_run.Synced(20.0))
        self.assertEqual(pipeline_run.song_bar(self.track, 0), 0.0)
        self.assertEqual(plan.segments, self.plan().segments)
        self.assertIsNone(plan.fitted)

    @unittest.skipUnless(importlib.util.find_spec("telegram"), "needs python-telegram-bot")
    def test_what_the_owner_is_told(self):
        from types import SimpleNamespace
        from bot import app
        state = SimpleNamespace(revisions=0, caption="טקסט")
        result = {"duration": 20, "music": "שיר", "on_beat": (9, 10), "strong": 7, "drop": 9.99}
        text = app.draft_text(state, result)
        self.assertIn("🥁 9 מתוך 10 חיתוכים על הקצב, 7 מהם על הפעימה החזקה\n⚡ אפקט ברגע שהשיר נופל (0:10)", text)
        text = app.draft_text(state, dict(result, strong=0, drop=None))
        self.assertIn("חיתוכים על הקצב\n", text + "\n")
        self.assertNotIn("⚡", text)

    def test_what_the_editor_is_told(self):
        self.assertIn("about 1.8 s long (3.5 s", editor.music_rule(True, [], 1.76))
        self.assertIn("about 1.5 s long (3.0 s", editor.music_rule(True, [], 3.0))
        self.assertIn("about 2.0 s long (4.0 s", editor.music_rule(True, [], 1.0))
        self.assertNotIn("bars", editor.music_rule(True, []))


@unittest.skipUnless(FFMPEG and MODEL, "needs ffmpeg and onnxruntime")
class HearBars(unittest.TestCase):
    """The real model, on a drum loop whose bars and drop are known."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)

    def test_bars_and_drop(self):
        import numpy as np
        rate, beat, rng = 22050, 0.5, np.random.default_rng(1)
        t = np.arange(int(beat * rate)) / rate
        out = np.zeros(40 * rate)
        for k in range(78):
            notes = ((0, 3, 7), (-4, 0, 3), (3, 7, 10), (-2, 2, 5))[k // 4 % 4]
            sound = sum(1500 * np.sin(2 * np.pi * 220 * 2 ** (n / 12) * t) for n in notes) * np.exp(-3 * t)
            if k >= 32 and k % 4 == 0:                                # the bass and drums come in at 16.3 s
                sound += 14000 * np.sin(2 * np.pi * 55 * t) * np.exp(-8 * t)
            elif k >= 32 and k % 2:
                sound += rng.normal(0, 7000, len(t)) * np.exp(-25 * t)
            at = int((0.3 + k * beat) * rate)
            out[at:at + len(t)] += sound
        with wave.open(str(self.dir / "a.wav"), "wb") as f:
            f.setnchannels(1), f.setsampwidth(2), f.setframerate(rate)
            f.writeframes(np.clip(out, -32000, 32000).astype("<i2").tobytes())
        heard = beats.hear(self.dir / "a.wav", 6.0, 24)
        self.assertAlmostEqual(heard.bar, 2.0, delta=0.05)
        for bar in heard.bars[1:-1]:
            self.assertLess(abs((bar + 6.0 - 0.3) / 2 - round((bar + 6.0 - 0.3) / 2)) * 2, 0.05, bar)
        self.assertAlmostEqual(heard.drop, 10.3, delta=0.05)

    def test_noise_has_no_beat(self):
        drum(self.dir / "a.wav", 120, 0.2, hits=False)
        self.assertEqual(beats.hear(self.dir / "a.wav", 0, 20), Music())

    def test_without_the_model(self):
        drum(self.dir / "a.wav", 120, 0.31)
        with mock.patch.object(beats, "_listen", side_effect=media.MemoryShort("no memory")):
            heard = beats.hear(self.dir / "a.wav", 0, 20)
        self.assertEqual((len(heard.beats) > 35, heard.bars, heard.drop), (True, [], None))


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
