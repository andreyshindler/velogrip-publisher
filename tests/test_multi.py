"""Several clips → one reel: the plan in the editor's order, the cut list across files, the editor's brief,
and the bot gathering clips from an album or after "כמה סרטונים"."""

import asyncio
import json
import unittest
from pathlib import Path

from pipeline import editor, media, plan as plan_mod, run as pipeline_run
from pipeline.jobs import Job
from pipeline.media import MediaInfo
from pipeline.plan import EditPlan, Segment
from pipeline.transcribe import Word
from tests.test_music import OWNER
from tests.test_music import BotCase


def info(duration, w, h, audio=True):
    return MediaInfo(duration, w, h, 30, audio, "h264", "yuv420p", "aac" if audio else None).to_dict()


CLIPS = [{"file": "clip_0.mp4", "offset": 0.0, "interval": 1.0, "sheet": "contact_1.jpg", "info": info(10, 1080, 1920)},
         {"file": "clip_1.mp4", "offset": 10.0, "interval": 1.0, "sheet": "contact_2.jpg",
          "info": info(20, 1920, 1080, audio=False)}]


class OrderedPlan(unittest.TestCase):
    def plan(self, segments, keep_order=True):
        return plan_mod.from_dict({"segments": segments}, source_duration=30, max_seconds=60, keep_order=keep_order)

    def test_order_is_kept(self):
        p = self.plan([{"start": 20, "end": 22, "focus": 0.8}, {"start": 2, "end": 5}, {"start": 12, "end": 14}])
        self.assertEqual([(s.start, s.end, s.focus) for s in p.segments],
                         [(20, 22, 0.8), (2, 5, None), (12, 14, None)])

    def test_single_clip_still_sorted(self):
        p = self.plan([{"start": 20, "end": 22}, {"start": 2, "end": 5}], keep_order=False)
        self.assertEqual([s.start for s in p.segments], [2, 20])

    def test_overlap_keeps_the_free_part(self):
        p = self.plan([{"start": 5, "end": 10}, {"start": 8, "end": 14}, {"start": 6, "end": 9}])
        self.assertEqual([(s.start, s.end) for s in p.segments], [(5, 14)])   # 10–14 joins 5–10; 6–9 is gone

    def test_overlap_in_the_middle(self):
        p = self.plan([{"start": 4, "end": 6}, {"start": 1, "end": 12}])
        self.assertEqual([(s.start, s.end) for s in p.segments], [(4, 12)])   # 6–12 is free and follows 4–6

    def test_focus_is_clamped(self):
        p = self.plan([{"start": 1, "end": 5, "focus": 7}])
        self.assertEqual(p.segments[0].focus, 1.0)

    def test_transitions(self):
        p = self.plan([{"start": 1, "end": 4}, {"start": 4, "end": 7, "transition": "zoom"},
                       {"start": 9, "end": 12, "transition": "spin"}], keep_order=False)
        self.assertEqual([(s.start, s.transition) for s in p.segments], [(1, "cut"), (4, "zoom"), (9, "cut")])
        p = self.plan([{"start": 1, "end": 4}, {"start": 4, "end": 7, "transition": "flash"}])
        self.assertEqual(len(p.segments), 2)                  # back to back, but the flash keeps its own shot

    def test_fallback_takes_from_every_clip(self):
        words = [Word(12.0, 12.5, "יאללה"), Word(25.0, 25.4, "וואו")]
        p = plan_mod.fallback_clips([(0, 10), (10, 30)], words, 12)
        self.assertEqual(len(p.segments), 2)
        self.assertTrue(0 <= p.segments[0].start and p.segments[0].end <= 10)
        self.assertTrue(10 <= p.segments[1].start and p.segments[1].end <= 30)
        self.assertLessEqual(p.segments[1].start, 12.0)                     # where the speech is


class CutList(unittest.TestCase):
    def test_pieces_come_from_their_clip(self):
        job = Job.create(Path(self.enterContext(__import__("tempfile").TemporaryDirectory())))
        meta = {"source": None, "clips": CLIPS, "info": info(30, 1080, 1920)}
        plan = EditPlan(segments=[Segment(25, 28, 0.2), Segment(8, 13, None, "flash")], framing="fit", crop_focus=0.7)
        inputs, pieces = pipeline_run.cut_list(job, meta, plan)
        self.assertEqual([(p, a, sz) for p, a, sz in inputs],
                         [(job.file("clip_0.mp4"), True, (1080, 1920)), (job.file("clip_1.mp4"), False, (1920, 1080))])
        self.assertEqual(pieces, [
            media.Piece(1, 15.0, 18.0, "fit", 0.2),            # horizontal clip: the plan's framing, the shot's focus
            media.Piece(0, 8.0, 10.0, "crop", 0.5, "flash"),   # vertical clip fills the frame; the shot's transition
            media.Piece(1, 0.0, 3.0, "fit", 0.7),              # the rest of 8–13 is in clip 2: no second flash
        ])

    def test_single_source_unchanged(self):
        job = Job.create(Path(self.enterContext(__import__("tempfile").TemporaryDirectory())))
        meta = {"source": "source.mp4", "info": info(30, 1920, 1080)}
        plan = EditPlan(segments=[Segment(1, 4), Segment(6, 9, 0.1)], framing="crop", crop_focus=0.4)
        inputs, pieces = pipeline_run.cut_list(job, meta, plan)
        self.assertEqual(len(inputs), 1)
        self.assertEqual(pieces, [media.Piece(0, 1, 4, "crop", 0.4), media.Piece(0, 6, 9, "crop", 0.1)])


class Brief(unittest.TestCase):
    def test_clips_brief(self):
        p = editor.build_prompt(instruction="ריל 20 שניות", info=MediaInfo(30, 1080, 1920, 30, True, "h264", "yuv420p", "aac"),
                                words=[Word(1, 1.5, "יאללה")], interval=1, max_seconds=60, clips=CLIPS)
        self.assertIn("clip 2: timeline 10.0–30.0s", p)
        self.assertIn("`contact_2.jpg`", p)
        self.assertIn("listed in the order they play", p)
        self.assertNotIn("in chronological order", p)
        self.assertNotIn("contact.jpg`", p)
        self.assertIn('"focus": 0.6', p)
        self.assertIn('"transition": "zoom"', p)
        self.assertIn('"action": 24.2', p)
        self.assertIn('the time it hits', p)
        self.assertIn("never two in a row", p)
        self.assertIn("ריל 20 שניות", p)

    def test_single_brief_unchanged(self):
        p = editor.build_prompt(instruction="", info=MediaInfo(30, 1080, 1920, 30, True, "h264", "yuv420p", "aac"),
                                words=[], interval=1, max_seconds=60)
        self.assertIn("## Source clip", p)
        self.assertIn("ORDER: the owner wants", p)


class Gathering(BotCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.clip = self.root / "clip.mp4"
        self.clip.write_bytes(b"\x00\x00\x00 ftypmp42 fake video")

    def jobs_now(self):
        return sorted(p.name for p in self.jobs.iterdir()) if self.jobs.exists() else []

    async def test_album_becomes_one_reel(self):
        for i in range(3):
            self.fake.send_video(OWNER, self.clip, caption="ריל מכל הקליפים" if i == 0 else "", album="alb1")
        await asyncio.to_thread(self.fake.choose, OWNER)
        await self.said("queued")
        self.assertEqual(len(self.started), 1)
        task = self.started[0]
        self.assertEqual(len(task.sources), 3)
        self.assertTrue(all(Path(s).exists() for s in task.sources))
        self.assertEqual(len(self.jobs_now()), 1)
        state = json.loads((self.jobs / task.job_id / "state.json").read_text())
        self.assertEqual(state["instruction"], "ריל מכל הקליפים")
        await self.said("קיבלתי 3 סרטונים")

    async def test_gather_then_edit(self):
        self.fake.send_text(OWNER, "כמה סרטונים ריל של 30 שניות")
        await self.said("ריל מכמה סרטונים")
        self.fake.send_video(OWNER, self.clip)
        await self.said("📥 1 סרטונים")
        self.fake.send_video(OWNER, self.clip, caption="תתחיל מהקפיצה")
        await self.said("📥 2 סרטונים")
        self.fake.send_text(OWNER, "https://example.com/v/3.mp4")
        await self.said("📥 3 סרטונים")
        self.fake.send_text(OWNER, "סיימתי")
        await asyncio.to_thread(self.fake.choose, OWNER)
        await self.said("queued")
        task = self.started[0]
        self.assertEqual(len(task.sources), 3)
        self.assertEqual(task.sources[2], "https://example.com/v/3.mp4")
        state = json.loads((self.jobs / task.job_id / "state.json").read_text())
        self.assertEqual(state["instruction"], "ריל של 30 שניות\nתתחיל מהקפיצה")
        # gathering is over: the next video is an ordinary reel again
        mark = len(self.fake.calls)
        self.fake.send_video(OWNER, self.clip)
        await asyncio.to_thread(self.fake.choose, OWNER, "free", mark)
        await asyncio.to_thread(self.fake.wait_for, lambda m, f, _: len(self.started) == 2, 10)
        self.assertEqual(self.started[1].sources, [])

    async def test_edit_button_and_cancel(self):
        self.fake.send_text(OWNER, "/multi")
        _, (_, fields, _) = await self.said("ריל מכמה סרטונים")
        buttons = json.loads(fields["reply_markup"])["inline_keyboard"][0]
        self.fake.press(OWNER, buttons[0]["callback_data"], fields["_mid"])      # 🎬 with nothing yet
        await self.said("עוד לא שלחת סרטונים")
        self.assertEqual(self.started, [])
        self.fake.press(OWNER, buttons[1]["callback_data"], fields["_mid"])      # ✖️
        await self.said("בוטל, הסרטונים נמחקו")
        self.assertEqual(self.jobs_now(), [])

    async def test_cancel_command(self):
        self.fake.send_text(OWNER, "/multi")
        await self.said("ריל מכמה סרטונים")
        self.fake.send_video(OWNER, self.clip)
        await self.said("📥 1 סרטונים")
        self.fake.send_text(OWNER, "/cancel")
        await self.said("בוטל, הסרטונים נמחקו")
        self.assertEqual(self.jobs_now(), [])


class LooseText(BotCase):
    """Text without 🔁: a reply to a draft re-edits it; otherwise the bot asks which draft it is for."""

    async def test_reply_to_a_draft(self):
        job = self.make_draft(600)
        self.fake.send_text(OWNER, "ריל של 50 שניות עם מוזיקה", reply_to=600)
        await self.said("queued")
        task = self.started[0]
        self.assertEqual((task.kind, task.job_id, task.feedback), ("revise", job.id, "ריל של 50 שניות עם מוזיקה"))

    async def test_which_draft(self):
        first, second = self.make_draft(601, "קפיצות"), self.make_draft(602, "פניות")
        self.fake.send_text(OWNER, "ריל של 50 שניות עם מוזיקה")
        _, (_, fields, _) = await self.said("זה תיקון לטיוטה")
        buttons = [b for row in json.loads(fields["reply_markup"])["inline_keyboard"] for b in row]
        self.assertEqual(len(buttons), 2)
        pick = next(b["callback_data"] for b in buttons if "פניות" in b["text"])
        self.fake.press(OWNER, pick, fields["_mid"])
        await self.said("queued")
        task = self.started[0]
        self.assertEqual((task.job_id, task.feedback), (second.id, "ריל של 50 שניות עם מוזיקה"))

    async def test_no_drafts(self):
        self.fake.send_text(OWNER, "ריל של 50 שניות")
        await self.said("שלח סרטון, לינק לסרטון")


@unittest.skipUnless(__import__("shutil").which("ffmpeg"), "needs ffmpeg")
class RealCut(unittest.TestCase):
    """Pieces in a new order from two files (one without sound): exact length, picture and sound in step."""

    def test_reordered_pieces(self):
        import subprocess, tempfile
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=25:d=12", "-f", "lavfi",
                            "-i", "sine=f=440:d=12", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
                            str(t / "a.mp4")], check=True)
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=360x640:r=60:d=8",
                            "-c:v", "libx264", "-preset", "ultrafast", str(t / "b.mp4")], check=True)
            inputs = [(t / "a.mp4", True, (640, 360)), (t / "b.mp4", False, (360, 640))]
            pieces = [media.Piece(1, 5.0, 6.51), media.Piece(0, 8.0, 10.2, "fit"), media.Piece(0, 1.0, 2.33, "crop", 0.1),
                      media.Piece(1, 0.5, 1.7)]
            length = media.cut_pieces(inputs, t / "out.mp4", pieces)
            expected = sum(p.end - p.start for p in pieces)
            self.assertAlmostEqual(length, expected, delta=0.04)
            out = media.probe(t / "out.mp4")
            self.assertEqual((out.width, out.height, out.fps), (1080, 1920, 30.0))
            self.assertFalse((t / "out_pieces").exists())
            # the tone is heard only in the two pieces from a.mp4 (1.5 s in → 1.51 + 2.2 + 1.33 s)
            levels = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(t / "out.mp4"), "-af",
                                     "asetnsamples=n=12000:p=0,astats=metadata=1:reset=1,ametadata=print:key=lavfi.astats.Overall.RMS_level",
                                     "-f", "null", "-"], capture_output=True, text=True).stderr
            rms = [float(l.split("=")[1]) if "inf" not in l else -999.0 for l in levels.splitlines() if "RMS_level=" in l]
            per = 12000 / 48000          # each value covers 0.25 s
            loud = [i * per for i, v in enumerate(rms) if v > -40]
            self.assertTrue(loud and 1.5 <= loud[0] <= 1.76, loud[:3])
            self.assertTrue(4.8 <= loud[-1] <= 5.05, loud[-3:])


if __name__ == "__main__":
    unittest.main()
