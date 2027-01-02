"""End-to-end bot test with the real pipeline and fake Telegram + Instagram. Run inside the Docker image:

    docker compose run --rm -e REEL_EDITOR=auto reels python -m tests.e2e_bot /app/jobs/in/clip.mp4

It plays the owner: sends a clip, asks for a re-edit, edits the caption, schedules and unschedules,
publishes, and checks a stranger is ignored and a too-big file is refused.
"""

from __future__ import annotations

import asyncio
import html
import json
import os
import subprocess
import sys
import time
import traceback
from pathlib import Path

from tests.fake_services import FakeServices

OWNER, STRANGER = 42, 7


def tools() -> dict[int, str]:
    """The programs of the pipeline that run now, by process id."""
    found = {}
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            name, _, rest = stat.read_text(errors="replace").partition("(")[2].rpartition(")")
        except OSError:
            continue
        if rest.split()[0] != "Z" and any(t in name for t in ("whisper", "ffmpeg", "node", "chrome")):
            found[int(stat.parent.name)] = name
    return found


def scenario(fake: FakeServices, clip: Path, jobs_dir: Path) -> None:
    def said(text_part, after=0, method=None, timeout=900):
        return fake.wait_for(lambda m, f, _: (method is None or m == method) and text_part in
                             (f.get("text") or f.get("caption") or ""), timeout=timeout, after=after)

    def buttons(fields) -> dict:
        markup = json.loads(fields["reply_markup"])
        return {b["callback_data"].split(":")[0]: b["callback_data"] for row in markup["inline_keyboard"] for b in row}

    fake.send_text(STRANGER, "/start")
    fake.send_text(OWNER, "/start")
    said("שלום! אני הבוט של VeloGrip")
    print("✓ /start")

    mark = first = len(fake.calls)
    fake.send_video(OWNER, clip, caption="ריל קצר עם כתוביות")
    def stop_at(step, since, seconds):
        """✖️ a moment into this step: everything it started has to end."""
        _, (_, status, _) = said(step, after=since)
        time.sleep(seconds)
        running = tools()
        fake.press(OWNER, buttons(status)["st"], status["_mid"])
        said("✖️ עצרתי", after=since, timeout=20)
        time.sleep(0.5)
        left = running.keys() & tools().keys()         # the storyboard, shown again, has new ones
        assert running and not left, f"running {running}, left {left}"
        print(f"✓ stopped while {step}: {len(running)} processes ({', '.join(sorted(set(running.values())))})")

    fake.choose(OWNER, "lesson", after=mark)
    stop_at("מתמלל", mark, 1.5)
    mark = len(fake.calls) - 2
    fake.choose(OWNER, "lesson", after=mark)
    fake.approve(OWNER, after=mark)
    stop_at("מרנדר", mark, 3)
    mark = len(fake.calls) - 3
    board = fake.approve(OWNER, after=mark)
    assert "תכנון הריל" in board and "1. " in board, board
    assert any(m == "sendPhoto" and f.get("chat_id") for m, f, _ in fake.calls[mark:]), "no storyboard picture"
    print("✓ pattern chosen, storyboard approved:", board.splitlines()[0])
    i, (_, draft1, files) = fake.wait_for(lambda m, f, _: m == "sendVideo", after=mark, timeout=900)
    assert files.get("video", 0) > 10_000, files
    assert "טיוטה" in draft1["caption"], draft1["caption"]
    stages = " ".join(fake.bot_texts(first))
    for stage in ("מוריד", "מרנדר", "מתוך 4", "מתוך 2", "▰"):
        assert stage in stages, stages
    assert "הוכנה ב-" in draft1["caption"] and "רינדור" in draft1["caption"], draft1["caption"]
    low_res = any("⚠️ הסרטון הגיע ב-" in t for t in fake.bot_texts(first))
    assert low_res == (os.environ.get("EXPECT_LOW_RES") == "1"), f"low-res note shown: {low_res}"
    btn = buttons(draft1)
    job_id = btn["pub"].split(":")[1]
    assert (jobs_dir / job_id / "draft.mp4").exists()
    print("✓ draft 1 sent", job_id, f"{files['video'] / 1e6:.1f} MB")

    mark = len(fake.calls)
    fake.press(OWNER, btn["re"], draft1["_mid"])
    said("מה לשנות", after=mark)
    fake.send_text(OWNER, "בלי כותרת בבקשה")
    fake.approve(OWNER, after=mark)
    i, (_, draft2, _) = fake.wait_for(lambda m, f, _: m == "sendVideo", after=mark, timeout=900)
    assert "טיוטה 2" in draft2["caption"], draft2["caption"]
    fake.wait_for(lambda m, f, _: m == "editMessageReplyMarkup" and int(f["message_id"]) == draft1["_mid"], after=mark)
    btn = buttons(draft2)
    print("✓ re-edit → draft 2, old buttons removed")

    mark = len(fake.calls)
    fake.press(OWNER, btn["cap"], draft2["_mid"])
    said("שלח את הכיתוב החדש", after=mark)
    fake.send_text(OWNER, "כיתוב חדש לבדיקה #mtb")
    said("הכיתוב עודכן", after=mark)
    print("✓ caption edited")

    before = json.loads((jobs_dir / job_id / "plan.json").read_text())
    mark = len(fake.calls)
    fake.press(OWNER, btn["subs"], draft2["_mid"])
    said("הכתוביות של הריל", after=mark)
    _, (_, rows_msg, _) = fake.wait_for(lambda m, f, _: m == "sendMessage" and
                                        (f.get("text") or "").startswith("<pre>"), after=mark)
    rows = html.unescape(rows_msg["text"][len("<pre>"):-len("</pre>")]).splitlines()
    assert rows, rows_msg
    rows[0] = " ".join(["VELOGRIP"] + rows[0].split()[1:])
    fake.send_text(OWNER, "\n".join(rows))
    i, (_, draft3, _) = fake.wait_for(lambda m, f, _: m == "sendVideo", after=mark, timeout=900)
    assert "טיוטה 3" in draft3["caption"], draft3["caption"]
    plan = json.loads((jobs_dir / job_id / "plan.json").read_text())
    assert plan["caption_lines"][0]["text"].startswith("VELOGRIP"), plan["caption_lines"]
    assert plan["segments"] == before["segments"], "the text fix must not re-plan the cut"
    page = (jobs_dir / job_id / "hf" / "index.html").read_text(encoding="utf-8")
    assert "VELOGRIP" in page
    draft2, btn = draft3, buttons(draft3)
    print("✓ caption text fixed → draft 3, same cut, IG caption kept")

    voice = jobs_dir / "voice_test.ogg"            # the owner speaks a change instead of typing it
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(clip), "-vn", "-t", "6", "-c:a", "libopus",
                    "-ac", "1", str(voice)], check=True)
    mark = len(fake.calls)
    fake.send_voice(OWNER, voice, duration=6, reply_to=draft3["_mid"])
    _, (_, heard, _) = said("🎤 שמעתי", after=mark, timeout=300)
    assert len(heard["text"].splitlines()[1]) > 3, heard["text"]
    fake.approve(OWNER, after=mark)
    i, (_, draft4, _) = fake.wait_for(lambda m, f, _: m == "sendVideo", after=mark, timeout=900)
    assert "טיוטה 4" in draft4["caption"], draft4["caption"]
    assert not list((jobs_dir / "voice").glob("*")), "the recording is deleted"
    voice.unlink()
    draft2, btn = draft4, buttons(draft4)
    print("✓ voice message → heard:", heard["text"].splitlines()[1][:60], "→ draft 4")

    mark = len(fake.calls)                          # a re-edit writes a new IG caption: set ours again
    fake.press(OWNER, btn["cap"], draft2["_mid"])
    said("שלח את הכיתוב החדש", after=mark)
    fake.send_text(OWNER, "כיתוב חדש לבדיקה #mtb")
    said("הכיתוב עודכן", after=mark)

    mark = len(fake.calls)                          # the cover picture of the reel
    fake.press(OWNER, btn["cov"], draft2["_mid"])
    _, (_, ask, _) = said("השער בפרופיל", after=mark)
    choice = json.loads(ask["reply_markup"])["inline_keyboard"][0][1]["callback_data"]
    fake.press(OWNER, choice, ask["_mid"])
    said("🖼️ השער: השנייה", after=mark)
    cover = json.loads((jobs_dir / job_id / "state.json").read_text())["cover"]
    print(f"✓ cover chosen at {cover}s")

    mark = len(fake.calls)
    fake.press(OWNER, btn["sch"], draft2["_mid"])
    said("מתי לפרסם", after=mark)
    fake.send_text(OWNER, "פעם 19:00")
    said("🤔", after=mark)
    fake.send_text(OWNER, "מחר 10:00")
    _, (_, sched, _) = said("מתוזמן ל", after=mark)
    state = json.loads((jobs_dir / job_id / "state.json").read_text())
    assert state["status"] == "scheduled" and state["scheduled_at"], state
    print("✓ scheduled:", sched["text"].splitlines()[0])

    mark = len(fake.calls)
    fake.press(OWNER, buttons(sched)["unsch"], sched["_mid"])
    _, (_, unsch, _) = said("התזמון בוטל", after=mark)
    print("✓ unscheduled")

    mark = len(fake.calls)
    fake.press(OWNER, buttons(unsch)["pub"], unsch["_mid"])
    _, (_, confirm, _) = said("לפרסם עכשיו", after=mark)
    fake.press(OWNER, buttons(confirm)["yes"], confirm["_mid"])
    _, (_, done, _) = said("פורסם", after=mark, timeout=120)
    assert "instagram.com/reel/" in done["text"], done["text"]
    container = fake.ig["containers"]["c1"]
    assert container["caption"] == "כיתוב חדש לבדיקה #mtb", container
    assert container["thumb_offset"] == str(int(cover * 1000)), container
    assert fake.ig["uploads"]["c1"]["bytes"] > 10_000
    assert not (jobs_dir / job_id).exists(), "job folder should be deleted after publishing"
    print("✓ published:", done["text"].splitlines()[-1])

    mark = len(fake.calls)
    fake.press(OWNER, btn["pub"], draft2["_mid"])
    fake.wait_for(lambda m, f, _: m == "answerCallbackQuery" and "כבר לא קיימת" in f.get("text", ""), after=mark)
    print("✓ old button on a published job → 'no longer exists'")

    mark = len(fake.calls)
    fake.send_video(OWNER, clip, size=30_000_000)
    said("גדול מ-20MB", after=mark)
    print("✓ too-big upload refused")

    assert not [c for c in fake.calls if str(c[1].get("chat_id")) == str(STRANGER)], "stranger got a reply"
    print("✓ stranger ignored")


async def main(clip: Path) -> None:
    fake = FakeServices.start()
    os.environ.update(TELEGRAM_BOT_TOKEN="123:fake", TELEGRAM_ALLOWED_USER_ID=str(OWNER),
                      TELEGRAM_API_URL=fake.url, TELEGRAM_LOCAL_MODE="0",
                      IG_ACCESS_TOKEN="fake", IG_USER_ID="17841455829983821",
                      IG_GRAPH_URL=f"{fake.url}/graph", IG_RUPLOAD_URL=f"{fake.url}/rupload")
    from bot import config as bot_config
    from bot.app import build_app, post_init, post_stop
    from pipeline import config as pipeline_config

    ps = pipeline_config.load()
    app = build_app(bot_config.load(), ps)
    await app.initialize()
    await app.start()
    await post_init(app)
    await app.updater.start_polling(poll_interval=0.05, timeout=1)
    try:
        await asyncio.to_thread(scenario, fake, clip, ps.jobs_dir)
        print("ALL GOOD")
    except BaseException:
        traceback.print_exc()
        print("last bot calls:")
        for m, f, _ in fake.calls[-12:]:
            print("  ", m, {k: str(v)[:90] for k, v in f.items() if k in ("text", "caption", "message_id", "_mid")})
        raise
    finally:
        await app.updater.stop()
        await app.stop()
        await post_stop(app)
        await app.shutdown()
        fake.stop()


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1])))
