"""A tiny fake of the Telegram Bot API and the Instagram Graph API, for tests without network.

    server = FakeServices.start()
    TELEGRAM_API_URL=server.url  TELEGRAM_LOCAL_MODE=0
    IG_GRAPH_URL=server.url/graph  IG_RUPLOAD_URL=server.url/rupload
"""

from __future__ import annotations

import email
import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BOT_USER = {"id": 999, "is_bot": True, "first_name": "Fake", "username": "fake_bot",
            "can_join_groups": False, "can_read_all_group_messages": False, "supports_inline_queries": False}


def _parse_body(content_type: str, body: bytes) -> tuple[dict, dict]:
    """Returns (fields, files{name: size})."""
    if not body:
        return {}, {}
    if content_type.startswith("application/json"):
        return json.loads(body), {}
    if content_type.startswith("application/x-www-form-urlencoded"):
        return {k: v[0] for k, v in urllib.parse.parse_qs(body.decode()).items()}, {}
    if content_type.startswith("multipart/form-data"):
        msg = email.message_from_bytes(f"Content-Type: {content_type}\r\n\r\n".encode() + body)
        fields, files = {}, {}
        for part in msg.get_payload():
            name = part.get_param("name", header="content-disposition")
            payload = part.get_payload(decode=True) or b""
            if part.get_filename():
                files[name] = len(payload)
            else:
                fields[name] = payload.decode("utf-8", "replace")
        return fields, files
    return {}, {}


class FakeServices:
    def __init__(self):
        self.lock = threading.Condition()
        self.updates: list[dict] = []
        self.next_update = 1
        self.next_message = 100
        self.calls: list[tuple[str, dict, dict]] = []     # (method, fields, files)
        self.files: dict[str, Path] = {}
        self.local_files = False        # like `telegram-bot-api --local`: getFile returns an absolute path
        self.ig: dict = {"containers": {}, "published": [], "uploads": {}}
        self.httpd: ThreadingHTTPServer | None = None

    # ---- lifecycle -------------------------------------------------------------------------
    @classmethod
    def start(cls) -> "FakeServices":
        fake = cls()
        handler = type("H", (_Handler,), {"fake": fake})
        fake.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=fake.httpd.serve_forever, daemon=True).start()
        return fake

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def stop(self):
        self.httpd.shutdown()

    # ---- the "user" side -------------------------------------------------------------------
    def _push(self, update: dict) -> None:
        with self.lock:
            update["update_id"] = self.next_update
            self.next_update += 1
            self.updates.append(update)
            self.lock.notify_all()

    def _message(self, user_id: int, chat: dict | None = None, **extra) -> dict:
        with self.lock:
            self.next_message += 1
            mid = self.next_message
        user = {"id": user_id, "is_bot": False, "first_name": "Owner"}
        return {"message_id": mid, "date": int(time.time()), "chat": chat or {"id": user_id, "type": "private"},
                "from": user, **extra}

    def send_text(self, user_id: int, text: str, chat: dict | None = None, reply_to: int | None = None) -> None:
        entities = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}] if text.startswith("/") else []
        extra = {}
        if reply_to is not None:
            extra["reply_to_message"] = {"message_id": reply_to, "date": int(time.time()),
                                         "chat": {"id": user_id, "type": "private"}, "from": BOT_USER}
        self._push({"message": self._message(user_id, chat, text=text, entities=entities, **extra)})

    def added_to_group(self, by_user: int, group_id: int) -> None:
        user = {"id": by_user, "is_bot": False, "first_name": "Someone"}
        self._push({"my_chat_member": {
            "chat": {"id": group_id, "type": "supergroup", "title": "G"}, "from": user, "date": int(time.time()),
            "old_chat_member": {"status": "left", "user": BOT_USER},
            "new_chat_member": {"status": "member", "user": BOT_USER}}})

    def send_video(self, user_id: int, path: Path, caption: str = "", size: int | None = None,
                   album: str | None = None) -> None:
        file_id = f"vid{len(self.files) + 1}"
        self.files[file_id] = path
        video = {"file_id": file_id, "file_unique_id": file_id + "u", "width": 1080, "height": 1920,
                 "duration": 10, "file_size": size if size is not None else path.stat().st_size,
                 "mime_type": "video/mp4", "file_name": path.name}
        extra = {"video": video}
        if caption:
            extra["caption"] = caption
        if album:
            extra["media_group_id"] = album
        self._push({"message": self._message(user_id, **extra)})

    def send_audio(self, user_id: int, path: Path, caption: str = "", reply_to: int | None = None,
                   title: str = "", performer: str = "") -> None:
        file_id = f"aud{len(self.files) + 1}"
        self.files[file_id] = path
        audio = {"file_id": file_id, "file_unique_id": file_id + "u", "duration": 30,
                 "file_size": path.stat().st_size, "mime_type": "audio/mpeg", "file_name": path.name}
        if title:
            audio["title"] = title
        if performer:
            audio["performer"] = performer
        extra = {"audio": audio}
        if caption:
            extra["caption"] = caption
        if reply_to is not None:
            extra["reply_to_message"] = {"message_id": reply_to, "date": int(time.time()),
                                         "chat": {"id": user_id, "type": "private"}, "from": BOT_USER}
        self._push({"message": self._message(user_id, **extra)})

    def send_voice(self, user_id: int, path: Path, duration: int = 5, reply_to: int | None = None) -> None:
        file_id = f"voc{len(self.files) + 1}"
        self.files[file_id] = path
        extra = {"voice": {"file_id": file_id, "file_unique_id": file_id + "u", "duration": duration,
                           "file_size": path.stat().st_size, "mime_type": "audio/ogg"}}
        if reply_to is not None:
            extra["reply_to_message"] = {"message_id": reply_to, "date": int(time.time()),
                                         "chat": {"id": user_id, "type": "private"}, "from": BOT_USER}
        self._push({"message": self._message(user_id, **extra)})

    def press(self, user_id: int, data: str, message_id: int) -> None:
        msg = {"message_id": message_id, "date": int(time.time()), "chat": {"id": user_id, "type": "private"},
               "from": BOT_USER, "text": "…"}
        self._push({"callback_query": {"id": f"cb{self.next_update}", "chat_instance": "ci", "data": data,
                                       "from": {"id": user_id, "is_bot": False, "first_name": "Owner"},
                                       "message": msg}})

    def choose(self, user_id: int, name: str = "free", after: int = 0, timeout: float = 30.0) -> None:
        """Answer "which pattern?" (the question that follows new footage)."""
        def asked(method, fields, _):
            return f":{name}" in (fields.get("reply_markup") or "") and "tpl:" in fields["reply_markup"]
        _, (_, fields, _) = self.wait_for(asked, timeout=timeout, after=after)
        markup = json.loads(fields["reply_markup"])
        data = next(b["callback_data"] for row in markup["inline_keyboard"] for b in row
                    if b["callback_data"].startswith("tpl:") and b["callback_data"].endswith(f":{name}"))
        self.press(user_id, data, fields["_mid"])

    def approve(self, user_id: int, after: int = 0, timeout: float = 900.0) -> str:
        """Press ✅ on the storyboard; returns its text."""
        def board(method, fields, _):
            return method == "sendMessage" and '"sb:' in (fields.get("reply_markup") or "")
        _, (_, fields, _) = self.wait_for(board, timeout=timeout, after=after)
        markup = json.loads(fields["reply_markup"])
        self.press(user_id, next(b["callback_data"] for row in markup["inline_keyboard"] for b in row
                                 if b.get("callback_data", "").endswith(":ok")), fields["_mid"])
        return fields["text"]

    # ---- assertions ------------------------------------------------------------------------
    def wait_for(self, predicate, timeout: float = 600.0, after: int = 0):
        """Wait until a bot call (method, fields, files) at index >= after matches; return (index, call)."""
        deadline = time.time() + timeout
        with self.lock:
            while True:
                for i in range(after, len(self.calls)):
                    if predicate(*self.calls[i]):
                        return i, self.calls[i]
                left = deadline - time.time()
                if left <= 0:
                    raise TimeoutError(f"no matching call; last calls: {[c[0] for c in self.calls[-8:]]}")
                self.lock.wait(min(left, 1.0))

    def bot_texts(self, after: int = 0) -> list[str]:
        return [f.get("text") or f.get("caption") or "" for m, f, _ in self.calls[after:]
                if m in ("sendMessage", "editMessageText", "sendVideo")]


class _Handler(BaseHTTPRequestHandler):
    fake: FakeServices

    def log_message(self, *args):  # quiet
        pass

    def _send(self, payload, status: int = 200, raw: bytes | None = None):
        body = raw if raw is not None else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/octet-stream" if raw is not None else "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._dispatch(b"")

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self._dispatch(self.rfile.read(length) if length else b"")

    def _dispatch(self, body: bytes):
        url = urllib.parse.urlparse(self.path)
        parts = url.path.strip("/").split("/")
        query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        if parts[0] == "file":                                  # /file/bot<token>/<file_path>
            path = self.fake.files.get(parts[-1])
            return self._send(None, raw=path.read_bytes()) if path else self._send({"ok": False}, 404)
        if parts[0].startswith("bot"):
            fields, files = _parse_body(self.headers.get("Content-Type", ""), body)
            return self._telegram(parts[1], fields, files)
        if parts[0] == "graph":
            fields, _ = _parse_body(self.headers.get("Content-Type", ""), body)
            return self._graph(self.command, parts[1:], {**query, **fields})
        if parts[0] == "rupload":
            self.fake.ig["uploads"][parts[-1]] = {"bytes": len(body), "file_size": self.headers.get("file_size"),
                                                  "auth": self.headers.get("Authorization", "")[:6]}
            return self._send({"success": True})
        self._send({"error": "unknown"}, 404)

    # ---- Telegram --------------------------------------------------------------------------
    def _telegram(self, method: str, fields: dict, files: dict):
        fake = self.fake
        if method == "getUpdates":
            offset = int(fields.get("offset") or 0)
            timeout = min(float(fields.get("timeout") or 0), 1.0)
            with fake.lock:
                deadline = time.time() + timeout
                while True:
                    pending = [u for u in fake.updates if u["update_id"] >= offset]
                    if pending or time.time() >= deadline:
                        break
                    fake.lock.wait(deadline - time.time())
            return self._send({"ok": True, "result": pending})
        with fake.lock:
            fake.calls.append((method, fields, files))
            fake.lock.notify_all()
        if method == "getMe":
            return self._send({"ok": True, "result": BOT_USER})
        if method == "getFile":
            fid = fields["file_id"]
            path = fake.files[fid]
            return self._send({"ok": True, "result": {"file_id": fid, "file_unique_id": fid + "u",
                                                      "file_size": path.stat().st_size if path.exists() else 1,
                                                      "file_path": str(path) if fake.local_files else fid}})
        if method in ("sendMessage", "sendVideo", "sendDocument", "sendAudio", "sendPhoto", "editMessageText",
                      "editMessageReplyMarkup"):
            chat_id = int(fields.get("chat_id") or 0)
            with fake.lock:
                fake.next_message += 1
                mid = int(fields.get("message_id") or fake.next_message)
                fields["_mid"] = mid   # lets the test press buttons on this message
            msg = {"message_id": mid, "date": int(time.time()), "chat": {"id": chat_id, "type": "private"},
                   "from": BOT_USER}
            if "text" in fields:
                msg["text"] = fields["text"]
            if method == "sendVideo":
                msg["video"] = {"file_id": "out", "file_unique_id": "outu", "width": 1080, "height": 1920,
                                "duration": 1}
                msg["caption"] = fields.get("caption", "")
            if method == "sendPhoto":
                msg["photo"] = [{"file_id": "pic", "file_unique_id": "picu", "width": 1080, "height": 1920}]
            if method == "sendDocument":
                msg["document"] = {"file_id": "doc", "file_unique_id": "docu"}
                msg["caption"] = fields.get("caption", "")
            return self._send({"ok": True, "result": msg})
        return self._send({"ok": True, "result": True})   # deleteWebhook, setMyCommands, answerCallbackQuery …

    # ---- Instagram Graph -------------------------------------------------------------------
    def _graph(self, verb: str, parts: list[str], params: dict):
        ig = self.fake.ig
        parts = parts[1:] if parts and parts[0].startswith("v") else parts   # tolerate a version segment
        if verb == "POST" and parts[-1] == "media":
            cid = f"c{len(ig['containers']) + 1}"
            ig["containers"][cid] = {"caption": params.get("caption"), "polls": 0, "media_type": params.get("media_type"),
                                     "thumb_offset": params.get("thumb_offset"),
                                     "audio": params.get("audio_configuration")}
            return self._send({"id": cid})
        if verb == "POST" and parts[-1] == "media_publish":
            mid = f"m{len(ig['published']) + 1}"
            ig["published"].append({"id": mid, "creation_id": params.get("creation_id")})
            return self._send({"id": mid})
        if verb == "GET" and parts[-1] == "ig_audio":
            if ig.get("audio_error"):
                return self._send({"error": {"message": ig["audio_error"], "code": 10}}, 403)
            found = ig.get("songs", {}).get(params.get("search_query", ""), [])
            ig.setdefault("searches", []).append(params.get("search_query"))
            return self._send({"audio": [{"audio_id": s, "title": f"Song {s}", "display_artist": "Band",
                                          "duration_in_ms": 30000, "audio_type": "music"} for s in found]})
        if verb == "GET" and any(parts[0] in found for found in ig.get("songs", {}).values()):
            return self._send({"audio_id": parts[0], "download_url":
                               f"{self.fake.url}/file/bot1/{parts[0]}" if parts[0] in self.fake.files else None})
        if verb == "GET" and parts[0] in ig["containers"]:
            c = ig["containers"][parts[0]]
            c["polls"] += 1
            return self._send({"status_code": "FINISHED" if c["polls"] > 1 else "IN_PROGRESS", "id": parts[0]})
        if verb == "GET" and parts[-1] == "media":
            return self._send({"data": ig.get("media", [])})
        if verb == "GET" and parts[-1] == "insights":
            if ig.get("insights_error"):
                return self._send({"error": ig["insights_error"]}, 400)
            numbers, asked = ig.get("insights", {}).get(parts[0], {}), params.get("metric", "").split(",")
            unknown = [n for n in asked if n in ig.get("unknown_metrics", ())]
            if unknown or parts[0] in ig.get("gone", ()):
                return self._send({"error": {"message": f"(#100) not available: {unknown}", "code": 100}}, 400)
            return self._send({"data": [{"name": n, "period": "lifetime", "values": [{"value": numbers[n]}],
                                         "id": f"{parts[0]}/insights/{n}/lifetime"} for n in asked if n in numbers]})
        if verb == "GET" and parts[0] in ig.get("gone", ()):
            return self._send({"error": {"message": "does not exist", "code": 100}}, 400)
        if verb == "GET" and parts[0].startswith("m"):
            return self._send({"permalink": f"https://www.instagram.com/reel/FAKE{parts[0]}/", "id": parts[0]})
        if verb == "GET" and len(parts) > 1 and parts[1] == "content_publishing_limit":
            return self._send({"data": [{"quota_usage": len(ig["published"]), "config": {"quota_total": 100}}]})
        if verb == "GET":
            return self._send({"username": "velogripmtb", "media_count": len(ig["published"]), "id": parts[0]})
        return self._send({"error": {"message": "unknown"}}, 400)
