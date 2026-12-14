"""The Hebrew vocabulary hint: brings back exclamations and slang, but never lets whisper recite it on noise."""
import dataclasses
import os
import unittest
from pathlib import Path
from unittest import mock

from pipeline import config, transcribe, vocab
from pipeline.config import WHISPER_PROMPT
from pipeline.transcribe import Word, echoes_prompt


def W(text):
    return [Word(i, i + 0.5, t) for i, t in enumerate(text.split())]


class EchoDetection(unittest.TestCase):
    def test_recited_hint_on_wind(self):
        # what whisper wrote for 20 s of wind-like noise with the hint
        self.assertTrue(echoes_prompt(W("אסי, סעמק, אוף, וואלה. אסי אסי, סעמק, אוף, וואלה."), WHISPER_PROMPT))
        self.assertTrue(echoes_prompt(W("או או, איי איי איי, וואו, יאללה"), WHISPER_PROMPT))

    def test_real_speech_is_kept(self):
        for text in ("עכשיו זה גם קטע מגניב. וואו, וואו, וואו, איי, איי, איי, איי. וואו, איזה מפחיד היה. אח, סעמך.",
                     "או או איי איי איי וואו", "יאללה אחי", "אח סעמק", "סעמק אוף וואלה"):
            self.assertFalse(echoes_prompt(W(text), WHISPER_PROMPT), text)


class HintUse(unittest.TestCase):
    def setUp(self):
        self.s = dataclasses.replace(config.load(), whisper_model="/dev/null")   # "exists"
        self.env = mock.patch.dict(os.environ, {"VOCAB_FILE": "/nonexistent/vocabulary.json"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.hint = vocab.whisper_hint(WHISPER_PROMPT)

    def run_with(self, results, lang="he", settings=None):
        calls = []

        def fake(wav, settings, lang, hint, progress):
            calls.append(hint)
            return results.pop(0)
        with mock.patch.object(transcribe, "_whisper", fake):
            words = transcribe.transcribe(Path("a.wav"), settings or self.s, lang)
        return words, calls

    def test_hint_used_for_hebrew(self):
        words, calls = self.run_with([W("אח סעמק")])
        self.assertEqual(calls, [self.hint])
        self.assertTrue(self.hint.startswith(WHISPER_PROMPT[:-1]))        # slang first, then coaching words
        self.assertEqual([w.text for w in words], ["אח", "סעמק"])

    def test_recital_falls_back_to_no_hint(self):
        words, calls = self.run_with([W("סעמק, אוף, וואלה. סעמק, אוף, וואלה."), []])
        self.assertEqual(calls, [self.hint, ""])
        self.assertEqual(words, [])

    def test_no_hint_for_other_languages(self):
        _, calls = self.run_with([W("hello")], lang="en")
        self.assertEqual(calls, [""])

    def test_hint_can_be_turned_off(self):
        with mock.patch.dict(os.environ, {"WHISPER_PROMPT": "off"}):
            s = dataclasses.replace(config.load(), whisper_model="/dev/null")
        self.assertEqual(s.whisper_prompt, "")
        _, calls = self.run_with([W("שלום")], settings=s)
        self.assertEqual(calls, [""])


if __name__ == "__main__":
    unittest.main()
