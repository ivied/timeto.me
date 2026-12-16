"""The web app: log time from a browser and look after the server.

There is no login form and there are no accounts: the owner opens a personal
link once per browser and stays signed in. The server is on the public
internet, so without the link no data and no app is served.

The link is https://<host>/open#<key>. The key sits after the '#', a part of the
address browsers never send, so it does not end up in proxy or server logs.
"""

from __future__ import annotations

import gzip
import hashlib
import hmac
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse

from . import agent, commands, config, db

COOKIE = "timeto_session"
COOKIE_MAX_AGE = 400 * 86_400
STATIC_DIR = Path(__file__).parent / "static"
STATIC_FILES = {"app.js": "text/javascript", "app.css": "text/css", "icon.svg": "image/svg+xml"}
NO_STORE = {"Cache-Control": "no-store"}

router = APIRouter()


def _session_value(web_key: str) -> str:
    # Not the key itself: a stolen cookie does not reveal the link.
    return hmac.new(web_key.encode("utf-8"), b"timeto-web-session", hashlib.sha256).hexdigest()


def has_session(request: Request) -> bool:
    web_key = config.web_key()
    cookie = request.cookies.get(COOKIE)
    if web_key is None or not cookie:
        return False
    return hmac.compare_digest(cookie.encode("utf-8"), _session_value(web_key).encode("utf-8"))


def require_session(request: Request) -> None:
    if not has_session(request):
        raise HTTPException(status_code=401, detail="Откройте личную ссылку")
    # Cookies are sent by the browser on its own. A custom header is not, so a
    # foreign page cannot change anything on the owner's behalf.
    if request.method not in ("GET", "HEAD") and request.headers.get("x-timeto-web") != "1":
        raise HTTPException(status_code=403, detail="missing X-Timeto-Web header")


def _command_error(e: commands.CommandError) -> HTTPException:
    return HTTPException(status_code=e.status, detail=str(e))


# The agent's refusals, in the owner's language.
AGENT_ERRORS = {
    "overlaps_records": "На это время уже есть другие записи",
    "already_running": "Эта активность и так записана на это время",
    "start_in_future": "Время в будущем",
    "end_in_future": "Время в будущем",
    "start_too_early": "Слишком давно: так далеко назад записать уже нельзя",
    "nothing_before": "До этого времени записей нет",
    "unknown_activity": "Такой активности нет",
    "bad_start": "Некорректное время",
    "bad_end": "Конец должен быть позже начала",
    "not_pending": "Предложение уже неактуально",
    "not_found": "Не найдено",
}


def _agent_error(e: agent.AgentError) -> HTTPException:
    return HTTPException(status_code=e.status, detail=AGENT_ERRORS.get(e.code, str(e)))


# --- pages ---


@router.get("/open", include_in_schema=False)
def open_page() -> Response:
    """The page behind the personal link. It holds no data: its script trades the key for a session."""
    if config.web_key() is None:
        raise HTTPException(status_code=404)
    return FileResponse(STATIC_DIR / "open.html", media_type="text/html", headers=NO_STORE)


@router.get("/open.js", include_in_schema=False)
def open_script() -> Response:
    if config.web_key() is None:
        raise HTTPException(status_code=404)
    return FileResponse(STATIC_DIR / "open.js", media_type="text/javascript", headers=NO_STORE)


@router.post("/api/web/session", include_in_schema=False)
def open_session(request: Request, body: dict[str, Any] = Body(...)) -> Response:
    """Trade the key of the personal link for a long-lived session cookie."""
    web_key = config.web_key()
    key = body.get("key")
    if web_key is None:
        raise HTTPException(status_code=404)
    if not isinstance(key, str) or not hmac.compare_digest(key.encode("utf-8"), web_key.encode("utf-8")):
        raise HTTPException(status_code=403, detail="Ссылка не подходит")
    response = Response(status_code=204, headers=NO_STORE)
    response.set_cookie(
        COOKIE,
        _session_value(web_key),
        max_age=COOKIE_MAX_AGE,
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
    )
    return response


@router.get("/", include_in_schema=False)
def index(request: Request) -> Response:
    if config.web_key() is None:
        raise HTTPException(status_code=404)
    if not has_session(request):
        return HTMLResponse(
            "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            "<title>TimeTo</title><body style='font:16px system-ui;margin:3rem auto;max-width:28rem;padding:0 1rem'>"
            "<p>Откройте личную ссылку, чтобы войти.</p>",
            status_code=401,
        )
    return FileResponse(STATIC_DIR / "index.html", media_type="text/html", headers={"Cache-Control": "no-cache"})


@router.get("/static/{name}", include_in_schema=False, dependencies=[Depends(require_session)])
def static_file(name: str) -> Response:
    if name not in STATIC_FILES:
        raise HTTPException(status_code=404)
    return FileResponse(STATIC_DIR / name, media_type=STATIC_FILES[name], headers={"Cache-Control": "no-cache"})


# --- logging time ---


@router.post("/api/web/intervals", dependencies=[Depends(require_session)])
def create_interval(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Start an activity now ({activity_id, note?}) or add a past interval (+ time, unix seconds)."""
    try:
        with db.writer() as conn:
            interval_id = commands.create_interval(
                conn, body.get("activity_id"), note=body.get("note"), time=body.get("time")
            )
    except commands.CommandError as e:
        raise _command_error(e)
    return {"interval_id": interval_id}


@router.patch("/api/web/intervals/{interval_id}", dependencies=[Depends(require_session)])
def update_interval(interval_id: int, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Change any of activity_id, note, time. Fields that are not sent stay as they are."""
    fields = {k: body[k] for k in ("activity_id", "note", "time") if k in body}
    if not fields:
        raise HTTPException(status_code=422, detail="Нечего менять")
    try:
        with db.writer() as conn:
            entry = agent.entry_of_interval(conn, interval_id)
            commands.update_interval(conn, interval_id, **fields)
            agent.owner_touched(conn, entry, None)  # from now on it is the owner's record, not the agent's
    except commands.CommandError as e:
        raise _command_error(e)
    return {"interval_id": interval_id}


@router.delete("/api/web/intervals/{interval_id}", dependencies=[Depends(require_session)])
def delete_interval(interval_id: int) -> dict[str, Any]:
    try:
        with db.writer() as conn:
            entry = agent.entry_of_interval(conn, interval_id)
            commands.delete_interval(conn, interval_id)
            agent.owner_touched(conn, entry, interval_id)
    except commands.CommandError as e:
        raise _command_error(e)
    return {"deleted": interval_id}


@router.delete("/api/web/commands/{command_id}", dependencies=[Depends(require_session)])
def dismiss_command(command_id: int) -> dict[str, Any]:
    try:
        with db.writer() as conn:
            commands.dismiss(conn, command_id)
    except commands.CommandError as e:
        raise _command_error(e)
    return {"dismissed": command_id}


# --- the agent: proposals to answer, automatic records to undo, the switch ---


@router.get("/api/web/agent", dependencies=[Depends(require_session)])
def agent_info() -> dict[str, Any]:
    with db.writer() as conn:
        agent.expire_proposals(conn)
        return {
            "enabled": agent.is_enabled(conn),
            "has_token": config.agent_token() is not None,
            "proposals": agent.list_proposals(conn, "pending", 0, 20),
            "recent_entries": [
                agent.entry_json(conn, r)
                for r in conn.execute("SELECT * FROM agent_entries ORDER BY id DESC LIMIT 20").fetchall()
            ],
            "recent_proposals": [
                agent.proposal_json(r)
                for r in conn.execute("SELECT * FROM proposals ORDER BY id DESC LIMIT 20").fetchall()
            ],
        }


@router.put("/api/web/agent", dependencies=[Depends(require_session)])
def agent_switch(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """The switch: off = the agent can read, but neither write nor propose."""
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        raise HTTPException(status_code=422, detail="enabled: true или false")
    with db.writer() as conn:
        agent.set_enabled(conn, enabled)
    return {"enabled": enabled}


@router.post("/api/web/proposals/{proposal_id}/accept", dependencies=[Depends(require_session)])
def accept_proposal(proposal_id: int, body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """Yes. With any of activity_id, start, end in the body: yes, but like this."""
    fields = {k: body[k] for k in ("activity_id", "start", "end") if k in body}
    try:
        with db.writer() as conn:
            return {"proposal": agent.proposal_json(agent.answer_proposal(conn, proposal_id, True, "web", **fields))}
    except agent.AgentError as e:
        raise _agent_error(e)


@router.post("/api/web/proposals/{proposal_id}/reject", dependencies=[Depends(require_session)])
def reject_proposal(proposal_id: int) -> dict[str, Any]:
    try:
        with db.writer() as conn:
            return {"proposal": agent.proposal_json(agent.answer_proposal(conn, proposal_id, False, "web"))}
    except agent.AgentError as e:
        raise _agent_error(e)


@router.post("/api/web/agent/entries/{entry_id}/cancel", dependencies=[Depends(require_session)])
def cancel_agent_entry(entry_id: int) -> dict[str, Any]:
    """Undo an automatic record: both its start and the return to the previous activity."""
    try:
        with db.writer() as conn:
            return {"entry": agent.entry_json(conn, agent.cancel_by_owner(conn, entry_id))}
    except agent.AgentError as e:
        raise _agent_error(e)
    except commands.CommandError as e:
        raise _command_error(e)


# --- looking after the server ---


@router.get("/api/web/server", dependencies=[Depends(require_session)])
def server_info() -> dict[str, Any]:
    """Everything the 'Server' page shows."""
    with db.reader() as conn:
        meta = {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM meta")}
        counts = [
            {"entity_type": r["entity_type"], "live": r["live"], "deleted": r["deleted"]}
            for r in conn.execute(
                "SELECT entity_type, SUM(is_deleted = 0) AS live, SUM(is_deleted) AS deleted "
                "FROM entities GROUP BY entity_type ORDER BY entity_type"
            )
        ]
        syncs = [dict(r) for r in conn.execute("SELECT * FROM syncs ORDER BY id DESC LIMIT 30")]
        backups = [
            dict(r)
            for r in conn.execute(
                "SELECT id, received_at, backup_time, LENGTH(body) AS gzip_bytes FROM backups ORDER BY id DESC"
            )
        ]
        command_rows = commands.listing(conn)
    path = config.db_path()
    return {
        "now": int(datetime.now(timezone.utc).timestamp()),
        "data_as_of": int(meta["data_as_of"]) if "data_as_of" in meta else None,
        "last_received_at": int(meta["last_received_at"]) if "last_received_at" in meta else None,
        "last_full_at": int(meta["last_full_at"]) if "last_full_at" in meta else None,
        "tz": meta.get("tz") or config.default_tz(),
        "system": meta.get("system"),
        "db_bytes": os.path.getsize(path) if os.path.exists(path) else 0,
        "counts": counts,
        "syncs": syncs,
        "backups": backups,
        "commands": command_rows,
        "has_read_token": config.read_token() is not None,
    }


@router.get("/api/web/tokens", dependencies=[Depends(require_session)])
def tokens() -> dict[str, Any]:
    """What to type into the phone app and what to give to agents."""
    return {
        "sync_token": config.sync_token(),
        "read_token": config.read_token(),
        "agent_token": config.agent_token(),
    }


@router.get("/api/web/backups/{backup_id}", dependencies=[Depends(require_session)])
def download_backup(backup_id: int) -> Response:
    """A full snapshot as a file the app restores from."""
    with db.reader() as conn:
        row = conn.execute("SELECT body, backup_time FROM backups WHERE id = ?", (backup_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Копии нет")
    stamp = datetime.fromtimestamp(row["backup_time"], timezone.utc).strftime("%Y_%m_%d_%H_%M_%S")
    return Response(
        content=gzip.decompress(row["body"]),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="timeto_{stamp}.json"'},
    )
