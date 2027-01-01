"""The owner's words: what whisper keeps mishearing, learned from the owner's own corrections.

When the owner fixes caption text (📝), the words they put in and the phrase they replaced are kept in
RUN_DIR/vocabulary.json. The words join whisper's vocabulary hint (so they are heard right next time),
and the fixes are shown to the editor ("זה הרבה סיבובים" → "זה דגש על סיבובים"), so it corrects the same
mishearing in later transcripts. `/vocab` in the bot lists, adds and removes words.
"""

from __future__ import annotations

import difflib
import json
import logging
import os
import re
from pathlib import Path

log = logging.getLogger(__name__)

# Riding-coach words the owner says a lot (instruction clips), added to whisper's hint
COACHING = ["דגש", "סיבובים", "מבט קדימה", "מיקום גוף", "בלימה", "ונפגש בשבילים"]   # the last: the sign-off
MAX_WORDS = 15        # learned words in whisper's hint (its prompt is short: ~220 tokens)
MAX_FIXES = 30        # corrections shown to the editor
_CYRILLIC = re.compile("[\u0400-\u04ff]")
_TOKEN = re.compile(r"[\w֐-׿'\"׳״-]+")


def path() -> Path:
    custom = os.environ.get("VOCAB_FILE")
    return Path(custom) if custom else Path(os.environ.get("RUN_DIR", "/app/run")) / "vocabulary.json"


def load(file: Path | None = None) -> dict:
    try:
        data = json.loads((file or path()).read_text(encoding="utf-8"))
        words = [str(w) for w in data.get("words", []) if str(w).strip()]
        fixes = [[str(a), str(b)] for a, b in data.get("fixes", []) if str(a).strip() and str(b).strip()]
        return {"words": words, "fixes": fixes}
    except (OSError, ValueError, TypeError, AttributeError):
        return {"words": [], "fixes": []}


def save(data: dict, file: Path | None = None) -> None:
    file = file or path()
    try:
        file.parent.mkdir(parents=True, exist_ok=True)
        tmp = file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(file)
    except OSError as exc:
        log.warning("vocabulary not saved: %s", exc)


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(text)


def _add_words(data: dict, words: list[str]) -> list[str]:
    added = []
    for w in words:
        w = w.strip(" ,.")
        if len(w) < 2 or w in COACHING:
            continue
        if w in data["words"]:
            data["words"].remove(w)
        else:
            added.append(w)
        data["words"].insert(0, w)          # newest first
    del data["words"][MAX_WORDS * 3:]
    return added


def learn(old_rows: list[str], new_rows: list[str], file: Path | None = None) -> list[str]:
    """Remember what the owner changed in the caption text. Returns the new words."""
    data = load(file)
    new_words: list[str] = []
    for old, new in zip(old_rows, new_rows):
        if new.strip() in ("", "-") or old.strip() == new.strip():
            continue
        a, b = _tokens(old), _tokens(new)
        for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b).get_opcodes():
            if op in ("replace", "insert"):
                new_words += [w for w in b[j1:j2] if len(w) >= 3]   # "על", "זה" are no news
        if any(op != "equal" for op, *_ in difflib.SequenceMatcher(None, a, b).get_opcodes()):
            pair = [old.strip(), new.strip()]
            if pair in data["fixes"]:
                data["fixes"].remove(pair)
            data["fixes"].insert(0, pair)
    del data["fixes"][MAX_FIXES:]
    added = _add_words(data, new_words)
    save(data, file)
    return added


def add(words: list[str], file: Path | None = None) -> list[str]:
    data = load(file)
    added = _add_words(data, words)
    save(data, file)
    return added


def remove(word: str, file: Path | None = None) -> bool:
    data = load(file)
    if word not in data["words"]:
        return False
    data["words"].remove(word)
    save(data, file)
    return True


def whisper_hint(base: str, file: Path | None = None) -> str:
    """whisper's vocabulary hint: the slang (base), the coaching words, the owner's own words."""
    if not base:
        return ""
    own = [w for w in load(file)["words"] if not _CYRILLIC.search(w)]    # the hint is for Hebrew speech
    extra = COACHING + [w for w in own[:MAX_WORDS] if w not in COACHING]
    return base.rstrip(". ") + ", " + ", ".join(extra) + "."


def editor_note(file: Path | None = None) -> str:
    """For the editor's brief: how the owner fixed mishearings before."""
    data = load(file)
    if not data["fixes"] and not data["words"]:
        return ""
    lines = ["## The owner's corrections",
             "The owner fixed these caption lines on earlier reels (whisper's text → what was really said). "
             "The same mishearings come back: fix them the same way when the transcript has them."]
    lines += [f'- "{a}" → "{b}"' for a, b in data["fixes"][:MAX_FIXES]]
    if data["words"]:
        lines.append("Words the owner uses: " + ", ".join(data["words"][:MAX_WORDS * 2]))
    return "\n".join(lines)
