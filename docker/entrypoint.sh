#!/usr/bin/env bash
# Runs as root: make the mounted volumes writable for the app user, then drop privileges.
set -euo pipefail

for d in "${JOBS_DIR:-/app/jobs}" "${MODELS_DIR:-/models}" "${RUN_DIR:-/app/run}" "${MUSIC_DIR:-/app/music}"; do
  mkdir -p "$d"
  if [ "$(id -u)" = "0" ] && [ "$(stat -c %u "$d")" != "$(id -u app)" ]; then
    chown app:app "$d" || true
  fi
done

case "${1:-}" in
  download-models) shift; set -- /app/scripts/download_models.sh "$@" ;;
  doctor)          shift; set -- /app/scripts/doctor.sh "$@" ;;
  reel)            shift; set -- python -m pipeline.run "$@" ;;
  bot)             shift; set -- python -m bot "$@" ;;
esac

if [ "$(id -u)" = "0" ]; then
  exec setpriv --reuid=app --regid=app --init-groups env HOME=/home/app "$@"
fi
exec "$@"
