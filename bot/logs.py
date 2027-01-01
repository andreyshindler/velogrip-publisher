"""The bot's log in files that outlive its container, and reading them from outside.

`docker compose logs` starts again with every deploy, so the log is also kept in RUN_DIR/logs. With LOGS_TOKEN in .env,
GET <EDITOR_URL>logs with the header X-Logs-Token returns the last lines: for whoever helps to find out what went
wrong, without any access to the server. It can only read, only these two logs, and secrets are blanked out.
"""

from __future__ import annotations

import hmac
import logging
import os
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import deploy

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
NAMES = ("bot", "deploy")
MAX_LINES = 2000
MIN_TOKEN = 32                    # shorter ones are refused: this address is open to the whole internet
SECRET_NAME = re.compile(r"TOKEN|SECRET|PASSWORD|HASH|(?:^|_)KEY$")
PATTERNS = (                      # secrets by their shape, in case one comes from somewhere else
    re.compile(r"(?<!\d)\d{6,}:[A-Za-z0-9_-]{30,}"),                   # a Telegram bot token, also in /bot<token>/
    re.compile(r"\bsk-ant-[A-Za-z0-9_-]+"),
    re.compile(r"\bEAA[A-Za-z0-9]{20,}"),                              # Meta
    re.compile(r"(?i)(?<=access_token=)[^&\s\"']+"),
    re.compile(r"(?i)(?<=bearer )[^\s\"']+"),
    re.compile(r"(?<=/)\d{9,12}-[0-9a-f]{64}"),                        # the edit screen's signed media addresses
)


def path(name: str) -> Path:
    return deploy.state_dir() / "deploy.log" if name == "deploy" else deploy.state_dir().parent / "logs" / "bot.log"


def keep() -> None:
    """Also write the log to a file: 3 x 1 MB."""
    try:
        path("bot").parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(path("bot"), maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    except OSError as exc:
        logging.getLogger("bot.logs").warning("the log is not kept in a file: %s", exc)
        return
    handler.setFormatter(logging.Formatter(FORMAT))
    logging.getLogger().addHandler(handler)


def _token() -> str:
    token = os.environ.get("LOGS_TOKEN", "").strip()
    return token if len(token) >= MIN_TOKEN else ""


def enabled() -> bool:
    return bool(_token())


def allowed(given: str) -> bool:
    return enabled() and hmac.compare_digest(given.encode("utf-8", "surrogateescape"), _token().encode())


def blank(text: str) -> str:
    for name, value in os.environ.items():
        if SECRET_NAME.search(name) and len(value.strip()) >= 8:
            text = text.replace(value.strip(), "***")
    for pattern in PATTERNS:
        text = pattern.sub("***", text)
    return text


def tail(name: str, lines: int = 300) -> str:
    """The last lines of a log, oldest first, also from before its file was rotated."""
    lines = max(1, min(lines, MAX_LINES))
    found: list[str] = []
    for file in (path(name), *(Path(f"{path(name)}.{n}") for n in (1, 2))):
        if len(found) >= lines:
            break
        try:
            found = file.read_text(encoding="utf-8", errors="replace").splitlines() + found
        except OSError:
            continue
    return blank("\n".join(found[-lines:])) + "\n"
