"""Caption lines from the editor take their word times from the transcript."""
import unittest

from pipeline import align, compose
from pipeline import plan as plan_mod
from pipeline.transcribe import Word


def words(*items):
    return [Word(s, e, t) for s, e, t in items]


SPOKEN = words((1.00, 1.30, "אך"), (1.32, 1.80, "שמור"), (2.40, 2.70, "איזה"), (2.75, 3.30, "ירידה"),
               (4.10, 4.40, "עכשיו"), (4.45, 4.90, "תסתכלו"), (5.00, 5.60, "קדימה"))


class AlignTests(unittest.TestCase):
    def times(self, timed):
        return [(s, e) for s, e, _ in timed]

    def test_fixed_spelling_keeps_the_spoken_times(self):
        timed = align.timed_line("אח סעמק איזה ירידה", 0.8, 3.0, SPOKEN)
        self.assertEqual([t for *_, t in timed], ["אח", "סעמק", "איזה", "ירידה"])
        self.assertEqual(self.times(timed), [(1.0, 1.3), (1.32, 1.8), (2.4, 2.7), (2.75, 3.3)])

    def test_rough_line_times_from_the_editor_do_not_matter(self):
        timed = align.timed_line("עכשיו תסתכלו קדימה", 3.5, 5.0, SPOKEN)   # starts 0.6 s early, ends early
        self.assertEqual(self.times(timed), [(4.1, 4.4), (4.45, 4.9), (5.0, 5.6)])

    def test_added_word_goes_between_its_neighbours(self):
        timed = align.timed_line("עכשיו תסתכלו רק קדימה", 4.1, 5.6, SPOKEN)
        self.assertEqual(timed[0][:2], (4.1, 4.4))
        self.assertEqual(timed[3][:2], (5.0, 5.6))
        self.assertGreaterEqual(timed[2][0], timed[1][1] - 1e-9)
        self.assertLessEqual(timed[2][1], 5.0)
        self.assertEqual(timed[2][2], "רק")

    def test_added_word_without_a_pause_shares_the_word_before(self):
        timed = align.timed_line("איזה ממש ירידה", 2.4, 3.3, SPOKEN)
        self.assertEqual(timed[0][0], 2.4)
        self.assertEqual(timed[2][:2], (2.75, 3.3))
        self.assertLess(timed[0][1], timed[1][0] + 1e-9)
        self.assertGreaterEqual(timed[1][1] - timed[1][0], align.MIN_WORD - 1e-9)

    def test_word_left_out_by_the_editor_is_skipped(self):
        timed = align.timed_line("עכשיו קדימה", 4.1, 5.6, SPOKEN)
        self.assertEqual(self.times(timed), [(4.1, 4.4), (5.0, 5.6)])

    def test_a_spoken_word_times_only_one_line(self):
        used = set()
        first = align.timed_line("איזה ירידה", 2.4, 3.3, SPOKEN, used)
        second = align.timed_line("ירידה עכשיו", 3.0, 4.4, SPOKEN, used)  # the editor repeated a word
        self.assertEqual(first[1][:2], (2.75, 3.3))
        self.assertEqual(second[1][:2], (4.1, 4.4))
        self.assertGreaterEqual(second[0][0], 3.3 - 1e-9)

    def test_nothing_to_match_keeps_the_editors_span(self):
        timed = align.timed_line("שלום לכולם", 7.0, 8.0, SPOKEN)
        self.assertEqual(timed[0][0], 7.0)
        self.assertAlmostEqual(timed[-1][1], 8.0)
        self.assertEqual(align.timed_line("שלום", 1.0, 2.0, []), [(1.0, 2.0, "שלום")])

    def test_normalize(self):
        self.assertEqual(align.normalize("סעמך!"), align.normalize("סעמכ"))
        self.assertEqual(align.normalize("שָׁלוֹם,"), "שלומ")
        self.assertGreater(align.similarity("ירידה", "הירידה"), 0.8)


class ComposeTests(unittest.TestCase):
    def test_captions_follow_the_voice_through_the_cut(self):
        plan = plan_mod.from_dict({"segments": [{"start": 0.9, "end": 3.4}, {"start": 4.0, "end": 5.7}],
                                   "caption_lines": [{"start": 0.5, "end": 2.5, "text": "אח סעמק"},
                                                     {"start": 2.5, "end": 3.0, "text": "איזה ירידה"},
                                                     {"start": 3.6, "end": 5.0, "text": "עכשיו תסתכלו קדימה"}]},
                                  source_duration=6, max_seconds=90)
        lines = compose.caption_lines(plan, SPOKEN, plan.duration)
        self.assertEqual([" ".join(w.text for w in ln.words) for ln in lines],
                         ["אח סעמק", "איזה ירידה", "עכשיו תסתכלו קדימה"])
        self.assertAlmostEqual(lines[0].words[0].start, 0.1)       # 1.0 in the source, segment from 0.9
        self.assertAlmostEqual(lines[1].words[1].start, 1.85)
        self.assertAlmostEqual(lines[2].words[0].start, 2.5 + 0.1)  # second segment starts at 2.5 in the reel
        self.assertAlmostEqual(lines[2].words[2].start, 2.5 + 1.0)

    def test_word_cut_out_inside_a_line_is_kept_next_to_the_word_before(self):
        plan = plan_mod.from_dict({"segments": [{"start": 2.0, "end": 4.42}, {"start": 4.95, "end": 8.0}],
                                   "caption_lines": [{"start": 4.1, "end": 5.6, "text": "עכשיו תסתכלו קדימה"}]},
                                  source_duration=10, max_seconds=90)
        lines = compose.caption_lines(plan, SPOKEN, plan.duration)
        self.assertEqual([w.text for w in lines[0].words], ["עכשיו", "תסתכלו", "קדימה"])
        self.assertAlmostEqual(lines[0].words[2].start, 2.42 + 0.05)   # קדימה right after the cut
        starts = [w.start for w in lines[0].words]
        self.assertEqual(starts, sorted(starts))


if __name__ == "__main__":
    unittest.main()
