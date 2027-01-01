#!/usr/bin/env bash
# One-time setup on the VPS:  sudo deploy/editor.sh
# Connects the bot's edit screen to https://<this server>/reels/ through the nginx that already runs here:
# one line is added to that site's config. It is checked (nginx -t) before it is used and taken back if it is
# not valid. Running it again is safe.   Undo:  sudo deploy/editor.sh --remove
set -euo pipefail

HOST="${EDITOR_HOST:-srv1515969.hstgr.cloud}"
PORT="${EDITOR_HOST_PORT:-18787}"
NGINX="${NGINX:-nginx}"
SNIPPET="${SNIPPET:-/etc/nginx/snippets/velogrip-reels.conf}"
BACKUPS="${BACKUPS:-/var/backups/velogrip-nginx}"
RELOAD="${RELOAD:-}"

[ "$(id -u)" = 0 ] || { echo "run with sudo: sudo $0" >&2; exit 1; }
if ! command -v "$NGINX" >/dev/null; then
  echo "nginx is not installed on the server itself. What listens on port 443:" >&2
  (ss -ltnp 'sport = :443' 2>/dev/null; docker ps --format '{{.Names}}  {{.Image}}  {{.Ports}}' 2>/dev/null | grep 443) >&2 || true
  echo "Nothing was changed. Send this output to Claude." >&2
  exit 1
fi
reload() { if [ -n "$RELOAD" ]; then $RELOAD; else systemctl reload nginx; fi; }

CONFIG="$("$NGINX" -T 2>/dev/null)" || { echo "the current nginx config is not valid (nginx -t). Nothing was changed." >&2; exit 1; }

# Finds the site's HTTPS server block and adds (or removes) the include line. Prints the file it changed.
change() {
  CONFIG="$CONFIG" python3 - "$1" "$HOST" "$SNIPPET" "$BACKUPS" <<'PY'
import os, re, shutil, sys, time
mode, host, snippet, backups = sys.argv[1:]
line = f"    include {snippet};  # the velogrip bot's edit screen (deploy/editor.sh)\n"
files = list(dict.fromkeys(os.path.realpath(f) for f in
                           re.findall(r"^# configuration file (.+):$", os.environ["CONFIG"], re.M)))

def blank(text):                       # comments and quoted strings → spaces, so braces and words in them do not count
    return re.sub(r"#[^\n]*|\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'", lambda m: " " * len(m.group()), text)

def servers(text):                     # (after the opening brace, closing brace) of every server block
    clean = blank(text)
    for m in re.finditer(r"(?<![\w.$-])server\s*\{", clean):
        depth, i = 1, m.end()
        while depth and i < len(clean):
            depth += {"{": 1, "}": -1}.get(clean[i], 0)
            i += 1
        yield m.end(), i - 1, clean[m.end():i - 1]

def save(path, text):
    os.makedirs(backups, exist_ok=True)
    shutil.copy2(path, os.path.join(backups, f"{os.path.basename(path)}.{int(time.time())}"))
    with open(path, "w", encoding="utf-8") as f:      # the same file: owner and mode stay
        f.write(text)
    print(path)

texts = {f: open(f, encoding="utf-8").read() for f in files if os.path.isfile(f)}
ours = [f for f, t in texts.items() if re.search(rf"^[^#\n]*include {re.escape(snippet)};", t, re.M)]
if mode == "remove":
    for f in ours:
        save(f, re.sub(rf"^[^#\n]*include {re.escape(snippet)};[^\n]*\n", "", texts[f], flags=re.M))
    sys.exit()
if ours:
    sys.exit()                         # connected before: only the snippet is refreshed
named, default = [], []
for f, text in texts.items():
    for start, end, body in servers(text):
        listens = re.findall(r"\blisten\s+([^;]+);", body)
        if not any(re.search(r"(?:^|[:\s])443\b", x) for x in listens):
            continue
        names = " ".join(re.findall(r"\bserver_name\s+([^;]+);", body)).split()
        if host in names:
            named.append((f, start, body))
        elif any("default_server" in x for x in listens):
            default.append((f, start, body))
found = named or default
if len(found) != 1:
    sys.exit(f"expected one HTTPS site for {host} in the nginx config, found {len(found)}")
f, start, body = found[0]
if re.search(r"\blocation\s+(?:[=~^*]+\s*)?/reels\b", body):
    sys.exit(f"{f} already has a /reels location")
text = texts[f]
at = text.find("\n", start) + 1
if at == 0 or text[start:at].strip() and not text[start:at].strip().startswith("#"):
    at = start                         # something follows the brace on the same line
    line = "\n" + line
save(f, text[:at] + line + text[at:])
PY
}

if [ "${1:-}" = "--remove" ]; then
  change remove
  "$NGINX" -t || { echo "nginx does not accept its config, so it was not reloaded." >&2; exit 1; }
  reload
  rm -f "$SNIPPET"
  echo "✓ the edit screen is disconnected. To get the chat buttons back, put EDITOR_URL= in .env and restart the bot."
  exit 0
fi

OLD_SNIPPET=""; [ -f "$SNIPPET" ] && OLD_SNIPPET="$(cat "$SNIPPET")"
mkdir -p "$(dirname "$SNIPPET")"
cat > "$SNIPPET" <<CONF
# The velogrip bot's edit screen. Written by velogrip-publisher/deploy/editor.sh
location = /reels { return 301 /reels/; }
location ^~ /reels/ {
    proxy_pass http://127.0.0.1:$PORT/;
    proxy_http_version 1.1;
    proxy_set_header Host \$host;
    proxy_set_header Connection "";
    proxy_read_timeout 60s;
    proxy_max_temp_file_size 0;
    client_max_body_size 1m;
    access_log off;
    add_header X-Robots-Tag "noindex" always;
}
CONF
undo() {
  if [ -n "$OLD_SNIPPET" ]; then printf '%s\n' "$OLD_SNIPPET" > "$SNIPPET"; else rm -f "$SNIPPET"; fi
  if [ -n "${CHANGED:-}" ]; then
    cp "$(ls -t "$BACKUPS/$(basename "$CHANGED")".* | head -1)" "$CHANGED"
  fi
}
if ! CHANGED="$(change add)"; then undo; echo "Nothing was changed. Send this output to Claude." >&2; exit 1; fi
if ! CHECK="$("$NGINX" -t 2>&1)"; then
  undo; echo "$CHECK" >&2; echo "nginx did not accept the change, so it was taken back." >&2; exit 1
fi
reload
echo "✓ nginx forwards https://$HOST/reels/ to the bot${CHANGED:+ (changed: $CHANGED)}"

sleep 1
if ! curl -fsS -m 10 "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; then
  echo "  the bot does not answer on port $PORT yet. If it was just updated, wait a minute; it connects by itself."
elif curl -fsS -m 10 "https://$HOST/reels/health" 2>/dev/null | grep -q velogrip-reels; then
  echo "✓ it answers. The bot will write to you in Telegram within a minute."
else
  echo "!! https://$HOST/reels/ does not reach the bot yet. Send this output to Claude."
fi
