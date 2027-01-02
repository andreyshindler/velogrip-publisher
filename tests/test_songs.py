"""The song of a reel that is being made: one sent in the chat, the one suggested, one from Instagram.
Also the titles to choose from, under the planned shots."""

import asyncio
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from pipeline import download, ig_audio
from pipeline import plan as plan_mod
from pipeline import run as pipeline_run
from tests.test_storyboard import OWNER, ReelCase

IDEA = {"mood": "קצבי, תופים ברורים", "search": "energetic drums", "track": "Ride"}


class Songs(ReelCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.rhythm = True
        patch = mock.patch.object(pipeline_run, "has_rhythm", lambda job, settings: self.rhythm)
        patch.start()
        self.patches.append(patch)
        self.song = Path(self.tmp.name) / "song.mp3"
        self.song.write_bytes(b"ID3 song")
        self.music = Path(self.tmp.name) / "music"

    def info(self):
        return json.loads((self.state()[0] / "music_upload.json").read_text())

    async def settled(self, status):
        """The state after the job ended."""
        for _ in range(100):
            if any((p / "state.json").exists() for p in self.jobs.iterdir()) and self.state()[1]["status"] == status:
                return
            await asyncio.sleep(0.05)
        self.fail(f"not {status}: {self.state()[1]['status']}")

    # ---- a song sent in the chat
    async def test_sent_while_the_shots_are_shown(self):
        await self.new_board()
        mark = len(self.fake.calls)
        self.fake.send_audio(OWNER, self.song, title="Flow")
        said = await self.said('"Flow" בריל הזה', mark)
        self.assertEqual(self.plan()["music"], "uploaded")
        self.assertEqual(len(self.drafts), 1, "nothing is made again")
        rhythm = await self.said("קצב ברור", mark)
        self.assertIn("החיתוכים ייפלו על הקצב", rhythm["text"])
        self.press(said, "sb:", ":ok")                                   # ✅ is right under the song
        await self.video(mark)
        self.assertEqual(self.drafts[-1]["plan_override"]["music"], "uploaded")

    async def test_sent_before_the_pattern_is_chosen(self):
        self.fake.send_video(OWNER, self.clip)
        asked = await self.said("איזו תבנית")
        self.fake.send_audio(OWNER, self.song, title="Flow")
        await self.said("עכשיו בחר תבנית")
        mark = len(self.fake.calls)
        self.press(asked, "tpl:", ":action")
        await self.said('מתכנן את השוטים לפי "Flow"', mark)
        board = await self.board(mark)
        self.assertIn("🎵 מוזיקה: Flow", board["text"])                   # also when the editor forgot it
        self.assertEqual(self.plan()["music"], "uploaded")
        self.assertEqual(self.info(), {"name": "Flow"})

    async def test_sent_while_it_is_planned(self):
        gate, made = threading.Event(), pipeline_run.draft

        def slow(job, settings, **kw):
            gate.wait(10)
            return made(job, settings, **kw)
        with mock.patch.object(pipeline_run, "draft", slow):
            self.fake.send_video(OWNER, self.clip)
            await asyncio.to_thread(self.fake.choose, OWNER, "action", 0)
            await self.settled("working")
            self.fake.send_audio(OWNER, self.song, title="Flow")
            await self.said('"Flow" בריל הזה')
            gate.set()
            board = await self.board()
        self.assertIn("🎵 מוזיקה: Flow", board["text"])
        self.assertEqual(self.plan()["music"], "uploaded")

    async def test_sent_while_it_renders_is_offered_to_the_draft(self):
        board = await self.new_board()
        gate, made = threading.Event(), pipeline_run.draft

        def slow(job, settings, **kw):
            gate.wait(10)
            return made(job, settings, **kw)
        mark = len(self.fake.calls)
        with mock.patch.object(pipeline_run, "draft", slow):
            self.press(board, "sb:", ":ok")
            await self.settled("working")
            self.fake.send_audio(OWNER, self.song, title="Flow")
            await self.said('"Flow" בריל הזה', mark)
            gate.set()
            await self.video(mark)
        asked = await self.said("להוסיף אותו לטיוטה הזאת?", mark)
        await self.settled("draft")
        mark = len(self.fake.calls)
        self.press(asked, "mu:")
        await self.video(mark)
        self.assertEqual(self.drafts[-1]["plan_override"]["music"], "uploaded")

    async def test_not_for_this_reel(self):
        await self.new_board()
        mark = len(self.fake.calls)
        self.fake.send_audio(OWNER, self.song, title="Flow")
        said = await self.said('"Flow" בריל הזה', mark)
        self.press(said, "mk:")
        await self.said("ייכנס לריל הבא שתשלח", mark)
        job = self.state()[0]
        self.assertEqual(self.plan()["music"], "")
        self.assertFalse((job / "music_upload.mp3").exists())
        self.assertTrue((self.music / "next" / "next.mp3").exists())

        mark = len(self.fake.calls)                                      # … and the next video gets it
        self.fake.send_video(OWNER, self.clip)
        asked = await self.said("איזו תבנית", mark)
        self.assertIn('"Flow" כבר מחכה לריל הזה', asked["text"])

    async def test_the_song_of_a_cancelled_reel_waits_for_the_next(self):
        board = await self.new_board()
        self.fake.send_audio(OWNER, self.song, title="Flow")
        await self.said('"Flow" בריל הזה')
        self.press(board, "sb:", ":x")
        said = await self.said("בוטל, הסרטון נמחק")
        self.assertIn('"Flow" מחכה לריל הבא', said["text"])
        self.assertEqual(json.loads((self.music / "next" / "next.json").read_text()), {"name": "Flow"})

    async def test_a_restart_keeps_the_song(self):
        board = await self.new_board()
        self.press(board, "sb:", ":ok")
        await self.video()
        await self.settled("draft")
        job, state = self.state()
        for has_draft, said in ((True, "להוסיף אותו לטיוטה הזאת?"), (False, "🎵 מוזיקה: Flow")):
            (job / "state.json").write_text(json.dumps({**state, "status": "working"}))
            (job / "music_upload.mp3").write_bytes(b"ID3 song")
            (job / "music_upload.json").write_text(json.dumps({"name": "Flow", "waiting": True}))
            if not has_draft:
                (job / "draft.mp4").unlink()
            mark = len(self.fake.calls)
            await self.bot_app.recover(self.app)
            await self.said(said, mark)
            self.assertEqual(self.info(), {"name": "Flow"})

    async def test_no_clear_rhythm_is_said(self):
        self.rhythm = False
        await self.new_board()
        self.fake.send_audio(OWNER, self.song, title="Flow")
        await self.said("אין בו קצב ברור")

    # ---- what would fit
    async def test_suggestion_from_the_library(self):
        (self.music / "library").mkdir(parents=True)
        (self.music / "library" / "Ride.mp3").write_bytes(b"ID3 ride")
        self.extra = {"song_idea": IDEA}
        await self.new_board()
        await self.said("ואז תבחר שיר")
        idea = await self.said("מה מתאים לסרטון הזה: קצבי, תופים ברורים")
        like = next(b for b in self.buttons(idea) if "Pixabay" in b["text"])
        self.assertEqual(like["url"], "https://pixabay.com/music/search/energetic%20drums/")
        self.assertIn("✅ Ride", self.labels(idea))
        mark = len(self.fake.calls)
        self.press(idea, "ms:")
        said = await self.said('"Ride" בריל הזה', mark)
        self.assertEqual(self.plan()["music"], "Ride")
        self.assertEqual(len(self.drafts), 1)
        self.press(said, "mn:")                                          # changed their mind
        await self.said("יהיה בלי מוזיקה", mark)
        self.assertEqual(self.plan()["music"], "")
        self.assertTrue(self.state()[1]["no_music"])

    async def test_no_suggestion_when_there_is_music(self):
        self.extra = {"song_idea": IDEA, "music": "uploaded"}
        self.fake.send_audio(OWNER, self.song, title="Flow")
        await self.said("קיבלתי את")
        await self.new_board()
        await asyncio.sleep(0.5)
        self.assertFalse([t for t in self.fake.bot_texts() if "מה מתאים לסרטון" in t])

    # ---- titles
    async def test_choosing_a_title(self):
        self.extra = {"hook": "ראשונה", "hooks": ["ראשונה", "שנייה", "שלישית"]}
        board = await self.new_board()
        self.assertIn("✓ ראשונה|🔤 שנייה|🔤 שלישית", self.labels(board))
        mark = len(self.fake.calls)
        self.press(board, "hk:", ":1")
        _, (_, shown, _) = await self.wait(lambda m, f, _: m == "editMessageReplyMarkup"
                                           and "✓ שנייה" in self.labels(f), mark)
        self.assertEqual(self.plan()["hook"], "שנייה")
        self.assertEqual(len(self.drafts), 1)
        self.press(board, "sb:", ":ok")
        await self.video(mark)
        self.assertEqual(self.drafts[-1]["plan_override"]["hook"], "שנייה")

    # ---- Instagram
    async def test_a_song_from_instagram(self):
        self.extra = {"song_idea": IDEA}
        self.fake.files["777"] = self.song
        self.fake.ig["songs"] = {"energetic drums": ["776", "777"]}      # 776 has no file to hear
        await self.new_board()
        idea = await self.said("מה מתאים לסרטון הזה")
        mark = len(self.fake.calls)
        self.press(idea, "ig:")
        found = await self.said("שמתאימים לסרטון", mark)
        self.assertNotIn("776", self.labels(found))
        self.press(found, "igp:")
        await self.wait(lambda m, f, _: m == "sendAudio", mark)
        self.press(found, "igs:")
        said = await self.said('"Song 777 - Band" בריל הזה', mark)
        self.assertIn("מתנגן תמיד מתחילתו", said["text"])
        self.assertNotIn("איזה חלק", self.labels(said))
        self.assertEqual(self.info(), {"name": "Song 777 - Band", "instagram": "777"})

        made = pipeline_run.draft                                         # as the real one does for such a song

        def with_song(job, settings, **kw):
            result = made(job, settings, **kw)
            job.file("publish.mp4").write_bytes(b"no song")
            job.write_json("draft.json", {"duration": 16.8, "instagram_audio": {
                "audio_id": "777", "audio_volume": 30, "video_volume": 100}})
            return result
        with mock.patch.object(pipeline_run, "draft", with_song):
            self.press(said, "sb:", ":ok")
            draft = await self.video(mark)
        await self.settled("draft")
        mark = len(self.fake.calls)
        self.press(draft, "pub:")
        sure = await self.said("לפרסם עכשיו", mark)
        self.press(sure, "yes:")
        await self.said("פורסם", mark)
        self.assertEqual(json.loads(self.fake.ig["containers"]["c1"]["audio"])["audio_id"], "777")
        self.assertEqual(self.fake.ig["uploads"]["c1"]["bytes"], len(b"no song"))

    async def test_instagram_refuses(self):
        self.fake.ig["audio_error"] = "(#10) Application does not have permission for this action"
        self.extra = {"song_idea": IDEA}
        await self.new_board()
        idea = await self.said("מה מתאים לסרטון הזה")
        mark = len(self.fake.calls)
        self.press(idea, "ig:")
        said = await self.said("לא נותן לבוט לחפש שירים", mark)
        self.assertIn("permission", said["text"])
        self.fake.send_text(OWNER, "/igcheck")
        await self.said("לא זמין בחשבון הזה", mark)
        self.assertFalse(self.bot_app.instagram_ready(), "not offered again")
        del self.fake.ig["audio_error"]
        mark = len(self.fake.calls)
        self.fake.send_text(OWNER, "/igcheck")
        await self.said("לא החזיר שירים", mark)
        self.fake.files["777"] = self.song
        self.fake.ig["songs"] = {"": ["777"]}
        mark = len(self.fake.calls)
        self.fake.send_text(OWNER, "/igcheck")
        await self.said("שירים מאינסטגרם: עובד", mark)
        self.assertTrue(self.bot_app.instagram_ready())

    async def test_too_many_hashtags_are_mentioned(self):
        board = await self.new_board()
        self.press(board, "sb:", ":ok")
        draft = await self.video()
        await self.settled("draft")
        self.press(draft, "cap:")
        await self.said("שלח את הכיתוב החדש")
        self.fake.send_text(OWNER, "בוקר #a #b #c #d #e #f")
        said = await self.said("הכיתוב עודכן")
        self.assertIn("עד 5 האשטגים", said["text"])


class Reply(unittest.TestCase):
    def test_the_list_is_found(self):
        row = {"audio_id": "1", "title": "a"}
        self.assertEqual(ig_audio._rows({"audio": [row], "paging": {}}), [row])
        self.assertEqual(ig_audio._rows({"data": [row, "x"]}), [row])
        self.assertEqual(ig_audio._rows({"audio": [], "paging": {}}), [])


class Plan(unittest.TestCase):
    def build(self, **extra):
        return plan_mod.from_dict({"segments": [{"start": 0, "end": 5}], **extra}, source_duration=60, max_seconds=60)

    def test_titles_and_idea(self):
        p = self.build(hook="א", hooks=["ב", "א", "ב", 3, " "], song_idea={**IDEA, "search": "epic! rock/../x & y z"})
        self.assertEqual((p.hook, p.hooks), ("א", ["ב", "א"]))
        self.assertEqual(p.song_idea["search"], "epic rock x")
        self.assertEqual(self.build(hook="א", hooks=["א"]).hooks, [])
        self.assertEqual(self.build(hook="שלי", hooks=["ב", "ג", "ד"]).hooks, ["שלי", "ב", "ג", "ד"])
        self.assertIsNone(self.build(song_idea="x").song_idea)
        again = plan_mod.from_dict(p.to_dict(), source_duration=60, max_seconds=60)
        self.assertEqual((again.hooks, again.song_idea), (p.hooks, p.song_idea))

    def test_five_hashtags(self):
        self.assertEqual(len(self.build(hashtags=[f"#t{i}" for i in range(9)]).hashtags), 5)

    def test_a_pixabay_link_names_the_song(self):
        self.assertEqual(download.link_title("https://cdn.pixabay.com/audio/2024/audio_5d43.mp3?filename=calm-river-12345.mp3"),
                         "calm river")
        self.assertEqual(download.link_title("https://youtu.be/abc"), "")

    def test_the_title_is_there_in_the_first_frame(self):
        source = Path(pipeline_run.compose.__file__).read_text()
        line = next(l for l in source.splitlines() if '"#hook .box"' in l)
        self.assertNotIn("opacity", line)


if __name__ == "__main__":
    unittest.main()
