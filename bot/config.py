"""Bot settings from the environment."""

from __future__ import annotations

import os
from dataclasses import dataclass
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class BotSettings:
    token: str
    allowed_users: frozenset[int]
    api_url: str            # "" = Telegram's cloud Bot API; else a local telegram-bot-api server
    local: bool             # the server at api_url runs with --local (big files, files on a shared disk)
    timezone: ZoneInfo
    draft_ttl_hours: float  # unpublished drafts are deleted after this long

    @property
    def local_mode(self) -> bool:
        return bool(self.api_url) and self.local

    @property
    def max_download_mb(self) -> int:
        return 2000 if self.local_mode else 20


def load() -> BotSettings:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("TELEGRAM_BOT_TOKEN is missing in .env")
    users = frozenset(int(u) for u in os.environ.get("TELEGRAM_ALLOWED_USER_ID", "").replace(",", " ").split()
                      if u.strip().lstrip("-").isdigit())
    if len(users) != 1:   # one owner, by design: nobody else can use the bot
        raise SystemExit("TELEGRAM_ALLOWED_USER_ID must be exactly one numeric Telegram user id (yours)")
    api_url = os.environ.get("TELEGRAM_API_URL", "").strip().rstrip("/")
    return BotSettings(
        token=token,
        allowed_users=users,
        api_url=api_url,
        local=os.environ.get("TELEGRAM_LOCAL_MODE", "1" if api_url else "0").strip() not in ("0", "false", ""),
        timezone=ZoneInfo(os.environ.get("BOT_TIMEZONE", "Asia/Jerusalem")),
        draft_ttl_hours=float(os.environ.get("DRAFT_TTL_HOURS", "72")),
    )
