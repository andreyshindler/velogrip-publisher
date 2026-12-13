#!/usr/bin/env bash
# Tests deploy/deploy.sh with a local "GitHub" (bare repo) and fake docker / docker compose.
#   bash tests/test_deploy.sh
set -euo pipefail

SRC="$(cd "$(dirname "$0")/.." && pwd)"
T="$(mktemp -d)"
trap 'rm -rf "$T"' EXIT
fail() { echo "✗ $*"; exit 1; }

# fake docker + compose: record calls, fail on demand
mkdir -p "$T/bin"
cat > "$T/bin/fake-docker" <<'EOF'
#!/usr/bin/env bash
echo "docker $*" >> "$CALLS"
EOF
cat > "$T/bin/fake-compose" <<'EOF'
#!/usr/bin/env bash
echo "compose $*" >> "$CALLS"
case "$1" in
  build) [ "${FAKE_BUILD_FAIL:-0}" = 1 ] && { echo "build exploded"; exit 1; } ;;
  logs)  [ "${FAKE_NO_READY:-0}" = 1 ] || echo "INFO bot: bot ready (version x)" ;;
  --profile) [ "$3" = ps ] && [ "${FAKE_TGAPI:-0}" = 1 ] && echo c0ffee ;;
esac
exit 0
EOF
chmod +x "$T/bin/"*
export DOCKER="$T/bin/fake-docker" COMPOSE="$T/bin/fake-compose" CALLS="$T/calls" HEALTH_TIMEOUT=3

git init -q --bare -b main "$T/origin.git"
git clone -q "$T/origin.git" "$T/work" 2>/dev/null
cd "$T/work"
git config user.email t@t && git config user.name t
mkdir -p deploy && cp "$SRC/deploy/deploy.sh" deploy/ && echo v1 > app.txt
git add . && git commit -qm "v1" && git push -q origin main
git clone -q "$T/origin.git" "$T/vps" 2>/dev/null       # the checkout on the "VPS"
VPS="$T/vps" STATE="$T/vps/run/deploy"

commit() { (cd "$T/work" && echo "$1" > app.txt && git commit -qam "$1" && git push -q origin main); }
result() { python3 -c "import json,sys; print(json.load(open('$STATE/result.json'))['$1'])"; }
head_msg() { git -C "$VPS" log -1 --format=%s; }

# 1. timer run, nothing new → silent
AUTO=1 "$VPS/deploy/deploy.sh" || fail "auto no-op exited non-zero"
[ ! -f "$STATE/result.json" ] || fail "auto no-op wrote a result"
echo "✓ nothing new: silent"

# 2. a merge lands → timer deploys it
commit "v2 new feature"
: > "$CALLS"
AUTO=1 "$VPS/deploy/deploy.sh" || fail "auto deploy failed: $(cat "$STATE/deploy.log")"
[ "$(result status)" = updated ] || fail "status $(result status)"
[ "$(head_msg)" = "v2 new feature" ] || fail "checkout not updated"
grep -q "v2 new feature" "$STATE/result.json" || fail "commit list missing"
grep -q '"trigger": "auto"' "$STATE/result.json" || fail "trigger missing"
grep -q "compose build bot" "$CALLS" && grep -q "compose up -d --no-build bot" "$CALLS" || fail "no build/up"
grep -q "docker tag velogrip-publisher:latest velogrip-publisher:previous" "$CALLS" || fail "no backup tag"
[ ! -f "$STATE/running.json" ] || fail "running.json left behind"
echo "✓ merge → deployed ($(result old) → $(result new))"

# 3. /deploy from the bot when already current
echo '{"request_id": "r1", "chat_id": 42, "message_id": 7}' > "$STATE/request.json"
"$VPS/deploy/deploy.sh" || fail "uptodate run failed"
[ "$(result status)" = uptodate ] && [ "$(result chat_id)" = 42 ] && [ "$(result request_id)" = r1 ] || fail "uptodate result"
[ ! -f "$STATE/request.json" ] || fail "request not consumed"
echo "✓ /deploy when current → uptodate, reported to the right chat"

# 4. build fails → stays on the old commit
commit "v3 broken build"
: > "$CALLS"
FAKE_BUILD_FAIL=1 AUTO=1 "$VPS/deploy/deploy.sh" && fail "broken build reported success"
[ "$(result status)" = failed ] || fail "status $(result status)"
[ "$(head_msg)" = "v2 new feature" ] || fail "not rolled back: $(head_msg)"
grep -q "compose up" "$CALLS" && fail "bot restarted despite failed build"
grep -q "docker tag velogrip-publisher:previous velogrip-publisher:latest" "$CALLS" || fail "image not restored"
echo "✓ failed build → rolled back, bot untouched ($(result message))"

: > "$CALLS"; before="$(stat -c %Y "$STATE/result.json")"; sleep 1
AUTO=1 "$VPS/deploy/deploy.sh" || fail "retry of a failed commit was not silent"
[ "$(stat -c %Y "$STATE/result.json")" = "$before" ] && [ ! -s "$CALLS" ] || fail "timer retried the failed commit"
echo "✓ timer does not retry the same failed commit every 2 minutes"

# 5. new bot never says "bot ready" → rolled back and restarted on the old image
commit "v4 crashes on start"
: > "$CALLS"
FAKE_NO_READY=1 AUTO=1 "$VPS/deploy/deploy.sh" && fail "crashing bot reported success"
[ "$(head_msg)" = "v4 crashes on start" ] && fail "not rolled back"
[ "$(grep -c "compose up -d --no-build bot" "$CALLS")" = 2 ] || fail "old bot not restarted"
echo "✓ bot fails health check → rolled back to $(head_msg | cut -c1-20)…, old bot restarted"

# 6. local edits on the VPS → refuse
echo "hand edit" > "$VPS/app.txt"
echo '{"request_id": "r-local", "chat_id": 42}' > "$STATE/request.json"
"$VPS/deploy/deploy.sh" && fail "deployed over local changes"
grep -q "local changes" "$STATE/result.json" || fail "wrong message"
git -C "$VPS" checkout -q app.txt
echo "✓ local changes on the VPS → refused"
echo '{"request_id": "r2", "chat_id": 42}' > "$STATE/request.json"
"$VPS/deploy/deploy.sh" || fail "/deploy did not retry the failed commit"
[ "$(head_msg)" = "v4 crashes on start" ] && [ "$(result status)" = updated ] || fail "manual retry"
git -C "$VPS" reset -q --hard HEAD~1
echo "✓ /deploy retries a failed commit on request"

# 7. after the fix is merged, the timer picks it up
commit "v5 fixed"
AUTO=1 "$VPS/deploy/deploy.sh" || fail "fix not deployed"
[ "$(head_msg)" = "v5 fixed" ] || fail "fix not checked out"
echo "✓ next merge deploys normally"
grep -q "compose --profile bigfiles up" "$CALLS" && fail "local Bot API server touched while not in use"

# 8. the local Bot API server, when it runs, gets the new settings too
: > "$CALLS"
commit "v6 server settings"
FAKE_TGAPI=1 AUTO=1 "$VPS/deploy/deploy.sh" || fail "deploy with the local server failed"
grep -q "compose --profile bigfiles up -d --no-build telegram-bot-api" "$CALLS" || fail "local server not updated"
echo "✓ local Bot API server updated when in use"

# 9. a merge that changes deploy.sh: the new version does the rest of that same deploy
: > "$CALLS"
(cd "$T/work" && sed -i 's|^build_and_restart() {$|build_and_restart() {\n  echo "compose NEW-DEPLOY-SCRIPT" >> "$CALLS"|' deploy/deploy.sh \
  && grep -q NEW-DEPLOY-SCRIPT deploy/deploy.sh && git commit -qam "v7 new deploy steps" && git push -q origin main)
AUTO=1 "$VPS/deploy/deploy.sh" || fail "deploy with a new deploy.sh failed"
grep -q "NEW-DEPLOY-SCRIPT" "$CALLS" || fail "the new deploy.sh did not run"
[ "$(grep -c "compose build bot" "$CALLS")" = 1 ] || fail "built more than once"
[ "$(result status)" = updated ] && [ "$(head_msg)" = "v7 new deploy steps" ] || fail "status $(result status)"
grep -q "continuing with the new deploy.sh" "$STATE/deploy.log" || fail "log lost the first half"
grep -q "== git fetch" "$STATE/deploy.log" || fail "log lost the first half"
[ ! -f "$STATE/running.json" ] && [ ! -f "$STATE/request.json" ] || fail "request files left behind"
echo "✓ changed deploy.sh takes effect in the same deploy"

# 10. a deploy.sh with a syntax error is not run: rolled back
(cd "$T/work" && echo 'if then fi (' >> deploy/deploy.sh && git commit -qam "v8 broken deploy.sh" && git push -q origin main)
AUTO=1 "$VPS/deploy/deploy.sh" && fail "broken deploy.sh reported success"
[ "$(head_msg)" = "v7 new deploy steps" ] || fail "not rolled back: $(head_msg)"
grep -q "syntax error" "$STATE/result.json" || fail "wrong message"
echo "✓ broken deploy.sh → rolled back"
echo "ALL GOOD"
