# TimeTo — Client Sync Adapter (Android + iOS via KMP shared)

Notion card: https://www.notion.so/TimeTo-sync-client-adapter-Android-iOS-34f8e03c4e3a8168b2e8f91cda565329
Repo: https://github.com/ivied/timeto.me  (fork, push к ivied)

## Контекст

В `main` уже есть `server/` (FastAPI + SQLite, операционный sync) и заглушка `shared/.../backups/BackupSync.kt`, которая шлёт *полный JSON-бэкап* на корневой `POST`. Но сервер этот endpoint не имеет — он принимает массивы операций на `POST /api/sync/push`. Нужно превратить клиент в полноценного потребителя серверного API.

Серверные эндпоинты (см. `server/app/main.py`):

- `POST /api/sync/register` — `{device_id, device_name, platform}` → `{registered, current_version}`
- `POST /api/sync/push` — `{device_id, operations:[{op_type, entity_type, entity_id, data, timestamp, client_op_id?}]}` → `{version, operations_applied, conflicts}`
- `GET /api/sync/pull?device_id=...&since_version=N` → `{operations:[...], current_version}`
- `GET /api/sync/state` → `{version, entities:[...]}`
- `GET /api/sync/snapshot/{version}` — полный снимок состояния на версии
- `GET /api/health`

Entity types в сервере (см. `server/app/models.py`): `intervals, goals, tasks, checklists, checklist_items, shortcuts, repeatings, event_templates, notes, kv` (и `events` в Backup.kt).

Операции: `create | update | delete`. Last-write-wins по `timestamp` (миллисекунды).

## Цель этой ветки (MVP)

Сделать `BackupSync` *настоящим* клиентом операционного API. **Не переписывать store слой** — берём полный snapshot и конвертируем в операции.

### Push (upload)

1. Адаптер `SyncClient` (новый файл `shared/.../backups/SyncClient.kt`):
   - Регистрирует устройство при первом вызове (если ещё не зарегистрировано — флаг в KvDb).
   - Берёт JSON snapshot через существующий `Backup.create("autobackup")`.
   - Парсит JSON и для каждой записи каждой коллекции (`tasks, goals, ...`) генерирует операцию `create` с `op_type="create"`, `entity_type=<имя коллекции>`, `entity_id=<id записи>`, `data=<полный JSON-объект записи>`, `timestamp=<now ms>`.
   - Шлёт батчем на `POST /api/sync/push`.
   - Сохраняет `version` из ответа в `KvDb.KEY.SYNC_LAST_PUSHED_VERSION`.
2. Сохранить `BackupSync.uploadIfEnabled` обратно совместимым *по поведению* — оно вызывается из `AutoBackupAndroid` после авто-бэкапа. Внутри теперь должно использовать `SyncClient.push(...)` вместо старого raw POST.
3. Если `BACKUP_SYNC_URL` пустой — ничего не делать (как сейчас).

### Pull (download) — отдельный публичный метод

`SyncClient.pullAndApply()`:
1. Читает `KvDb.KEY.SYNC_LAST_PULLED_VERSION` (default 0).
2. `GET /api/sync/pull?device_id=...&since_version=N`.
3. Применяет операции к локальной БД через transaction:
   - Группирует операции по entity_type
   - Для каждой записи: `create`/`update` → `Backupable__Item.backupable__restore(json)` (можно сначала delete-by-id потом insert), `delete` → удаление по id.
4. Сохраняет `current_version` из ответа в `SYNC_LAST_PULLED_VERSION`.
5. Логирует через `zlog`.

> ⚠️ Применение операций должно происходить **внутри одной транзакции** через тот же паттерн, что в `Backup.restore()`. Использовать `db.transaction { ... }` без коркорутин внутри.

### Где вызывать pull

- В `AutoBackupAndroid` — после успешного push можно сразу делать pull (опционально, для двусторонней синхронизации).
- В `Cache.init()` или при старте app — pull при запуске, чтобы подтянуть изменения с других устройств.
- На iOS — аналогично через iOS-side delegate.

### Регистрация устройства

- При первом push: если `KvDb.KEY.SYNC_DEVICE_ID` пуст → сгенерировать UUID (`UnixTime`-based или `kotlin.random.Random` UUID), вызвать `POST /api/sync/register` с `device_name=SystemInfo.device`, `platform=<android|ios>`. Сохранить device_id в KvDb.
- При последующих push — переиспользовать сохранённый device_id.

## Что добавить в KvDb.KEY

```
SYNC_DEVICE_ID
SYNC_LAST_PUSHED_VERSION
SYNC_LAST_PULLED_VERSION
SYNC_DEVICE_REGISTERED   // bool флаг
```

(`BACKUP_SYNC_URL` уже есть.)

## Тесты

`shared/src/commonTest/.../SyncClientTest.kt`:
- mock-сервер (Ktor MockEngine) проверяет:
  - register вызывается один раз (на первый push)
  - push отправляет правильный shape (operations как массив, timestamp заполнен, op_type=create)
  - pull читает since_version из KvDb и сохраняет current_version
  - apply операций корректно создаёт/обновляет/удаляет записи
- e2e против локального сервера (опционально, behind флаг env): запустить `python3 -m uvicorn app.main:app` и прогнать против него

`server/` тесты не трогать — они уже зелёные.

## Сборка/проверка

- JDK 21 (через brew): `export JAVA_HOME=/opt/homebrew/opt/openjdk@21/libexec/openjdk.jdk/Contents/Home && export PATH=$JAVA_HOME/bin:$PATH`
- Android SDK (через brew): `export ANDROID_HOME=/opt/homebrew/share/android-commandlinetools` (см. `local.properties`: `sdk.dir=/opt/homebrew/share/android-commandlinetools`)
- `./gradlew :shared:compileKotlinMetadata` — должна проходить
- `./gradlew :shared:allTests` — все зелёные
- `./gradlew :android:assembleDebug` — успешно

## Доставка

- Ветка: `feature/client-sync-adapter`
- Базируется на `main` форка `ivied/timeto.me`
- Коммиты атомарные:
  1. `feat(shared): add KvDb keys for sync (device_id, versions, registered)`
  2. `feat(shared): add SyncClient adapter for operational sync`
  3. `feat(shared): wire BackupSync.uploadIfEnabled to SyncClient.push`
  4. `feat(shared): SyncClient.pullAndApply with transaction restore`
  5. `feat(android): pull on auto-backup completion`
  6. `test(shared): SyncClient unit tests with Ktor MockEngine`
- PR в `ivied/timeto.me` с базой `main`, заголовок `feat: client sync adapter (operational protocol)`, body с описанием и ссылкой на Notion.

## Что НЕ делать

- Не переписывать `Backup.kt`/`Backupable.kt` (только использовать).
- Не трогать сервер.
- Не делать инкрементальные операции на каждый CRUD (это следующая итерация).
- Не править iOS-обёртку, если для iOS-таргета нужны platform-specific вызовы — оставить TODO (через `expect/actual`) и создать issue в Notion.
- Не мерджить — Серёга будет ревьюить PR сам.

## Definition of Done

- [ ] PR открыт в `ivied/timeto.me`, base=main
- [ ] `./gradlew :shared:allTests` зелёные
- [ ] `./gradlew :android:assembleDebug` успешно
- [ ] Manual smoke: запустить локальный сервер (`cd server && python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8080`), прописать `BACKUP_SYNC_URL=http://127.0.0.1:8080` в KvDb (или через настройки), запустить Android — проверить в логах что push прошёл, в `/api/sync/state` появились entities. Привести команды в PR description.
- [ ] Notion-карточка `34f8e03c-4e3a-8168-b2e8-f91cda565329` обновлена: context graph (ЧТО/ПОЧЕМУ/КАК/РЕШЕНИЯ/ПРОБЛЕМЫ/СВЯЗИ) заполнен, статус → QA.
- [ ] Если что-то блокирует — карточка → Blocked с пояснением, не молчать.
