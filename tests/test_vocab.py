"""The owner's corrections teach the transcription and the editor."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pipeline import vocab
from tests.test_caption_fix import PLAN, write_job
from tests.test_music import OWNER, BotCase


class Learning(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.file = Path(self.tmp.name) / "run" / "vocabulary.json"
        self.env = mock.patch.dict(os.environ, {"VOCAB_FILE": str(self.file)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_a_fixed_line_is_remembered(self):
        added = vocab.learn(["זה הרבה סיבובים", "עכשיו תסתכלו קדימה"], ["זה דגש על סיבובים", "עכשיו תסתכלו קדימה"])
        self.assertEqual(added, [])                      # "דגש" is a coaching word already, "על" too short
        data = vocab.load()
        self.assertEqual(data["fixes"], [["זה הרבה סיבובים", "זה דגש על סיבובים"]])
        vocab.learn(["אך שמור"], ["אח סעמק"])
        self.assertIn("סעמק", vocab.load()["words"])
        self.assertEqual(vocab.load()["fixes"][0], ["אך שמור", "אח סעמק"])   # newest first

    def test_removed_and_same_lines_teach_nothing(self):
        vocab.learn(["משהו", "אותו דבר"], ["-", "אותו דבר"])
        self.assertEqual(vocab.load(), {"words": [], "fixes": []})

    def test_whisper_hint_has_slang_coaching_and_learned_words(self):
        vocab.add(["פדלים", "קורנרינג"])
        hint = vocab.whisper_hint("או או, איי איי איי, וואו.")
        self.assertTrue(hint.startswith("או או, איי איי איי, וואו, דגש"))
        self.assertIn("קורנרינג", hint)
        self.assertTrue(hint.endswith("."))
        self.assertEqual(vocab.whisper_hint(""), "")     # hint switched off stays off
        self.assertLess(len(hint), 400)

    def test_lists_stay_short(self):
        vocab.add([f"מילה{i}" for i in range(100)])
        self.assertLessEqual(len(vocab.load()["words"]), vocab.MAX_WORDS * 3)
        hint = vocab.whisper_hint("וואו.")
        self.assertEqual(hint.count(","), len(vocab.COACHING) + vocab.MAX_WORDS)

    def test_editor_note(self):
        self.assertEqual(vocab.editor_note(), "")
        vocab.learn(["זה הרבה סיבובים"], ["זה דגש על סיבובים"])
        note = vocab.editor_note()
        self.assertIn('"זה הרבה סיבובים" → "זה דגש על סיבובים"', note)

    def test_remove_and_broken_file(self):
        vocab.add(["פדלים"])
        self.assertTrue(vocab.remove("פדלים"))
        self.assertFalse(vocab.remove("פדלים"))
        self.file.write_text("{oops")
        self.assertEqual(vocab.load(), {"words": [], "fixes": []})

    def test_editor_prompt_gets_the_note(self):
        from pipeline import config, editor
        from pipeline.media import MediaInfo
        from pipeline.transcribe import Word
        vocab.learn(["זה הרבה סיבובים"], ["זה דגש על סיבובים"])
        seen = {}

        def fake_claude(prompt, *a, **kw):
            seen["prompt"] = prompt
            raise editor.PlanError("stop here")
        info = MediaInfo(duration=10, width=1080, height=1920, fps=30, has_audio=True, video_codec="h264",
                         pix_fmt="yuv420p", audio_codec="aac")
        settings = config.load()
        settings = settings.__class__(**{**settings.__dict__, "editor": "claude"})
        with mock.patch.object(editor, "ask_claude", side_effect=fake_claude):
            try:
                editor.make_plan(job_dir=Path(self.tmp.name), settings=settings, instruction="", info=info,
                                 words=[Word(1, 2, "זה")], interval=1.0, max_seconds=30)
            except Exception:
                pass
        self.assertIn("The owner's corrections", seen.get("prompt", ""))
        self.assertIn("זה דגש על סיבובים", (Path(self.tmp.name) / "editor_prompt.md").read_text())


class Bot(BotCase):
    async def test_caption_fix_teaches_and_vocab_command(self):
        job = self.make_draft(910, "ריל")
        write_job(job, PLAN)
        self.fake.press(OWNER, f"subs:{job.id}", 910)
        await self.said("📝 הכתוביות של הריל")
        self.fake.send_text(OWNER, "אח סעמק איזה ירידה\nעכשיו תסתכלו קדימה")
        await self.said("למדתי: סעמק")
        await self.said("queued")
        self.fake.send_text(OWNER, "/vocab פדלים, קורנרינג")
        await self.said("נוסף למילון: פדלים, קורנרינג")
        self.fake.send_text(OWNER, "/vocab")
        _, (_, fields, _) = await self.said("מילים שהתמלול מכיר")
        self.assertIn("קורנרינג", fields["text"])
        self.assertIn("אח שמור איזה ירידה ← אח סעמק איזה ירידה", fields["text"])
        self.fake.send_text(OWNER, "/vocab מחק פדלים")
        await self.said("הוסר מהמילון: פדלים")
        self.assertTrue((self.root / "run" / "vocabulary.json").exists())


if __name__ == "__main__":
    unittest.main()
