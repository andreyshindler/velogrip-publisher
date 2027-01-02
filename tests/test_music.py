"""Music: the owner's track or a library track under the reel, lowered automatically while someone speaks."""

import asyncio
import dataclasses
import json
import subprocess
import shutil
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pipeline import config, editor, music, plan as plan_mod, run as pipeline_run
from pipeline.plan import EditPlan, Segment
from tests.fake_services import FakeServices

OWNER = 42


class Ducking(unittest.TestCase):
    def test_short_pauses_stay_ducked(self):
        words = [(1.0, 1.3), (1.4, 1.8), (2.5, 3.0), (6.0, 6.4)]
        self.assertEqual(music.speech_spans(words), [(1.0, 3.0), (6.0, 6.4)])

    def test_volume_expression(self):
        self.assertEqual(music.volume_expression(0.5, []), "0.500")
        expr = music.volume_expression(0.5, [(1.0, 3.0), (6.0, 6.4)])
        self.assertTrue(expr.startswith("0.500*(1-0.600*max("), expr)
        # evaluate it like ffmpeg would, at a few times
        def at(t):
            env = {"t": t, "clip": lambda x, lo, hi: min(hi, max(lo, x)), "max": max, "min": min}
            return eval(expr, {}, env)
        self.assertAlmostEqual(at(0.0), 0.5)          # music up before anyone speaks
        self.assertAlmostEqual(at(2.0), 0.2)          # 0.4 of it under speech
        self.assertAlmostEqual(at(4.5), 0.5)          # back up in the pause
        self.assertGreater(at(0.8), 0.2)            # ramping down before the first word
        self.assertLess(at(0.8), 0.5)

    def test_safe_name(self):
        self.assertEqual(music.safe_name("  אנרגטי / רוק: מהיר  "), "אנרגטי רוק מהיר")


class Choice(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        (self.dir / "library").mkdir()
        (self.dir / "library" / "אנרגטי.mp3").write_bytes(b"x")
        (self.dir / "library" / "רגוע.m4a").write_bytes(b"x")
        (self.dir / "library" / "notes.txt").write_text("not audio")
        self.s = dataclasses.replace(config.load(), music_dir=self.dir)
        self.plan = EditPlan(segments=[Segment(0, 10)])

    def tearDown(self):
        self.tmp.cleanup()

    def test_library(self):
        self.assertEqual([t.name for t in music.library(self.dir)], ["אנרגטי", "רגוע"])

    def test_pick(self):
        up = self.dir / "music_upload.mp3"
        self.plan.music = "uploaded"
        self.assertEqual(pipeline_run.pick_music(self.plan, up, self.s, "Song"), (up, "Song"))
        self.assertEqual(pipeline_run.pick_music(self.plan, None, self.s), (None, ""))
        self.plan.music = "רגוע"
        path, name = pipeline_run.pick_music(self.plan, None, self.s)
        self.assertEqual((path.name, name), ("רגוע.m4a", "רגוע"))
        self.plan.music = "ג'אז"                     # not in the library
        self.assertEqual(pipeline_run.pick_music(self.plan, None, self.s), (None, ""))
        self.plan.music = ""
        self.assertEqual(pipeline_run.pick_music(self.plan, up, self.s), (None, ""))

    def test_plan_field(self):
        p = plan_mod.from_dict({"segments": [{"start": 0, "end": 8}], "music": " רגוע ", "music_volume": 9},
                               source_duration=10, max_seconds=60)
        self.assertEqual((p.music, p.music_volume), ("רגוע", 1.5))
        p = plan_mod.from_dict({"segments": [{"start": 0, "end": 8}]}, source_duration=10, max_seconds=60)
        self.assertEqual((p.music, p.music_volume), ("", 0.5))

    def test_brief(self):
        self.assertIn("no music is available", editor.music_rule(False, []))
        rule = editor.music_rule(False, ["אנרגטי", "רגוע"])
        self.assertIn('"אנרגטי", "רגוע"', rule)
        self.assertIn("only when the instruction or feedback asks for music", rule)
        self.assertIn('"uploaded"', editor.music_rule(True, ["רגוע"]))


class BotCase(unittest.IsolatedAsyncioTestCase):
    """A running bot against fake Telegram; the pipeline is not started (enqueue records the task)."""

    async def asyncSetUp(self):
        self.fake = FakeServices.start()
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.root = root
        self.jobs, self.music = root / "jobs", root / "music"
        (root / "run" / "deploy").mkdir(parents=True)
        (root / "run" / "deploy" / "installed").write_text("x")
        os.environ.update(TELEGRAM_BOT_TOKEN="123:fake", TELEGRAM_ALLOWED_USER_ID=str(OWNER),
                          TELEGRAM_API_URL=self.fake.url, TELEGRAM_LOCAL_MODE="0",
                          JOBS_DIR=str(self.jobs), RUN_DIR=str(root / "run"), MUSIC_DIR=str(self.music))
        from bot import app as bot_app
        from bot import config as bot_config
        from pipeline import config as pipeline_config
        self.bot_app = bot_app
        self.started = []

        async def fake_enqueue(app, task, reply_to):        # stop before the pipeline
            self.started.append(task)
            await reply_to.reply_text("queued")
        self.patch = mock.patch.object(bot_app, "enqueue", fake_enqueue)
        self.patch.start()
        self.app = bot_app.build_app(bot_config.load(), pipeline_config.load())
        await self.app.initialize()
        await self.app.start()
        await bot_app.post_init(self.app)
        await self.app.updater.start_polling(poll_interval=0.05, timeout=1)
        self.song = root / "song.mp3"
        self.song.write_bytes(b"ID3 song")

    async def asyncTearDown(self):
        await self.app.updater.stop()
        await self.app.stop()
        await self.bot_app.post_stop(self.app)
        await self.app.shutdown()
        self.patch.stop()
        os.environ.pop("MUSIC_DIR", None)
        self.fake.stop()
        self.tmp.cleanup()

    async def said(self, part, after=0):
        return await asyncio.to_thread(self.fake.wait_for, lambda m, f, _: part in (f.get("text") or ""), 10, after)

    def make_draft(self, message_id=500, instruction=""):
        from bot.state import DRAFT, JobState
        from pipeline.jobs import Job
        job = Job.create(self.jobs)
        JobState(job.id, OWNER, status=DRAFT, draft_message_id=message_id, instruction=instruction).save(self.jobs)
        return job


class MusicBot(BotCase):
    async def test_reply_to_draft_re_edits_with_the_track(self):
        job = self.make_draft(500)
        self.fake.send_audio(OWNER, self.song, reply_to=500, title="Flow", performer="DJ")
        await self.said("queued")
        task = self.started[0]
        self.assertEqual((task.kind, task.job_id), ("revise", job.id))
        self.assertEqual((task.music, task.feedback), ("uploaded", ""))   # only the music changes, no new AI plan
        self.assertEqual((job.path / "music_upload.mp3").read_bytes(), b"ID3 song")
        self.assertEqual(json.loads((job.path / "music_upload.json").read_text())["name"], "DJ - Flow")
        self.assertEqual(pipeline_run.uploaded_music(job).name, "music_upload.mp3")

    async def test_reply_with_caption_is_the_feedback(self):
        self.make_draft(501)
        self.fake.send_audio(OWNER, self.song, reply_to=501, caption="מוזיקה חזקה יותר")
        await self.said("queued")
        self.assertEqual(self.started[0].feedback, "מוזיקה חזקה יותר")

    async def test_reply_to_something_else(self):
        self.fake.send_audio(OWNER, self.song, reply_to=999)
        await self.said("זו לא טיוטה")
        self.assertEqual(self.started, [])

    async def test_track_for_the_next_reel(self):
        self.fake.send_audio(OWNER, self.song, title="Flow")
        await self.said("תיכנס לריל הבא")
        self.assertTrue((self.music / "next" / "next.mp3").exists())
        self.fake.send_text(OWNER, "/music")
        await self.said("מחכה לריל הבא: Flow")
        self.fake.send_text(OWNER, "ריל קצר https://youtu.be/xyz")
        await asyncio.to_thread(self.fake.choose, OWNER)
        await self.said("queued")
        task = self.started[0]
        job_dir = self.jobs / task.job_id
        self.assertEqual((job_dir / "music_upload.mp3").read_bytes(), b"ID3 song")
        self.assertEqual(json.loads((job_dir / "music_upload.json").read_text())["name"], "Flow")
        self.assertFalse(list((self.music / "next").glob("next.*")), "used once")

    async def test_cancel_next(self):
        self.fake.send_audio(OWNER, self.song)
        await self.said("תיכנס לריל הבא")
        self.fake.send_text(OWNER, "/music בטל")
        await self.said("אין מוזיקה שמחכה")
        self.assertFalse(list((self.music / "next").glob("next.*")))

    async def test_library(self):
        self.fake.send_audio(OWNER, self.song, caption="ספרייה אנרגטי רוק")
        await self.said("נשמר בספרייה: אנרגטי רוק")
        self.assertEqual((self.music / "library" / "אנרגטי רוק.mp3").read_bytes(), b"ID3 song")
        self.fake.send_audio(OWNER, self.song, caption="לספרייה: רגוע")
        await self.said("נשמר בספרייה: רגוע")
        self.fake.send_text(OWNER, "/music")
        _, (_, fields, _) = await self.said("ספריית המוזיקה")
        self.assertIn("• אנרגטי רוק\n• רגוע", fields["text"])
        self.fake.send_text(OWNER, "/music מחק רגוע")
        await self.said("נמחק מהספרייה: רגוע")
        self.assertEqual([p.name for p in (self.music / "library").iterdir()], ["אנרגטי רוק.mp3"])
        self.assertEqual(self.started, [], "library uploads start no job")


class MusicLinks(BotCase):
    """"מוזיקה <link>": the server downloads the song's audio (yt-dlp), then as for a file."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        from pipeline import download
        from pipeline.media import PipelineError
        self.urls = []
        self.error = None

        def fake_fetch_audio(url, dest_dir, stem=".incoming"):
            self.urls.append(url)
            if self.error:
                raise PipelineError(self.error)
            out = dest_dir / f"{stem}.mp3"
            out.write_bytes(b"ID3 link")
            return out, "Epic Ride"
        self.dl_patch = mock.patch.object(download, "fetch_audio", fake_fetch_audio)
        self.dl_patch.start()

    async def asyncTearDown(self):
        self.dl_patch.stop()
        await super().asyncTearDown()

    async def test_link_for_the_next_reel(self):
        self.fake.send_text(OWNER, "מוזיקה https://cdn.pixabay.com/download/audio/x.mp3")
        await self.said("תיכנס לריל הבא")
        self.assertEqual(self.urls, ["https://cdn.pixabay.com/download/audio/x.mp3"])
        self.assertEqual((self.music / "next" / "next.mp3").read_bytes(), b"ID3 link")
        self.assertIn("Epic Ride", (self.music / "next" / "next.json").read_text())

    async def test_link_as_reply_to_a_draft(self):
        job = self.make_draft(600)
        self.fake.send_text(OWNER, "שיר: https://youtu.be/abc חזק יותר", reply_to=600)
        await self.said("queued")
        task = self.started[0]
        self.assertEqual((task.kind, task.job_id, task.feedback), ("revise", job.id, "חזק יותר"))
        self.assertEqual((job.path / "music_upload.mp3").read_bytes(), b"ID3 link")

    async def test_link_into_the_library(self):
        self.fake.send_text(OWNER, "ספרייה אפי https://soundcloud.com/a/b")
        await self.said("נשמר בספרייה: אפי")
        self.assertTrue((self.music / "library" / "אפי.mp3").exists())
        self.fake.send_text(OWNER, "ספרייה https://soundcloud.com/a/c")     # no name: the song's title
        await self.said("נשמר בספרייה: Epic Ride")

    async def test_instruction_with_a_video_link_is_a_reel(self):
        self.fake.send_text(OWNER, "מוזיקה אנרגטית, ריל קצר https://youtu.be/ride")
        await asyncio.to_thread(self.fake.choose, OWNER)
        await self.said("queued")
        self.assertEqual((self.started[0].kind, self.started[0].source), ("new", "https://youtu.be/ride"))
        self.assertEqual(self.urls, [])

    async def test_failure_explains_pixabay(self):
        self.error = "yt-dlp failed (exit 1):\nERROR: HTTP Error 403: Forbidden"
        self.fake.send_text(OWNER, "מוזיקה https://pixabay.com/music/beats-epic-123/")
        await self.said("לא הצלחתי להוריד את השיר")
        text = next(t for t in self.fake.bot_texts() if "לא הצלחתי להוריד את השיר" in t)
        self.assertIn("403", text)
        self.assertIn("קישור ההורדה הישיר", text)
        self.assertFalse(list((self.music / "next").glob("next.*")))

    async def test_bare_music_links_are_songs(self):
        for url in ("https://pixabay.com/music/rock-i-feel-strong-412402/",
                    "https://cdn.pixabay.com/download/audio/2025/01/01/audio_abc.mp3?filename=x.mp3",
                    "https://soundcloud.com/artist/track", "https://example.com/files/song.mp3"):
            before = len(self.fake.calls)
            self.fake.send_text(OWNER, url)
            await self.said("תיכנס לריל הבא", after=before)
        self.assertEqual(len(self.urls), 4)
        self.assertEqual(self.started, [])

    async def test_bare_video_links_are_reels(self):
        self.fake.send_text(OWNER, "https://youtu.be/ride")
        await asyncio.to_thread(self.fake.choose, OWNER)
        await self.said("queued")
        self.assertEqual(self.urls, [])

    async def test_word_without_link(self):
        self.fake.send_text(OWNER, "מוזיקה")
        await self.said("קישור לשיר")


class MusicMenu(BotCase):
    """🎵 on a draft: the library as buttons (✅ choose, ▶️ listen), "no music", and Pixabay style links."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        (self.music / "library").mkdir(parents=True)
        for name in ("אנרגטי", "רגוע"):
            (self.music / "library" / f"{name}.mp3").write_bytes(b"ID3 " + name.encode())
        self.job = self.make_draft(700)

    def buttons(self, fields):
        markup = json.loads(fields["reply_markup"])
        return [b for row in markup["inline_keyboard"] for b in row]

    async def open_menu(self):
        before = len(self.fake.calls)
        self.fake.press(OWNER, f"mus:{self.job.id}", 700)
        _, (_, fields, _) = await self.said("בחר מוזיקה", after=before)
        return self.buttons(fields)

    async def test_menu_lists_the_library_and_styles(self):
        buttons = await self.open_menu()
        labels = [b["text"] for b in buttons]
        self.assertIn("✅ אנרגטי", labels)
        self.assertIn("✅ רגוע", labels)
        self.assertIn("🔇 בלי מוזיקה", labels)
        self.assertNotIn("🎵 השיר ששלחתי", labels)          # nothing uploaded for this draft
        urls = [b["url"] for b in buttons if "url" in b]
        self.assertIn("https://pixabay.com/music/search/rock/", urls)
        self.assertIn("https://pixabay.com/music/search/hip%20hop/", urls)
        self.assertTrue(all(len(b.get("callback_data", "").encode()) <= 64 for b in buttons))

    async def test_choose_swaps_only_the_music(self):
        buttons = await self.open_menu()
        choose = next(b["callback_data"] for b in buttons if b["text"] == "✅ רגוע")
        self.fake.press(OWNER, choose, 701)
        await self.said("queued")
        task = self.started[0]
        self.assertEqual((task.kind, task.job_id, task.music), ("revise", self.job.id, "רגוע"))

    async def test_no_music(self):
        buttons = await self.open_menu()
        self.fake.press(OWNER, next(b["callback_data"] for b in buttons if b["text"] == "🔇 בלי מוזיקה"), 701)
        await self.said("queued")
        self.assertEqual(self.started[0].music, "")

    async def test_listen_sends_the_track(self):
        buttons = await self.open_menu()
        self.fake.press(OWNER, next(b["callback_data"] for b in buttons if b["text"] == "▶️ שמע"), 701)
        await asyncio.to_thread(self.fake.wait_for, lambda m, f, files: m == "sendAudio", 10)
        self.assertEqual(self.started, [])

    async def test_stale_button(self):
        buttons = await self.open_menu()
        choose = next(b["callback_data"] for b in buttons if b["text"] == "✅ אנרגטי")
        (self.music / "library" / "אנרגטי.mp3").unlink()    # the library changed since the menu was sent
        self.fake.press(OWNER, choose, 701)
        await asyncio.to_thread(self.fake.wait_for, lambda m, f, _: m == "answerCallbackQuery"
                                and "השתנתה" in (f.get("text") or ""), 10)
        self.assertEqual(self.started, [])

    async def test_my_track_button_when_uploaded(self):
        (self.job.path / "music_upload.mp3").write_bytes(b"ID3")
        buttons = await self.open_menu()
        self.fake.press(OWNER, next(b["callback_data"] for b in buttons if b["text"] == "🎵 השיר ששלחתי"), 701)
        await self.said("queued")
        self.assertEqual(self.started[0].music, "uploaded")

    async def test_music_command_has_style_links(self):
        before = len(self.fake.calls)
        self.fake.send_text(OWNER, "/music")
        _, (_, fields, _) = await self.said("ספריית המוזיקה", after=before)
        self.assertTrue(any("pixabay.com/music/search/epic/" in b.get("url", "") for b in self.buttons(fields)))


class WhichDraft(BotCase):
    """A track sent without a reply: buttons for each open draft, the next reel, the library, or drop it."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.first = self.make_draft(800, "ריל קפיצות")
        self.second = self.make_draft(801, "ריל פניות בסינגל")

    async def sent_track(self):
        self.fake.send_audio(OWNER, self.song, title="Flow")
        _, (_, fields, _) = await self.said("לאיזו טיוטה")
        markup = json.loads(fields["reply_markup"])
        return fields["_mid"], [b for row in markup["inline_keyboard"] for b in row]

    async def test_buttons_name_the_drafts(self):
        _, buttons = await self.sent_track()
        labels = [b["text"] for b in buttons]
        self.assertTrue(any("ריל קפיצות" in t for t in labels), labels)
        self.assertTrue(any("ריל פניות בסינגל" in t for t in labels), labels)
        self.assertIn("⏭️ לריל הבא", labels)
        self.assertIn("📚 לספרייה", labels)

    async def test_pick_a_draft(self):
        mid, buttons = await self.sent_track()
        self.fake.press(OWNER, next(b["callback_data"] for b in buttons if "ריל פניות" in b["text"]), mid)
        await self.said("queued")
        task = self.started[0]
        self.assertEqual((task.kind, task.job_id, task.music), ("revise", self.second.id, "uploaded"))
        self.assertEqual((self.second.path / "music_upload.mp3").read_bytes(), b"ID3 song")
        self.assertEqual(json.loads((self.second.path / "music_upload.json").read_text())["name"], "Flow")
        self.assertFalse(list((self.music / "next").glob("next.*")), "moved, not copied")
        self.assertFalse((self.first.path / "music_upload.mp3").exists())

    async def test_to_the_library(self):
        mid, buttons = await self.sent_track()
        self.fake.press(OWNER, next(b["callback_data"] for b in buttons if b["text"] == "📚 לספרייה"), mid)
        await asyncio.to_thread(self.fake.wait_for, lambda m, f, _: "נשמר בספרייה: Flow" in (f.get("text") or ""), 10)
        self.assertTrue((self.music / "library" / "Flow.mp3").exists())
        self.assertEqual(self.started, [])

    async def test_listen_to_parts_of_the_waiting_song(self):
        mid, buttons = await self.sent_track()
        self.fake.press(OWNER, next(b["callback_data"] for b in buttons if b["text"] == "⏭️ לריל הבא"), mid)
        _, (_, kept, _) = await self.said("ייכנס לריל הבא")
        cut = json.loads(kept["reply_markup"])["inline_keyboard"][0][0]["callback_data"]
        self.assertLessEqual(len(cut.encode()), 64)

        def previews(src, folder, duration):
            self.assertEqual((src, duration), (self.music / "next" / "next.mp3", 20.0))
            folder.mkdir()
            (folder / "p.mp3").write_bytes(b"ID3 part")
            return [music.Preview(70, 90, folder / "p.mp3", True)]
        with mock.patch.object(self.bot_app.music_lib, "previews", previews):
            self.fake.press(OWNER, cut.replace("mcut", "mprev"), mid)
            await self.said("לחץ ✅ על הקטע")
        sent = next(f for m, f, _ in self.fake.calls if m == "sendAudio")
        self.fake.press(OWNER, json.loads(sent["reply_markup"])["inline_keyboard"][0][0]["callback_data"], sent["_mid"])
        await self.said("נבחר: מ-1:10")
        self.assertEqual(json.loads((self.music / "next" / "next.json").read_text()),
                         {"name": "Flow", "later": True, "start": 70.0})
        self.assertFalse((self.music / "next" / "previews").exists())
        self.assertEqual(self.started, [])

    async def test_keep_for_next_and_drop(self):
        mid, buttons = await self.sent_track()
        self.fake.press(OWNER, next(b["callback_data"] for b in buttons if b["text"] == "⏭️ לריל הבא"), mid)
        await asyncio.to_thread(self.fake.wait_for, lambda m, f, _: "ייכנס לריל הבא" in (f.get("text") or ""), 10)
        self.assertTrue((self.music / "next" / "next.mp3").exists())
        self.fake.press(OWNER, next(b["callback_data"] for b in buttons if b["text"] == "🗑️ לא צריך"), mid)
        await asyncio.to_thread(self.fake.wait_for, lambda m, f, _: "אין מוזיקה שמחכה" in (f.get("text") or ""), 10)
        self.assertFalse(list((self.music / "next").glob("next.*")))
        # a draft button after the track is gone
        self.fake.press(OWNER, next(b["callback_data"] for b in buttons if "ריל קפיצות" in b["text"]), mid)
        await asyncio.to_thread(self.fake.wait_for, lambda m, f, _: "אין שיר שמחכה" in (f.get("text") or ""), 10)
        self.assertEqual(self.started, [])


class PartCase(BotCase):
    """A draft with music, and the ✂️ menu."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        (self.music / "library").mkdir(parents=True)
        (self.music / "library" / "רוק.mp3").write_bytes(b"ID3 rock")
        self.job = self.make_draft(900)
        self.job.write_json("plan.json", {"music": "uploaded", "music_start": None})

    def buttons(self, fields):
        return [b for row in json.loads(fields["reply_markup"])["inline_keyboard"] for b in row]

    async def ask_part(self):
        before = len(self.fake.calls)
        self.fake.press(OWNER, f"mus:{self.job.id}", 900)
        _, (_, fields, _) = await self.said("בחר מוזיקה", after=before)
        cut = next(b["callback_data"] for b in self.buttons(fields) if b["text"] == "✂️ איזה חלק מהשיר")
        self.fake.press(OWNER, cut, fields["_mid"])
        _, (_, fields, _) = await self.said("מאיפה להתחיל", after=before)
        return fields


class MusicPart(PartCase):
    """Which part of the song: a time with the track ("1:20", "פזמון") or ✂️ in the 🎵 menu."""

    async def test_loudest_button(self):
        fields = await self.ask_part()
        loud = next(b["callback_data"] for b in self.buttons(fields) if b["text"] == "🔥 החלק הכי חזק")
        self.fake.press(OWNER, loud, fields.get("message_id") or 0)
        await self.said("queued")
        task = self.started[0]
        self.assertEqual((task.job_id, task.music, task.music_start), (self.job.id, None, "loudest"))
        self.assertTrue(task.music_only)

    async def test_typed_time(self):
        await self.ask_part()
        self.fake.send_text(OWNER, "שלום")                 # not a time: asked again
        await self.said("לא הבנתי את הזמן")
        self.fake.send_text(OWNER, "1:20")
        await self.said("queued")
        self.assertEqual(self.started[0].music_start, 80.0)

    async def test_no_part_button_without_music(self):
        self.job.write_json("plan.json", {"music": ""})
        self.fake.press(OWNER, f"mus:{self.job.id}", 900)
        _, (_, fields, _) = await self.said("בחר מוזיקה")
        self.assertNotIn("✂️ איזה חלק מהשיר", [b["text"] for b in self.buttons(fields)])

    async def test_time_in_the_caption_of_a_reply(self):
        self.fake.send_audio(OWNER, self.song, reply_to=900, title="Flow", caption="מ-1:05")
        await self.said("queued")
        task = self.started[0]
        self.assertEqual((task.music, task.feedback), ("uploaded", ""))     # not an AI re-edit
        self.assertEqual(json.loads((self.job.path / "music_upload.json").read_text())["start"], 65.0)

    async def test_chorus_for_the_waiting_track(self):
        self.fake.send_audio(OWNER, self.song, title="Flow", caption="פזמון")
        _, (_, fields, _) = await self.said("החלק הכי חזק")
        self.assertEqual(json.loads((self.music / "next" / "next.json").read_text())["start"], "loudest")
        pick = next(b["callback_data"] for b in self.buttons(fields) if b["callback_data"].startswith("mt:"))
        self.fake.press(OWNER, pick, fields["_mid"])
        await self.said("queued")
        self.assertEqual(json.loads((self.job.path / "music_upload.json").read_text()),
                         {"name": "Flow", "start": "loudest"})


class ListenParts(PartCase):
    """🎧 in the ✂️ menu: reel-long pieces with ✅, or the whole song."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        (self.job.path / "music_upload.mp3").write_bytes(b"ID3 flow")
        self.job.write_json("music_upload.json", {"name": "Flow"})
        self.job.write_json("draft.json", {"duration": 20})

    def fake_previews(self, src, folder, duration):
        self.asked = (src, duration)
        folder.mkdir(parents=True, exist_ok=True)
        items = []
        for i, (start, loud) in enumerate([(70, True), (0, False), (20, False)]):
            (folder / f"p{i}.mp3").write_bytes(b"ID3 part")
            items.append(music.Preview(start, start + duration, folder / f"p{i}.mp3", loud))
        return items

    async def test_pieces_then_choose(self):
        fields = await self.ask_part()
        prev = next(b["callback_data"] for b in self.buttons(fields) if b["text"] == "🎧 קטעים לבחירה")
        with mock.patch.object(self.bot_app.music_lib, "previews", self.fake_previews):
            self.fake.press(OWNER, prev, 0)
            await self.said("לחץ ✅ על הקטע")
        self.assertEqual(self.asked, (self.job.path / "music_upload.mp3", 20.0))
        sent = [f for m, f, _ in self.fake.calls if m == "sendAudio"]
        self.assertEqual([f["caption"] for f in sent], ["🔥 הכי חזק · 1:10–1:30", "קטע 1 · 0:00–0:20", "קטע 2 · 0:20–0:40"])
        self.assertFalse((self.job.path / "previews").exists())                  # cleaned up
        pick = json.loads(sent[0]["reply_markup"])["inline_keyboard"][0][0]
        self.assertEqual(pick["text"], "✅ את זה")
        self.fake.press(OWNER, pick["callback_data"], sent[0]["_mid"])
        await self.said("queued")
        self.assertEqual((self.started[0].music, self.started[0].music_start), (None, 70.0))

    async def test_whole_song_then_type(self):
        fields = await self.ask_part()
        full = next(b["callback_data"] for b in self.buttons(fields) if b["text"] == "🎧 השיר המלא")
        self.fake.press(OWNER, full, 0)
        _, (_, sent, _) = await asyncio.to_thread(self.fake.wait_for, lambda m, f, _: m == "sendAudio", 10)
        self.assertIn("הזמן מופיע בנגן", sent["caption"])
        self.fake.send_text(OWNER, "2:05")
        await self.said("queued")
        self.assertEqual(self.started[0].music_start, 125.0)


@unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
class RealPreviews(unittest.TestCase):
    def test_pieces_from_a_song(self):
        with tempfile.TemporaryDirectory() as tmp:
            song = Path(tmp) / "song.mp3"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=f=440:d=20", "-f", "lavfi", "-i",
                            "sine=f=3000:d=10", "-f", "lavfi", "-i", "sine=f=440:d=30", "-filter_complex",
                            "[0]volume=0.05[a];[1]volume=0.8[b];[2]volume=0.05[c];[a][b][c]concat=n=3:v=0:a=1",
                            "-c:a", "libmp3lame", str(song)], check=True)
            items = music.previews(song, Path(tmp) / "p", 10.0)
            self.assertEqual((items[0].start, items[0].loudest), (20.0, True))
            self.assertEqual([i.start for i in items[1:]], [0.0, 10.0, 30.0, 40.0, 50.0])   # 20 is the loudest one
            for i in items:
                self.assertGreater(i.path.stat().st_size, 10_000)
                self.assertAlmostEqual(music.track_seconds(i.path), i.end - i.start, delta=0.15)


class Offsets(unittest.TestCase):
    def test_preview_starts(self):
        self.assertEqual(music.preview_starts(15, 20, 0), [(0.0, False)])            # shorter than the reel
        got = music.preview_starts(180, 20, 63)
        self.assertEqual(got[0], (63.0, True))
        self.assertEqual([s for s, _ in got[1:]], [0.0, 25.0, 50.0, 75.0, 100.0, 125.0, 150.0])
        got = music.preview_starts(60, 20, 20)
        self.assertEqual([s for s, _ in got[1:]], [0.0, 40.0])                       # 20 = the loudest

    def test_music_offset(self):
        from bot.app import music_offset
        self.assertEqual(music_offset("1:20"), 80.0)
        self.assertEqual(music_offset("מ-0:45"), 45.0)
        self.assertEqual(music_offset("מדקה 2:00"), 120.0)
        self.assertEqual(music_offset("45 שניות"), 45.0)
        self.assertEqual(music_offset("פזמון"), "loudest")
        self.assertEqual(music_offset("החלק הכי חזק"), "loudest")
        self.assertEqual(music_offset("מההתחלה", from_top=True), 0.0)
        self.assertIsNone(music_offset("מההתחלה"))
        self.assertIsNone(music_offset("תעשה את זה קצר יותר"))
        self.assertIsNone(music_offset("ריל 1:20 עם כתוביות"))

    def test_plan_value(self):
        from pipeline.plan import music_start
        self.assertEqual(music_start("loudest"), "loudest")
        self.assertEqual(music_start("80"), 80.0)
        self.assertEqual(music_start(-5), 0.0)
        self.assertIsNone(music_start(None))
        self.assertIsNone(music_start("soon"))
        self.assertIsNone(music_start(float("nan")))

    def test_loudest_window(self):
        levels = [-40.0] * 40 + [-10.0] * 10 + [-40.0] * 20      # 0.5 s steps: loud from 20 s to 25 s
        self.assertEqual(music.loudest_start(levels, 5.0), 20.0)
        self.assertEqual(music.loudest_start(levels[:8], 5.0), 0.0)   # the track is shorter than the reel
        self.assertEqual(music.loudest_start([float("-inf")] * 30, 5.0), 0.0)


class DraftText(unittest.TestCase):
    def test_music_line(self):
        from bot.app import draft_text
        from bot.state import JobState
        text = draft_text(JobState("j", 1, caption="כיתוב"), {"duration": 20, "summary": "קטע", "music": "רגוע"})
        self.assertIn("קטע\n🎵 מוזיקה: רגוע", text)
        self.assertNotIn("(מ-", text)
        text = draft_text(JobState("j", 1), {"duration": 20, "music": "רגוע", "music_from": 80.2})
        self.assertIn("🎵 מוזיקה: רגוע (מ-1:20)", text)


if __name__ == "__main__":
    unittest.main()
