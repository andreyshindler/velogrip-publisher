# velogrip-publisher

Telegram bot on VPS srv1515969 that turns raw MTB clips into captioned Instagram Reels for VeloGrip and publishes them to **@velogripmtb** after the owner approves.

## Flow

1. Owner sends a video (or a link) plus a short instruction to the bot, e.g. "30-second reel, Hebrew captions".
2. **yt-dlp** downloads links; uploaded files are taken from Telegram.
3. **whisper.cpp** transcribes (Hebrew, model `large-v3-turbo` quantized) → word-level timestamps.
4. **Claude Code** (headless `claude -p`, Read tool only) looks at a frame grid (`contact.jpg`) + the transcript and returns an **edit plan** (JSON): segments, framing, hook title, corrected caption lines, IG caption + hashtags.
5. **FFmpeg** cuts and frames the segments to 1080x1920@30 (`edit.mp4`); the pipeline writes a **HyperFrames** composition from a fixed template (footage, word-highlight captions, hook, handle/logo, optional music); **HyperFrames** renders it with headless Chrome; FFmpeg finalises for Instagram (H.264 yuv420p, AAC 48 kHz, faststart).
6. Bot sends the draft with inline buttons: ✅ Publish · ✏️ Edit caption · 🔁 Re-edit.
7. On ✅, publish via the Instagram Graph API (resumable upload, see `ig_reel_test.py`), reply with the permalink.
8. Delete the job folder. Optionally keep the final MP4 for N days, then delete.

## Constraints

- Every job runs in its own temp dir under `jobs/<id>/`; always cleaned up, also on failure.
- Telegram Bot API accepts uploads only up to 20 MB. Plan: run a local Telegram Bot API server (raises the limit to 2 GB) or accept links.
- No GPU; everything runs on the CPU. Process one job at a time (queue).
- Music must be baked into the MP4: the API cannot add Instagram library audio, location or link stickers.
- Instagram API limit: 100 published posts per 24h (check `/content_publishing_limit`).

## Code layout (everything runs in Docker)

- `Dockerfile` – Ubuntu 24.04: ffmpeg, yt-dlp (pip), whisper.cpp (built from source, `WHISPER_NATIVE=ON` = tuned for the building CPU), Node 22 + `hyperframes` + its pinned chrome-headless-shell, Claude Code CLI, GSAP + Heebo font vendored to `/opt/velogrip/vendor` (no CDN at render time). Runs as user `app` (uid 1000); `docker/entrypoint.sh` fixes volume ownership and drops privileges.
- `docker-compose.yml` – service `reels`; volumes `./jobs`, `./models`, `./assets`. Subcommands: `doctor`, `download-models`, `reel <source> [options]`.
- `pipeline/` – `run.py` (CLI + `prepare()`/`draft()` used by the bot), `download.py`, `media.py` (ffprobe/ffmpeg), `transcribe.py` (whisper.cpp JSON → words, hallucination filter), `editor.py` (Claude prompt + `--json-schema`), `plan.py` (EditPlan validation, time mapping, no-AI fallback), `compose.py` (HyperFrames HTML), `render.py`, `jobs.py` (job folders, `sweep_stale`).
- `assets/brand.json` (colours, handle), optional `assets/logo.png`.
- Tests: `python3 -m unittest discover -s tests` (no ffmpeg/whisper needed).
- Bot usage: `prepare(job, source)` once per video, then `draft(job, instruction=…, feedback=…)` for every (re-)edit; the previous `plan.json` is passed to the editor with the feedback. Delete the job with `job.cleanup()` after publish/cancel; `sweep_stale()` for abandoned drafts.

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
CLAUDE_CODE_OAUTH_TOKEN=     # from `claude setup-token` on the VPS
```

See `.env.example` for optional tuning variables.

Only the owner's Telegram user ID may use the bot.

## Status / next steps

1. [ ] Run `python3 ig_reel_test.py` (token check), then `--publish test.mp4` to confirm publishing works without App Review.
2. [x] Toolchain as a Docker image (tested: build, doctor, model download, English transcription with word timings, render).
3. [x] Pipeline: download → transcribe → plan → cut → compose → render (tested end to end with `REEL_EDITOR=auto` and a mocked Claude reply).
4. [ ] On the VPS: `docker compose build`, `download-models`, `claude setup-token` → `.env`, then a real Hebrew clip with the Claude editor. Not yet verified: Hebrew transcription quality on real speech, the real Claude editor call, render time on the VPS CPU.
5. [ ] Telegram bot: auth by user ID, job queue (one at a time), local Bot API server for >20 MB uploads, cleanup.
6. [ ] Approval buttons + publish (move `ig_reel_test.py` logic into `pipeline/publish.py`) + scheduling.
7. [ ] Run as a compose service with `restart: unless-stopped`.
