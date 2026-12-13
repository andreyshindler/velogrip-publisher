"""/deploy: the bot drops run/deploy/request.json; a systemd path unit on the host runs deploy/deploy.sh,
which writes run/deploy/result.json. The bot never touches Docker or git itself."""

from __future__ import annotations

import json
import os
import secrets
import time
from pathlib import Path


def state_dir() -> Path:
    return Path(os.environ.get("RUN_DIR", "/app/run")) / "deploy"


def version() -> str:
    return os.environ.get("APP_VERSION", "dev")


def installed(base: Path | None = None) -> bool:
    return ((base or state_dir()) / "installed").exists()


def in_progress(base: Path | None = None) -> bool:
    d = base or state_dir()
    return (d / "request.json").exists() or (d / "running.json").exists()


def request(chat_id: int, message_id: int, base: Path | None = None) -> str:
    d = base or state_dir()
    request_id = f"{int(time.time())}-{secrets.token_hex(3)}"
    tmp = d / "request.json.tmp"
    tmp.write_text(json.dumps({"request_id": request_id, "chat_id": chat_id, "message_id": message_id,
                               "requested_at": time.time(), "from_version": version()}), encoding="utf-8")
    tmp.replace(d / "request.json")   # atomic: the path unit sees a complete file
    return request_id


def unreported_result(base: Path | None = None) -> dict | None:
    """The last deploy result, if the bot has not told the owner about it yet."""
    d = base or state_dir()
    try:
        result = json.loads((d / "result.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    try:
        reported = (d / "reported").read_text(encoding="utf-8").strip()
    except OSError:
        reported = ""
    return None if result.get("request_id") == reported else result


def mark_reported(result: dict, base: Path | None = None) -> None:
    ((base or state_dir()) / "reported").write_text(str(result.get("request_id", "")), encoding="utf-8")
