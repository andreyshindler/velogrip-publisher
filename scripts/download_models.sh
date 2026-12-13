#!/usr/bin/env bash
# Download the whisper.cpp model (+ the small Silero VAD model) into $MODELS_DIR.
# Usage: download-models [model-name]   e.g. large-v3-turbo-q5_0 (default), large-v3-turbo-q8_0, medium-q5_0
set -euo pipefail

MODELS_DIR="${MODELS_DIR:-/models}"
MODEL="${1:-${WHISPER_MODEL:-large-v3-turbo-q5_0}}"
HF="https://huggingface.co"

fetch() {  # url dest min_bytes
  local url="$1" dest="$2" min="$3"
  if [ -s "$dest" ] && [ "$(stat -c %s "$dest")" -ge "$min" ]; then
    echo "✓ $(basename "$dest") already present"; return
  fi
  echo "↓ $(basename "$dest")"
  curl -fL --progress-bar --retry 4 --retry-delay 3 -C - -o "$dest.part" "$url"
  [ "$(stat -c %s "$dest.part")" -ge "$min" ] || { echo "✗ $dest: download too small" >&2; exit 1; }
  mv "$dest.part" "$dest"
}

mkdir -p "$MODELS_DIR"
fetch "$HF/ggerganov/whisper.cpp/resolve/main/ggml-${MODEL}.bin" "$MODELS_DIR/ggml-${MODEL}.bin" 50000000
fetch "$HF/ggml-org/whisper-vad/resolve/main/ggml-silero-v5.1.2.bin" "$MODELS_DIR/ggml-silero-v5.1.2.bin" 500000
ls -lh "$MODELS_DIR"
