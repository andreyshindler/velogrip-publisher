#!/usr/bin/env bash
# Replaces the Instagram token in .env on the VPS:  deploy/ig-token.sh
# It asks for the new token without showing it, checks it with Instagram (nothing is published), and only then
# saves it and restarts the bot. If the check fails nothing is changed.
set -euo pipefail

REPO="${REPO:-$(cd "$(dirname "$0")/.." && pwd)}"
ENV_FILE="${ENV_FILE:-$REPO/.env}"
GRAPH="${IG_GRAPH_URL:-https://graph.facebook.com/v25.0}"
COMPOSE="${COMPOSE:-docker compose}"

[ "$(id -u)" != 0 ] || [ -n "${ALLOW_ROOT:-}" ] || { echo "run it without sudo, as the user who owns the folder" >&2; exit 1; }
[ -w "$ENV_FILE" ] || { echo "cannot write $ENV_FILE" >&2; exit 1; }

printf 'Paste the new token and press Enter (it is not shown): '
IFS= read -rs TOKEN || true
echo
TOKEN="$(printf %s "$TOKEN" | tr -d '[:space:]')"
case "$TOKEN" in
  ""|*[!A-Za-z0-9_-]*) echo "✗ this does not look like a token. Nothing was changed." >&2; exit 1 ;;
esac

# the token goes through the environment, not the command line, where other users of the server could see it
TOKEN="$TOKEN" GRAPH="$GRAPH" ENV_FILE="$ENV_FILE" python3 - <<'PY'
import json, os, re, sys, urllib.error, urllib.parse, urllib.request
token, graph, path = os.environ["TOKEN"], os.environ["GRAPH"], os.environ["ENV_FILE"]
text = open(path, encoding="utf-8").read()
user = re.search(r"^IG_USER_ID=[\"']?(\d+)", text, re.M)
if not user:
    sys.exit("✗ IG_USER_ID is missing in .env. Nothing was changed.")

def ask(what, **params):
    request = urllib.request.Request(f"{graph}/{what}?{urllib.parse.urlencode(params)}",
                                     headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=30) as reply:
            return json.load(reply)
    except urllib.error.HTTPError as exc:
        try:
            reason = json.load(exc)["error"]["message"]
        except (ValueError, KeyError, TypeError):
            reason = exc.reason
        sys.exit(f"✗ {what.split('/')[-1]}: {reason}\nNothing was changed.")
    except OSError as exc:
        sys.exit(f"✗ no answer from Instagram: {exc}\nNothing was changed.")

account = ask(user[1], fields="username")
print(f"✓ the account: @{account.get('username')}")
ask(f"{user[1]}/content_publishing_limit", fields="quota_usage")
print("✓ it may publish")
reels = [m for m in ask(f"{user[1]}/media", fields="id,media_product_type", limit=50).get("data", [])
         if m.get("media_product_type") == "REELS"]
if reels:
    ask(f"{reels[0]['id']}/insights", metric="views")
    print("✓ it may read the reels' numbers")
else:
    print("  no reels yet, so reading numbers was not checked")

line = f"IG_ACCESS_TOKEN={token}"
text, n = re.subn(r"^IG_ACCESS_TOKEN=.*$", lambda m: line, text, flags=re.M)
if not n:
    text = text.rstrip("\n") + f"\n{line}\n"
new = path + ".new"
with os.fdopen(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
    f.write(text)
os.chmod(new, 0o600)
os.replace(new, path)
print("✓ saved in .env")
PY
unset TOKEN
(cd "$REPO" && $COMPOSE up -d --no-build bot)
echo "✓ the bot restarts with the new token. In Telegram: /report"
