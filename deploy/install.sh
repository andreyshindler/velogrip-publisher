#!/usr/bin/env bash
# One-time setup on the VPS:  sudo deploy/install.sh
# Installs systemd units that run deploy/deploy.sh:
#   - every 2 minutes, if main on GitHub has new commits (automatic deploy after a merge)
#   - when the bot asks for it (/deploy in Telegram)
# Turn the automatic part off with:  sudo systemctl disable --now velogrip-deploy-poll.timer
set -euo pipefail

[ "$(id -u)" = 0 ] || { echo "run with sudo: sudo $0" >&2; exit 1; }
REPO="$(cd "$(dirname "$0")/.." && pwd)"
STATE="$REPO/run/deploy"
command -v python3 >/dev/null || { echo "python3 is needed on the host" >&2; exit 1; }
command -v flock >/dev/null || { echo "flock (util-linux) is needed on the host" >&2; exit 1; }

# The bot container must be able to drop a request file here: use the image's app uid (APP_UID).
APP_ID="$(docker run --rm --entrypoint id velogrip-publisher:latest -u app 2>/dev/null || true)"
case "$APP_ID" in ''|*[!0-9]*) echo "build the image first: docker compose build" >&2; exit 1 ;; esac
mkdir -p "$STATE"
chown "$APP_ID:$APP_ID" "$REPO/run" "$STATE"
chmod 0755 "$REPO/deploy/deploy.sh"

cat > /etc/systemd/system/velogrip-deploy.service <<UNIT
[Unit]
Description=Deploy velogrip-publisher (pull, build, restart the bot)
After=docker.service network-online.target
Requires=docker.service

[Service]
Type=oneshot
WorkingDirectory=$REPO
ExecStart=$REPO/deploy/deploy.sh
TimeoutStartSec=1800
UNIT

cat > /etc/systemd/system/velogrip-deploy.path <<UNIT
[Unit]
Description=Watch for deploy requests from the velogrip bot

[Path]
PathExists=$STATE/request.json
Unit=velogrip-deploy.service

[Install]
WantedBy=multi-user.target
UNIT

cat > /etc/systemd/system/velogrip-deploy-poll.service <<UNIT
[Unit]
Description=Deploy velogrip-publisher if main on GitHub has new commits
After=docker.service network-online.target
Requires=docker.service

[Service]
Type=oneshot
WorkingDirectory=$REPO
Environment=AUTO=1
ExecStart=$REPO/deploy/deploy.sh
TimeoutStartSec=1800
UNIT

cat > /etc/systemd/system/velogrip-deploy-poll.timer <<UNIT
[Unit]
Description=Check GitHub for new commits on main every 2 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=2min
RandomizedDelaySec=15

[Install]
WantedBy=timers.target
UNIT

systemctl daemon-reload
systemctl enable --now velogrip-deploy.path velogrip-deploy-poll.timer
date -Is > "$STATE/installed"
chown "$APP_ID:$APP_ID" "$STATE/installed"
echo "✓ installed: merges to main deploy within ~2 minutes; /deploy in the bot deploys now."
echo "  logs: journalctl -u velogrip-deploy.service   ·   last run: $STATE/deploy.log"
