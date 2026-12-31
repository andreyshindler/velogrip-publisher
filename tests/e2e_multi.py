"""End-to-end: several clips → one reel, with the real pipeline and fake Telegram. Inside the Docker image:

    docker compose run --rm -e REEL_EDITOR=auto reels python -m tests.e2e_multi a.mp4 b.mp4 c.mp4

Sends the clips as an album (one draft from all of them), re-edits it, then gathers two clips after
"כמה סרטונים" and finishes with "סיימתי".
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import traceback
from pathlib import Path

from pipeline.media import probe
from tests.fake_services import FakeServices

OWNER = 42


def scenario(fake: FakeServices, clips: list[Path], jobs_dir: Path) -> None:
    def draft_after(mark):
        return fake.wait_for(lambda m, f, _: m == "sendVideo", after=mark, timeout=1200)

    def buttons(fields) -> dict:
        markup = json.loads(fields["reply_markup"])
        return {b["callback_data"].split(":")[0]: b["callback_data"] for row in markup["inline_keyboard"] for b in row}

    mark = len(fake.calls)
    for i, clip in enumerate(clips):
        fake.send_video(OWNER, clip, caption="ריל מכל הקליפים" if i == 0 else "", album="e2e-album")
    fake.choose(OWNER, "action", after=mark)
    _, (_, board, _) = fake.wait_for(lambda m, f, _: m == "sendMessage" and '"sb:' in (f.get("reply_markup") or ""),
                                     after=mark, timeout=1200)
    reorder = json.loads(board["reply_markup"])["inline_keyboard"][1][0]["callback_data"]
    count = sum(1 for line in board["text"].splitlines() if line[:1].isdigit())
    assert count >= 2, board["text"]
    fake.press(OWNER, reorder, board["_mid"])                      # the owner turns the order around
    fake.wait_for(lambda m, f, _: "מספרי השוטים" in (f.get("text") or ""), after=mark)
    again = len(fake.calls)
    fake.send_text(OWNER, " ".join(str(n) for n in range(count, 0, -1)))
    fake.approve(OWNER, after=again)
    print(f"✓ storyboard: {count} shots, reversed by the owner")
    _, (_, draft1, files) = draft_after(mark)
    assert files.get("video", 0) > 10_000, files
    assert any(f"קיבלתי {len(clips)} סרטונים" in t for t in fake.bot_texts(mark)), fake.bot_texts(mark)
    job_id = buttons(draft1)["pub"].split(":")[1]
    job = jobs_dir / job_id
    meta = json.loads((job / "meta.json").read_text())
    assert len(meta["clips"]) == len(clips), meta
    assert all((job / f"contact_{n}.jpg").exists() for n in range(1, len(clips) + 1))
    plan = json.loads((job / "plan.json").read_text())
    info = probe(job / "draft.mp4")
    assert (info.width, info.height) == (1080, 1920), info
    print(f"✓ album → one draft: {len(clips)} clips, {len(plan['segments'])} segments, {info.duration:.1f}s")

    mark = len(fake.calls)
    fake.press(OWNER, buttons(draft1)["re"], draft1["_mid"])
    fake.wait_for(lambda m, f, _: "מה לשנות" in (f.get("text") or ""), after=mark)
    fake.send_text(OWNER, "קצר יותר")
    fake.approve(OWNER, after=mark)
    _, (_, draft2, _) = draft_after(mark)
    assert "טיוטה 2" in draft2["caption"], draft2["caption"]
    print("✓ re-edit of the several-clip draft")

    mark = len(fake.calls)
    fake.send_text(OWNER, "כמה סרטונים ריל של 10 שניות")
    fake.wait_for(lambda m, f, _: "ריל מכמה סרטונים" in (f.get("text") or ""), after=mark)
    for clip in clips[:2]:
        fake.send_video(OWNER, clip)
    fake.wait_for(lambda m, f, _: "📥 2 סרטונים" in (f.get("text") or ""), after=mark)
    fake.send_text(OWNER, "סיימתי")
    fake.choose(OWNER, "free", after=mark)
    fake.approve(OWNER, after=mark)
    _, (_, draft3, _) = draft_after(mark)
    job3 = jobs_dir / buttons(draft3)["pub"].split(":")[1]
    assert len(json.loads((job3 / "meta.json").read_text())["clips"]) == 2
    assert json.loads((job3 / "state.json").read_text())["instruction"] == "ריל של 10 שניות"
    print("✓ gathered clips → one draft")


async def main(clips: list[Path]) -> None:
    fake = FakeServices.start()
    os.environ.update(TELEGRAM_BOT_TOKEN="123:fake", TELEGRAM_ALLOWED_USER_ID=str(OWNER),
                      TELEGRAM_API_URL=fake.url, TELEGRAM_LOCAL_MODE="0")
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
        await asyncio.to_thread(scenario, fake, clips, ps.jobs_dir)
        print("ALL GOOD")
    except BaseException:
        traceback.print_exc()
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
    asyncio.run(main([Path(p) for p in sys.argv[1:]]))
