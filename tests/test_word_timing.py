"""Word timing comes from whisper's DTW alignment, not its segment times (which can be seconds off)."""
import json
import tempfile
import unittest
from pathlib import Path

from pipeline import transcribe
from pipeline.transcribe import Word, dtw_preset, retime


def seg(text, start, end, dtw=None, p=0.9):
    tokens = [{"text": " " + text, "p": p, "t_dtw": -1 if dtw is None else int(dtw * 100)}]
    return {"text": " " + text, "offsets": {"from": int(start * 1000), "to": int(end * 1000)}, "tokens": tokens}


def parse(segments):
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
        json.dump({"transcription": segments}, f, ensure_ascii=False)
    try:
        return transcribe.parse_whisper_json(Path(f.name))
    finally:
        Path(f.name).unlink()


class WordTiming(unittest.TestCase):
    def test_dtw_fixes_a_misplaced_first_word(self):
        # what whisper.cpp did on the owner's clip: "או" placed 6 s before it was said
        words = parse([seg("עכשיו", 3.1, 3.4, dtw=3.35), seg("או", 10.2, 16.4, dtw=16.32),
                       seg("זה", 16.45, 16.7, dtw=16.74), seg("מפחיד", 16.7, 17.3, dtw=17.1)])
        self.assertEqual([w.text for w in words], ["עכשיו", "או", "זה", "מפחיד"])
        self.assertAlmostEqual(words[1].start, 16.07, places=2)
        self.assertTrue(all(a.start < b.start for a, b in zip(words, words[1:])))
        self.assertTrue(all(w.end - w.start <= 1.2 for w in words))
        self.assertLessEqual(words[0].end, words[1].start)          # a word lasts until the next one

    def test_without_dtw_segment_times_are_kept(self):
        words = parse([seg("hello", 1.0, 1.4), seg("there", 1.4, 1.9)])
        self.assertEqual([(w.start, w.end) for w in words], [(1.0, 1.4), (1.4, 1.9)])

    def test_hallucinations_still_dropped(self):
        self.assertEqual(parse([seg("תודה", 0.0, 9.0, dtw=4.0), seg("רבה", 9.0, 20.0, dtw=12.0)]), [])
        words = parse([seg("סע", 1.0, 1.3, dtw=1.3), seg("מממ", 2.0, 8.0, dtw=5.0, p=0.3)])
        self.assertEqual([w.text for w in words], ["סע"])          # a stretched low-confidence "word" is noise

    def test_order_is_kept_when_dtw_goes_backwards(self):
        words = retime([Word(1.0, 1.2, "a"), Word(1.2, 1.4, "b")], {})
        self.assertEqual([w.start for w in words], [1.0, 1.2])
        a, b = Word(1.0, 1.2, "a"), Word(1.2, 1.4, "b")
        words = retime([a, b], {id(a): 2.0, id(b): 1.5})
        self.assertLess(words[0].start, words[1].start)

    def test_presets(self):
        self.assertEqual(dtw_preset("large-v3-turbo-q5_0"), "large.v3.turbo")
        self.assertEqual(dtw_preset("large-v3"), "large.v3")
        self.assertEqual(dtw_preset("medium-q5_0"), "medium")
        self.assertIsNone(dtw_preset("/models/my-finetune.bin"))


if __name__ == "__main__":
    unittest.main()
