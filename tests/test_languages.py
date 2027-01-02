"""Hebrew, Russian and English: every clip is captioned in the language mostly spoken in it."""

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
    (tmp / "ggml-base.bin").write_bytes(b"model")
    return dataclasses.replace(config.load(), **{"models_dir": tmp, "language": "he", "alt_language": "ru,en",
                                                 "detect_model_path": tmp / "ggml-base.bin", **changes})


def write_wav(path: Path, seconds: float):
    with wave.open(str(path), "wb") as fh:
        fh.setnchannels(1), fh.setsampwidth(2), fh.setframerate(16000)
        fh.writeframes(bytes(2 * round(16000 * seconds)))


def fake_whisper(speech: dict[str, list[tuple[float, float]]], answers: dict[str, str], seen: dict | None = None):
    """The first run (--vad) prints each recording's speech segments, the second a language per sentence."""
    def run(cmd, on_line=None, **_):
        for arg in map(str, cmd):
            name = Path(arg).name
            if not name.endswith(".wav"):
                continue
            on_line(f"main: processing '{arg}' (160000 samples, 10.0 sec), 2 threads, lang = auto ...")
            if "--vad" in cmd:
                for n, (a, b) in enumerate(speech.get(name, [])):
                    on_line(f"whisper_vad_segments_from_probs: VAD segment {n}: start = {a:.2f}, end = {b:.2f} (x)")
            else:
                if seen is not None:
                    with wave.open(arg, "rb") as fh:
                        seen[name] = round(fh.getnframes() / 16000, 2)
                if answers.get(name):
                    on_line(f"whisper_full_with_state: auto-detected language: {answers[name]}")
    return run


class Detect(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.wavs = [self.tmp / "a.wav", None, self.tmp / "b.wav"]
        for wav in filter(None, self.wavs):
            write_wav(wav, 20)

    def heard(self, speech, answers, seen=None, **changes):
        with mock.patch.object(transcribe, "run", fake_whisper(speech, answers, seen)):
            return transcribe.sentence_languages(self.wavs, settings_for(self.tmp, **changes))

    def test_every_sentence_gets_its_own_language(self):
        seen: dict = {}
        said = self.heard({"a.wav": [(1, 3), (5, 8), (10, 11)], "b.wav": [(2, 4), (6, 6.4), (7, 9)]},
                          {"a_s0.wav": "he (p = 0.97)", "a_s1.wav": "ru (p = 0.99)", "a_s2.wav": "ru (p = 0.32)",
                           "b_s0.wav": "uk (p = 0.80)", "b_s2.wav": "ja (p = 0.90)"}, seen)
        self.assertEqual(said, [[(1, 3, "he"), (5, 8, "ru"), (10, 11, "he")], [],
                                [(2, 4, "ru"), (6, 6.4, "he"), (7, 9, "he")]])    # the short one: like its neighbour
        self.assertEqual(seen["a_s0.wav"], 2.15)                                 # the sentence, a little padded
        self.assertNotIn("b_s1.wav", seen)                                       # too short to ask
        self.assertEqual(sorted(p.name for p in self.tmp.glob("*.wav")), ["a.wav", "b.wav"])

    def test_an_english_clip(self):
        """Nearly all of it surely English: what the detector was not sure of is English too."""
        said = self.heard({"a.wav": [(0, 5), (5.3, 5.7), (6, 6.8), (9, 10.5), (12.5, 19)]},
                          {"a_s0.wav": "en (p = 0.99)", "a_s2.wav": "en (p = 0.95)", "a_s3.wav": "cy (p = 0.31)",
                           "a_s4.wav": "en (p = 0.97)"})
        self.assertEqual({lang for *_, lang in said[0]}, {"en"})
        self.assertEqual(len(said[0]), 5)

    def test_english_must_be_sure_in_a_hebrew_clip(self):
        answers = {"a_s0.wav": "he (p = 0.9)", "a_s1.wav": "en (p = 0.95)", "a_s2.wav": "en (p = 0.7)",
                   "a_s3.wav": "en (p = 0.93)", "b_s0.wav": "en (p = 0.6)"}
        speech = {"a.wav": [(0, 4), (4.5, 5.3), (6, 8), (10, 13)], "b.wav": [(1, 4)]}
        said = self.heard(speech, answers)
        # 0.8 s and "70 % sure" stay Hebrew; a clear sentence in English is English; noise alone is not
        self.assertEqual([lang for *_, lang in said[0]], ["he", "he", "he", "en"])
        self.assertEqual(said[2], [(1, 4, "he")])
        self.assertEqual([lang for *_, lang in self.heard(speech, answers, alt_language="ru")[0]], ["he"] * 4)

    def test_turned_off_or_a_model_missing(self):
        with mock.patch.object(transcribe, "run", side_effect=AssertionError("whisper ran")):
            nothing = [[], [], []]
            self.assertEqual(transcribe.sentence_languages(self.wavs, settings_for(self.tmp, alt_language="")), nothing)
            for missing in ("vad_model_path", "detect_model_path"):
                settings = settings_for(self.tmp)
                getattr(settings, missing).unlink()
                self.assertEqual(transcribe.sentence_languages(self.wavs, settings), nothing)

    def test_a_failed_detection_does_not_stop_the_job(self):
        with mock.patch.object(transcribe, "run", side_effect=transcribe.PipelineError("boom")):
            self.assertEqual(transcribe.sentence_languages(self.wavs, settings_for(self.tmp)), [[], [], []])


class Spans(unittest.TestCase):
    def test_the_clip_keeps_its_main_language_around_the_other_sentences(self):
        said = [(1.0, 3.0, "he"), (3.4, 5.0, "ru"), (5.4, 7.0, "ru"), (9.0, 14.0, "he")]
        self.assertEqual(transcribe.base_language(said, "he"), "he")
        spans = transcribe.language_spans(20.0, said, "he")
        self.assertEqual([(round(a, 2), round(b, 2), c) for a, b, c in spans],
                         [(0.0, 3.25, "he"), (3.25, 7.15, "ru"), (7.15, 20.0, "he")])

    def test_no_speech_or_one_language_is_one_stretch(self):
        self.assertEqual(transcribe.base_language([], "he"), "he")
        self.assertEqual(transcribe.language_spans(8.0, [], "he"), [(0.0, 8.0, "he")])
        said = [(0.0, 2.0, "ru"), (3.0, 8.0, "ru")]
        self.assertEqual(transcribe.base_language(said, "he"), "ru")
        self.assertEqual(transcribe.language_spans(8.0, said, "ru"), [(0.0, 8.0, "ru")])

    def test_a_caption_line_holds_one_language(self):
        words = [Word(0.0, 0.3, "יאללה"), Word(0.35, 0.6, "Дед"), Word(0.65, 0.9, "Мороз"), Word(0.95, 1.2, "בא")]
        self.assertEqual([[w.text for w in line] for line in transcribe.to_lines(words)],
                         [["יאללה"], ["Дед", "Мороз"], ["בא"]])

    def test_one_language_is_transcribed_whole(self):
        with mock.patch.object(transcribe, "transcribe", return_value=[]) as whole:
            transcribe.transcribe_spans(Path("a.wav"), [(0, 4, "ru"), (4, 9, "ru")], None)
        self.assertEqual(whole.call_args.args[2], "ru")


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


class Skipped(unittest.TestCase):
    def test_which_sentences_have_no_words(self):
        said = [(0.9, 7.9, "he"), (8.7, 10.4, "he"), (12.6, 14.1, "he"), (17.5, 24.0, "en"), (30.0, 30.8, "he")]
        words = [Word(17.5 + i * .5, 17.9 + i * .5, "x") for i in range(12)]
        self.assertEqual(transcribe.skipped(words, said), [(0.9, 14.1, "he")])    # the last one is too short to tell

    def test_they_are_transcribed_again_alone(self):
        wav = Path(tempfile.mkdtemp()) / "audio.wav"
        write_wav(wav, 20)
        said = [(2.0, 6.0, "he"), (8.0, 12.0, "en"), (15.0, 19.0, "he")]
        before = [Word(2.5, 2.9, "שריד")] + [Word(8 + i * .5, 8.4 + i * .5, "ok") for i in range(8)]
        asked = []

        def fake(part, settings, language=None, progress=None):
            asked.append(language)
            return [Word(0.15 + i, 0.5 + i, f"מילה{i}") for i in range(3)] if len(asked) == 1 else []
        with mock.patch.object(transcribe, "transcribe", fake):
            words = transcribe.fill_skipped(wav, before, said, None)
        self.assertEqual(asked, ["he", "he"])
        self.assertEqual([(w.text, w.start) for w in words[:3]], [("מילה0", 2.0), ("מילה1", 3.0), ("מילה2", 4.0)])
        self.assertEqual(len(words), 11, "nothing came of the last stretch, and the English stays")
        self.assertEqual([p.name for p in wav.parent.iterdir()], ["audio.wav"])


class Again(unittest.TestCase):
    """A job transcribed by an older version is transcribed again on a re-edit."""

    def job(self, meta):
        from pipeline.jobs import Job
        job = Job.create(Path(tempfile.mkdtemp()))
        job.write_json("meta.json", meta)
        for name in ("source.mov", "clip_0.mov", "clip_1.mov"):
            job.file(name).write_bytes(b"video")
        return job

    def test_which_jobs(self):
        from pipeline import run
        info = {"has_audio": True}
        self.assertTrue(run.speech_outdated(self.job({"source": "source.mov", "info": info, "language": "he"})))
        self.assertFalse(run.speech_outdated(self.job({"source": "source.mov", "info": info, "also": []})))
        self.assertFalse(run.speech_outdated(self.job({"source": "source.mov", "info": info, "speech": 2})))
        self.assertFalse(run.speech_outdated(self.job({"source": "gone.mov", "info": info})))
        self.assertFalse(run.speech_outdated(self.job({"source": "source.mov", "info": {"has_audio": False}})))
        self.assertFalse(run.speech_outdated(self.job(
            {"source": None, "info": info, "clips": [{"file": "clip_0.mov", "also": ["ru"]}, {"file": "clip_1.mov"}]})))

    def test_transcribed_again_in_place(self):
        from pipeline import run
        one = {"duration": 5.0, "width": 1080, "height": 1920, "fps": 30.0, "has_audio": True,
               "video_codec": "h264", "pix_fmt": "yuv420p", "audio_codec": "aac"}
        clips = [{"file": "clip_0.mov", "offset": 0.0, "info": one}, {"file": "clip_1.mov", "offset": 5.0, "info": one}]
        job = self.job({"source": None, "clips": clips, "info": {**one, "duration": 10.0}})
        said = [[(1.0, 3.0, "he")], [(1.0, 4.0, "ru")]]
        steps = []
        with mock.patch.object(run.media, "extract_audio"), mock.patch.object(run.media, "timeline_audio"), \
                mock.patch.object(run.transcribe, "sentence_languages", return_value=said), \
                mock.patch.object(run.transcribe, "transcribe_spans", return_value=[Word(6, 7, "привет")]) as heard:
            run.retranscribe(job, config.load(), progress=lambda stage, f=None: steps.append(stage))
        self.assertEqual(heard.call_args.args[1], [(0.0, 5.0, "he"), (5.0, 10.0, "ru")])
        meta = job.read_json("meta.json")
        self.assertEqual([(c["language"], c["also"]) for c in meta["clips"]], [("he", []), ("ru", [])])
        self.assertEqual((meta["speech"], meta["words"], set(steps)), (2, 1, {"transcribe"}))
        self.assertFalse(run.speech_outdated(job))


class Around(unittest.TestCase):
    def test_the_editor_is_told_which_clip_is_russian(self):
        self.assertEqual(editor.language_note([{"language": "he"}, {"language": "he"}]), "")
        self.assertEqual(editor.language_note(None, "he"), "")
        note = editor.language_note([{"language": "he"}, {"language": "ru"}])
        self.assertIn("clip 2: Russian", note)
        self.assertIn("with some sentences in Russian", editor.language_note(None, "he", ["ru"]))
        self.assertIn("never translate", note)
        self.assertIn("- the clip: English", editor.language_note(None, "en"))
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
        job.write_json("meta.json", {"clips": [{"language": "he", "also": []}, {"language": "he", "also": ["ru"]}]})
        self.assertEqual(app.speech_note(job, "he"), "🗣️ חלק מהכתוביות ברוסית בסרטון 2")
        job.write_json("meta.json", {"language": "ru", "also": ["he"]})
        self.assertEqual(app.speech_note(job, "he"), "🗣️ כתוביות ברוסית")
        job.write_json("meta.json", {"language": "en", "also": []})
        self.assertEqual(app.speech_note(job, "he"), "🗣️ כתוביות באנגלית")
        job.write_json("meta.json", {"language": "he"})
        self.assertEqual(app.speech_note(job, "he"), "")


if __name__ == "__main__":
    unittest.main()
