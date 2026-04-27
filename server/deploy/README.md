# TimeTo Sync — Deploy

Скрипты и шаблоны для деплоя `server/` на любой Debian/Ubuntu VPS с Docker.

## Файлы

- `deploy.sh` — идемпотентный bootstrap-скрипт: ставит prereqs, клонит репо, поднимает docker compose, настраивает nginx + Let's Encrypt + systemd
- `timeto-sync.service` — systemd unit для автостарта docker-стека
- `nginx.conf.example` — reverse-proxy с HTTPS и security headers (плейсхолдер `SYNC_DOMAIN` подставляется при деплое)

## Quick start

На VPS под root:

```bash
sudo bash <(curl -fsSL https://raw.githubusercontent.com/ivied/timeto.me/main/server/deploy/deploy.sh) \
  sync.timeto.me  you@example.com
```

После успешного деплоя `BACKUP_SYNC_URL = https://sync.timeto.me`.

## Требования

- Debian 11+/Ubuntu 22.04+
- Открытые порты 80, 443
- DNS A-запись с домена на IP VPS (создать заранее)
- Email для Let's Encrypt уведомлений

## Verify

```bash
curl https://sync.timeto.me/api/health
# {"status":"ok","version":0,"devices":0,"operations":0}
```

## Прописать URL в TimeTo

Android: открыть приложение → Settings → Backup → Backup Sync URL → ввести `https://sync.timeto.me` → Save. Триггернуть auto-backup. Проверить логи и `/api/sync/state`.

## Обновление

```bash
cd /opt/timeto-sync && git pull && cd server && docker compose up -d --build
```

## Backup БД

SQLite файл лежит в `/opt/timeto-sync/server/data/sync.db` (volume из docker-compose). Бэкапить любым способом (rsync, restic, borg).
