"""📝 Correcting the caption text of a draft: rows out, corrected rows back, a quick re-render."""
import asyncio
import json
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path

from pipeline import config, transcribe
from pipeline import run as pipeline
from pipeline.jobs import Job
from pipeline.transcribe import Word
from tests.test_music import OWNER, BotCase

WORDS = [Word(1.0, 1.3, "אך"), Word(1.32, 1.8, "שמור"), Word(2.4, 2.7, "איזה"), Word(2.75, 3.3, "ירידה"),
         Word(6.1, 6.4, "עכשיו"), Word(6.45, 6.9, "תסתכלו"), Word(7.0, 7.6, "קדימה")]
INFO = {"duration": 10.0, "width": 1080, "height": 1920, "fps": 30.0, "has_audio": True,
        "video_codec": "h264", "pix_fmt": "yuv420p", "audio_codec": "aac"}


def write_job(job: Job, plan: dict, clips=None) -> None:
    meta = {"info": INFO, "contact_interval": 1.0}
    if clips:
        meta["clips"] = clips
    job.write_json("meta.json", meta)
    job.write_json("plan.json", plan)
    transcribe.save(WORDS, job.file("transcript.json"))


PLAN = {"segments": [{"start": 0.5, "end": 3.5}, {"start": 5.8, "end": 8.0}],
        "caption_lines": [{"start": 5.9, "end": 7.5, "text": "עכשיו תסתכלו קדימה"},
                          {"start": 0.8, "end": 3.4, "text": "אח שמור איזה ירידה"}]}


class Rows(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = config.load()
        self.job = Job.create(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_rows_in_reel_order_and_corrected(self):
        write_job(self.job, PLAN)
        self.assertEqual(pipeline.caption_rows(self.job, self.settings), ["אח שמור איזה ירידה", "עכשיו תסתכלו קדימה"])
        plan = pipeline.with_caption_rows(self.job, self.settings, ["אח סעמק איזה ירידה", "עכשיו תסתכלו קדימה"])
        texts = [c["text"] for c in plan["caption_lines"]]
        self.assertEqual(texts, ["אח סעמק איזה ירידה", "עכשיו תסתכלו קדימה"])
        self.assertEqual(plan["caption_lines"][0]["start"], 0.8)     # the times stay
        self.assertEqual(plan["segments"], PLAN["segments"])

    def test_dash_removes_a_line_and_count_must_match(self):
        write_job(self.job, PLAN)
        plan = pipeline.with_caption_rows(self.job, self.settings, ["-", "עכשיו תסתכלו קדימה"])
        self.assertEqual([c["text"] for c in plan["caption_lines"]], ["עכשיו תסתכלו קדימה"])
        with self.assertRaises(ValueError):
            pipeline.with_caption_rows(self.job, self.settings, ["רק שורה אחת"])
        plan = pipeline.with_caption_rows(self.job, self.settings, ["-", "-"])
        self.assertFalse(plan["captions"])

    def test_captions_straight_from_the_transcript_become_rows(self):
        write_job(self.job, {"segments": [{"start": 0.5, "end": 3.5}, {"start": 5.8, "end": 8.0}]})
        rows = pipeline.caption_rows(self.job, self.settings)
        self.assertEqual(" ".join(rows), "אך שמור איזה ירידה עכשיו תסתכלו קדימה")
        plan = pipeline.with_caption_rows(self.job, self.settings, [r.replace("אך שמור", "אח סעמק") for r in rows])
        self.assertIn("אח סעמק", " ".join(c["text"] for c in plan["caption_lines"]))

    def test_reordered_clips_list_rows_as_the_reel_plays(self):
        plan = dict(PLAN, segments=[{"start": 5.8, "end": 8.0}, {"start": 0.5, "end": 3.5}])
        write_job(self.job, plan, clips=[{"file": "clip_1.mp4", "offset": 0.0, "info": INFO}])
        self.assertEqual(pipeline.caption_rows(self.job, self.settings), ["עכשיו תסתכלו קדימה", "אח שמור איזה ירידה"])

    def test_no_captions(self):
        write_job(self.job, {"segments": [{"start": 0.5, "end": 3.5}], "captions": False, "caption_lines": []})
        self.assertEqual(pipeline.caption_rows(self.job, self.settings), [])


class Button(BotCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.job = self.make_draft(900, "ריל")
        write_job(self.job, PLAN)

    async def open_rows(self):
        self.fake.press(OWNER, f"subs:{self.job.id}", 900)
        await self.said("📝 הכתוביות של הריל")
        _, (_, fields, _) = await self.said("איזה ירידה")
        self.assertEqual(fields.get("parse_mode"), "HTML")
        self.assertTrue(fields["text"].startswith("<pre>"))

    async def test_corrected_rows_rerender_without_ai(self):
        await self.open_rows()
        self.fake.send_text(OWNER, "אח סעמק איזה ירידה\n\nעכשיו תסתכלו קדימה")
        await self.said("queued")
        task = self.started[0]
        self.assertEqual((task.kind, task.job_id), ("revise", self.job.id))
        self.assertEqual(task.captions, ["אח סעמק איזה ירידה", "עכשיו תסתכלו קדימה"])
        self.assertTrue(task.quick)
        self.assertEqual(task.feedback, "")

    async def test_wrong_number_of_rows_asks_again(self):
        await self.open_rows()
        self.fake.send_text(OWNER, "אח סעמק איזה ירידה עכשיו תסתכלו קדימה")
        await self.said("צריך 2 שורות, הגיעו 1")
        self.fake.send_text(OWNER, "אח סעמק איזה ירידה\nעכשיו תסתכלו קדימה")
        await self.said("queued")
        self.assertEqual(len(self.started), 1)

    async def test_draft_without_captions(self):
        write_job(self.job, {"segments": [{"start": 0.5, "end": 3.5}], "captions": False, "caption_lines": []})
        self.fake.press(OWNER, f"subs:{self.job.id}", 900)
        await self.said("אין בריל הזה כתוביות")


if __name__ == "__main__":
    unittest.main()
