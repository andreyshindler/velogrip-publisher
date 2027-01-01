"""Voice messages: whisper turns them into text, then they work like typed text."""
import unittest
import asyncio
from unittest import mock

from tests.test_caption_fix import write_job, PLAN
from tests.test_music import OWNER, BotCase


class Voice(BotCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.ogg = self.root / "voice.ogg"
        self.ogg.write_bytes(b"OggS voice")
        self.heard = "תקצר את ההתחלה ותוסיף מעברים"
        self.seen_files = []

        def fake_stt(src, settings, language=None):
            self.seen_files.append(src.read_bytes())
            return self.heard
        self.stt = mock.patch("pipeline.transcribe.speech_to_text", side_effect=fake_stt)
        self.stt.start()

    async def asyncTearDown(self):
        self.stt.stop()
        await super().asyncTearDown()

    async def test_voice_reply_to_a_draft_re_edits_it(self):
        job = self.make_draft(700, "ריל")
        self.fake.send_voice(OWNER, self.ogg, reply_to=700)
        await self.said("🎤 שמעתי")
        await self.said("queued")
        task = self.started[0]
        self.assertEqual((task.kind, task.job_id, task.feedback), ("revise", job.id, self.heard))
        self.assertEqual(self.seen_files, [b"OggS voice"])
        self.assertFalse(list((self.jobs / "voice").glob("*")), "the recording is deleted")

    async def test_voice_answers_the_question_the_bot_asked(self):
        job = self.make_draft(701, "ריל")
        self.fake.press(OWNER, f"re:{job.id}", 701)
        await self.said("מה לשנות")
        self.fake.send_voice(OWNER, self.ogg)
        await self.said("queued")
        self.assertEqual(self.started[0].feedback, self.heard)

    async def test_voice_while_a_caption_is_expected_asks_what_it_is(self):
        from bot.state import JobState
        job = self.make_draft(704, "ריל")
        self.fake.press(OWNER, f"cap:{job.id}", 704)
        await self.said("שלח את הכיתוב החדש")
        self.fake.send_voice(OWNER, self.ogg)
        await self.said("מה זה היה?")
        self.assertNotEqual(JobState.load(self.jobs, job.id).caption, self.heard)   # nothing saved yet
        self.fake.press(OWNER, f"vc:re:{job.id}", 704)
        await self.said("queued")
        self.assertEqual((self.started[0].kind, self.started[0].feedback), ("revise", self.heard))

    async def test_a_dictated_caption_is_saved_when_chosen(self):
        from bot.state import JobState
        job = self.make_draft(705, "ריל")
        self.fake.press(OWNER, f"cap:{job.id}", 705)
        await self.said("שלח את הכיתוב החדש")
        self.fake.send_voice(OWNER, self.ogg)
        await self.said("מה זה היה?")
        self.fake.press(OWNER, f"vc:cap:{job.id}", 705)
        await self.said("הכיתוב עודכן")
        self.assertEqual(JobState.load(self.jobs, job.id).caption, self.heard)
        self.assertEqual(self.started, [])

    async def test_voice_with_open_drafts_asks_which(self):
        self.make_draft(702, "ריל קפיצות")
        self.fake.send_voice(OWNER, self.ogg)
        await self.said("זה תיקון לטיוטה")

    async def test_caption_rows_by_voice_are_counted(self):
        job = self.make_draft(703, "ריל")
        write_job(job, PLAN)
        self.fake.press(OWNER, f"subs:{job.id}", 703)
        await self.said("📝 הכתוביות של הריל")
        self.fake.send_voice(OWNER, self.ogg)                 # one spoken line for two rows
        await self.said("צריך 2 שורות, הגיעו 1")

    async def test_silence_and_failure_and_length(self):
        self.heard = ""
        self.fake.send_voice(OWNER, self.ogg)
        await self.said("לא שמעתי דיבור")
        self.stt.stop()
        with mock.patch("pipeline.transcribe.speech_to_text", side_effect=RuntimeError("model missing")):
            self.fake.send_voice(OWNER, self.ogg)
            await self.said("לא הצלחתי לתמלל")
        self.stt.start()
        self.fake.send_voice(OWNER, self.ogg, duration=600)
        await self.said("ארוכה מדי")
        self.assertEqual(self.started, [])


if __name__ == "__main__":
    unittest.main()
