#!/usr/bin/env bash
# TimeTo Sync — deploy script (idempotent).
#
# Usage on the VPS (run as root or with sudo):
#   curl -fsSL https://raw.githubusercontent.com/ivied/timeto.me/main/server/deploy/deploy.sh | sudo bash -s -- sync.example.com you@example.com
#
# Or clone the repo and run:
#   sudo bash server/deploy/deploy.sh sync.example.com you@example.com

set -euo pipefail

SYNC_DOMAIN="${1:-}"
LE_EMAIL="${2:-}"

if [[ -z "$SYNC_DOMAIN" || -z "$LE_EMAIL" ]]; then
  echo "Usage: $0 <domain> <letsencrypt-email>"
  echo "Example: $0 sync.timeto.me you@example.com"
  exit 1
fi

INSTALL_DIR="/opt/timeto-sync"
REPO_URL="https://github.com/ivied/timeto.me.git"

echo "==> Installing prerequisites"
apt-get update -qq
apt-get install -y -qq git docker.io docker-compose-plugin nginx certbot python3-certbot-nginx

echo "==> Cloning/updating repo at $INSTALL_DIR"
if [[ -d "$INSTALL_DIR/.git" ]]; then
  git -C "$INSTALL_DIR" pull --ff-only
else
  git clone --depth 1 "$REPO_URL" "$INSTALL_DIR"
fi

echo "==> Starting docker stack"
cd "$INSTALL_DIR/server"
docker compose down 2>/dev/null || true
docker compose up -d --build
sleep 3
curl -fsS http://127.0.0.1:8080/api/health
echo

echo "==> Installing systemd unit"
cp "$INSTALL_DIR/server/deploy/timeto-sync.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable timeto-sync.service

echo "==> Configuring nginx"
sed "s/SYNC_DOMAIN/$SYNC_DOMAIN/g" "$INSTALL_DIR/server/deploy/nginx.conf.example" \
  > /etc/nginx/sites-available/timeto-sync
ln -sf /etc/nginx/sites-available/timeto-sync /etc/nginx/sites-enabled/timeto-sync
mkdir -p /var/www/certbot
nginx -t
systemctl reload nginx

echo "==> Issuing/renewing TLS cert via certbot"
certbot --nginx -d "$SYNC_DOMAIN" --non-interactive --agree-tos -m "$LE_EMAIL" --redirect

echo "==> Verifying public endpoint"
curl -fsS "https://$SYNC_DOMAIN/api/health"
echo

echo "==> Done."
echo "    BACKUP_SYNC_URL = https://$SYNC_DOMAIN"
echo "    Next: open TimeTo on Android, set Backup Sync URL in settings, trigger auto-backup,"
echo "    then verify on the server: curl https://$SYNC_DOMAIN/api/sync/state"
