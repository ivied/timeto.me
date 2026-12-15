"""TimeTo sync server: the phone uploads snapshots, agents read where the time went.

Every endpoint except the bare health check needs a bearer token.
"""

from __future__ import annotations

import asyncio
import gzip
import hmac
import json
import time
import zlib
from contextlib import asynccontextmanager
from typing import Any, AsyncGenerator, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool

from . import commands, config, db, ingest, timeline, web


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    # Fail at start, not at the first request, if the tokens are missing.
    config.sync_token()
    config.read_token()
    config.web_key()
    db.init_db()
    yield


# No /docs and no /openapi.json: nothing is served without a token.
app = FastAPI(title="TimeTo Sync Server", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(web.router)


@app.middleware("http")
async def security_headers(request: Request, call_next):  # type: ignore[no-untyped-def]
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    )
    if request.url.scheme == "https":
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response


def _bearer(request: Request) -> str:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status_code=401, detail="bearer token required", headers={"WWW-Authenticate": "Bearer"})
    return token.strip()


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def require_write(request: Request) -> None:
    if not _same(_bearer(request), config.sync_token()):
        raise HTTPException(status_code=403, detail="this token cannot upload")


def require_read(request: Request) -> None:
    if web.has_session(request):
        return  # the owner's browser
    token = _bearer(request)
    read_token = config.read_token()
    if _same(token, config.sync_token()) or (read_token is not None and _same(token, read_token)):
        return
    raise HTTPException(status_code=403, detail="invalid token")


@app.get("/api/health")
def health() -> dict[str, str]:
    """Open on purpose and says nothing about the data."""
    return {"status": "ok"}


async def _read_body(request: Request) -> bytes:
    limit = config.max_body_bytes()
    chunks = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise HTTPException(status_code=413, detail="snapshot is too large")
        chunks.append(chunk)
    body = b"".join(chunks)
    if request.headers.get("content-encoding", "").lower() == "gzip":
        try:
            unpacker = zlib.decompressobj(wbits=31)
            body = unpacker.decompress(body, limit + 1)
        except zlib.error:
            raise HTTPException(status_code=400, detail="body is not valid gzip")
        if len(body) > limit:
            raise HTTPException(status_code=413, detail="snapshot is too large")
    return body


@app.put("/api/sync/backup", dependencies=[Depends(require_write)])
async def upload_backup(
    request: Request,
    intervals_limit: Optional[int] = Query(None, ge=1),
    tz: Optional[str] = Query(None, max_length=64),
) -> dict[str, Any]:
    """Upload a snapshot: the JSON the app writes as its own backup.

    intervals_limit: the phone sent only its latest N intervals.
    tz: the phone's time zone, remembered for day boundaries.
    """
    if tz is not None:
        try:
            ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError):
            raise HTTPException(status_code=422, detail=f"unknown time zone: {tz}")
    body = await _read_body(request)
    try:
        payload = json.loads(body)
    except ValueError:
        raise HTTPException(status_code=400, detail="body is not valid JSON")
    try:
        result = await run_in_threadpool(ingest.apply_snapshot, payload, intervals_limit, tz)
    except ingest.SnapshotError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except ingest.StaleSnapshot as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {
        "changed": result.changed,
        "sync_id": result.sync_id,
        "is_partial": result.is_partial,
        "created": result.created,
        "updated": result.updated,
        "deleted": result.deleted,
        "data_as_of": result.data_as_of,
        "counts": result.counts,
    }


def _phone_commands(after: int) -> list[dict[str, Any]]:
    with db.reader() as conn:
        if not commands.has_pending_after(conn, after):
            return []
    with db.writer() as conn:
        return commands.fetch_for_phone(conn, after)


@app.get("/api/sync/commands", dependencies=[Depends(require_write)])
async def phone_commands(
    after: int = Query(0, ge=0),
    wait: float = Query(0, ge=0, le=50),
) -> dict[str, Any]:
    """Changes made on the web that the phone has to apply to its own database.

    after: the last command id the phone has already applied.
    wait: if there is nothing yet, hold the request for up to this many seconds
    and answer the moment a change appears. The app does this while it is on
    screen, so a change made on the web reaches it within a second.
    The phone confirms what it applied through the SERVER_SYNC_STATE key of its next snapshot.
    """
    deadline = time.monotonic() + wait
    while True:
        found = await run_in_threadpool(_phone_commands, after)
        if found or time.monotonic() >= deadline:
            return {"commands": found}
        await asyncio.sleep(0.4)


@app.get("/api/sync/status", dependencies=[Depends(require_read)])
def sync_status() -> dict[str, Any]:
    """Is the data fresh: when the phone last uploaded and what the server holds."""
    with db.reader() as conn:
        meta = {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM meta")}
        counts = {
            row["entity_type"]: row["n"]
            for row in conn.execute(
                "SELECT entity_type, COUNT(*) AS n FROM entities WHERE is_deleted = 0 GROUP BY entity_type"
            )
        }
        last_sync = conn.execute("SELECT * FROM syncs ORDER BY id DESC LIMIT 1").fetchone()
        backups = conn.execute("SELECT COUNT(*) AS n FROM backups").fetchone()["n"]

    def as_int(key: str) -> Optional[int]:
        return int(meta[key]) if key in meta else None

    return {
        "data_as_of": as_int("data_as_of"),
        "last_received_at": as_int("last_received_at"),
        "last_full_at": as_int("last_full_at"),
        "tz": meta.get("tz"),
        "system": json.loads(meta["system"]) if "system" in meta else None,
        "counts": counts,
        "backups_kept": backups,
        "last_change": (
            {
                "sync_id": last_sync["id"],
                "received_at": last_sync["received_at"],
                "created": last_sync["created"],
                "updated": last_sync["updated"],
                "deleted": last_sync["deleted"],
            }
            if last_sync is not None
            else None
        ),
    }


@app.get("/api/timeline", dependencies=[Depends(require_read)])
def get_timeline(
    date_from: Optional[str] = Query(None, alias="from"),
    date_to: Optional[str] = Query(None, alias="to"),
    tz: Optional[str] = Query(None),
    live: bool = Query(False),
) -> dict[str, Any]:
    """Intervals with activity names for a range of days (default: today).

    live: count the running interval up to this very moment, not up to the last word from the phone.
    """
    with db.reader() as conn:
        try:
            first, last, zone, offset = timeline.parse_range(conn, date_from, date_to, tz)
        except timeline.QueryError as e:
            raise HTTPException(status_code=422, detail=str(e))
        return timeline.timeline(conn, first, last, zone, offset, live)


@app.get("/api/summary", dependencies=[Depends(require_read)])
def get_summary(
    date_from: Optional[str] = Query(None, alias="from"),
    date_to: Optional[str] = Query(None, alias="to"),
    tz: Optional[str] = Query(None),
    live: bool = Query(False),
) -> dict[str, Any]:
    """Seconds per activity: totals for the range and per day (default: today).

    live: count the running interval up to this very moment, not up to the last word from the phone.
    """
    with db.reader() as conn:
        try:
            first, last, zone, offset = timeline.parse_range(conn, date_from, date_to, tz)
        except timeline.QueryError as e:
            raise HTTPException(status_code=422, detail=str(e))
        return timeline.summary(conn, first, last, zone, offset, live)


@app.get("/api/activities", dependencies=[Depends(require_read)])
def get_activities() -> dict[str, Any]:
    with db.reader() as conn:
        activities = timeline.load_activities(conn)
    return {"activities": sorted(activities.values(), key=lambda a: a["id"])}


@app.get("/api/entities", dependencies=[Depends(require_read)])
def list_entity_types() -> dict[str, Any]:
    """Every collection the phone has synced, with record counts."""
    with db.reader() as conn:
        rows = conn.execute(
            "SELECT entity_type, SUM(is_deleted = 0) AS live, SUM(is_deleted) AS deleted "
            "FROM entities GROUP BY entity_type ORDER BY entity_type"
        ).fetchall()
    return {"types": [{"entity_type": r["entity_type"], "live": r["live"], "deleted": r["deleted"]} for r in rows]}


@app.get("/api/entities/{entity_type}", dependencies=[Depends(require_read)])
def get_entities(entity_type: str, include_deleted: bool = Query(False)) -> dict[str, Any]:
    """Raw records of one collection, in the same array form the app backs them up."""
    with db.reader() as conn:
        rows = conn.execute(
            "SELECT entity_id, data, is_deleted FROM entities WHERE entity_type = ? "
            + ("" if include_deleted else "AND is_deleted = 0 ")
            + "ORDER BY rowid",
            (entity_type,),
        ).fetchall()
    if not rows:
        raise HTTPException(status_code=404, detail=f"no records of type '{entity_type}'")
    return {
        "entity_type": entity_type,
        "records": [
            {"id": r["entity_id"], "data": json.loads(r["data"]), "is_deleted": bool(r["is_deleted"])} for r in rows
        ],
    }


@app.get("/api/backup/latest", dependencies=[Depends(require_read)])
def latest_backup() -> Response:
    """The latest full snapshot as a file the app can restore from."""
    with db.reader() as conn:
        row = conn.execute("SELECT body FROM backups ORDER BY id DESC LIMIT 1").fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="no full backup yet")
    return Response(content=gzip.decompress(row["body"]), media_type="application/json")
