"""The edit screen with the real pipeline (fake Telegram). Run inside the Docker image:

    docker compose run --rm -e REEL_EDITOR=auto reels python -m tests.e2e_editor /app/jobs/in/clip.mp4 [more clips]

Makes a draft, opens the edit screen as the owner's page would, waits for the preview video, changes the reel and
checks the new draft. With HOLD=<seconds> the server then stays up (for a browser test); it prints its address."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
import traceback
from pathlib import Path

import httpx

from tests.fake_services import FakeServices
from tests.test_editor import signed

OWNER = 42


def scenario(fake: FakeServices, clips: list[Path], jobs_dir: Path, address: str) -> None:
    from pipeline import media
    http = httpx.Client(base_url=address, timeout=60, trust_env=False)

    def call(action, want=200, **body):
        res = http.post(f"api/{action}", json={"job": job, **body}, headers={"Authorization": "tma " + signed()})
        assert res.status_code == want, res.text
        return res.json()

    fake.wait_for(lambda m, f, _: "מסך העריכה מחובר" in f.get("text", ""), timeout=30)
    if len(clips) == 1:
        fake.send_video(OWNER, clips[0], caption="ריל קצר")
    else:
        for clip in clips:
            fake.send_video(OWNER, clip, album="a1")
    fake.choose(OWNER, "free")
    fake.approve(OWNER)
    mark = len(fake.calls)
    fake.wait_for(lambda m, f, _: m == "sendVideo", timeout=900)
    job = next(p.name for p in jobs_dir.iterdir() if (p / "state.json").exists())
    print("✓ draft 1", job)

    started = time.monotonic()
    while True:
        status = call("status")
        if status.get("preview", {}).get("done"):
            break
        assert time.monotonic() - started < 300, status
        time.sleep(0.5)
    shown = call("open")
    assert shown["proxy"], status
    windows = shown["proxy"]["windows"]
    seconds = windows[-1]["at"] + windows[-1]["hi"] - windows[-1]["lo"]
    path = jobs_dir / job / json.loads((jobs_dir / job / "proxy.json").read_text())["file"]
    info = media.probe(path)
    assert (info.width, info.height) == (360, 640) and abs(info.duration - seconds) < 0.3, (info, seconds)
    part = http.get(shown["media"] + "video", headers={"Range": "bytes=0-99"})
    assert part.status_code == 206 and len(part.content) == 100, part
    still = http.get(shown["media"] + "still", params={"at": "0.50"})
    assert still.content[:2] == b"\xff\xd8", still
    print(f"✓ preview: {seconds:.0f} s, {path.stat().st_size / 1e6:.1f} MB, {len(windows)} windows")
    if os.environ.get("HOLD"):
        print("READY", address, job, flush=True)
        time.sleep(float(os.environ["HOLD"]))
        return

    shots = [{k: s[k] for k in ("id", "start", "end")} for s in shown["shots"]]
    shots[-1]["end"] = round(shots[-1]["end"] - 1, 3)
    shots = shots[::-1]
    lines = {str(shown["lines"][0]["id"]): "EDITED " + shown["lines"][0]["text"]} if shown["lines"] else {}
    mark = len(fake.calls)
    call("apply", version=shown["version"], shots=shots, lines=lines, hook="כותרת חדשה", caption="מהמסך #mtb", cover=1.5)
    _, (_, draft, _) = fake.wait_for(lambda m, f, _: m == "sendVideo", timeout=900, after=mark)
    assert "טיוטה 2" in draft["caption"] and "מהמסך #mtb" in draft["caption"], draft["caption"]
    again = call("open")
    want = sum((s["end"] - s["start"]) for s in shots)
    got = media.probe(jobs_dir / job / "draft.mp4").duration
    assert abs(got - want) < 0.3, (got, want)
    page = (jobs_dir / job / "hf" / "index.html").read_text(encoding="utf-8")
    assert "כותרת חדשה" in page and (not lines or "EDITED" in page)
    assert again["cover"] == 1.5 and again["number"] == 2, again
    print(f"✓ shots, captions, title, post text and cover in one render: {got:.1f} s")

    call("publish", version=again["version"])
    started = time.monotonic()
    while (status := call("status"))["status"] != "published":
        assert status["status"] == "publishing" and time.monotonic() - started < 60, status
        time.sleep(0.5)
    assert fake.ig["containers"]["c1"]["caption"] == "מהמסך #mtb" and not (jobs_dir / job).exists()
    print("✓ published from the screen:", status["link"])


async def main(clips: list[Path]) -> None:
    fake = FakeServices.start()
    port = int(os.environ.get("EDITOR_PORT", "8080"))
    address = f"http://127.0.0.1:{port}/"
    os.environ.update(TELEGRAM_BOT_TOKEN="123:fake", TELEGRAM_ALLOWED_USER_ID=str(OWNER), TELEGRAM_API_URL=fake.url,
                      TELEGRAM_LOCAL_MODE="0", EDITOR_URL=address, EDITOR_PORT=str(port), IG_ACCESS_TOKEN="fake",
                      IG_USER_ID="1", IG_GRAPH_URL=f"{fake.url}/graph", IG_RUPLOAD_URL=f"{fake.url}/rupload")
    from bot import logs
    logging.basicConfig(level=logging.INFO, format=logs.FORMAT)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
    logs.keep()                                   # RUN_DIR/logs/bot.log shows what the log says about all this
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
        await asyncio.to_thread(scenario, fake, clips, ps.jobs_dir, address)
        print("ALL GOOD")
    except BaseException:
        traceback.print_exc()
        for m, f, _ in fake.calls[-12:]:
            print("  ", m, {k: str(v)[:90] for k, v in f.items() if k in ("text", "caption")})
        raise
    finally:
        await app.updater.stop()
        await app.stop()
        await post_stop(app)
        await app.shutdown()
        fake.stop()


if __name__ == "__main__":
    asyncio.run(main([Path(p) for p in sys.argv[1:]]))
