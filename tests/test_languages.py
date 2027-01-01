"""Hebrew and Russian: every clip is captioned in the language mostly spoken in it."""

from __future__ import annotations

import dataclasses
import json
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

from pipeline import config, editor, transcribe, vocab
from pipeline.media import MediaInfo
from pipeline.transcribe import Word


def settings_for(tmp: Path, **changes):
    (tmp / "ggml-silero-v5.1.2.bin").write_bytes(b"vad")
    return dataclasses.replace(config.load(), **{"models_dir": tmp, "language": "he", "alt_language": "ru", **changes})


def fake_whisper(answers: dict[str, str]):
    """`answers`: file name → the language line whisper prints for it ("" = no speech found)."""
    def run(cmd, on_line=None, **_):
        for arg in map(str, cmd):
            name = Path(arg).name
            if name in answers:
                on_line(f"main: processing '{arg}' (160000 samples, 10.0 sec), 4 threads, lang = auto ...")
                if answers[name]:
                    on_line(f"whisper_full_with_state: auto-detected language: {answers[name]}")
    return run


class Detect(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.wavs = [self.tmp / f"{n}.wav" for n in "abcd"]

    def heard(self, answers, **changes):
        with mock.patch.object(transcribe, "run", fake_whisper(answers)):
            return transcribe.clip_languages(self.wavs[:len(answers)], settings_for(self.tmp, **changes))

    def test_each_clip_by_what_is_mostly_spoken_in_it(self):
        self.assertEqual(self.heard({"a.wav": "he (p = 0.97)", "b.wav": "ru (p = 0.99)",
                                     "c.wav": "uk (p = 0.80)", "d.wav": ""}), ["he", "ru", "ru", "he"])

    def test_an_unsure_or_other_guess_stays_hebrew(self):
        self.assertEqual(self.heard({"a.wav": "ru (p = 0.31)", "b.wav": "en (p = 0.90)"}), ["he", "he"])

    def test_turned_off_or_no_vad_model(self):
        with mock.patch.object(transcribe, "run", side_effect=AssertionError("whisper ran")):
            self.assertEqual(transcribe.clip_languages(self.wavs[:1], settings_for(self.tmp, alt_language="")), ["he"])
            settings = settings_for(self.tmp)
            settings.vad_model_path.unlink()
            self.assertEqual(transcribe.clip_languages(self.wavs[:1], settings), ["he"])
            self.assertEqual(transcribe.clip_languages([None], settings_for(self.tmp)), ["he"])

    def test_a_failed_detection_does_not_stop_the_job(self):
        with mock.patch.object(transcribe, "run", side_effect=transcribe.PipelineError("boom")):
            self.assertEqual(transcribe.clip_languages(self.wavs[:1], settings_for(self.tmp)), ["he"])


class Mixed(unittest.TestCase):
    def test_words_come_back_at_their_timeline_times(self):
        tmp = Path(tempfile.mkdtemp())
        wav = tmp / "audio.wav"
        with wave.open(str(wav), "wb") as fh:
            fh.setnchannels(1), fh.setsampwidth(2), fh.setframerate(16000)
            fh.writeframes(bytes(2 * 16000 * 12))
        lengths = {}

        def fake_transcribe(part, settings, language=None, progress=None):
            with wave.open(str(part), "rb") as fh:
                lengths[language] = fh.getnframes() / fh.getframerate()
            if language == "ru":
                return [Word(1.0, 1.4, "привет")]                    # 1 s into clip 2
            return [Word(0.5, 0.9, "שלום"), Word(6.0, 6.5, "ביי")]    # clip 1; 1 s into clip 3 (4 s + 1 s gap)

        spans = [(0.0, 4.0), (4.0, 9.0), (9.0, 12.0)]
        with mock.patch.object(transcribe, "transcribe", fake_transcribe):
            words = transcribe.transcribe_mixed(wav, spans, ["he", "ru", "he"], None)
        self.assertEqual([(w.text, w.start, w.end) for w in words],
                         [("שלום", 0.5, 0.9), ("привет", 5.0, 5.4), ("ביי", 10.0, 10.5)])
        self.assertEqual(lengths, {"he": 9.0, "ru": 6.0})            # the clips + 1 s of silence after each
        self.assertEqual(sorted(p.name for p in tmp.iterdir()), ["audio.wav"])


class Around(unittest.TestCase):
    def test_the_editor_is_told_which_clip_is_russian(self):
        self.assertEqual(editor.language_note([{"language": "he"}, {"language": "he"}]), "")
        self.assertEqual(editor.language_note(None, "he"), "")
        note = editor.language_note([{"language": "he"}, {"language": "ru"}])
        self.assertIn("clip 2: Russian", note)
        self.assertIn("never translate", note)
        self.assertIn("is in Hebrew", note)

    def test_make_plan_puts_the_languages_in_the_brief(self):
        tmp = Path(tempfile.mkdtemp())
        info = MediaInfo(duration=10.0, width=1080, height=1920, fps=30.0, has_audio=True, video_codec="h264",
                         pix_fmt="yuv420p", audio_codec="aac")
        kw = dict(job_dir=tmp, instruction="", info=info, words=[Word(1, 2, "привет")], interval=1.0,
                  max_seconds=30, language="ru")
        auto = editor.make_plan(settings=dataclasses.replace(config.load(), editor="auto"), **kw)
        self.assertTrue(auto.segments)
        with mock.patch.object(editor, "run", side_effect=RuntimeError("stop")) as ran:
            with self.assertRaises(RuntimeError):
                editor.make_plan(settings=dataclasses.replace(config.load(), editor="claude"), **kw)
        self.assertIn("- the clip: Russian", str(ran.call_args))

    def test_russian_words_stay_out_of_the_hebrew_hint(self):
        file = Path(tempfile.mkdtemp()) / "v.json"
        vocab.save({"words": ["привет", "דאבל"], "fixes": []}, file)
        hint = vocab.whisper_hint("או או", file)
        self.assertIn("דאבל", hint)
        self.assertNotIn("привет", hint)

    def test_the_bot_says_which_clips(self):
        from bot import app
        from pipeline.jobs import Job
        tmp = Path(tempfile.mkdtemp())
        job = Job.create(tmp)
        self.assertEqual(app.speech_note(job, "he"), "")
        job.write_json("meta.json", {"clips": [{"language": "he"}, {"language": "ru"}, {"language": "ru"}]})
        self.assertEqual(app.speech_note(job, "he"), "🗣️ כתוביות ברוסית בסרטון 2, 3")
        job.write_json("meta.json", {"language": "ru"})
        self.assertEqual(app.speech_note(job, "he"), "🗣️ כתוביות ברוסית")
        job.write_json("meta.json", {"language": "he"})
        self.assertEqual(app.speech_note(job, "he"), "")


if __name__ == "__main__":
    unittest.main()
