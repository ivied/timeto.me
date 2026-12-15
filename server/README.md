# TimeTo sync server

A small personal server for [timeto.me](https://timeto.me). The phone uploads all
app data to it; scripts and agents read where the time went.

- The phone is the single source of truth. Sync is one-way: phone → server.
- The phone uploads the same JSON the app writes as its backup. The server works
  out what was created, changed and deleted, so edits and deletions made in the
  app reach the server.
- Every collection of the backup is stored, including ones added by future app
  versions. Intervals and activities are also exposed as a timeline.
- The latest full snapshot of each day is kept in the app's own backup format and
  can be restored in the app.

FastAPI + SQLite, one container, about 50 MB of memory.

## Security

- Every endpoint except `GET /api/health` needs `Authorization: Bearer <token>`.
  The health check returns only `{"status":"ok"}`.
- Two tokens: `TIMETO_SYNC_TOKEN` (the phone: upload and read) and the optional
  `TIMETO_READ_TOKEN` (agents: read only). The server does not start without a
  sync token of at least 32 characters.
- The container port is bound to `127.0.0.1`. Put a reverse proxy or a tunnel
  with HTTPS in front of it. The app refuses to send the token over plain http.
- The app account credentials (`TOKEN`, `TOKEN_PASSWORD` in the app's key-value
  table) are removed on the phone and again on the server.
- Tokens live in `.env`, which is git-ignored.

## Run

```bash
cp .env.example .env      # then fill in the tokens
docker compose up -d --build
curl http://127.0.0.1:8787/api/health
```

Without Docker:

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
set -a; . ./.env; set +a
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8787
.venv/bin/python -m pytest
```

## Reading the data

```bash
AUTH="Authorization: Bearer $TIMETO_READ_TOKEN"

curl -H "$AUTH" "http://127.0.0.1:8787/api/summary"                              # today
curl -H "$AUTH" "http://127.0.0.1:8787/api/summary?from=2026-12-07&to=2026-12-13" # a week
curl -H "$AUTH" "http://127.0.0.1:8787/api/timeline?from=2026-12-10"              # every interval of a day
```

| Endpoint | What it returns |
|---|---|
| `GET /api/summary?from=&to=&tz=` | Seconds per activity: totals for the range and per day |
| `GET /api/timeline?from=&to=&tz=` | Intervals with start, end, activity, parent activities and note |
| `GET /api/activities` | Activities with their parent chain |
| `GET /api/sync/status` | When the phone last uploaded, app version, record counts |
| `GET /api/entities` | Every synced collection with record counts |
| `GET /api/entities/{type}` | Raw records of a collection (`tasks`, `notes`, `checklists`, …) |
| `GET /api/backup/latest` | Latest full snapshot as a file the app can restore |
| `PUT /api/sync/backup` | Upload a snapshot (the phone) |

Dates are `YYYY-MM-DD`; `from` defaults to today and `to` to `from`.

How to read the numbers:

- An interval lasts until the next one starts. The last interval is still running
  and is counted only up to `data_as_of`, the moment of the last upload: the
  server knows nothing about what happened after it. Check `data_as_of` before
  trusting today's totals.
- A day starts at local midnight plus the app's "day start" setting. The time
  zone is the `tz` parameter, else the zone the phone reported, else `TIMETO_TZ`.
- Deleted records are kept and marked (`include_deleted=true` on
  `/api/entities/{type}`); they are never counted in the timeline.

## Uploading

`PUT /api/sync/backup` with the backup JSON as the body (`Content-Encoding: gzip`
is accepted).

- `intervals_limit=N` — the phone sent only its latest N intervals. Older
  intervals are left alone; everything else in the snapshot is still complete.
- `tz=Area/City` — the phone's time zone.

The server refuses a snapshot, leaving the data untouched, if it has no intervals
or activities, comes from an app version older than the "activities" schema, is
older than what the server already has (409), or is larger than
`TIMETO_MAX_BODY_MB`.

## Backup of the server

Everything is in one SQLite file in the `timeto-data` volume (`/data/timeto.db`).
