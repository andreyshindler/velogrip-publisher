"""The web server behind the edit screen: a page that opens inside Telegram (a Mini App).

The page itself holds nothing private. Everything else needs proof that the owner opened it:
- API calls carry Telegram's signed initData (an HMAC made with the bot token), and its user must be the one
  TELEGRAM_ALLOWED_USER_ID;
- pictures, sound and video cannot carry a header, so their addresses have a signature of their own, for one job
  and a few hours.
Apart from the page, /logs gives the bot's log to whoever holds LOGS_TOKEN (bot/logs.py; off without one).

nginx on the VPS serves it over HTTPS (deploy/editor.sh). Until EDITOR_URL really reaches this process, `live` is
False and the bot keeps its chat buttons. A request that came in through that address proves it (the phone uses the
same way in); asking ourselves (`reachable`) is not enough, because a container often cannot reach its own server's
public address.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import httpx
from aiohttp import web
from telegram import InlineKeyboardButton, WebAppInfo

from pipeline import music as music_lib
from pipeline import run as pipeline
from pipeline.jobs import Job

from . import logs, prefs, texts

log = logging.getLogger("bot.web")

STATIC = Path(__file__).parent / "static"
JOB_ID = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{6}$")
SESSION_HOURS = 12            # how long after opening it the page may still talk to the bot
NONCE = secrets.token_hex(8)  # tells this process from anything else that answers at EDITOR_URL
HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self' https://telegram.org; style-src 'self'; font-src 'self'; "
        "img-src 'self'; media-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; "
        "frame-ancestors https://web.telegram.org https://*.web.telegram.org"),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}

live = False                  # EDITOR_URL was seen to reach this process
_arrived = ""                 # the EDITOR_URL a request came in through (kept in prefs.json over restarts)


def url() -> str:
    address = os.environ.get("EDITOR_URL", "").strip()
    return address and address.rstrip("/") + "/"


def button(job_id: str, label: str = "") -> InlineKeyboardButton:
    return InlineKeyboardButton(label or texts.BTN_EDITOR, web_app=WebAppInfo(f"{url()}?job={job_id}"))


def arrived(host: str) -> None:
    """Note a request by its Host header: nginx passes on the site's name, anything on the VPS itself has another."""
    global _arrived
    if url() and _arrived != url() and host.lower() == urlsplit(url()).netloc.lower():
        _arrived = url()
        if prefs.load().get("editor_seen") != _arrived:
            prefs.save(editor_seen=_arrived)


def was_reached() -> bool:
    return bool(url()) and prefs.load().get("editor_seen") == url()


# ------------------------------------------------------------------------------- who is asking
def check_init_data(raw: str, token: str, allowed: frozenset[int], now: float | None = None) -> int | None:
    """The user id in Telegram's initData when Telegram signed it, it is recent, and it is the owner's."""
    if not raw or len(raw) > 8192:
        return None
    pairs = parse_qsl(raw, keep_blank_values=True)
    fields = dict(pairs)
    given = fields.pop("hash", "")
    if len(fields) != len(pairs) - 1:             # a repeated field: not something Telegram sends
        return None
    text = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(secret, text.encode(), hashlib.sha256).hexdigest().encode(), given.encode()):
        return None
    try:
        age = (now or time.time()) - int(fields["auth_date"])
        user = json.loads(fields["user"])["id"]
    except (KeyError, TypeError, ValueError):
        return None
    return user if -300 <= age <= SESSION_HOURS * 3600 and type(user) is int and user in allowed else None


def _media_signature(token: str, job_id: str, expires: int) -> str:
    return hmac.new(b"velogrip-media:" + token.encode(), f"{job_id}|{expires}".encode(), hashlib.sha256).hexdigest()


def media_base(token: str, job_id: str) -> str:
    """The address (relative to the page) under which this job's files can be fetched for a while."""
    expires = int(time.time()) + SESSION_HOURS * 3600
    return f"m/{job_id}/{expires}-{_media_signature(token, job_id, expires)}/"


def media_allowed(token: str, job_id: str, pass_: str) -> bool:
    expires, _, given = pass_.partition("-")
    if not JOB_ID.match(job_id) or not re.fullmatch(r"\d{1,12}", expires) or int(expires) < time.time():
        return False
    return hmac.compare_digest(_media_signature(token, job_id, int(expires)).encode(), given.encode())


# ------------------------------------------------------------------------------- the server
class Server:
    """actions: an object with the coroutines open, status, apply, publish, unschedule, delete, trouble (bot/editing.py),
    each taking the job id and the request's JSON and returning JSON; they raise Refused to say no."""

    def __init__(self, settings, jobs_dir: Path, music_dir: Path, actions):
        self.settings, self.jobs_dir, self.music_dir, self.actions = settings, jobs_dir, music_dir, actions
        self.grabs = asyncio.Semaphore(2)          # ffmpeg runs for still pictures at the same time
        self.runner: web.AppRunner | None = None
        self.strangers, self.strangers_logged = 0, -60.0
        app = web.Application(client_max_size=256 * 1024, middlewares=[self._headers])
        app.router.add_get("/", self._page)
        app.router.add_get("/health", self._health)
        app.router.add_get("/logs", self._logs)
        app.router.add_get(r"/{name:(?:app\.js|app\.css)}", self._static)
        app.router.add_get(r"/fonts/{name:[a-z0-9-]+\.woff2}", self._font)
        app.router.add_post(r"/api/{action:open|status|apply|publish|unschedule|delete|trouble}", self._api)
        app.router.add_get("/m/{job}/{pass}/{name:video|draft|song|still}", self._media)
        self.app = app

    async def start(self, port: int, host: str = "0.0.0.0") -> int:
        self.runner = web.AppRunner(self.app, access_log=None)       # addresses carry signatures: not logged
        await self.runner.setup()
        site = web.TCPSite(self.runner, host, port)
        await site.start()
        return site._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self.runner:
            await self.runner.cleanup()

    @web.middleware
    async def _headers(self, request: web.Request, handler):
        arrived(request.host)
        try:
            response = await handler(request)
        except web.HTTPException as exc:
            exc.headers.update(HEADERS)
            raise
        if not response.prepared:
            response.headers.update(HEADERS)
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    async def _page(self, request):
        return web.FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    async def _static(self, request):
        return web.FileResponse(STATIC / request.match_info["name"], headers={"Cache-Control": "no-cache"})

    async def _font(self, request):
        path = Path(os.environ.get("VELOGRIP_VENDOR_DIR", "/opt/velogrip/vendor")) / "fonts" / request.match_info["name"]
        if not path.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Cache-Control": "public, max-age=604800"})

    async def _health(self, request):
        return web.json_response({"app": "velogrip-reels", "nonce": NONCE})

    def _refused(self, what: str) -> None:
        """Somebody without permission: counted, and logged at most once a minute so it cannot fill the log."""
        self.strangers += 1
        if time.monotonic() - self.strangers_logged >= 60:
            log.warning("refused %d request(s) without permission, the last one for %s", self.strangers, what)
            self.strangers, self.strangers_logged = 0, time.monotonic()

    async def _logs(self, request):
        """?name=bot|deploy&lines=300"""
        if not logs.enabled():
            raise web.HTTPNotFound()
        if not logs.allowed(request.headers.get("X-Logs-Token", "")):
            self._refused("the log")
            raise web.HTTPUnauthorized()
        name, lines = request.query.get("name", "bot"), request.query.get("lines", "300")
        if name not in logs.NAMES or not re.fullmatch(r"[0-9]{1,5}", lines):
            raise web.HTTPBadRequest()
        log.info("the %s log was read from outside (%s lines)", name, lines)
        return web.Response(text=await asyncio.to_thread(logs.tail, name, int(lines)))

    async def _api(self, request):
        scheme, _, raw = request.headers.get("Authorization", "").partition(" ")
        user = check_init_data(raw, self.settings.token, self.settings.allowed_users) if scheme == "tma" else None
        if user is None:
            self._refused("the edit screen")
            return web.json_response({"error": "auth", "message": texts.EDIT_ERRORS["auth"]}, status=401)
        try:
            body = await request.json()
        except ValueError:
            body = None
        job_id = body.get("job") if isinstance(body, dict) else None
        if not isinstance(job_id, str) or not JOB_ID.match(job_id):
            return web.json_response({"error": "gone", "message": texts.EDIT_ERRORS["gone"]}, status=404)
        if request.match_info["action"] not in ("status", "trouble"):    # every 2 seconds; logs by itself
            log.info("edit screen: %s %s", request.match_info["action"], job_id)
        try:
            data = await getattr(self.actions, request.match_info["action"])(job_id, body)
        except Refused as exc:
            log.info("edit screen: %s refused for %s: %s", request.match_info["action"], job_id, exc.key)
            return web.json_response({"error": exc.key, "message": texts.EDIT_ERRORS.get(exc.key, exc.key)},
                                     status=404 if exc.key == "gone" else 409)
        except Exception:
            log.exception("edit screen: %s failed for %s", request.match_info["action"], job_id)
            return web.json_response({"error": "server", "message": texts.EDIT_ERRORS["server"]}, status=500)
        return web.json_response(data)

    async def _media(self, request):
        job_id, name = request.match_info["job"], request.match_info["name"]
        if not media_allowed(self.settings.token, job_id, request.match_info["pass"]):
            raise web.HTTPForbidden()
        try:
            job = Job.open(self.jobs_dir, job_id)
        except FileNotFoundError:
            raise web.HTTPNotFound()
        kept = {"Cache-Control": "private, max-age=3600"}
        if name == "song":
            wanted = request.query.get("name", "")
            track = None if wanted == music_lib.UPLOADED else music_lib.find(self.music_dir, wanted)
            path = pipeline.uploaded_music(job) if wanted == music_lib.UPLOADED else track and track.path
            if not path:
                raise web.HTTPNotFound()
            return web.FileResponse(path, headers=kept)
        if name == "draft":
            path = job.file("draft.mp4")
        else:
            try:
                path = job.file(job.read_json("proxy.json")["file"])
            except (OSError, ValueError, KeyError):
                raise web.HTTPNotFound()
        if not path.is_file():
            raise web.HTTPNotFound()
        if name == "still":
            return await self._still(path, request.query.get("at", ""), kept)
        return web.FileResponse(path, headers={**kept, "Content-Type": "video/mp4"})

    async def _still(self, path: Path, at: str, headers: dict):
        if not re.fullmatch(r"\d{1,4}(\.\d{1,3})?", at):
            raise web.HTTPBadRequest()
        async with self.grabs:
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-nostdin", "-v", "error", "-ss", at, "-i", str(path), "-frames:v", "1",
                "-vf", "scale=270:480", "-q:v", "5", "-f", "mjpeg", "-",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            try:
                picture, _ = await asyncio.wait_for(proc.communicate(), 20)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                proc.kill()
                raise
        if not picture:
            raise web.HTTPNotFound()
        return web.Response(body=picture, content_type="image/jpeg", headers=headers)


class Refused(Exception):
    """The owner's request cannot be done now; key is one of texts.EDIT_ERRORS."""

    def __init__(self, key: str):
        super().__init__(key)
        self.key = key


async def reachable() -> bool:
    """Does EDITOR_URL reach this very process (through DNS, nginx and HTTPS)?"""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            answer = await client.get(url() + "health")
            return answer.status_code == 200 and answer.json().get("nonce") == NONCE
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        log.info("the bot cannot open %s from inside the container: %r", url(), exc)
        return False
