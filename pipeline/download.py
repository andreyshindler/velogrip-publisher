"""Get the footage into the job folder: copy a local file or download a link with yt-dlp."""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlsplit

from .media import PipelineError, run

URL = re.compile(r"^https?://", re.I)
MAX_BYTES = 2_000_000_000


# Sites behind Cloudflare's bot check (Pixabay) let yt-dlp in when it looks like Chrome (curl_cffi).
IMPERSONATE = ["--impersonate", "chrome", "--extractor-args", "generic:impersonate"]
_BLOCKED = ("cloudflare", "anti-bot", "impersonat", "http error 403")


def _ytdlp(args: list, **kw):
    """yt-dlp; if the site blocks bots, once more looking like a browser."""
    try:
        return run(["yt-dlp", *args], **kw)
    except PipelineError as exc:
        if not any(word in str(exc).lower() for word in _BLOCKED):
            raise
    return run(["yt-dlp", *IMPERSONATE, *args], **kw)


def fetch(source: str, dest_dir: Path, progress: Callable[[float], None] | None = None,
          stem: str = "source") -> Path:
    if URL.match(source):
        return _download(source, dest_dir, progress, stem)
    path = Path(source).expanduser()
    if not path.is_file():
        raise PipelineError(f"file not found: {source}")
    if path.stat().st_size > MAX_BYTES:
        raise PipelineError("the file is larger than 2 GB")
    target = dest_dir / f"{stem}{path.suffix.lower() or '.mp4'}"
    if path.resolve().parent == dest_dir.resolve():
        path.replace(target)          # already in the job folder (bot upload): just rename
    else:
        shutil.copy2(path, target)
    return target


def _download(url: str, dest_dir: Path, progress: Callable[[float], None] | None = None,
              stem: str = "source") -> Path:
    template = str(dest_dir / f"{stem}.%(ext)s")

    def on_line(line: str) -> bool:
        if not line.startswith("@yt "):
            return False
        done, _, total = line[4:].partition("/")
        if progress is not None and done.isdigit() and total.isdigit() and int(total) > 0:
            progress(min(1.0, int(done) / int(total)))
        return True

    _ytdlp(["--no-playlist", "--newline", "--restrict-filenames",
         "--progress-template", "download:@yt %(progress.downloaded_bytes)s/%(progress.total_bytes,progress.total_bytes_estimate)s",
         "--max-filesize", str(MAX_BYTES),
         "-f", "bv*[ext=mp4][vcodec^=avc1]+ba[ext=m4a]/bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b",
         "--merge-output-format", "mp4",
         "-o", template, url], timeout=30 * 60, on_line=on_line)
    files = [p for p in dest_dir.glob(f"{stem}.*") if not p.name.endswith((".part", ".ytdl"))]
    if not files:
        raise PipelineError("yt-dlp finished but no video was saved")
    return max(files, key=lambda p: p.stat().st_size)


AUDIO_MAX_SECONDS = 15 * 60


def fetch_audio(url: str, dest_dir: Path, stem: str = ".incoming") -> tuple[Path, str]:
    """Only the audio of a link (YouTube, SoundCloud, a direct .mp3 …) as mp3 in dest_dir.
    Returns (file, title)."""
    for old in dest_dir.glob(f"{stem}.*"):
        old.unlink(missing_ok=True)
    proc = _ytdlp(["--no-playlist", "--no-progress", "--restrict-filenames",
                "-f", "bestaudio/best", "-x", "--audio-format", "mp3", "--audio-quality", "2",
                "--max-filesize", "200M", "--match-filter", f"duration <=? {AUDIO_MAX_SECONDS}",
                "--print", "after_move:title", "-o", str(dest_dir / f"{stem}.%(ext)s"), url], timeout=15 * 60)
    files = [p for p in dest_dir.glob(f"{stem}.*") if p.suffix.lower() == ".mp3"]
    if not files:
        raise PipelineError("yt-dlp finished but no audio was saved (too long, or not a song link?)")
    title = next((line.strip() for line in reversed(proc.stdout.splitlines()) if line.strip()), "")
    return files[0], link_title(url) or title


def link_title(url: str) -> str:
    """A download link that says the song's name (Pixabay: …/audio_5d43e65cb4.mp3?filename=calm-river-12345.mp3)."""
    name = (parse_qs(urlsplit(url).query).get("filename") or [""])[0]
    name = re.sub(r"\.\w{2,4}$", "", name)
    return " ".join(re.sub(r"-\d{3,}$", "", name).replace("-", " ").replace("_", " ").split())[:60]
