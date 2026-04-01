# TimeTo — Сервер операционной синхронизации

## Что это

Сервер для синхронизации данных TimeTo между несколькими устройствами. Вместо передачи полных бэкапов используется **операционный подход** — устройства отправляют дельты (операции), а сервер их применяет и хранит полную историю.

## Архитектура

```
┌─────────┐     push (дельты)     ┌─────────────┐
│  iOS    │ ──────────────────►  │             │
│  Device │ ◄──────────────────  │   Sync      │
│         │     pull (с версии)   │   Server    │
└─────────┘                       │             │
                                  │  (source    │
┌─────────┐     push (дельты)     │   of truth) │
│ Android │ ──────────────────►  │             │
│ Device  │ ◄──────────────────  │             │
└─────────┘     pull (с версии)   └──────┬──────┘
                                         │
                                    SQLite DB
                                  (operations,
                                   snapshots,
                                   state)
```

- **Сервер** = единственный source of truth
- **Устройства** = клиенты, отправляют операции
- **Дельты** вместо полных бэкапов — экономия трафика
- **Версионирование** — каждая операция получает глобальную версию
- **Snapshots** — полные снимки состояния после каждого push-батча

## Entity Types

| Тип | Описание |
|-----|----------|
| `intervals` | Временные интервалы |
| `goals` | Цели |
| `tasks` | Задачи |
| `checklists` | Чеклисты |
| `checklist_items` | Элементы чеклистов |
| `shortcuts` | Ярлыки |
| `repeatings` | Повторяющиеся события |
| `event_templates` | Шаблоны событий |
| `notes` | Заметки |
| `kv` | Key-Value хранилище |

## Op Types

- `create` — создание сущности
- `update` — обновление сущности
- `delete` — удаление сущности (tombstone)

## API Endpoints

### `POST /api/sync/register` — Регистрация устройства

```bash
curl -X POST http://localhost:8080/api/sync/register \
  -H "Content-Type: application/json" \
  -d '{"device_id": "iphone-001", "device_name": "iPhone 15", "platform": "ios"}'
```

Ответ:
```json
{"device_id": "iphone-001", "registered": true, "current_version": 0}
```

### `POST /api/sync/push` — Отправка операций

```bash
curl -X POST http://localhost:8080/api/sync/push \
  -H "Content-Type: application/json" \
  -d '{
    "device_id": "iphone-001",
    "operations": [
      {
        "op_type": "create",
        "entity_type": "tasks",
        "entity_id": "task-abc-123",
        "data": {"title": "Купить молоко", "is_done": false},
        "timestamp": 1711987200.0,
        "client_op_id": "local-op-1"
      }
    ]
  }'
```

Ответ:
```json
{"version": 1, "operations_applied": 1, "conflicts": []}
```

### `GET /api/sync/pull` — Получение изменений

```bash
curl "http://localhost:8080/api/sync/pull?device_id=iphone-001&since_version=0"
```

Ответ:
```json
{
  "operations": [
    {
      "id": 1, "version": 1, "device_id": "iphone-001",
      "op_type": "create", "entity_type": "tasks", "entity_id": "task-abc-123",
      "data": {"title": "Купить молоко", "is_done": false},
      "timestamp": 1711987200.0, "client_op_id": "local-op-1",
      "created_at": "2024-04-01T12:00:00+00:00"
    }
  ],
  "current_version": 1
}
```

### `GET /api/sync/state` — Полное текущее состояние

```bash
curl http://localhost:8080/api/sync/state
```

### `GET /api/sync/snapshot/{version}` — Snapshot для rollback

```bash
curl http://localhost:8080/api/sync/snapshot/5
```

### `GET /api/health` — Проверка здоровья

```bash
curl http://localhost:8080/api/health
```

## Разрешение конфликтов

Конфликт возникает когда два устройства изменяют одну и ту же сущность, и одно из них не получило изменения другого перед push-ом.

### Стратегия

1. **Delete wins over edit** — удаление всегда побеждает редактирование (tombstone). Если одно устройство удалило сущность, а другое отредактировало — удаление выигрывает.

2. **Last-write-wins** — для остальных случаев выигрывает операция с более поздним `timestamp`. Каждое устройство ставит timestamp при создании операции.

### Пример конфликта

1. Устройство A создаёт задачу T1 (version=1)
2. Устройство B (не зная об этом) обновляет T1 с timestamp=now+10
3. Сервер определяет конфликт: T1 была изменена после последнего pull устройства B
4. Применяет last-write-wins: обновление B с более поздним timestamp побеждает

### Исключения

- KV-ключ `BACKUP_SYNC_URL` **не синхронизируется** (каждое устройство хранит свой URL)

## Запуск

### Docker Compose (рекомендуется)

```bash
cd server/
docker-compose up -d
```

Сервер будет доступен на `http://localhost:8080`.

### Напрямую через uvicorn

```bash
cd server/
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8080
```

## Тесты

```bash
cd server/
pip install -r requirements.txt
python -m pytest tests/ -v
```

Тесты покрывают:
- Регистрацию устройств
- Push одной и нескольких операций
- Pull с определённой версии
- Конфликт last-write-wins
- Конфликт delete vs edit
- Полное состояние
- Создание и получение snapshot-ов
- Исключение BACKUP_SYNC_URL
- Health check
- Ошибку push на незарегистрированное устройство
