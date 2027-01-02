"""Where the beats and the bars of a piece of music are, by the small model of "Beat This!" (JKU Linz, MIT;
assets/beat_this). beats.py runs it as its own process, so its memory (about 450 MB) is free again afterwards:

    ffmpeg … -ar 22050 -ac 1 -f f32le music.raw;  python -m pipeline.listen music.raw
    → {"beats": [[seconds, how sure a bar starts there 0–1], …], "levels": [[dB, dB of the bass], …] per 0.1 s}
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

MODEL = Path(__file__).resolve().parent.parent / "assets" / "beat_this" / "small0.onnx"
RATE, WINDOW, HOP, MELS = 22050, 1024, 441, 128        # what the model was trained on: 50 frames a second
FPS = RATE / HOP
CHUNK, BORDER = 750, 6    # frames per run (15 s): twice as many take twice the memory and find the same beats
LATE = 0.01               # the model's beats come this much after the drum (measured on known tracks)
LEVEL = 0.1               # seconds per level
BASS = 150                # Hz


def _mel_bank() -> np.ndarray:
    """(frequency bins × 128 bands), 30 Hz–11 kHz on the Slaney mel scale."""
    step = np.log(6.4) / 27
    top = 15 + np.log(11000 / 1000) / step
    mel = np.linspace(30 * 3 / 200, top, MELS + 2)
    hertz = np.where(mel < 15, mel * 200 / 3, 1000 * np.exp((mel - 15) * step))
    bins = np.linspace(0, RATE / 2, WINDOW // 2 + 1)[:, None]
    width = np.diff(hertz)
    return np.maximum(0, np.minimum((bins - hertz[:-2]) / width[:-1], (hertz[2:] - bins) / width[1:]))


def spectrogram(sound: np.ndarray) -> np.ndarray:
    padded = np.pad(sound, WINDOW // 2, mode="reflect")
    frames = np.lib.stride_tricks.sliding_window_view(padded, WINDOW)[::HOP]
    size = np.abs(np.fft.rfft(frames * np.hanning(WINDOW + 1)[:-1], axis=1)) / np.sqrt(WINDOW)
    return np.log1p(1000 * (size @ _mel_bank())).astype(np.float32)


def predict(mel: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Per frame: (is it a beat, does a bar start) as log-odds."""
    import onnxruntime

    options = onnxruntime.SessionOptions()
    options.intra_op_num_threads = 2
    options.enable_cpu_mem_arena = options.enable_mem_pattern = False       # a third of the memory
    options.log_severity_level = 3
    model = onnxruntime.InferenceSession(str(MODEL), options, providers=["CPUExecutionProvider"])
    name, count = model.get_inputs()[0].name, len(mel)
    out = np.full((2, count), -1000.0)
    inner = CHUNK - 2 * BORDER
    starts = list(range(0, count, inner))
    if count > inner:
        starts[-1] = count - inner
    for start in reversed(starts):                        # where two runs overlap, the earlier one counts
        lo, hi = start - BORDER, start + inner + BORDER
        part = np.pad(mel[max(0, lo):hi], ((max(0, -lo), max(0, min(BORDER, hi - count))), (0, 0)))
        beat, bar = model.run(None, {name: part[None]})[:2]
        end = min(count, start + inner)
        out[0, start:end] = beat[0][BORDER:BORDER + end - start]
        out[1, start:end] = bar[0][BORDER:BORDER + end - start]
    return out[0], out[1]


def beats(beat: np.ndarray, bar: np.ndarray) -> list[list[float]]:
    around = np.lib.stride_tricks.sliding_window_view(np.pad(beat, 3, constant_values=-1e4), 7).max(axis=1)
    sure = 1 / (1 + np.exp(-np.clip(np.pad(bar, 2, constant_values=-1e4), -50, 50)))
    found: list[list[float]] = []
    last = -9
    for i in np.flatnonzero((beat == around) & (beat > 0)):
        if i - last > 3:
            shift = 0.0
            if 0 < i < len(beat) - 1:                     # the top of the curve through three frames
                a, b, c = beat[i - 1:i + 2]
                shift = 0.5 * (a - c) / (a - 2 * b + c) if a - 2 * b + c < 0 else 0.0
            found.append([round(max(0.0, float((i + shift) / FPS) - LATE), 3), round(float(sure[i:i + 5].max()), 3)])
            last = i
    return found


def levels(sound: np.ndarray) -> list[list[float]]:
    size = round(LEVEL * RATE)
    parts = sound[:len(sound) // size * size].reshape(-1, size)
    power = np.abs(np.fft.rfft(parts, axis=1)) ** 2 / size ** 2
    low = power[:, :round(BASS * LEVEL) + 1].sum(axis=1)
    return [[round(float(10 * np.log10(v + 1e-9)), 1) for v in pair] for pair in zip(power.sum(axis=1), low)]


def main() -> None:
    sound = np.fromfile(sys.argv[1], dtype="<f4")
    print(json.dumps({"beats": beats(*predict(spectrogram(sound))), "levels": levels(sound)}))


if __name__ == "__main__":
    main()
