"""What Instagram tells about published reels: views, how long they were watched, saves, shares.

    GET /{media-id}/insights?metric=…      needs instagram_manage_insights
    GET /{ig-user-id}/media                the account's posts (instagram_basic is enough)

Instagram updates these numbers up to 48 hours late. A number it does not have yet is missing, not 0."""

from __future__ import annotations

import logging
from datetime import datetime

import requests

from .publish import IGConfig, PublishError, _api

log = logging.getLogger(__name__)

# ig_reels_avg_watch_time: milliseconds; reels_skip_rate: percent of the views that left in the first 3 seconds
NAMES = {"views": "views", "reach": "reach", "likes": "likes", "comments": "comments", "saved": "saved",
         "shares": "shares", "ig_reels_avg_watch_time": "watch_ms", "reels_skip_rate": "skip"}
BAD_REQUEST, EXPIRED = 100, 190      # Graph API error codes


class NoAccess(PublishError):
    """The token may not read insights."""


def _values(data: dict) -> dict[str, float]:
    found = {}
    for row in data.get("data") or []:
        name = NAMES.get(row.get("name"))
        value = ((row.get("values") or [{}])[0] or {}).get("value", (row.get("total_value") or {}).get("value"))
        if name and isinstance(value, (int, float)) and not isinstance(value, bool):
            found[name] = value
    return found


def metrics(cfg: IGConfig, media_id: str, session: requests.Session | None = None) -> dict[str, float]:
    """→ {"views", "reach", "likes", "comments", "saved", "shares", "watch_ms", "skip"}, without what is missing."""
    s = session or requests.Session()

    def ask(names) -> dict[str, float]:
        return _values(_api(s, "GET", f"{cfg.graph}/{media_id}/insights", cfg, params={"metric": ",".join(names)}))
    try:
        return ask(NAMES)
    except PublishError as exc:
        if exc.code == 10 or 200 <= (exc.code or 0) < 300:
            raise NoAccess(str(exc), exc.code) from exc
        if exc.code != BAD_REQUEST:
            raise
        first = exc
    found, worked = {}, False            # one metric it does not know fails the whole request: one at a time
    for name in NAMES:
        try:
            found.update(ask([name]))
            worked = True
        except PublishError as exc:
            if exc.code != BAD_REQUEST:
                raise
            log.info("no %s for %s: %s", name, media_id, exc)
    if not worked:
        raise first
    return found


def exists(cfg: IGConfig, media_id: str) -> bool:
    try:
        _api(requests.Session(), "GET", f"{cfg.graph}/{media_id}", cfg, params={"fields": "id"})
    except PublishError as exc:
        return exc.code != BAD_REQUEST
    return True


def recent(cfg: IGConfig) -> list[dict]:
    """The account's latest reels, newest first: {"id", "link", "at" (unix time), "caption"}."""
    data = _api(requests.Session(), "GET", f"{cfg.graph}/{cfg.user_id}/media", cfg, params={
        "fields": "id,caption,media_product_type,permalink,timestamp", "limit": "50"})
    reels = []
    for row in data.get("data") or []:
        if row.get("media_product_type") != "REELS" or not row.get("id"):
            continue
        try:
            at = datetime.strptime(str(row.get("timestamp")), "%Y-%m-%dT%H:%M:%S%z").timestamp()
        except ValueError:
            continue
        reels.append({"id": str(row["id"]), "link": row.get("permalink") or "", "at": at,
                      "caption": row.get("caption") or ""})
    return reels
