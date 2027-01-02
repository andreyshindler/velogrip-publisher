"""📊 What Instagram tells about the published reels, and the reports the owner gets."""

import asyncio
import html
import os
import stat
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from bot import reports, texts
from pipeline import insights
from pipeline.publish import IGConfig, PublishError
from tests.fake_services import FakeServices
from tests.test_storyboard import OWNER, ReelCase

NUMBERS = {"views": 1240, "reach": 980, "likes": 40, "comments": 3, "saved": 12, "shares": 5,
           "ig_reels_avg_watch_time": 6200, "reels_skip_rate": 38.4}
DENIED = {"message": "(#10) Application does not have permission for this action", "code": 10}


def reel(n, age=3.1, views=400, watch=5.0, skip=40.0, saved=4, kind="🔥 אקשן", seconds=10.0, **more):
    m = {"views": views, "watch_ms": watch * 1000, "skip": skip, "saved": saved, "shares": 0, "read": n}
    return {"id": f"m{n}", "at": time.time() - age * reports.DAY, "title": f"ריל {n}", "template": kind,
            "seconds": seconds, "song": True, "speech": False, "checks": {"3": m}, **more}


class Reading(unittest.TestCase):
    def setUp(self):
        self.fake = FakeServices.start()
        self.addCleanup(self.fake.stop)
        self.cfg = IGConfig("t", "1", graph=f"{self.fake.url}/graph")

    def test_numbers(self):
        self.fake.ig["insights"] = {"m1": NUMBERS}
        self.assertEqual(insights.metrics(self.cfg, "m1"), {
            "views": 1240, "reach": 980, "likes": 40, "comments": 3, "saved": 12, "shares": 5,
            "watch_ms": 6200, "skip": 38.4})

    def test_one_unknown_number_does_not_lose_the_others(self):
        self.fake.ig.update(insights={"m1": NUMBERS}, unknown_metrics=("reels_skip_rate",))
        found = insights.metrics(self.cfg, "m1")
        self.assertEqual((found["views"], "skip" in found), (1240, False))

    def test_what_it_does_not_have_yet_is_missing(self):
        self.fake.ig["insights"] = {"m1": {"views": 3}}
        self.assertEqual(insights.metrics(self.cfg, "m1"), {"views": 3})

    def test_no_permission(self):
        self.fake.ig["insights_error"] = DENIED
        with self.assertRaises(insights.NoAccess):
            insights.metrics(self.cfg, "m1")
        self.fake.ig["insights_error"] = {"message": "token expired", "code": 190}
        with self.assertRaises(PublishError) as raised:
            insights.metrics(self.cfg, "m1")
        self.assertNotIsInstance(raised.exception, insights.NoAccess)

    def test_only_reels(self):
        self.fake.ig["media"] = [
            {"id": "m9", "media_product_type": "REELS", "timestamp": "2027-01-01T10:00:00+0000", "permalink": "l",
             "caption": "כותרת\nעוד"},
            {"id": "m8", "media_product_type": "FEED", "timestamp": "2027-01-01T10:00:00+0000"}]
        self.assertEqual(insights.recent(self.cfg), [
            {"id": "m9", "link": "l", "at": datetime(2027, 1, 1, 10, tzinfo=timezone.utc).timestamp(),
             "caption": "כותרת\nעוד"}])


class Learning(unittest.TestCase):
    def test_when_numbers_are_read(self):
        def days(age, **kw):
            return reports.due({"id": "1", "at": time.time() - age * reports.DAY, **kw})
        self.assertEqual([days(2.9), days(3.1), days(3.1, checks={"3": {}}), days(7.5, checks={"3": {}})],
                         [[], [3], [], [7]])
        self.assertEqual([days(6), days(6, now={"views": 1}), days(3.1, gone=True)], [[0], [], []])

    def test_the_report(self):
        one = reel(1, views=1240, watch=6.2, skip=38.4, seconds=11.4)
        text = reports.report(one, [])
        for part in ('"ריל 1"', "צפיות: 1,240", "6.2 שניות מתוך 11 (54%)", "38%", "🔖 4 שמירות"):
            self.assertIn(part, text)
        self.assertIn(texts.ADVICE_EARLY, text)
        self.assertIn("פי 3.1 מהרגיל", reports.report(one, [reel(n) for n in (2, 3, 4)]))

    def test_advice_follows_the_weakest_number(self):
        others = [reel(n) for n in (2, 3, 4)]
        for changed, expected in (({"skip": 60.0}, texts.ADVICE_OPENING), ({"watch": 3.0}, texts.ADVICE_SHORTER),
                                  ({"saved": 1}, texts.ADVICE_SAVE), ({"watch": 7.0}, texts.ADVICE_GOOD),
                                  ({}, texts.ADVICE_USUAL), ({"views": 20}, texts.ADVICE_FEW_VIEWS),
                                  ({"skip": 50.0, "watch": 1.0}, texts.ADVICE_SHORTER)):
            self.assertEqual(reports.advice(reel(1, **changed), others), expected, changed)
        self.assertEqual(reports.advice(reel(1, watch=4.0), others[:2]), texts.ADVICE_HALF)

    def test_kinds_are_compared_only_with_enough_reels(self):
        good = [reel(n, views=1000) for n in range(4)]
        weak = [reel(n, views=400, kind="📚 שיעור") for n in range(4, 8)]
        self.assertEqual(reports.comparisons(good + weak[:3]), [])
        lines = reports.comparisons(good + weak)
        self.assertEqual(len(lines), 1)             # length, music and speech are the same in all of them
        self.assertIn("🔥 אקשן (1,000 צפיות, 4 רילס) מול 📚 שיעור (400, 4 רילס)", lines[0])
        self.assertEqual(reports.comparisons(good * 2 + weak[:2]), [])        # two lessons are not enough
        self.assertEqual(reports.comparisons([dict(e, template="") for e in good + weak]), [])

    def test_the_list(self):
        text = reports.summary([reel(1, title="<b>", link="https://x/1"), {"id": "2", "at": 1, "title": ""},
                                reel(3, gone=True)], html.escape, timezone.utc)
        for part in ('<a href="https://x/1">&lt;b&gt;</a>', "👁️ 400", "5.0″ (50%)", texts.NO_TITLE, texts.NO_NUMBERS,
                     "אחרי 8 רילס"):
            self.assertIn(part, text)
        self.assertNotIn("ריל 3", text)


class Telling(ReelCase):
    def context(self):
        return SimpleNamespace(application=self.app)

    def at(self, hour):
        """The bot's clock shows this hour."""
        real = datetime.now

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return real(tz).replace(hour=hour)
        return mock.patch.object(self.bot_app, "datetime", Clock)

    def told(self, part):
        return [f for m, f, _ in self.fake.calls if m == "sendMessage" and part in f.get("text", "")]

    async def published(self):
        self.extra = {"hook": "מבט קדימה"}
        board = await self.new_board("action")
        mark = len(self.fake.calls)
        self.press(board, "sb:", ":ok")
        draft = await self.video(mark)
        self.press(draft, "pub:")
        _, (_, ask, _) = await self.wait(lambda m, f, _: "reply_markup" in f and "yes" in f["reply_markup"], mark)
        self.press(ask, next(b["callback_data"] for b in self.buttons(ask) if "yes" in b.get("callback_data", "")))
        with mock.patch("pipeline.publish.time.sleep"):
            await self.said("פורסם", mark)

    async def test_from_publishing_to_the_report(self):
        await self.published()
        [known] = reports.load()
        self.assertEqual((known["id"], known["title"], known["template"], known["seconds"], known["shots"]),
                         ("m1", "מבט קדימה", "🔥 אקשן", 16.8, 3))
        self.fake.ig["insights"] = {"m1": NUMBERS}
        with self.at(12):
            await self.bot_app.collect_numbers(self.context())
            self.assertEqual(self.told("ימים אחרי הפרסום"), [])
            reports.update("m1", at=time.time() - 3.01 * reports.DAY)
        with self.at(3):                                           # at night the numbers are kept until the morning
            await self.bot_app.collect_numbers(self.context())
        self.assertEqual((self.told("ימים אחרי הפרסום"), reports.load()[0]["checks"]["3"]["views"]), ([], 1240))
        with self.at(9):
            await self.bot_app.collect_numbers(self.context())
            await self.bot_app.collect_numbers(self.context())
        [sent] = self.told("ימים אחרי הפרסום")
        self.assertIn("מבט קדימה", sent["text"])
        self.assertIn("instagram.com/reel", sent["reply_markup"])
        self.assertEqual(len(self.told("הנתונים על הרילס מחוברים")), 1)

    async def test_without_permission_the_owner_is_told_once(self):
        self.fake.ig.update(insights_error=DENIED, media=[
            {"id": "m5", "media_product_type": "REELS", "timestamp": "2026-12-20T10:00:00+0000", "caption": "ישן",
             "permalink": "https://www.instagram.com/reel/old/"}])
        for _ in range(2):
            await self.bot_app.collect_numbers(self.context())
        self.assertEqual(len(self.told("ig-token.sh")), 1)
        self.fake.send_text(OWNER, "/igcheck")
        await self.said("חסרה הרשאה. איך מוסיפים: /report")
        mark = len(self.fake.calls)
        self.fake.send_text(OWNER, "/report")
        await self.said("instagram_manage_insights", mark)

        self.fake.ig.update(insights_error=None, insights={"m5": NUMBERS})         # … and when it was added
        await self.bot_app.collect_numbers(self.context())
        self.assertEqual(len(self.told("הנתונים על הרילס מחוברים")), 1)
        mark = len(self.fake.calls)
        self.fake.send_text(OWNER, "/report")
        text = (await self.said("הרילס שלך", mark))["text"]
        self.assertIn('reel/old/">ישן</a> · 20/12', text)
        self.assertIn("👁️ 1,240", text)
        self.assertEqual(self.told("ימים אחרי הפרסום"), [], "no report on an old reel")

    async def test_a_reel_deleted_on_instagram(self):
        reports.add({"id": "m7", "at": time.time() - 3.1 * reports.DAY, "title": "נמחק"})
        self.fake.ig["gone"] = ("m7",)
        with self.at(12):
            await self.bot_app.collect_numbers(self.context())
        self.assertTrue(reports.load()[0]["gone"])
        self.assertEqual(self.told("ימים אחרי הפרסום"), [])
        self.fake.send_text(OWNER, "/report")
        await self.said("אין עדיין רילס בחשבון")


class NewToken(unittest.TestCase):
    """deploy/ig-token.sh"""

    def run_it(self, token, **ig):
        fake = FakeServices.start()
        self.addCleanup(fake.stop)
        fake.ig.update(media=[{"id": "m1", "media_product_type": "REELS"}], **ig)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.env = Path(tmp.name) / ".env"
        self.env.write_text("A=1\nIG_ACCESS_TOKEN=old\nIG_USER_ID=17\n# end\n")
        script = Path(__file__).resolve().parent.parent / "deploy" / "ig-token.sh"
        return subprocess.run(["bash", str(script)], input=token + "\n", capture_output=True, text=True, env={
            **os.environ, "REPO": tmp.name, "IG_GRAPH_URL": f"{fake.url}/graph", "COMPOSE": "echo COMPOSE",
            "ALLOW_ROOT": "1", "ENV_FILE": str(self.env)})

    def test_saved_after_the_check_and_never_shown(self):
        done = self.run_it("EAAnew123", insights={"m1": NUMBERS})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.env.read_text(), "A=1\nIG_ACCESS_TOKEN=EAAnew123\nIG_USER_ID=17\n# end\n")
        self.assertEqual(stat.S_IMODE(self.env.stat().st_mode), 0o600)
        self.assertIn("COMPOSE up -d --no-build bot", done.stdout)
        self.assertNotIn("EAAnew123", done.stdout + done.stderr)

    def test_a_token_without_the_permission_changes_nothing(self):
        for token, ig in (("EAAnew123", {"insights_error": DENIED}), ("", {}), ("two words; rm", {"insights_error": DENIED})):
            done = self.run_it(token, **ig)
            self.assertNotEqual(done.returncode, 0)
            self.assertIn("Nothing was changed", done.stderr)
            self.assertIn("IG_ACCESS_TOKEN=old", self.env.read_text())
            self.assertNotIn("COMPOSE", done.stdout)


if __name__ == "__main__":
    unittest.main()
