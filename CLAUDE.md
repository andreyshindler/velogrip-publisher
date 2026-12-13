# velogrip-publisher

Telegram bot on VPS srv1515969 that turns raw MTB clips into captioned Instagram Reels for VeloGrip and publishes them to **@velogripmtb** after the owner approves.

## Flow

1. Owner sends a video (or a link) plus a short instruction to the bot, e.g. "30-second reel, Hebrew captions".
2. **yt-dlp** downloads links; uploaded files are taken from Telegram.
3. **whisper.cpp** transcribes (Hebrew, model `large-v3-turbo` quantized) → word-level timestamps.
4. **Claude Code** picks the best moments and writes a **HyperFrames** composition (HTML: captions, animation, VeloGrip branding).
5. **HyperFrames** renders with headless Chrome; **FFmpeg** encodes the final 9:16 MP4.
6. Bot sends the draft with inline buttons: ✅ Publish · ✏️ Edit caption · 🔁 Re-edit.
7. On ✅, publish via the Instagram Graph API (resumable upload, see `ig_reel_test.py`), reply with the permalink.
8. Delete the job folder. Optionally keep the final MP4 for N days, then delete.

## Constraints

- Every job runs in its own temp dir under `jobs/<id>/`; always cleaned up, also on failure.
- Telegram Bot API accepts uploads only up to 20 MB. Plan: run a local Telegram Bot API server (raises the limit to 2 GB) or accept links.
- No GPU; everything runs on the CPU. Process one job at a time (queue).
- Music must be baked into the MP4: the API cannot add Instagram library audio, location or link stickers.
- Instagram API limit: 100 published posts per 24h (check `/content_publishing_limit`).

## Instagram / Meta setup (done)

- Meta app: **VeloGrip Reels** (ID 4491192414524086), business portfolio **Bike-instructor**, unpublished/dev mode.
- System user `velogrip-reels-bot` (Employee) with Content access to @velogripmtb and Develop access to the app.
- Token: system-user token, never expires, scopes `instagram_basic`, `instagram_content_publish`.
- Host: `graph.facebook.com/v25.0`, video upload via `rupload.facebook.com/ig-api-upload/v25.0/<container_id>`.

## Secrets

`.env` (never committed, chmod 600):

```
IG_ACCESS_TOKEN=
IG_USER_ID=17841455829983821
TELEGRAM_BOT_TOKEN=
TELEGRAM_ALLOWED_USER_ID=
```

Only the owner's Telegram user ID may use the bot.

## Status / next steps

1. [ ] Run `python3 ig_reel_test.py` (token check), then `--publish test.mp4` to confirm publishing works without App Review.
2. [ ] Install script for the toolchain (ffmpeg, yt-dlp, whisper.cpp + model, Node + HyperFrames + Chrome deps); check disk/RAM first (`df -h`, `free -h`, `nproc`).
3. [ ] Telegram bot skeleton: auth by user ID, job queue, temp dirs, cleanup.
4. [ ] Pipeline: download → transcribe → compose → render.
5. [ ] Approval buttons + publish + scheduling.
6. [ ] systemd service.
