#!/usr/bin/env bash
# deploy/editor.sh against a real nginx config (needs root and nginx; inside a container):
#   docker run --rm -v "$PWD":/r:ro <image with nginx, python3, curl, openssl> bash /r/tests/test_editor_nginx.sh
set -uo pipefail
cd "$(dirname "$0")/.."
HOST=srv1515969.hstgr.cloud; SITE=/etc/nginx/sites-available/coach
fail() { echo "✗ $1"; exit 1; }
mkdir -p /etc/nginx/sites-available /etc/nginx/sites-enabled /etc/nginx/conf.d /etc/nginx/snippets
rm -f /etc/nginx/sites-enabled/default
openssl req -x509 -newkey rsa:2048 -nodes -keyout /tmp/k.pem -out /tmp/c.pem -days 2 -subj "/CN=$HOST" \
  -addext "subjectAltName=DNS:$HOST" 2>/dev/null
cp /tmp/c.pem /usr/local/share/ca-certificates/t.crt; update-ca-certificates >/dev/null 2>&1
echo "127.0.0.1 $HOST" >> /etc/hosts
cat > /etc/nginx/nginx.conf <<'N'
events {}
http { include /etc/nginx/conf.d/*.conf; include /etc/nginx/sites-enabled/*; }
N
cat > $SITE <<N
# server { a comment with a brace
server {
    listen 80;
    server_name $HOST;
    return 301 https://\$host\$request_uri;
}
server { # the real one }
    server_name $HOST;
    add_header X-Frame-Options "DENY";
    location / { return 200 "the coach {site}"; }
    listen 443 ssl; # managed by Certbot
    ssl_certificate /tmp/c.pem;
    ssl_certificate_key /tmp/k.pem;
}
N
cat > /etc/nginx/sites-available/other <<'N'
server { listen 443 ssl; server_name other.example; ssl_certificate /tmp/c.pem; ssl_certificate_key /tmp/k.pem; return 200 other; }
N
ln -sf $SITE /etc/nginx/sites-enabled/coach; ln -sf /etc/nginx/sites-available/other /etc/nginx/sites-enabled/other
cp $SITE /tmp/original
mkdir -p /tmp/bot; echo '{"app": "velogrip-reels"}' > /tmp/bot/health; echo page > /tmp/bot/index.html
(cd /tmp/bot && python3 -m http.server 18787 --bind 127.0.0.1 >/dev/null 2>&1) &
nginx || fail "nginx does not start"
export RELOAD="nginx -s reload"
get() { curl -sS --noproxy '*' "https://$HOST$1"; }

NO_PROXY='*' no_proxy='*' bash deploy/editor.sh > /tmp/out 2>&1 || fail "first run: $(cat /tmp/out)"
grep -q "it answers" /tmp/out || fail "not connected: $(cat /tmp/out)"
[ "$(get /reels/)" = page ] || fail "the page: $(get /reels/)"
[ "$(get /)" = "the coach {site}" ] || fail "the site changed: $(get /)"
curl -sSI --noproxy '*' "https://$HOST/reels/" | grep -qi x-frame-options && fail "the site's frame header is on the page"
[ "$(diff /tmp/original $SITE | grep -c '^[<>]')" = 1 ] || fail "more than one line changed: $(diff /tmp/original $SITE)"
[ -L /etc/nginx/sites-enabled/coach ] || fail "the link became a file"
echo "✓ connected: one line added, the site as before"

cp $SITE /tmp/connected
NO_PROXY='*' no_proxy='*' bash deploy/editor.sh > /tmp/out 2>&1 || fail "second run: $(cat /tmp/out)"
cmp -s /tmp/connected $SITE || fail "the second run changed the config again"
echo "✓ a second run changes nothing"

bash deploy/editor.sh --remove > /tmp/out 2>&1 || fail "remove: $(cat /tmp/out)"
cmp -s /tmp/original $SITE || fail "remove left something: $(diff /tmp/original $SITE)"
echo "✓ --remove restores the original"

EDITOR_HOST_PORT="1;bad" bash deploy/editor.sh > /tmp/out 2>&1 && fail "a bad config was accepted"
cmp -s /tmp/original $SITE && [ ! -e /etc/nginx/snippets/velogrip-reels.conf ] && nginx -t 2>/dev/null || fail "not rolled back"
echo "✓ a config nginx refuses is taken back"

sed -i 's#location / {#location /reels { return 200 x; }\n    location / {#' $SITE; cp $SITE /tmp/taken
bash deploy/editor.sh > /tmp/out 2>&1 && fail "took over an existing /reels"
cmp -s /tmp/taken $SITE || fail "changed a site that has its own /reels"
EDITOR_HOST=unknown.example bash deploy/editor.sh > /tmp/out 2>&1 && fail "connected to some other site"
cmp -s /tmp/taken $SITE || fail "changed the config for an unknown host"
echo "✓ refuses an existing /reels and an unknown host"
echo "ALL GOOD"
