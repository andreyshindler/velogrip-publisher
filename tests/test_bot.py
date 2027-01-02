"""Bot-side unit tests (no ffmpeg/whisper): schedule parsing, job state, Instagram publishing against a fake."""

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from bot.state import DRAFT, JobState, all_states
from bot.timeparse import ScheduleError, describe, parse_when
from pipeline import publish
from tests.fake_services import FakeServices

TZ = ZoneInfo("Asia/Jerusalem")
NOW = datetime(2026, 12, 13, 20, 30, tzinfo=TZ)   # Sunday evening


class ScheduleTests(unittest.TestCase):
    def when(self, text):
        return parse_when(text, NOW, TZ).strftime("%Y-%m-%d %H:%M")

    def test_formats(self):
        self.assertEqual(self.when("21:00"), "2026-12-13 21:00")
        self.assertEqual(self.when("19:00"), "2026-12-14 19:00")          # already past today → tomorrow
        self.assertEqual(self.when("מחר 19:00"), "2026-12-14 19:00")
        self.assertEqual(self.when("מחר ב-8:30"), "2026-12-14 08:30")
        self.assertEqual(self.when("מחר ב 8:30"), "2026-12-14 08:30")
        self.assertEqual(self.when("יום שישי 8:30"), "2026-12-18 08:30")
        self.assertEqual(self.when("ראשון 19:00"), "2026-12-20 19:00")     # today is Sunday, 19:00 passed
        self.assertEqual(self.when("14/12 19:00"), "2026-12-14 19:00")
        self.assertEqual(self.when("2/1 9.15"), "2027-01-02 09:15")         # rolls into next year
        self.assertEqual(self.when("2027-01-05 10:00"), "2027-01-05 10:00")
        self.assertEqual(self.when("בעוד 2 שעות"), "2026-12-13 22:30")
        self.assertEqual(self.when("in 45 minutes"), "2026-12-13 21:15")

    def test_rejects(self):
        for text in ("היום 10:00", "מחר", "25:00", "31/2 10:00", "בעוד 90 ימים", "פעם 19:00", "1/6/2027 10:00"):
            with self.assertRaises(ScheduleError, msg=text):
                parse_when(text, NOW, TZ)

    def test_describe(self):
        self.assertEqual(describe(datetime(2026, 12, 18, 8, 30, tzinfo=TZ), TZ), "יום שישי 18/12 בשעה 08:30")


class StateTests(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            jobs = Path(d)
            (jobs / "20261213-120000-abcdef").mkdir()
            st = JobState("20261213-120000-abcdef", 42, status=DRAFT, caption="שלום")
            st.save(jobs)
            back = JobState.load(jobs, st.job_id)
            self.assertEqual((back.chat_id, back.status, back.caption), (42, DRAFT, "שלום"))
            self.assertEqual([s.job_id for s in all_states(jobs)], [st.job_id])
            self.assertIsNone(JobState.load(jobs, "../etc"))


class PublishTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeServices.start()
        self.cfg = publish.IGConfig("tok", "17841455829983821", graph=f"{self.fake.url}/graph",
                                    rupload=f"{self.fake.url}/rupload")

    def tearDown(self):
        self.fake.stop()

    def test_publish_flow(self):
        with tempfile.NamedTemporaryFile(suffix=".mp4") as f:
            f.write(b"\0" * 12345)
            f.flush()
            stages = []
            res = publish.publish_reel(self.cfg, Path(f.name), "ריל #mtb", progress=stages.append, poll_every=0.01)
        self.assertEqual(res["permalink"], "https://www.instagram.com/reel/FAKEm1/")
        self.assertEqual(stages, ["container", "upload", "processing", "publish"])
        self.assertEqual(self.fake.ig["uploads"]["c1"], {"bytes": 12345, "file_size": "12345", "auth": "OAuth "})
        self.assertEqual(self.fake.ig["containers"]["c1"]["caption"], "ריל #mtb")
        self.assertEqual(self.fake.ig["containers"]["c1"]["media_type"], "REELS")

    def test_account(self):
        self.assertEqual(publish.account(self.cfg)["username"], "velogripmtb")

    def test_api_error_is_readable(self):
        bad = publish.IGConfig("tok", "1", graph=f"{self.fake.url}/graph", rupload=f"{self.fake.url}/rupload")
        with self.assertRaises(publish.PublishError):
            publish._api(__import__("requests").Session(), "POST", f"{bad.graph}/1/nothing", bad, retries=0)

    def test_caption_limits(self):
        cap = publish.clean_caption("a " + " ".join(f"#t{i}" for i in range(40)))
        self.assertEqual(cap, "a #t0 #t1 #t2 #t3 #t4")
        self.assertEqual(publish.clean_caption("כיתוב #1\n\n#א #ב\n#ג #ד #ה סוף"), "כיתוב #1\n\n#א #ב\n#ג #ד סוף")
        self.assertEqual(len(publish.clean_caption("א" * 3000)), 2200)


if __name__ == "__main__":
    unittest.main()
