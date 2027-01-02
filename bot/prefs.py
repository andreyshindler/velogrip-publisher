"""The owner's standing choices (RUN_DIR/prefs.json): the storyboard step and their own reel patterns."""

from __future__ import annotations

import json
import os
import secrets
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


# ---- the owner's own patterns: [{"id", "name", "text", "silent"}] (silent: nobody speaks in its reels), and those proposed from a reference reel, not saved yet
FIRST_ID, FIRST_NAME = "custom", "שלי"     # the single pattern of earlier versions: {"pattern": "<text>"}
MAX_PATTERNS, MAX_PROPOSED = 10, 5
NAME_LENGTH, TEXT_LENGTH = 24, 1500


def _entries(key: str) -> list[dict]:
    found = load().get(key)
    return [dict(e) for e in found if isinstance(e, dict) and e.get("id") and e.get("text")] \
        if isinstance(found, list) else []


def patterns() -> list[dict]:
    old = str(load().get("pattern") or "")
    return ([{"id": FIRST_ID, "name": FIRST_NAME, "text": old}] if old else []) + _entries("patterns")


def find_pattern(pattern_id: str) -> dict | None:
    return next((p for p in patterns() if p["id"] == pattern_id), None)


def _free_name(name: str, others: list[dict]) -> str:
    name = " ".join(name.split())[:NAME_LENGTH].strip() or FIRST_NAME
    taken, free, n = {p["name"] for p in others}, name, 1
    while free in taken:
        n += 1
        free = f"{name[:NAME_LENGTH - 3].strip()} {n}"
    return free


def add_pattern(name: str, text: str, pattern_id: str = "", silent: bool = False) -> dict | None:
    """→ the saved pattern (its name made unique), None when there are already MAX_PATTERNS."""
    kept = patterns()
    if len(kept) >= MAX_PATTERNS:
        return None
    if not pattern_id:
        pattern_id = FIRST_ID if all(p["id"] != FIRST_ID for p in kept) else "p" + secrets.token_hex(3)
    new = {"id": pattern_id, "name": _free_name(name, kept), "text": text.strip()[:TEXT_LENGTH], "silent": silent}
    save(pattern="", patterns=kept + [new])
    return new


def change_pattern(pattern_id: str, *, name: str = "", text: str = "",
                   silent: bool | None = None) -> dict | None:
    kept = patterns()
    found = next((p for p in kept if p["id"] == pattern_id), None)
    if found is None:
        return None
    if name:
        found["name"] = _free_name(name, [p for p in kept if p is not found])
    if text:
        found["text"] = text.strip()[:TEXT_LENGTH]
    if silent is not None:
        found["silent"] = silent
    save(pattern="", patterns=kept)
    return found


def drop_pattern(pattern_id: str) -> dict | None:
    found = find_pattern(pattern_id)
    if found:
        save(pattern="", patterns=[p for p in patterns() if p["id"] != pattern_id])
    return found


def propose(name: str, text: str, silent: bool = False) -> dict:
    """Keep a proposed pattern until the owner saves it or says no (also over a restart)."""
    new = {"id": "p" + secrets.token_hex(3), "name": " ".join(name.split())[:NAME_LENGTH].strip() or FIRST_NAME,
           "text": text.strip()[:TEXT_LENGTH], "silent": silent}
    save(proposed=(_entries("proposed") + [new])[-MAX_PROPOSED:])
    return new


def find_proposed(pattern_id: str) -> dict | None:
    return next((p for p in _entries("proposed") if p["id"] == pattern_id), None)


def drop_proposed(pattern_id: str) -> None:
    save(proposed=[p for p in _entries("proposed") if p["id"] != pattern_id])
