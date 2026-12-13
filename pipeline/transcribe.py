"""Speech to text with whisper.cpp: word-level timestamps."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

from .config import Settings
from .media import PipelineError, run

log = logging.getLogger(__name__)

MAX_WORD_SECONDS = 2.5  # a "word" longer than this is whisper filling noise, not speech
# What whisper says when it hears wind, engine or music instead of speech
HALLUCINATIONS = {
    "תודה רבה", "תודה", "תודה שצפיתם", "תודה על הצפייה", "תודה רבה שצפיתם", "כתוביות", "תרגום",
    "thank you", "thanks for watching", "thank you for watching", "you", "bye", "music",
}


@dataclass
class Word:
    start: float
    end: float
    text: str
    p: float = 1.0


_PROGRESS = re.compile(r"progress\s*=\s*(\d+)%")


def transcribe(wav: Path, settings: Settings, language: str | None = None,
               progress: Callable[[float], None] | None = None) -> list[Word]:
    model = settings.whisper_model_path
    if not model.exists():
        raise PipelineError(f"whisper model not found: {model}. Run: docker compose run --rm reels download-models")
    out_base = wav.with_suffix("")
    cmd = [settings.whisper_bin, "-m", model, "-f", wav,
           "-l", language or settings.language, "-t", settings.whisper_threads,
           "-ml", "1", "-sow",          # one word per segment → word timestamps
           "-sns",                      # suppress non-speech tokens ([music], ♪ …)
           "-ojf", "-of", out_base, "-np", "-pp"]
    if settings.vad_model_path.exists():  # skip wind/engine noise; stops "תודה רבה" hallucinations
        cmd += ["--vad", "-vm", settings.vad_model_path]
    def on_line(line: str) -> bool:
        m = _PROGRESS.search(line)
        if m and progress is not None:
            progress(int(m.group(1)) / 100)
        return bool(m)

    run(cmd, timeout=60 * 60, on_line=on_line)
    return parse_whisper_json(out_base.with_suffix(".json"))


def parse_whisper_json(path: Path) -> list[Word]:
    data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    words: list[Word] = []
    for seg in data.get("transcription", []):
        text = (seg.get("text") or "").strip()
        if not text or (text.startswith("[") and text.endswith("]")):
            continue
        offsets = seg.get("offsets") or {}
        start, end = offsets.get("from", 0) / 1000.0, offsets.get("to", 0) / 1000.0
        probs = [t.get("p", 1.0) for t in seg.get("tokens", [])
                 if not str(t.get("text", "")).startswith("[_")]
        p = sum(probs) / len(probs) if probs else 1.0
        if words and text in {".", ",", "?", "!", "…"}:  # glue punctuation onto the previous word
            words[-1].text += text
            words[-1].end = max(words[-1].end, end)
            continue
        words.append(Word(start=round(start, 3), end=round(max(end, start + 0.05), 3), text=text, p=round(p, 3)))
    return drop_hallucinations(drop_repetitions(words))


def _norm(text: str) -> str:
    return re.sub(r"[^\w\s]", "", text).strip().lower()


def drop_hallucinations(words: list[Word]) -> list[Word]:
    """Remove stretched-out "words" and transcripts that are only a stock phrase like "תודה רבה"."""
    if _norm(" ".join(w.text for w in words)) in HALLUCINATIONS:
        return []
    return [w for w in words if w.end - w.start <= MAX_WORD_SECONDS or w.p >= 0.8]


def drop_repetitions(words: list[Word], max_repeat: int = 3) -> list[Word]:
    """Whisper loops on noise ("וואו וואו וואו וואו …"): keep at most max_repeat identical words in a row."""
    kept: list[Word] = []
    run_len = 0
    for w in words:
        if kept and w.text == kept[-1].text:
            run_len += 1
            if run_len >= max_repeat:
                continue
        else:
            run_len = 0
        kept.append(w)
    return kept


def save(words: list[Word], path: Path) -> None:
    path.write_text(json.dumps([asdict(w) for w in words], ensure_ascii=False, indent=1), encoding="utf-8")


def load(path: Path) -> list[Word]:
    return [Word(**w) for w in json.loads(path.read_text(encoding="utf-8"))]


def to_lines(words: list[Word], max_words: int = 4, max_gap: float = 0.6, max_chars: int = 22) -> list[list[Word]]:
    """Group words into caption lines: break on pauses, punctuation and length."""
    lines: list[list[Word]] = []
    current: list[Word] = []
    for w in words:
        if current:
            gap = w.start - current[-1].end
            chars = sum(len(x.text) + 1 for x in current) + len(w.text)
            if (len(current) >= max_words or gap > max_gap or chars > max_chars
                    or current[-1].text[-1:] in ".?!,…"):
                lines.append(current)
                current = []
        current.append(w)
    if current:
        lines.append(current)
    return lines


def as_timed_text(words: list[Word]) -> str:
    """Compact transcript for the editor: one line per phrase with source timestamps."""
    if not words:
        return "(no speech detected)"
    rows = []
    for line in to_lines(words, max_words=12, max_gap=0.8, max_chars=80):
        low = [w.text for w in line if w.p < 0.4]
        note = f"   (unsure: {' '.join(low)})" if low else ""
        rows.append(f"[{line[0].start:6.2f}–{line[-1].end:6.2f}] {' '.join(w.text for w in line)}{note}")
    return "\n".join(rows)
