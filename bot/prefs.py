"""The owner's standing choices (RUN_DIR/prefs.json): the storyboard step and their own reel pattern."""

from __future__ import annotations

import json
import os
from pathlib import Path


def _path() -> Path:
    return Path(os.environ.get("RUN_DIR", "/app/run")) / "prefs.json"


def load() -> dict:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save(**changes) -> None:
    data = {**load(), **changes}
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def preview() -> bool:
    """Show the shots for approval before rendering (on unless /preview turned it off)."""
    return bool(load().get("preview", True))


def pattern() -> str:
    return str(load().get("pattern") or "")
