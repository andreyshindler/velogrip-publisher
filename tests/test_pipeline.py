"""Unit tests that need no ffmpeg/whisper/Chrome:  python -m unittest discover -s tests"""

import json
import tempfile
import unittest
from pathlib import Path

from pipeline import compose, editor, plan as plan_mod, transcribe
from pipeline.plan import PlanError
from pipeline.transcribe import Word


class PlanTests(unittest.TestCase):
    def test_sanitises_segments(self):
        p = plan_mod.from_dict({"segments": [{"start": 10, "end": 14}, {"start": -2, "end": 3},
                                             {"start": 12, "end": 16}, {"start": 30, "end": 30.2}]},
                               source_duration=20, max_seconds=90)
        self.assertEqual([(s.start, s.end) for s in p.segments], [(0.0, 3.0), (10.0, 16.0)])
        self.assertAlmostEqual(p.duration, 9.0)

    def test_trims_to_max_length(self):
        p = plan_mod.from_dict({"segments": [{"start": 0, "end": 20}, {"start": 30, "end": 50}]},
                               source_duration=60, max_seconds=25)
        self.assertAlmostEqual(p.duration, 25.0)
        self.assertEqual(p.segments[-1].end, 35.0)

    def test_rejects_too_short(self):
        with self.assertRaises(PlanError):
            plan_mod.from_dict({"segments": [{"start": 0, "end": 2}]}, source_duration=60, max_seconds=30)
        with self.assertRaises(PlanError):
            plan_mod.from_dict({"segments": []}, source_duration=60, max_seconds=30)

    def test_bad_enums_fall_back(self):
        p = plan_mod.from_dict({"segments": [{"start": 0, "end": 5}], "framing": "zoom",
                                "caption_position": "top", "hashtags": "#a #b"},
                               source_duration=10, max_seconds=30)
        self.assertEqual((p.framing, p.caption_position, p.hashtags), ("crop", "bottom", ["#a", "#b"]))

    def test_time_mapping(self):
        p = plan_mod.from_dict({"segments": [{"start": 2, "end": 6}, {"start": 10, "end": 15}]},
                               source_duration=20, max_seconds=90)
        self.assertEqual(p.to_output(3), 1)
        self.assertEqual(p.to_output(11), 5)
        self.assertIsNone(p.to_output(8))
        self.assertEqual(p.map_span(5, 11), [(3, 4), (4, 5)])  # contiguous across the cut

    def test_full_caption(self):
        p = plan_mod.from_dict({"segments": [{"start": 0, "end": 5}], "ig_caption": "שלום",
                                "hashtags": ["mtb", "#אופניים"]}, source_duration=10, max_seconds=30)
        self.assertEqual(p.full_caption(), "שלום\n\n#mtb #אופניים")

    def test_fallback_picks_speech(self):
        words = [Word(40 + i * 0.5, 40.4 + i * 0.5, "מילה") for i in range(20)]
        p = plan_mod.fallback_plan(120, words, 15)
        self.assertLessEqual(p.segments[0].start, 40)
        self.assertGreaterEqual(p.segments[0].end, 49)


class EditorTests(unittest.TestCase):
    def test_extract_json_with_fence_and_prose(self):
        text = 'Sure! {not json} here:\n```json\n{"segments": [{"start": 1, "end": 5}], "hook": "a {b}"}\n```'
        self.assertEqual(editor.extract_json(text)["hook"], "a {b}")

    def test_extract_json_missing(self):
        with self.assertRaises(PlanError):
            editor.extract_json("no plan, sorry")

    def test_prompt_contains_inputs(self):
        from pipeline.media import MediaInfo
        info = MediaInfo(30, 1920, 1080, 30, True, "h264", "yuv420p", "aac")
        prev = plan_mod.from_dict({"segments": [{"start": 0, "end": 10}]}, source_duration=30, max_seconds=90)
        prompt = editor.build_prompt(instruction="ריל של 20 שניות", info=info,
                                     words=[Word(1, 1.5, "שלום", 0.2)], interval=1, max_seconds=60,
                                     previous=prev, feedback="תקצר את ההתחלה")
        for needle in ("ריל של 20 שניות", "landscape", "שלום", "unsure", "תקצר את ההתחלה", "contact.jpg"):
            self.assertIn(needle, prompt)


class TranscriptTests(unittest.TestCase):
    def test_parse_whisper_json(self):
        data = {"transcription": [
            {"offsets": {"from": 0, "to": 400}, "text": " היום", "tokens": [{"text": "[_BEG_]", "p": 0.1}, {"text": " היום", "p": 0.9}]},
            {"offsets": {"from": 400, "to": 420}, "text": ",", "tokens": []},
            {"offsets": {"from": 500, "to": 900}, "text": " [Music]", "tokens": []},
            {"offsets": {"from": 900, "to": 1300}, "text": " רוכבים", "tokens": [{"text": " רוכבים", "p": 0.5}]},
        ]}
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "a.json"
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            words = transcribe.parse_whisper_json(path)
        self.assertEqual([w.text for w in words], ["היום,", "רוכבים"])
        self.assertEqual(words[0].p, 0.9)
        self.assertEqual(words[1].start, 0.9)

    def test_drop_repetitions(self):
        words = [Word(i, i + 0.5, "וואו") for i in range(6)] + [Word(7, 7.5, "יפה")]
        self.assertEqual([w.text for w in transcribe.drop_repetitions(words)], ["וואו"] * 3 + ["יפה"])

    def test_drop_hallucinations(self):
        self.assertEqual(transcribe.drop_hallucinations([Word(0, 4.8, "תודה", 0.3), Word(4.8, 8, "רבה.", 0.8)]), [])
        self.assertEqual(transcribe.drop_hallucinations([Word(0, 0.4, "תודה", 0.9), Word(0.5, 0.9, "רבה", 0.9)]), [])
        kept = transcribe.drop_hallucinations([Word(0, 0.4, "תודה", 0.9), Word(0.5, 0.9, "לכולם", 0.9)])
        self.assertEqual(len(kept), 2)

    def test_lines_break_on_pause(self):
        words = [Word(0, 0.3, "א"), Word(0.35, 0.6, "ב"), Word(2.0, 2.3, "ג")]
        self.assertEqual([[w.text for w in ln] for ln in transcribe.to_lines(words)], [["א", "ב"], ["ג"]])


class ComposeTests(unittest.TestCase):
    def setUp(self):
        self.plan = plan_mod.from_dict({
            "segments": [{"start": 2, "end": 6}, {"start": 10, "end": 15}], "hook": "ככה <עוברים>",
            "caption_lines": [{"start": 2.5, "end": 4, "text": "היום נלמד"}, {"start": 7, "end": 8, "text": "נחתך"},
                              {"start": 10.5, "end": 12, "text": "מסתכלים קדימה"}]},
            source_duration=20, max_seconds=90)

    def test_caption_lines_follow_the_cut(self):
        lines = compose.caption_lines(self.plan, [], self.plan.duration)
        self.assertEqual([" ".join(w.text for w in ln.words) for ln in lines], ["היום נלמד", "מסתכלים קדימה"])
        self.assertAlmostEqual(lines[0].start, 0.5)
        self.assertAlmostEqual(lines[1].start, 4.5)
        self.assertLessEqual(lines[0].end, lines[1].start)

    def test_captions_from_words_when_no_lines(self):
        p = plan_mod.from_dict({"segments": [{"start": 0, "end": 5}]}, source_duration=5, max_seconds=90)
        lines = compose.caption_lines(p, [Word(1, 1.4, "שלום"), Word(1.5, 1.9, "לכולם")], 5)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].words[1].text, "לכולם")

    def test_html_is_escaped_and_complete(self):
        lines = compose.caption_lines(self.plan, [], self.plan.duration)
        page = compose.build_html(self.plan, lines, self.plan.duration, {"handle": "@velogripmtb"},
                                  has_logo=False, music="music.mp3")
        self.assertIn("ככה &lt;עוברים&gt;", page)
        self.assertIn('data-duration="9.000"', page)
        self.assertIn('window.__timelines["main"] = tl;', page)
        self.assertIn('id="music"', page)
        self.assertNotIn("cdn.jsdelivr", page)


if __name__ == "__main__":
    unittest.main()
