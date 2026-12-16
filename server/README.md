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
- Three tokens: `TIMETO_SYNC_TOKEN` (the phone: upload and read), the optional
  `TIMETO_READ_TOKEN` (read only) and the optional `TIMETO_AGENT_TOKEN` (read,
  plus the agent's own entries and proposals; it cannot upload, take the phone's
  commands or open the web app). The server does not start without a sync token
  of at least 32 characters.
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
  or to delete it; add a record in the past. An agent's proposal appears here as
  a card with three answers. Records written by an agent carry an "авто" mark:
  tap for the reason and to undo.
- **Отчёт** — time per activity for a day or a week.
- **Сервер** — when the phone last synced, what is stored, changes waiting for
  the phone, daily backups to download, the address and tokens for the phone app
  and for agents, and the switch that leaves the agent with reading only.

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
| `GET /api/now?etag=&wait=` | What is running now and since when; can wait for a change |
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

## Agent API

For a program that watches what the owner is doing and fills the places where
he forgot to switch the activity. Authenticate with
`Authorization: Bearer $TIMETO_AGENT_TOKEN`. All times are unix seconds.

What the agent can and cannot do:

- It writes **entries** (a stretch of time, written at once) and **proposals**
  (a question the owner answers). It cannot create activities: pick an id from
  `GET /api/activities`.
- It changes and deletes only its own entries. Records the owner made by hand
  are out of its reach, and so is anything of its own that the owner has
  touched or accepted.
- The phone stays the source of truth: an entry goes to the phone as commands,
  like a change made on the web, and is `pending` until the phone confirms it.
- Nothing is added to the interval's note. The reason lives on the server and
  is shown in the web app behind the "авто" mark.
- The owner can switch the agent off in the web app (Сервер → Агент). Then
  every write answers `403` with code `agent_disabled`; reading goes on, and
  `GET /api/now` says `"agent_enabled": false`.

### What is running now

`GET /api/now` (any token) — cheap, one row:

```json
{
  "etag": "5934:1797299560:12",
  "interval": {
    "interval_id": 5934, "activity_id": 12, "activity": "Work", "activity_path": ["Work"],
    "since": "2026-12-14T22:52:40-03:00", "since_ts": 1797299560,
    "note": null, "is_pending": false, "auto": null
  },
  "data_as_of": "2026-12-14T23:17:05-03:00", "data_as_of_ts": 1797301025,
  "last_received_at_ts": 1797301026, "now_ts": 1797301100,
  "tz": "America/Argentina/Buenos_Aires", "agent_enabled": true
}
```

- `data_as_of` is when the phone last spoke. If it is old, the phone may have
  switched since and the server does not know yet.
- `GET /api/now?etag=<etag>&wait=50` holds the request until the running record
  is no longer the one with this etag (the owner switched by hand, or the phone
  confirmed a pending record), or until `wait` seconds pass (50 at most). Loop
  on it to notice a manual switch within a second.
- `auto` is set when the running record was written by an agent:
  `{entry_id, role, origin, reason}`.

### Entries

`POST /api/agent/entries`

```json
{"key": "xcode-2026-12-14T14:05", "activity_id": 12, "start": 1797267900, "end": 1797270000,
 "reason": "14:05–14:40 в окне Xcode проект X"}
```

- `key` — idempotency key, up to 200 characters. The same key always returns
  the same entry (`"created": false`) and writes nothing twice, whatever else
  is in the body.
- `end` is optional. With it, the server writes two records in one operation:
  the activity starts at `start`, and whatever was recorded before `start`
  resumes at `end` (`return_activity_id` in the answer). Without it the
  activity runs until the next record.
- `reason` — up to 500 characters, shown to the owner.

Rules, each with its error `code`:

| Code | Status | Meaning |
|---|---|---|
| `start_in_future`, `end_in_future` | 422 | Nothing may be written ahead of time |
| `start_too_early` | 422 | `start` is too far back; `earliest_start` is in the answer. An entry the agent writes on its own may start no earlier than the start of yesterday. A proposal, which the owner answers, may be about today and the six days before it. Days are the app's days in the owner's time zone. Correcting an entry without moving its start is not limited |
| `overlaps_records` | 409 | Other records start inside the stretch, or the owner's record starts exactly at `start`; `conflicts` lists them. Someone has already said what happened there: write around them |
| `already_running` | 409 | This activity is already the one recorded at `start` or just before it; extend that stretch instead |
| `nothing_before` | 422 | Nothing was tracked before `start` |
| `unknown_activity`, `bad_*`, `unknown_field` | 422 | The request itself is wrong |
| `agent_disabled` | 403 | The owner switched the agent off |

Errors come as `{"detail": {"code": "...", "message": "...", ...}}`.

Stretches may touch, so a whole day can be written as a chain
`[A, B] [B, C] [C, D]`, in any order:

- A record that starts exactly at `end` is not inside the stretch. The stretch
  ends there and no return record is written, whoever made that record.
- If the record exactly at `start` is the return record of an earlier stretch
  (written by this server, not by the owner), the new stretch takes it over: the
  same moment, another activity. `return_activity_id` of the new stretch is what
  the earlier one was returning to, so the end of the chain goes back to what
  was recorded before the chain began.
- When a link is undone or withdrawn, its neighbours keep their ends: the time
  it covered goes back to what was recorded before the chain.
- A stretch that ends on its neighbour's start has no end of its own to move:
  `PATCH` of its `end` answers `409` `joined`. Its activity and start can still
  be corrected.

`PATCH /api/agent/entries/{id}` with any of `activity_id`, `start`, `end`,
`reason` corrects the agent's own entry under the same rules. An open entry can
get an `end`; an `end` cannot be removed. `DELETE /api/agent/entries/{id}` takes
the entry back. Both answer `409`:

- `not_yours` — the owner changed, undid or accepted it; it is his now;
- `taken_by_phone` — the phone is applying it this very moment; retry after
  its next sync (watch `GET /api/agent/events`).

`GET /api/agent/entries/{id}`, `GET /api/agent/entries?status=&after_id=&limit=`.

An entry's `status`:

| Status | Meaning |
|---|---|
| `pending` | Waiting for the phone. `taken_by_phone` tells whether it has fetched it |
| `applied` | On the phone exactly as written |
| `failed` | The phone refused it (`error`). If it had applied half, the server took that half back |
| `changed_by_user` | The owner changed the record, in the app or on the web. `final` is what stands there now: `{activity_id, start, end}` |
| `cancelled_by_user` | The owner undid or deleted it |
| `withdrawn` | The agent took it back |

Changes made in the app are noticed for 7 days after an entry's start.

### Proposals

`POST /api/agent/proposals`

```json
{"key": "switch-2026-12-14T14:05", "activity_id": 12, "start": 1797267900,
 "reason": "20 минут в Xcode", "expires_at": 1797269700}
```

Same fields and rules as an entry, plus `expires_at` (within 24 hours; 15
minutes from now if left out). A proposal that could not be written as an entry
is refused straight away with the same codes. A new proposal whose time overlaps
a pending one replaces it (`superseded`); proposals that only touch do not, so a
day can be proposed as a chain of stretches with ends. An open proposal (no
`end`) reaches to the present and replaces every pending one after its start:
use it for "what is happening now", not for the past.

The owner sees a card in the web app and answers yes, yes with another activity
or start, or no. A yes becomes an entry with `"origin": "proposal"`; it is the
owner's record, and the agent can neither change nor delete it.

If the owner answers somewhere else — in a messenger, say — pass his answer on:

`POST /api/agent/proposals/{id}/answer`

```json
{"answer": "accept", "via": "telegram", "start": 1797267600}
```

`answer` is `accept` or `reject`; `via` names the channel; `activity_id`,
`start`, `end` are what he changed. This is for the owner's own answer only: to
write without asking, use an entry.

`DELETE /api/agent/proposals/{id}` withdraws a pending proposal.
`GET /api/agent/proposals/{id}`, `GET /api/agent/proposals?status=&after_id=&limit=`.

A proposal's `status`: `pending`, `accepted`, `rejected`, `expired`,
`superseded`, `withdrawn`. An accepted one carries exactly what the owner agreed
to: `accepted: {activity_id, start, end}`, `is_adjusted` (he changed
something), `answered_via`, `entry_id`.

### What became of them

`GET /api/agent/events?after=<last id seen>&wait=50&limit=100` — every change
of state of the agent's entries and proposals, oldest first. With `wait` the
request is held until there is a newer event.

```json
{"events": [
  {"id": 41, "at": 1797270100, "kind": "proposal", "object_id": 7, "key": "switch-…", "status": "accepted",
   "detail": {"accepted": {"activity_id": 9, "start": 1797267600, "end": null},
              "is_adjusted": true, "entry_id": 15, "via": "web"}},
  {"id": 42, "at": 1797270160, "kind": "entry", "object_id": 15, "key": "proposal:7", "status": "applied", "detail": null},
  {"id": 43, "at": 1797279000, "kind": "entry", "object_id": 15, "key": "proposal:7", "status": "changed_by_user",
   "detail": {"final": {"activity_id": 9, "start": 1797267000, "end": 1797271200}}}
]}
```

Keep the id of the last event and ask for what came after it.

### In the timeline

`/api/timeline` items carry `auto`: `null` for records made by hand, otherwise
`{entry_id, role, origin, reason}` — `role` is `start` (the activity that was
written) or `return` (what resumes after it), `origin` is `agent` or
`proposal`. The mark goes away once the owner changes the record.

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
