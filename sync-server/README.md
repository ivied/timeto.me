# TimeTo Sync Server

Минимальный sync-сервер для TimeTo (last-write-wins).

## Эндпоинты

- `POST /backup?filename=<name>` — загрузить бэкап (JSON body)
- `GET /backup/latest` — получить последний бэкап
- `GET /backup/list` — список всех бэкапов
- `GET /health` — healthcheck

## Настройка в TimeTo

Settings → BACKUP_SYNC_URL → `https://your-server:8420/backup`

## Запуск

```bash
pip install -r requirements.txt
SYNC_TOKEN=your-secret PORT=8420 python server.py
```

## Docker

```bash
docker build -t timeto-sync .
docker run -p 8420:8420 -v /data/backups:/data/backups -e SYNC_TOKEN=secret timeto-sync
```

## Переменные окружения

- `SYNC_TOKEN` — Bearer token для авторизации (пустой = без авторизации)
- `PORT` — порт (по умолчанию 8420)
- `BACKUP_DIR` — директория для хранения бэкапов (по умолчанию ./backups)
- `MAX_BACKUPS` — максимальное количество хранимых бэкапов (по умолчанию 50)
