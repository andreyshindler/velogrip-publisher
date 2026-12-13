#!/usr/bin/env bash
# Check that every tool in the image works. Exit code != 0 if something required is missing.
set -uo pipefail
ok=0
check() { local name="$1"; shift; if out=$("$@" 2>&1); then echo "✓ $name: $(echo "$out" | head -1)"; else echo "✗ $name: $(echo "$out" | tail -1)"; ok=1; fi; }

check ffmpeg       ffmpeg -hide_banner -version
check yt-dlp       yt-dlp --version
check whisper-cli  bash -c 'whisper-cli --help >/dev/null 2>&1 && echo ok'
check node         node -v
check hyperframes  hyperframes --version
check chrome       hyperframes browser path
check claude       claude --version
check python       python -c 'import pipeline, requests; print("pipeline ok")'

MODEL="${MODELS_DIR:-/models}/ggml-${WHISPER_MODEL:-large-v3-turbo-q5_0}.bin"
if [ -s "$MODEL" ]; then echo "✓ model: $MODEL"; else echo "! model missing: run 'docker compose run --rm reels download-models'"; fi
if [ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}${ANTHROPIC_API_KEY:-}" ]; then echo "✓ claude auth: set"; else echo "! claude auth missing: set CLAUDE_CODE_OAUTH_TOKEN in .env (run 'claude setup-token' on the VPS)"; fi
echo "cpus: $(nproc)  mem: $(free -h | awk '/Mem:/{print $2}')  jobs disk free: $(df -h "${JOBS_DIR:-/app/jobs}" | awk 'NR==2{print $4}')"
exit $ok
