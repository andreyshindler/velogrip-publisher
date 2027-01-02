"""Publish a reel to Instagram (@velogripmtb) with the Graph API resumable upload.

Same flow as ig_reel_test.py: create a REELS container → upload the bytes to rupload.facebook.com →
wait until Instagram has processed the video → media_publish → read the permalink.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import requests

log = logging.getLogger(__name__)

API_VERSION = "v25.0"
CAPTION_LIMIT = 2200
HASHTAG_LIMIT = 5        # of the app since December 2025 (the API documentation still says 30)
HASHTAG = re.compile(r"(?<!\S)#\w\S*")


class PublishError(RuntimeError):
    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code             # the Graph API's error code


@dataclass(frozen=True)
class IGConfig:
    token: str
    user_id: str
    graph: str = f"https://graph.facebook.com/{API_VERSION}"
    rupload: str = f"https://rupload.facebook.com/ig-api-upload/{API_VERSION}"

    @classmethod
    def from_env(cls) -> "IGConfig":
        token = os.environ.get("IG_ACCESS_TOKEN", "").strip()
        user_id = os.environ.get("IG_USER_ID", "").strip()
        if not token or not user_id:
            raise PublishError("IG_ACCESS_TOKEN / IG_USER_ID are missing in .env")
        return cls(token=token, user_id=user_id,
                   graph=os.environ.get("IG_GRAPH_URL", cls.graph).rstrip("/"),
                   rupload=os.environ.get("IG_RUPLOAD_URL", cls.rupload).rstrip("/"))


def clean_caption(caption: str) -> str:
    """Instagram limits: 2200 characters, 5 hashtags (the ones after them are dropped)."""
    extra = list(HASHTAG.finditer(caption))[HASHTAG_LIMIT:]
    for tag in reversed(extra):
        caption = caption[:tag.start()].rstrip(" ") + caption[tag.end():]
    return caption.strip()[:CAPTION_LIMIT]


def _api(session: requests.Session, method: str, url: str, cfg: IGConfig, *, retries: int = 2, **kwargs) -> dict:
    for attempt in range(retries + 1):
        try:
            r = session.request(method, url, headers={"Authorization": f"Bearer {cfg.token}"}, timeout=120, **kwargs)
        except requests.RequestException as exc:
            if attempt < retries:
                time.sleep(3 * (attempt + 1))
                continue
            raise PublishError(f"network error talking to Instagram: {exc}") from exc
        if r.status_code >= 500 and attempt < retries:
            time.sleep(3 * (attempt + 1))
            continue
        try:
            data = r.json() if r.content else {}
        except ValueError:
            data = {"error": {"message": r.text[:300]}}
        if r.status_code >= 400 or "error" in data:
            err = data.get("error", data)
            msg = err.get("error_user_msg") or err.get("message") if isinstance(err, dict) else str(err)
            raise PublishError(f"Instagram API error ({r.status_code}): {msg}",
                               err.get("code") if isinstance(err, dict) else None)
        return data
    raise PublishError("unreachable")


def account(cfg: IGConfig, session: requests.Session | None = None) -> dict:
    """Username and today's publishing quota."""
    s = session or requests.Session()
    acc = _api(s, "GET", f"{cfg.graph}/{cfg.user_id}", cfg, params={"fields": "username,media_count"})
    lim = _api(s, "GET", f"{cfg.graph}/{cfg.user_id}/content_publishing_limit", cfg,
               params={"fields": "quota_usage,config"})
    row = (lim.get("data") or [{}])[0]
    return {"username": acc.get("username"), "media_count": acc.get("media_count"),
            "quota_used": row.get("quota_usage", 0), "quota_total": row.get("config", {}).get("quota_total")}


def publish_reel(cfg: IGConfig, video: Path, caption: str, *, progress: Callable[[str], None] | None = None,
                 poll_every: float = 10.0, max_wait: float = 15 * 60,
                 session: requests.Session | None = None, cover: float | None = None, audio: dict | None = None) -> dict:
    """Publish (cover: the second of the video to use as its picture; audio: a song of Instagram's that it adds to
    the video, {"audio_id", "audio_volume", "video_volume"}, see ig_audio.py) and return {"media_id", "permalink"}. Raises PublishError with a readable message."""
    step = progress or (lambda _stage: None)
    s = session or requests.Session()
    size = video.stat().st_size

    step("container")
    data = {"media_type": "REELS", "upload_type": "resumable",
            "caption": clean_caption(caption), "share_to_feed": "true"}
    if cover is not None:
        data["thumb_offset"] = str(int(cover * 1000))       # milliseconds
    if audio:
        data["audio_configuration"] = json.dumps(audio)
    container = _api(s, "POST", f"{cfg.graph}/{cfg.user_id}/media", cfg, data=data)
    cid = container["id"]

    step("upload")
    with video.open("rb") as fh:
        try:
            r = s.post(f"{cfg.rupload}/{cid}", data=fh, timeout=900, headers={
                "Authorization": f"OAuth {cfg.token}", "offset": "0", "file_size": str(size)})
        except requests.RequestException as exc:
            raise PublishError(f"upload failed: {exc}") from exc
    if r.status_code >= 400:
        raise PublishError(f"upload failed ({r.status_code}): {r.text[:300]}")

    step("processing")
    deadline = time.monotonic() + max_wait
    while True:
        st = _api(s, "GET", f"{cfg.graph}/{cid}", cfg, params={"fields": "status_code,status"})
        code = st.get("status_code")
        if code == "FINISHED":
            break
        if code in ("ERROR", "EXPIRED"):
            raise PublishError(f"Instagram could not process the video: {st.get('status')}")
        if time.monotonic() > deadline:
            raise PublishError("Instagram is still processing the video after 15 minutes")
        time.sleep(poll_every)

    step("publish")
    pub = _api(s, "POST", f"{cfg.graph}/{cfg.user_id}/media_publish", cfg, data={"creation_id": cid}, retries=0)
    media_id = pub["id"]
    try:
        permalink = _api(s, "GET", f"{cfg.graph}/{media_id}", cfg, params={"fields": "permalink"}).get("permalink")
    except PublishError:
        permalink = None  # it is published; the link is a nice-to-have
    log.info("published %s %s", media_id, permalink)
    return {"media_id": media_id, "permalink": permalink}
