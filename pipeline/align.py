"""Give the editor's corrected caption text the word timings of the transcript.

The editor (Claude) returns caption lines with fixed spelling but only a rough start/end per line; the
transcript has every word's time from whisper's token alignment (~0.1 s). Spreading a line's span over its
words by length put the highlight up to half a second off, and the line itself started when the editor
guessed. Here each line's words are matched to the transcript words around it (a small alignment that
allows fixed spellings, added and dropped words), and every matched word takes the time it was said.
Words the transcript does not have are placed between their neighbours. A line that matches too little
keeps the editor's span (spread by length, as before).
"""

from __future__ import annotations

import difflib
import re
from typing import Sequence

from .transcribe import Word

MARGIN = 1.5          # seconds around the editor's line in which its words are looked for
SKIP_TOKEN = 0.4      # cost of a caption word the transcript does not have
SKIP_INSIDE = 0.3     # cost of leaving out a transcript word inside the line's span
SKIP_OUTSIDE = 0.02   # ... outside it (it belongs to the line before or after)
SUBSTITUTE = 0.3      # a caption word in a transcript word's place scores similarity - this
MIN_MATCHED = 0.5     # share of a line's words that must be found, else the editor's span is kept
MIN_WORD = 0.08       # shortest time a word is highlighted

_NIQQUD = re.compile(r"[֑-ׇ]")
_PUNCT = re.compile(r"[^\w]", re.UNICODE)
_FINAL = str.maketrans("ךםןףץё", "כמנפצе")   # Hebrew final letters; Russian ё is often written е


def normalize(token: str) -> str:
    return _PUNCT.sub("", _NIQQUD.sub("", token)).lower().translate(_FINAL)


def similarity(a: str, b: str) -> float:
    a, b = normalize(a), normalize(b)
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def spread(tokens: Sequence[str], start: float, end: float) -> list[tuple[float, float, str]]:
    """Share a span between words by their length (for words without a time of their own)."""
    if not tokens:
        return []
    weights = [len(t) + 2 for t in tokens]
    total, t, out = sum(weights), start, []
    for tok, w in zip(tokens, weights):
        d = (end - start) * w / total
        out.append((round(t, 3), round(t + d, 3), tok))
        t += d
    return out


def _align(tokens: list[str], words: list[Word], start: float, end: float) -> list[int | None]:
    """For each token, the index of its transcript word (or None): the best-scoring monotone alignment."""
    n, m = len(tokens), len(words)
    inside = [w.end > start - 0.2 and w.start < end + 0.2 for w in words]
    skip_word = [SKIP_INSIDE if inside[j] else SKIP_OUTSIDE for j in range(m)]
    neg = float("-inf")
    score = [[neg] * (m + 1) for _ in range(n + 1)]
    move = [[0] * (m + 1) for _ in range(n + 1)]       # 1 = pair, 2 = skip token, 3 = skip word
    score[0][0] = 0.0
    for i in range(n + 1):
        for j in range(m + 1):
            here = score[i][j]
            if here == neg:
                continue
            if i < n and j < m:
                sim = similarity(tokens[i], words[j].text)
                if sim >= 0.5 or inside[j]:            # a misheard word in its place still gives the time
                    s = here + sim - SUBSTITUTE
                    if s > score[i + 1][j + 1]:
                        score[i + 1][j + 1], move[i + 1][j + 1] = s, 1
            if i < n:
                s = here - SKIP_TOKEN
                if s > score[i + 1][j]:
                    score[i + 1][j], move[i + 1][j] = s, 2
            if j < m:
                s = here - skip_word[j]
                if s > score[i][j + 1]:
                    score[i][j + 1], move[i][j + 1] = s, 3
    pairs: list[int | None] = [None] * n
    i, j = n, m
    while i or j:
        mv = move[i][j]
        if mv == 1:
            i, j = i - 1, j - 1
            pairs[i] = j
        elif mv == 2:
            i -= 1
        else:
            j -= 1
    return pairs


def timed_line(text: str, start: float, end: float, words: Sequence[Word],
               used: set[int] | None = None) -> list[tuple[float, float, str]]:
    """The words of one caption line with source times. `used` (transcript indices already given to
    earlier lines) is updated, so one spoken word never times two caption words."""
    tokens = text.split()
    if not tokens:
        return []
    used = used if used is not None else set()
    window = [k for k, w in enumerate(words)
              if k not in used and w.end > start - MARGIN and w.start < end + MARGIN]
    if window:
        pairs = _align(tokens, [words[k] for k in window], start, end)
    else:
        pairs = [None] * len(tokens)
    matched = [window[p] if p is not None else None for p in pairs]
    if sum(p is not None for p in matched) < MIN_MATCHED * len(tokens):
        return spread(tokens, start, end)
    used.update(k for k in matched if k is not None)

    out: list[tuple[float, float, str] | None] = [None] * len(tokens)
    for i, k in enumerate(matched):
        if k is not None:
            out[i] = (words[k].start, max(words[k].end, words[k].start + MIN_WORD), tokens[i])
    i = 0
    while i < len(tokens):                      # runs of words the transcript does not have
        if out[i] is not None:
            i += 1
            continue
        j = i
        while j < len(tokens) and out[j] is None:
            j += 1
        before = out[i - 1] if i > 0 else None
        after = out[j] if j < len(tokens) else None
        need = MIN_WORD * (j - i)
        if before and after:
            a, b = before[1], after[0]
            if b - a < need:                    # no pause between them: share the word before
                a = max(before[0] + MIN_WORD, b - need)
                out[i - 1] = (before[0], a, before[2])
        elif before:
            a = before[1]
            b = a + max(need, 0.3 * (j - i))
        else:
            b = after[0]
            a = max(0.0, b - max(need, 0.3 * (j - i)))
        for idx, piece in enumerate(spread(tokens[i:j], a, max(b, a + need))):
            out[i + idx] = piece
        i = j
    timed = [(round(s, 3), round(e, 3), t) for s, e, t in out]
    for idx in range(1, len(timed)):            # keep them in order
        s, e, t = timed[idx]
        if s < timed[idx - 1][0]:
            s = timed[idx - 1][0]
            timed[idx] = (s, max(e, s + MIN_WORD), t)
    return timed
