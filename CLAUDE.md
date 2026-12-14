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

- `Dockerfile` – Ubuntu 24.04: ffmpeg, yt-dlp (pip), whisper.cpp (built from source, `WHISPER_NATIVE=ON` = tuned for the building CPU), Node 22 + `hyperframes` + its pinned chrome-headless-shell, Claude Code CLI, GSAP + Heebo font vendored to `/opt/velogrip/vendor` (no CDN at render time). Runs as user `app` (uid = build arg `APP_UID` from `.env`, default 1000; on srv1515969 the user `komodo` is 1001); `docker/entrypoint.sh` fixes volume ownership and drops privileges.
- `docker-compose.yml` – service `reels`; volumes `./jobs`, `./models`, `./assets`. Subcommands: `doctor`, `download-models`, `reel <source> [options]`.
- `pipeline/` – `run.py` (CLI + `prepare()`/`draft()` used by the bot), `download.py`, `media.py` (ffprobe/ffmpeg), `transcribe.py` (whisper.cpp JSON → words, hallucination filter; word starts from DTW token alignment `-dtw large.v3.turbo -nfa`, ~0.1 s accurate; VAD off by default because whisper.cpp's VAD time mapping put the first word after a pause up to 6 s early — measured in a test with speech at known times in brown noise; Hebrew clips get a vocabulary hint `--prompt` (`WHISPER_PROMPT`: "או או, איי איי איי, … סעמק …") so exclamations and slang are not dropped or misheard; on wind noise whisper can recite the hint, `echoes_prompt` catches that and transcription runs again without it), `editor.py` (Claude prompt + `--json-schema`), `plan.py` (EditPlan validation, time mapping, no-AI fallback), `compose.py` (HyperFrames HTML), `render.py`, `jobs.py` (job folders, `sweep_stale`).
- `pipeline/reference.py` – style analysis of someone else's reel ("סגנון <link>", `/style <link>`, or a video captioned "סגנון"): download, transcript (any language), scene cuts (ffmpeg `select=gt(scene,0.3)`), frame sheets (6x5, a frame every 0.5 s, time in the corner). The bot (`run_style`) sends the report, transcript and sheets as files (not photos, so Telegram keeps the detail) and deletes the job; no `state.json`, nothing is published. The owner passes the results on to tune the template (`compose.py`).
- `pipeline/music.py` – music under the reel. Sources: the owner's track for this job (`jobs/<id>/music_upload.<ext>` + `.json` with its name; the plan says `"uploaded"`) or the library `MUSIC_DIR/library/<name>.<ext>` (the file name is the mood; the editor picks one by name only when the instruction/feedback asks for music). `prepare_track`: loop/cut to the reel length, `loudnorm` to -12 LUFS, `music_volume` between sentences and ×0.4 (-8 dB) while someone speaks (raised from -16 LUFS / ×0.25: on a real draft the music was barely audible under talk) (speech stretches from the transcript's word times mapped to reel time, pauses < 1.2 s joined, 0.35 s ramps; no ducking when the footage is muted), fade in/out → `music.m4a`, played by HyperFrames at volume 1. Bot: an audio file as a reply to a draft re-edits it with the track; with the caption "ספרייה <name>" it goes into the library; otherwise it waits in `MUSIC_DIR/next/` and the bot asks where it goes: a button per open draft (draft/scheduled, newest first, labelled with the date and instruction; the track moves into that job and it is re-edited with it), ⏭️ the next video, 📚 the library, 🗑️ drop it. `/music` lists the library, `/music מחק <name>`, `/music בטל`. A link instead of a file: "מוזיקה <link>" (the link right after the word, else it is a reel instruction with a video link) or "ספרייה <name> <link>" — `download.fetch_audio` (yt-dlp `-x --audio-format mp3`, ≤ 15 min) on the VPS; works for YouTube, SoundCloud and direct audio links; a bare link to Pixabay Music / SoundCloud / an audio file is a song without the word. When a site blocks bots (Cloudflare, HTTP 403) yt-dlp runs once more with `--impersonate chrome` (curl-cffi, `download._ytdlp`, also for video links); Pixabay pages download that way (verified on the VPS). The draft's 🎵 button opens a menu: library tracks (✅ choose, ▶️ listen = `send_audio`), "my track" when one was uploaded, 🔇 no music, and Pixabay search links by style (`texts.MUSIC_CATEGORIES`, URL buttons; also under `/music`). A music choice, or a bare audio reply to a draft, is a revise with `Task.music` set: the saved plan is reused with only `music` changed (`plan_override`), no AI call, and the owner's caption is kept. Which part of the song: plan `music_start` (seconds, `"loudest"`, or null = from the top / the time sent with the track, kept in `music_upload.json` `start`); `music.resolve_start` → `prepare_track(start=…)` trims after loudnorm (past the end → the last stretch); `"loudest"` = the reel-long window with the most energy from a 0.5 s RMS scan (`loudest_start`), usually the chorus/drop. Set by a time as the track's caption ("1:20", "מ-1:20", "45", "פזמון"; also "מוזיקה <link> 1:20"), or ✂️ in the 🎵 menu (⏮️ / 🔥 / 0:30 / 1:00 / 1:30 buttons or a typed time, awaiting `music_start`; 🎧 קטעים לבחירה sends reel-long MP3 pieces — the strongest first, then even steps, `music.previews` — each with ✅ `mpt:<job>:<s>`; 🎧 השיר המלא sends the whole track to listen to and type a time); a new track resets it, a 🔁 re-edit with the same track keeps it; the draft shows "(מ-1:20)". CLI: `--music-start`. Callback data carries the library index + a 4-hex name hash, so a menu shown before the library changed says so instead of picking the wrong track. `./music` is a writable volume outside git.
- Several clips → one reel: `run.prepare_many` (≤ 10 clips, ≤ 15 min together) saves `clip_<i>.<ext>`, puts them back to back on one timeline (`meta.json` `clips`: file, info, offset, contact sheet), transcribes one WAV of all the sound (`media.timeline_audio`, silence for a clip without sound, each exactly as long as its video) and makes `contact_<n>.jpg` per clip labelled "C<n> <timeline time>". Everything downstream (plan, captions, ducking) works in timeline time; `editor.multi_brief` swaps the source section and the segment rules (order = story: hook shot first, cut on action, short action shots, every useful clip, no repeats; per-segment `focus` for horizontal clips); `plan.from_dict(keep_order=True)` keeps the editor's order (overlaps trimmed to the longest free part, back-to-back pieces joined); `run.cut_list` → `media.cut_pieces` takes each piece from its own file (split at clip boundaries; vertical clips always fill the frame, horizontal ones follow `framing`/`focus`; silent clips get silence). No-AI fallback: an equal share of every clip (`plan.fallback_clips`). Bot: an album (`media_group_id`) becomes one job `ALBUM_WAIT` s after its last video (caption = instruction); or "כמה סרטונים …" / `/multi` gathers videos and links (other text adds to the instruction) until 🎬 ערוך / "סיימתי" (✖️ / `/cancel` deletes them); `Task.sources`. CLI: several sources. Tested: `tests/test_multi.py`, `tests/e2e_multi.py` (real pipeline, album + re-edit + gathering).
- `pipeline/publish.py` – Instagram resumable upload → wait for FINISHED → media_publish → permalink (`IG_GRAPH_URL` / `IG_RUPLOAD_URL` override the hosts for tests).
- `bot/` – python-telegram-bot 22 (`python -m bot`, compose service `bot`). `app.py`: owner-only — `only_owner` runs before every handler: exactly one `TELEGRAM_ALLOWED_USER_ID` (the bot refuses to start otherwise), private chat only, everything else dropped silently, groups/channels are left (`tests/test_bot_auth.py`); one asyncio worker runs the pipeline in a thread (one job at a time), status message shows step n/6, an overall bar + %, the step's own % where the tool reports it (whisper `-pp`, ffmpeg `-progress`, HyperFrames `@hf-progress` lines, yt-dlp) and elapsed time (`progress.py`, redrawn every 5 s; tools' output is streamed by `media.run(on_line=…)`); the draft says how long it took, draft video with buttons (publish → confirm, schedule, edit caption, re-edit, delete). Per-job state in `jobs/<id>/state.json` (`state.py`), so schedules survive restarts (`recover()` re-arms them, publishes missed ones, reports interrupted work). Hourly `sweep()` deletes drafts older than `DRAFT_TTL_HOURS`. `timeparse.py` parses "19:00", "מחר 19:00", "שישי 8:30", "14/12 19:00", "בעוד 2 שעות" (Asia/Jerusalem). Texts in `texts.py`.
- Cloud Bot API limits: download 20 MB, upload 50 MB (bigger drafts get a 720p preview for Telegram; Instagram gets the full file). With the `bigfiles` compose profile (local `telegram-bot-api`, shared volume) the download limit is 2 GB: the server runs as `APP_UID` (it saves files mode 600, so as its own uid 101 the bot could not read them), the bot copies the file straight from the volume and deletes the server's copy, and `deploy.sh` also updates that service when it is running (not yet verified on the VPS).
- `deploy/` – deployment on the VPS. `install.sh` (once, with sudo) installs systemd units: `velogrip-deploy-poll.timer` runs `deploy.sh` with `AUTO=1` every 2 min and deploys only if `origin/main` moved; `velogrip-deploy.path` runs it when the bot drops `run/deploy/request.json` (`/deploy`). `deploy.sh`: fetch → refuse if not on main or the checkout has local changes → fast-forward → tag `:previous` → build (`GIT_COMMIT` → `APP_VERSION`, shown by `/version`) → smoke import → `up -d bot` → wait for "bot ready" → on any failure `git reset` + restore `:previous`. If the merge changed `deploy.sh` itself, the new version finishes that same deploy (`DEPLOY_CONTINUE_FROM`, after a `bash -n` check), so changes to the deploy steps apply at once; the local Bot API server (`bigfiles`) is updated too when it runs. A failed commit is remembered (`failed_commit`) so the timer does not retry it every 2 minutes; `/deploy` retries it. Results in `run/deploy/result.json`, reported once by the bot (`report_deploy`). The bot never gets Docker or git access.
- **Merging to `main` deploys to the VPS within ~2 minutes.** Only merge what is tested.
- `assets/brand.json` (colours, handle), optional `assets/logo.png`.
- Tests: `bash tests/test_deploy.sh`; `python3 -m unittest discover -s tests -t .` (no ffmpeg/whisper needed; needs `requirements.txt`). End to end with fake Telegram + Instagram (`tests/fake_services.py`), inside the image: `docker compose run --rm -v ./tests:/app/tests reels python -m tests.e2e_bot /app/jobs/in/clip.mp4`.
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
5. [x] Telegram bot: owner-only, queue, approval buttons, publish, scheduling, cleanup, compose service with `restart: unless-stopped` (tested end to end against fakes).
6. [ ] On the VPS: bot token + user id in `.env`, `docker compose up -d bot`, first real reel. Not yet verified: real Telegram, real Instagram publish (run `ig_reel_test.py` first), the `bigfiles` local Bot API server.
7. [x] Auto-deploy on merge to main + `/deploy` + rollback (tested with a local git remote and fake docker: `bash tests/test_deploy.sh`). Not yet verified on the VPS itself (systemd units, real `docker compose`).
8. [x] Music from an audio message / library with ducking under speech (tested end to end against fakes with the real pipeline).
9. [ ] Ideas: keep published MP4s for N days, quota check before publishing.
