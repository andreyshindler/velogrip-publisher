"""Speech to text with whisper.cpp: word-level timestamps."""

from __future__ import annotations

import json
import logging
import re
import wave
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

from . import memory, vocab
from .config import Settings
from .media import MemoryShort, PipelineError, extract_audio, run

log = logging.getLogger(__name__)

MAX_WORD_SECONDS = 2.5  # a "word" longer than this is whisper filling noise, not speech
# What whisper says when it hears wind, engine or music instead of speech
HALLUCINATIONS = {
    "תודה רבה", "תודה", "תודה שצפיתם", "תודה על הצפייה", "תודה רבה שצפיתם", "כתוביות", "תרגום",
    "thank you", "thanks for watching", "thank you for watching", "you", "bye", "music",
    "спасибо", "спасибо за просмотр", "спасибо за внимание", "продолжение следует", "субтитры сделал dimatorzok",
    "субтитры создавал dimatorzok", "редактор субтитров асемкин корректор аегорова",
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


# whisper sometimes hears Russian as one of its neighbours
LANGUAGE_FAMILY = {"ru": {"ru", "uk", "be"}}
MIN_LANGUAGE_P = 0.5
# English is the detector's favourite for noise, and Hebrew speech is full of English words: be surer of it
ENGLISH_P, ENGLISH_SECONDS = 0.8, 1.0
MOSTLY = 0.8              # a clip with this share of its speech in one language: what is unclear is in it too
_FILE = re.compile(r"main: processing '(.+?)' \(")
_DETECTED = re.compile(r"auto-detected language: (\w+) \(p = ([\d.]+)\)")
_SEGMENT = re.compile(r"VAD segment \d+: start = ([\d.]+), end = ([\d.]+)")
SENTENCE_PAUSE_MS = 300   # a pause this long ends a sentence
MAX_SENTENCE = 8          # seconds; longer stretches of speech are split at their quietest point
SHORT = 0.6               # too short to tell the language: it takes its neighbour's
NEIGHBOUR = 1.5           # … when that one is at most this far away
PAD = 0.15
SPLIT_GAP = 1.0           # seconds of silence between pieces transcribed together
FEWEST_WORDS = 0.5        # words a second under which a sentence counts as skipped (speech has 2-3)
MAX_FILLS = 6             # stretches transcribed again in one recording

Span = tuple[float, float, str]          # start, end, language


def _detect(wavs: list[Path], settings: Settings, extra: list, on_file: Callable[[int], None] | None = None
            ) -> tuple[list[list[tuple[float, float]]], list[tuple[str, float] | None]]:
    """One whisper run over all the recordings (the model is loaded once), stopping at language detection.
    Returns per recording the speech segments (with --vad) and (language, probability)."""
    names = [str(w) for w in wavs]
    segments: list[list[tuple[float, float]]] = [[] for _ in wavs]
    guesses: list[tuple[str, float] | None] = [None] * len(wavs)
    current = -1

    def read(line: str) -> bool:
        nonlocal current
        if m := _FILE.search(line):
            current = names.index(m.group(1)) if m.group(1) in names else -1
            if on_file is not None and current >= 0:
                on_file(current)
        elif current >= 0:
            if m := _SEGMENT.search(line):
                segments[current].append((float(m.group(1)), float(m.group(2))))
            elif m := _DETECTED.search(line):
                guesses[current] = (m.group(1), float(m.group(2)))
        return False

    with memory.room(memory.LANGUAGE, "language detection"):
        run([settings.whisper_bin, "-m", settings.detect_model_path, "-l", "auto", "-dl",
             "-t", settings.whisper_threads, *extra, *wavs], timeout=30 * 60, on_line=read)
    return segments, guesses


def _cut_wav(wav: Path, pieces: list[tuple[Path, float, float]]) -> None:
    """Write stretches (seconds) of one WAV as their own files."""
    with wave.open(str(wav), "rb") as fh:
        params, rate, width = fh.getparams(), fh.getframerate(), fh.getsampwidth() * fh.getnchannels()
        pcm = fh.readframes(fh.getnframes())
    for out, a, b in pieces:
        with wave.open(str(out), "wb") as fh:
            fh.setparams(params)
            fh.writeframes(pcm[round(max(0.0, a) * rate) * width:round(b * rate) * width])


def _told(guess: tuple[str, float] | None, seconds: float, main: str, others: list[str]) -> tuple[str | None, bool]:
    """What the detector's guess says about a sentence: (language, or None = like its neighbour; is it sure?)."""
    if not guess:
        return main, False
    code, p = guess
    for lang in others:
        if code in LANGUAGE_FAMILY.get(lang, {lang}):
            if lang == "en":
                sure = p >= ENGLISH_P and seconds >= ENGLISH_SECONDS
                return (lang if sure else None), sure
            return (lang, True) if p >= MIN_LANGUAGE_P else (main, False)
    return main, p >= MIN_LANGUAGE_P


def _unclear_like_the_rest(rows: list[tuple[float, float, str | None, bool]], main: str
                           ) -> tuple[list[tuple[float, float, str | None]], str]:
    """In a clip that is nearly all in one other language, the sentences the detector was not sure of are in
    it too. → (the sentences, the language for those nothing is known about)."""
    total = sum(b - a for a, b, *_ in rows) or 1.0
    for lang in {lang for *_, lang, sure in rows if sure and lang != main}:
        if sum(b - a for a, b, l, sure in rows if sure and l == lang) >= MOSTLY * total:
            return [(a, b, l if sure else None) for a, b, l, sure in rows], lang
    return [(a, b, l) for a, b, l, _ in rows], main


def _sentence_languages(guesses: list[tuple[float, float, str | None]], main: str) -> list[Span]:
    """Too short to tell (None): the nearest sentence's language if it is close, else the main one."""
    out = []
    for a, b, lang in guesses:
        if lang is None:
            near = [(max(c - b, a - d), other) for c, d, other in guesses if other is not None]
            gap, lang = min(near, default=(NEIGHBOUR + 1, main))
            lang = lang if gap <= NEIGHBOUR else main
        out.append((a, b, lang))
    return out


def sentence_languages(wavs: list[Path | None], settings: Settings,
                       progress: Callable[[float], None] | None = None) -> list[list[Span]]:
    """For each recording (None = a clip without sound) its sentences and the language each is spoken in:
    the main one or one of the others (Russian, English). A few words of another language inside a sentence
    do not change it. Speech is found by VAD, the language by a small model (0.9 s a sentence on 2 threads;
    95 of 96 short Hebrew and Russian phrases right, also with wind; English: see ENGLISH_P)."""
    nothing: list[list[Span]] = [[] for _ in wavs]
    main = settings.language
    others = [code for code in re.split(r"[\s,]+", settings.alt_language) if code and code != main]
    heard = [(i, w) for i, w in enumerate(wavs) if w is not None]
    if not others or main == "auto" or not heard:
        return nothing
    missing = [p for p in (settings.vad_model_path, settings.detect_model_path) if not p.exists()]
    if missing:
        log.warning("not telling %s from %s: no %s", main, "/".join(others), ", ".join(map(str, missing)))
        return nothing
    pieces: list[tuple[int, float, float, Path | None]] = []      # recording, start, end, its own WAV
    try:
        segments, _ = _detect([w for _, w in heard], settings, [
            "--vad", "-vm", settings.vad_model_path, "-vsd", str(SENTENCE_PAUSE_MS), "-vmsd", str(MAX_SENTENCE)])
        for (i, wav), found in zip(heard, segments):
            own = []
            for j, (a, b) in enumerate(found):
                part = wav.with_name(f"{wav.stem}_s{j}.wav") if b - a >= SHORT else None
                pieces.append((i, a, b, part))
                if part is not None:
                    own.append((part, a - PAD / 2, b + PAD / 2))
            _cut_wav(wav, own)
        parts = [part for *_, part in pieces if part is not None]
        guesses = _detect(parts, settings, [], None if progress is None or not parts else
                          lambda n: progress(n / len(parts)))[1] if parts else []
    except MemoryShort:
        raise
    except PipelineError as exc:                # transcribing in the main language beats failing
        log.warning("language detection failed: %s", exc)
        return nothing
    finally:
        for *_, part in pieces:
            if part is not None:
                part.unlink(missing_ok=True)
    said = dict(zip(parts, guesses))
    result: list[list[Span]] = [[] for _ in wavs]
    for i, _ in heard:
        rows = []
        for n, a, b, part in pieces:
            if n != i:
                continue
            lang, sure = None, False
            if part is not None:
                guess = said.get(part)
                lang, sure = _told(guess, b - a, main, others)
                log.info("speech %d, %.1f–%.1fs: %s → %s", n + 1, a, b, guess, lang or "like its neighbour")
            rows.append((a, b, lang, sure))
        result[i] = _sentence_languages(*_unclear_like_the_rest(rows, main))
    return result


def base_language(sentences: list[Span], main: str) -> str:
    """The language mostly spoken in a clip (no speech: the main one)."""
    seconds: dict[str, float] = {}
    for a, b, lang in sentences:
        seconds[lang] = seconds.get(lang, 0.0) + (b - a)
    return max(seconds, key=lambda k: (seconds[k], k == main), default=main)


def language_spans(duration: float, sentences: list[Span], base: str) -> list[Span]:
    """The whole clip as stretches with one language each: the sentences in another language than `base`
    (padded a little, never into a neighbouring sentence), and `base` everywhere else."""
    other: list[list] = []
    for i, (a, b, lang) in enumerate(sentences):
        if lang == base:
            continue
        before = (sentences[i - 1][1] + a) / 2 if i else 0.0
        after = (b + sentences[i + 1][0]) / 2 if i + 1 < len(sentences) else duration
        start, end = max(0.0, a - PAD, min(before, a)), min(duration, b + PAD, max(after, b))
        if other and other[-1][2] == lang and (i == 0 or sentences[i - 1][2] == lang):
            other[-1][1] = end                   # one stretch with the sentence before
        else:
            other.append([start, end, lang])
    spans, at = [], 0.0
    for a, b, lang in other:
        if a - at >= 0.3:
            spans.append((at, a, base))
        spans.append((a, b, lang))
        at = b
    if duration - at >= 0.3 or not spans:
        spans.append((at, duration, base))
    return spans


def transcribe_spans(wav: Path, spans: list[Span], settings: Settings,
                     progress: Callable[[float], None] | None = None, said: list[Span] = ()) -> list[Word]:
    """The recording in one language: as it is. Several: each language's stretches together, and the
    sentences (`said`) whisper skipped there once more on their own."""
    languages = {lang for *_, lang in spans}
    if len(languages) <= 1:
        return transcribe(wav, settings, next(iter(languages)) if languages else settings.language, progress)
    words = transcribe_mixed(wav, [(a, b) for a, b, _ in spans], [lang for *_, lang in spans], settings, progress)
    return fill_skipped(wav, words, list(said), settings)


def skipped(words: list[Word], said: list[Span]) -> list[Span]:
    """Stretches where speech was found but (almost) no words came out; neighbours in one language together."""
    out: list[Span] = []
    for a, b, lang in said:
        heard = sum(a - PAD <= (w.start + w.end) / 2 <= b + PAD for w in words)
        if b - a < 1.0 or heard >= FEWEST_WORDS * (b - a):
            continue
        if out and out[-1][2] == lang and a - out[-1][1] <= 2.5 and b - out[-1][0] <= 28:
            out[-1] = (out[-1][0], b, lang)
        else:
            out.append((a, b, lang))
    return out


def fill_skipped(wav: Path, words: list[Word], said: list[Span], settings: Settings) -> list[Word]:
    """whisper sometimes stops after one sentence of stretches that were put together, or skips the first
    ones. Such a stretch is transcribed again alone, and replaces what was there if it has more words."""
    for n, (a, b, lang) in enumerate(skipped(words, said)):
        if n >= MAX_FILLS:
            log.warning("more speech without words; leaving it")
            break
        part = wav.with_name(f"{wav.stem}_again.wav")
        start = max(0.0, a - PAD)
        try:
            _cut_wav(wav, [(part, start, b + PAD)])
            found = [Word(round(w.start + start, 3), round(min(w.end + start, b + PAD), 3), w.text, w.p)
                     for w in transcribe(part, settings, lang) if w.start + start < b + PAD]
        finally:
            part.unlink(missing_ok=True)
            part.with_suffix(".json").unlink(missing_ok=True)
        inside = [w for w in words if start <= (w.start + w.end) / 2 <= b + PAD]
        log.info("speech without words, %.1f–%.1fs (%s): %d words on their own, %d before", a, b, lang,
                 len(found), len(inside))
        if len(found) > len(inside):
            words = sorted([w for w in words if w not in inside] + found, key=lambda w: w.start)
    return words


def transcribe_mixed(wav: Path, spans: list[tuple[float, float]], languages: list[str], settings: Settings,
                     progress: Callable[[float], None] | None = None) -> list[Word]:
    """One recording with stretches (start, end in seconds) in different languages: the stretches of each
    language are transcribed together, and the words put back at their own times."""
    with wave.open(str(wav), "rb") as fh:
        params, rate, width = fh.getparams(), fh.getframerate(), fh.getsampwidth() * fh.getnchannels()
        pcm = fh.readframes(fh.getnframes())
    words: list[Word] = []
    total, done = sum(b - a for a, b in spans) or 1.0, 0.0
    for lang in sorted(set(languages)):
        part = wav.with_name(f"{wav.stem}_{lang}.wav")
        mine = [span for span, l in zip(spans, languages) if l == lang]
        share = sum(b - a for a, b in mine) / total
        places, data, at = [], [], 0.0          # (where it starts in the part, its timeline span)
        for a, b in mine:
            chunk = pcm[round(a * rate) * width:round(b * rate) * width]
            places.append((at, a, b))
            data += [chunk, bytes(round(SPLIT_GAP * rate) * width)]
            at += len(chunk) / width / rate + SPLIT_GAP
        with wave.open(str(part), "wb") as fh:
            fh.setparams(params)
            fh.writeframes(b"".join(data))
        try:
            report = None if progress is None else (lambda f, done=done, share=share: progress(done + f * share))
            for w in transcribe(part, settings, lang, report):
                at, a, b = next((p for p in reversed(places) if p[0] <= w.start + 0.05), places[0])
                start = min(max(w.start - at + a, a), b - 0.05)
                words.append(Word(start=round(start, 3), end=round(min(max(w.end - at + a, start + 0.05), b), 3),
                                  text=w.text, p=w.p))
        finally:
            part.unlink(missing_ok=True)
            part.with_suffix(".json").unlink(missing_ok=True)
        done += share
    return sorted(words, key=lambda w: w.start)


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

    with memory.room(memory.SPEECH, "transcription"):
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


def _russian(text: str) -> bool:
    return any("\u0400" <= ch <= "\u04ff" for ch in text)


def to_lines(words: list[Word], max_words: int = 4, max_gap: float = 0.6, max_chars: int = 22) -> list[list[Word]]:
    """Group words into caption lines: break on pauses, punctuation and length."""
    lines: list[list[Word]] = []
    current: list[Word] = []
    for w in words:
        if current:
            gap = w.start - current[-1].end
            chars = sum(len(x.text) + 1 for x in current) + len(w.text)
            if (len(current) >= max_words or gap > max_gap or chars > max_chars
                    or _russian(w.text) != _russian(current[-1].text)     # never two languages on one line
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
