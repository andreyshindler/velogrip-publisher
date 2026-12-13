#!/usr/bin/env bash
# Deploy the latest main: pull → build → smoke test → restart the bot → health check.
# If anything fails, the previous version keeps (or goes back to) running.
#
# Started by systemd:
#   velogrip-deploy-poll.timer  every 2 minutes with AUTO=1: deploys only if origin/main moved (a merge)
#   velogrip-deploy.path        when the bot writes run/deploy/request.json (/deploy in Telegram)
# or by hand:  sudo deploy/deploy.sh
#
# Writes run/deploy/result.json (the bot reports it in Telegram) and run/deploy/deploy.log.
set -uo pipefail

REPO="${REPO:-$(cd "$(dirname "$0")/.." && pwd)}"
BRANCH="${DEPLOY_BRANCH:-main}"
DOCKER="${DOCKER:-docker}"
COMPOSE="${COMPOSE:-docker compose}"
IMAGE="${IMAGE:-velogrip-publisher}"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-90}"
STATE="$REPO/run/deploy"
LOG="$STATE/deploy.log"

mkdir -p "$STATE"
exec 9>"$STATE/lock"
flock -n 9 || { echo "a deploy is already running"; exit 0; }

OWNER="$(stat -c %U "$REPO")"
as_owner() {  # git must run as the user who owns the checkout (their SSH key, no "dubious ownership")
  if [ "$(id -un)" = "$OWNER" ]; then "$@"; else runuser -u "$OWNER" -- "$@"; fi
}
git_() { as_owner git -C "$REPO" "$@"; }

# Set when this script re-ran itself after the pull brought a new version of it (see below).
CONTINUE_FROM="${DEPLOY_CONTINUE_FROM:-}"

# Timer run: stay silent unless main has new commits (no log, no result, no Telegram message).
if [ -z "$CONTINUE_FROM" ] && [ "${AUTO:-0}" = 1 ] && [ ! -f "$STATE/request.json" ]; then
  git_ fetch -q origin "$BRANCH" 2>/dev/null || exit 0
  target="$(git_ rev-parse "origin/$BRANCH")"
  [ "$(git_ rev-parse HEAD)" = "$target" ] && exit 0
  # a commit that already failed is retried only by /deploy (or the next merge), not every 2 minutes
  [ "$target" = "$(cat "$STATE/failed_commit" 2>/dev/null)" ] && exit 0
  printf '{"request_id": "auto-%s", "trigger": "auto"}\n' "$(date +%s)" > "$STATE/request.json"
fi

# The request from the bot (chat id, message id, request id); a manual run has none.
if [ -n "$CONTINUE_FROM" ]; then
  :   # running.json is already there
elif [ -f "$STATE/request.json" ]; then
  mv "$STATE/request.json" "$STATE/running.json"
else
  printf '{"request_id": "manual-%s"}\n' "$(date +%s)" > "$STATE/running.json"
fi

compose() { (cd "$REPO" && $COMPOSE "$@"); }

STATUS=failed MESSAGE="" OLD="" NEW="" COMMITS="" REEXEC=0

finish() {
  STATUS="$STATUS" MESSAGE="$MESSAGE" OLD="$OLD" NEW="$NEW" COMMITS="$COMMITS" \
  python3 - "$STATE" <<'PY'
import json, os, sys, time
state = sys.argv[1]
req = json.load(open(f"{state}/running.json"))
log = open(f"{state}/deploy.log", encoding="utf-8", errors="replace").read().splitlines()
result = {**req, "status": os.environ["STATUS"], "ok": os.environ["STATUS"] != "failed",
          "message": os.environ["MESSAGE"], "old": os.environ["OLD"][:7], "new": os.environ["NEW"][:7],
          "commits": [c for c in os.environ["COMMITS"].splitlines() if c], "log_tail": log[-25:],
          "finished": time.time()}
tmp = f"{state}/result.json.tmp"
json.dump(result, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
os.chmod(tmp, 0o644)
os.replace(tmp, f"{state}/result.json")
PY
  rm -f "$STATE/running.json"
  if [ "$STATUS" = failed ] && [ -n "$NEW" ]; then echo "$NEW" > "$STATE/failed_commit"; fi
  if [ "$STATUS" = updated ]; then rm -f "$STATE/failed_commit"; fi
  echo "deploy: $STATUS ${MESSAGE}"
}

rollback() {  # $1 = reason
  MESSAGE="$1"
  echo "!! $1, rolling back to ${OLD:0:7}"
  git_ reset -q --hard "$OLD"
  if $DOCKER image inspect "$IMAGE:previous" >/dev/null 2>&1; then
    $DOCKER tag "$IMAGE:previous" "$IMAGE:latest"
  fi
  if [ "${RESTARTED:-0}" = 1 ]; then
    compose up -d --no-build bot
  fi
}

deploy() {
  if [ -n "$CONTINUE_FROM" ]; then
    OLD="$CONTINUE_FROM"; NEW="$(git_ rev-parse HEAD)"
    COMMITS="$(git_ log --format='%h %s' "$OLD..$NEW" | head -15)"
    echo "== continuing with the new deploy.sh"
    build_and_restart; return
  fi
  echo "== deploy $(date -Is) in $REPO"
  OLD="$(git_ rev-parse HEAD)" || { MESSAGE="not a git checkout"; return; }
  echo "== git fetch"
  git_ fetch -q origin "$BRANCH" || { MESSAGE="git fetch failed"; return; }
  NEW="$(git_ rev-parse "origin/$BRANCH")"
  local current
  current="$(git_ rev-parse --abbrev-ref HEAD)"
  if [ "$current" != "$BRANCH" ]; then
    MESSAGE="the checkout is on branch $current, not $BRANCH"; return
  fi
  if [ -n "$(git_ status --porcelain --untracked-files=no)" ]; then
    MESSAGE="there are local changes in the checkout (git status)"; return
  fi

  if [ "$OLD" = "$NEW" ] && [ "${FORCE:-0}" != 1 ]; then
    STATUS=uptodate; MESSAGE="already up to date"; return
  fi
  COMMITS="$(git_ log --format='%h %s' "$OLD..$NEW" | head -15)"
  git_ merge -q --ff-only "origin/$BRANCH" || { MESSAGE="cannot fast-forward to origin/$BRANCH"; return; }

  # This merge changed deploy.sh itself: let the new version do the rest of the deploy,
  # so a change to the deploy steps applies right away and not one merge later.
  if ! git_ diff --quiet "$OLD" "$NEW" -- deploy/deploy.sh; then
    if bash -n "$REPO/deploy/deploy.sh"; then
      echo "== deploy.sh changed: continuing with the new version"
      REEXEC=1; return
    fi
    rollback "the new deploy.sh has a syntax error"; return
  fi
  build_and_restart
}

build_and_restart() {
  if $DOCKER image inspect "$IMAGE:latest" >/dev/null 2>&1; then
    $DOCKER tag "$IMAGE:latest" "$IMAGE:previous"
  fi

  echo "== build ${NEW:0:7}"
  if ! GIT_COMMIT="${NEW:0:7}" compose build bot; then
    rollback "the image build failed"; return
  fi

  echo "== smoke test"
  if ! compose run --rm --no-deps -T reels python -c "import bot.app, pipeline.run, pipeline.publish; print('imports ok')"; then
    rollback "the new image fails its smoke test"; return
  fi

  # The optional local Bot API server (compose profile "bigfiles"): apply changes to its settings too,
  # but only if it is in use, and never fail the deploy over it.
  if [ -n "$(compose --profile bigfiles ps -q telegram-bot-api 2>/dev/null)" ]; then
    echo "== update the local Bot API server"
    compose --profile bigfiles up -d --no-build telegram-bot-api || echo "!! could not update telegram-bot-api"
  fi

  echo "== restart bot"
  local since
  since="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  RESTARTED=1
  compose up -d --no-build bot || { rollback "docker compose up failed"; return; }

  echo "== health check (up to ${HEALTH_TIMEOUT}s)"
  local waited=0
  while [ "$waited" -lt "$HEALTH_TIMEOUT" ]; do
    if compose logs --since "$since" bot 2>&1 | grep -q "bot ready"; then
      STATUS=updated; MESSAGE="ok"; echo "== bot is up"; return
    fi
    sleep 3; waited=$((waited + 3))
  done
  compose logs --since "$since" --tail 30 bot 2>&1 || true
  rollback "the new bot did not start within ${HEALTH_TIMEOUT}s"
}

if [ -n "$CONTINUE_FROM" ]; then deploy >> "$LOG" 2>&1; else deploy > "$LOG" 2>&1; fi
if [ "$REEXEC" = 1 ]; then
  exec env DEPLOY_CONTINUE_FROM="$OLD" "$REPO/deploy/deploy.sh"
fi
finish
[ "$STATUS" != failed ]
