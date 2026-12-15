# TimeTo sync server

A small personal server for [timeto.me](https://timeto.me). The phone uploads all
app data to it; scripts and agents read where the time went; a web app lets the
owner log time from a browser and look after the server.

- The phone is the single source of truth. It uploads the same JSON the app
  writes as its backup. The server works out what was created, changed and
  deleted, so edits and deletions made in the app reach the server.
- Time logged on the web becomes a command. The phone fetches it, applies it to
  its own database and confirms it with its next upload. Until then the change
  is laid over the phone's data and marked as pending, so the web app and the
  agents see it at once.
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
- The web app has no login form and no accounts. The owner opens a personal
  link, `https://<host>/open#<TIMETO_WEB_KEY>`, once per browser and stays
  signed in for about a year. Without the link nothing is served, the page and
  its scripts included. Changing the key signs every browser out.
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

## Deploy on a VPS

Needs Docker and a host name pointing at the VPS.

```bash
git clone https://github.com/<you>/timeto.me.git && cd timeto.me/server
cp .env.example .env      # fill in the three secrets
docker compose up -d --build
```

Then put HTTPS in front of `127.0.0.1:8787`: see `deploy/Caddyfile.example`.
If Traefik already runs on the host, use `deploy/docker-compose.traefik.yml`
instead of the default compose file; the way to run it is at its top.
The personal link is `https://<host>/open#<TIMETO_WEB_KEY>`; the phone app takes
`https://<host>` and `TIMETO_SYNC_TOKEN` in Settings → Server Sync.

To update: `git pull && docker compose up -d --build`.

## Web app

Three tabs:

- **Сейчас** — what is running and for how long, one tap to start another
  activity, today's records; tap a record to change its activity, start or note,
  or to delete it; add a record in the past.
- **Отчёт** — time per activity for a day or a week.
- **Сервер** — when the phone last synced, what is stored, changes waiting for
  the phone, daily backups to download, the address and tokens for the phone app
  and for agents.

A record made on the web shows "ждёт телефон" until the phone has taken it:

- within a second or two while the app is on the phone's screen (it keeps a
  request to the server open);
- when the app is opened;
- about every 15 minutes while the app is in the background, later when the
  phone is dozing. Android allows nothing more frequent without push messages.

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
| `GET /api/sync/commands?after=&wait=` | Changes made on the web, for the phone to apply; `wait` holds the request until there is one |

Dates are `YYYY-MM-DD`; `from` defaults to today and `to` to `from`.

How to read the numbers:

- An interval lasts until the next one starts. The last interval is still running
  and is counted only up to the last word from the phone or the web: the server
  knows nothing about what happened after it. Check `data_as_of` before trusting
  today's totals, or pass `live=1` to count the running interval up to now.
- `is_pending` marks records changed on the web that the phone has not confirmed.
- Notes come without the app's internal markers (`#t2700` and the like).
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
