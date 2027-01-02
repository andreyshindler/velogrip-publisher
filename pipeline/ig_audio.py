"""Songs from Instagram itself (the Audio API, June 2026): search, listen, and attach one when the reel is published.

    GET  /ig_audio?audio_type=music&user_id=…[&search_query=…]     without words: what is trending now
    POST /{ig-user-id}/media  audio_configuration={"audio_id", "audio_volume", "video_volume"}

Instagram mixes such a song in by itself, from its first second and at one volume for the whole reel. So the draft
plays it just like that, and what is uploaded is the same reel without the music (run.draft writes publish.mp4).
Only songs whose file Instagram lets us download are offered: the owner has to hear what will be published, and the
cuts need the beat.
"""

from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import requests

from .publish import IGConfig, PublishError, _api

log = logging.getLogger(__name__)

MAX_SONG_BYTES = 60_000_000
MAX_SONGS = 12           # looked at per search
FIELDS = "audio_id,title,display_artist,duration_in_ms,download_url"


@dataclass(frozen=True)
class Song:
    id: str
    title: str
    artist: str
    seconds: float
    url: str                 # the file; the address works for about a day

    @property
    def name(self) -> str:
        return " - ".join(filter(None, (self.title, self.artist))) or "שיר מאינסטגרם"


def _song(row: dict) -> Song | None:
    """None without a file: "download_url" is null for some songs."""
    song_id, url = str(row.get("audio_id") or row.get("id") or ""), str(row.get("download_url") or "")
    if not song_id or not url.startswith("http"):
        return None
    try:
        seconds = float(row.get("duration_in_ms") or 0) / 1000
    except (TypeError, ValueError):
        seconds = 0.0
    return Song(song_id, str(row.get("title") or "").strip()[:80],
                str(row.get("display_artist") or "").strip()[:60], seconds, url)


def _rows(data: dict) -> list[dict]:
    """The songs in a reply: {"audio": [...]}; any other list of songs is taken too, the documentation shows none."""
    lists = [data.get("audio"), *data.values()]
    return next((rows for found in lists if isinstance(found, list)
                 and (rows := [r for r in found if isinstance(r, dict) and (r.get("audio_id") or r.get("id"))])), [])


def _with_file(s: requests.Session, cfg: IGConfig, row: dict) -> Song | None:
    """The search may leave the file out; the song's own details have it."""
    found = _song(row)
    song_id = str(row.get("audio_id") or row.get("id"))
    if found or not re.fullmatch(r"\w+", song_id):
        return found
    try:
        details = _api(s, "GET", f"{cfg.graph}/{song_id}", cfg, params={"user_id": cfg.user_id, "fields": FIELDS},
                       retries=0)
    except PublishError as exc:
        log.warning("no details of Instagram song %s: %s", song_id, exc)
        return None
    return _song({**row, **details, "audio_id": song_id})


def search(cfg: IGConfig, words: str = "", session: requests.Session | None = None) -> list[Song]:
    """Songs that fit the words (English works best), or the trending ones. Raises PublishError with Instagram's
    reason when the account may not use this."""
    s = session or requests.Session()
    params = {"audio_type": "music", "user_id": cfg.user_id}
    if words:
        params["search_query"] = words
    data = _api(s, "GET", f"{cfg.graph}/ig_audio", cfg, params=params)
    rows = _rows(data)
    with ThreadPoolExecutor(4) as pool:
        found = [song for song in pool.map(lambda row: _with_file(s, cfg, row), rows[:MAX_SONGS]) if song]
    log.info("Instagram songs for %r: %d, %d of the first %d can be downloaded (reply: %s; a song: %s)",
             words or "trending", len(rows), len(found), MAX_SONGS,
             ", ".join(f"{k}[{len(v)}]" if isinstance(v, list) else k for k, v in data.items()) or "empty",
             ", ".join(rows[0]) if rows else "-")           # names of fields only
    return found


def fetch(song: Song, target: Path) -> Path:
    """The song's file. The address is Instagram's own storage: it gets no token."""
    try:
        with requests.get(song.url, stream=True, timeout=60) as r:
            r.raise_for_status()
            size = 0
            with target.open("wb") as fh:
                for block in r.iter_content(1 << 16):
                    size += len(block)
                    if size > MAX_SONG_BYTES:
                        raise PublishError("the song's file is too big")
                    fh.write(block)
    except requests.RequestException as exc:
        target.unlink(missing_ok=True)
        raise PublishError(f"could not download the song: {type(exc).__name__}") from exc
    except PublishError:
        target.unlink(missing_ok=True)
        raise
    return target
