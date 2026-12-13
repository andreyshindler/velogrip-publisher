"""Get the footage into the job folder: copy a local file or download a link with yt-dlp."""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Callable

from .media import PipelineError, run

URL = re.compile(r"^https?://", re.I)
MAX_BYTES = 2_000_000_000


def fetch(source: str, dest_dir: Path, progress: Callable[[float], None] | None = None) -> Path:
    if URL.match(source):
        return _download(source, dest_dir, progress)
    path = Path(source).expanduser()
    if not path.is_file():
        raise PipelineError(f"file not found: {source}")
    if path.stat().st_size > MAX_BYTES:
        raise PipelineError("the file is larger than 2 GB")
    target = dest_dir / f"source{path.suffix.lower() or '.mp4'}"
    if path.resolve().parent == dest_dir.resolve():
        path.replace(target)          # already in the job folder (bot upload): just rename
    else:
        shutil.copy2(path, target)
    return target


def _download(url: str, dest_dir: Path, progress: Callable[[float], None] | None = None) -> Path:
    template = str(dest_dir / "source.%(ext)s")

    def on_line(line: str) -> bool:
        if not line.startswith("@yt "):
            return False
        done, _, total = line[4:].partition("/")
        if progress is not None and done.isdigit() and total.isdigit() and int(total) > 0:
            progress(min(1.0, int(done) / int(total)))
        return True

    run(["yt-dlp", "--no-playlist", "--newline", "--restrict-filenames",
         "--progress-template", "download:@yt %(progress.downloaded_bytes)s/%(progress.total_bytes,progress.total_bytes_estimate)s",
         "--max-filesize", str(MAX_BYTES),
         "-f", "bv*[ext=mp4][vcodec^=avc1]+ba[ext=m4a]/bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b",
         "--merge-output-format", "mp4",
         "-o", template, url], timeout=30 * 60, on_line=on_line)
    files = [p for p in dest_dir.glob("source.*") if not p.name.endswith((".part", ".ytdl"))]
    if not files:
        raise PipelineError("yt-dlp finished but no video was saved")
    return max(files, key=lambda p: p.stat().st_size)
