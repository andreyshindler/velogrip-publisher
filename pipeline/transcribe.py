"""Speech to text with whisper.cpp: word-level timestamps."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

from . import vocab
from .config import Settings
from .media import PipelineError, extract_audio, run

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

# whisper.cpp's DTW presets (alignment heads per model)
DTW_PRESETS = {"tiny", "tiny.en", "base", "base.en", "small", "small.en", "medium", "medium.en",
               "large.v1", "large.v2", "large.v3", "large.v3.turbo"}
DTW_LEAD = 0.25   # DTW marks a word ~0.25 s after it starts (measured): show it that much earlier


def dtw_preset(model: str) -> str | None:
    """'large-v3-turbo-q5_0' → 'large.v3.turbo' (None for a model without a preset, e.g. a custom path)."""
    name = Path(model).name.removeprefix("ggml-").removesuffix(".bin")
    name = re.sub(r"-q\d+_\d+$|-q\d+$|-f16$|-f32$", "", name).replace("-", ".")
    return name if name in DTW_PRESETS else None


def transcribe(wav: Path, settings: Settings, language: str | None = None,
               progress: Callable[[float], None] | None = None) -> list[Word]:
    model = settings.whisper_model_path
    if not model.exists():
        raise PipelineError(f"whisper model not found: {model}. Run: docker compose run --rm reels download-models")
    lang = language or settings.language
    # the hint is Hebrew: slang, coaching words and the words the owner corrected before (vocab)
    hint = vocab.whisper_hint(settings.whisper_prompt) if lang.startswith("he") else ""
    if not hint:
        return _whisper(wav, settings, lang, "", progress)
    # The hint brings back exclamations and slang whisper otherwise drops or mishears, but on wind noise
    # whisper can recite the hint itself ("סעמק, אוף, וואלה" in a loop): then go again without it.
    words = _whisper(wav, settings, lang, hint, progress)
    if not echoes_prompt(words, hint):
        return words
    log.warning("whisper recited the vocabulary hint; transcribing again without it")
    return _whisper(wav, settings, lang, "", None)   # rare (noise only): the bar waits at the step's end


def _whisper(wav: Path, settings: Settings, lang: str, hint: str,
             progress: Callable[[float], None] | None) -> list[Word]:
    out_base = wav.with_suffix("")
    cmd = [settings.whisper_bin, "-m", settings.whisper_model_path, "-f", wav,
           "-l", lang, "-t", settings.whisper_threads,
           "-ml", "1", "-sow",          # one word per segment → word timestamps
           "-sns",                      # suppress non-speech tokens ([music], ♪ …)
           "-ojf", "-of", out_base, "-np", "-pp"]
    preset = dtw_preset(settings.whisper_model)
    if preset:   # token timestamps aligned on the audio (DTW): the word timing the captions follow
        cmd += ["-dtw", preset, "-nfa"]          # DTW does not work with flash attention
    if hint:
        cmd += ["--prompt", hint]
    if settings.whisper_vad and settings.vad_model_path.exists():
        cmd += ["--vad", "-vm", settings.vad_model_path]
    def on_line(line: str) -> bool:
        m = _PROGRESS.search(line)
        if m and progress is not None:
            progress(int(m.group(1)) / 100)
        return bool(m)

    run(cmd, timeout=60 * 60, on_line=on_line)
    return parse_whisper_json(out_base.with_suffix(".json"))


def echoes_prompt(words: list[Word], prompt: str) -> bool:
    """True if the transcript recites the prompt: 4 of its entries in a row in the prompt's order, or
    3 in a row twice ("סעמק אוף וואלה … סעמק אוף וואלה"). Repeats of one word ("איי איי איי") count once;
    a single "או או איי איי איי וואו" is speech."""
    entries = [_norm(e).split() for e in prompt.split(",")]
    index = {w: i for i, e in enumerate(entries) for w in e}
    seq: list[int | None] = []
    for w in words:
        i = index.get(_norm(w.text))
        if seq and i is not None and i == seq[-1]:
            continue
        seq.append(i)
    streak, threes = 1, 0
    for a, b in zip(seq, seq[1:]):
        streak = streak + 1 if a is not None and b == a + 1 else 1
        if streak >= 4:
            return True
        threes += streak == 3
    return threes >= 2


def parse_whisper_json(path: Path) -> list[Word]:
    data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    words: list[Word] = []
    aligned: dict[int, float] = {}       # id(word) → DTW time of its first token (seconds)
    for seg in data.get("transcription", []):
        text = (seg.get("text") or "").strip()
        if not text or (text.startswith("[") and text.endswith("]")):
            continue
        offsets = seg.get("offsets") or {}
        start, end = offsets.get("from", 0) / 1000.0, offsets.get("to", 0) / 1000.0
        tokens = [t for t in seg.get("tokens", []) if not str(t.get("text", "")).startswith("[_")]
        probs = [t.get("p", 1.0) for t in tokens]
        p = sum(probs) / len(probs) if probs else 1.0
        if words and text in {".", ",", "?", "!", "…"}:  # glue punctuation onto the previous word
            words[-1].text += text
            words[-1].end = max(words[-1].end, end)
            continue
        word = Word(start=round(start, 3), end=round(max(end, start + 0.05), 3), text=text, p=round(p, 3))
        dtw = [t["t_dtw"] for t in tokens if isinstance(t.get("t_dtw"), (int, float)) and t["t_dtw"] >= 0]
        if dtw:
            aligned[id(word)] = dtw[0] / 100.0   # centiseconds
        words.append(word)
    # Filter on whisper's own segment times (a stretched-out "word" is noise), then time what is left by DTW.
    return retime(drop_hallucinations(drop_repetitions(words)), aligned)


def retime(words: list[Word], aligned: dict[int, float]) -> list[Word]:
    """Word starts from the DTW alignment (accurate to ~0.1 s; whisper's segment times can be seconds off,
    worst on the first word after a pause). Each word lasts until the next one, at most 1.2 s."""
    if not words or not any(id(w) in aligned for w in words):
        return words
    starts: list[float] = []
    for w in words:
        t = aligned.get(id(w))
        t = max(0.0, t - DTW_LEAD) if t is not None else w.start
        if starts:
            t = max(t, starts[-1] + 0.05)          # keep the order
        starts.append(t)
    out: list[Word] = []
    for i, (w, start) in enumerate(zip(words, starts)):
        limit = starts[i + 1] if i + 1 < len(words) else start + max(0.3, min(1.2, w.end - w.start))
        end = min(limit, start + 1.2)
        out.append(Word(start=round(start, 3), end=round(max(end, start + 0.1), 3), text=w.text, p=w.p))
    return out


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


def speech_to_text(src: Path, settings: Settings, language: str | None = None) -> str:
    """A voice message as plain text (the owner speaking an instruction instead of typing it)."""
    wav = src.with_suffix(".wav")
    try:
        extract_audio(src, wav)
        words = transcribe(wav, settings, language)
    finally:
        wav.unlink(missing_ok=True)
        src.with_suffix(".json").unlink(missing_ok=True)   # whisper's own output next to the WAV
    return " ".join(w.text.strip() for w in words if w.text.strip())
