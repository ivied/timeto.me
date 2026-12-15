"""Changes made on the web.

The phone stays the single source of truth. A change made on the web becomes a
command: the phone fetches it, applies it to its own database and confirms it
with its next snapshot. Until then the change is laid over the phone's data, so
the web page and the agents see it at once.
"""

from __future__ import annotations

import json
import sqlite3
import time as clock
from typing import Any, Optional

from . import notes

# The key the phone keeps in its own key-value table. It travels inside every
# snapshot, so "applied" is confirmed by the same data that proves it.
PHONE_STATE_KEY = "SERVER_SYNC_STATE"

MAX_CLOCK_SKEW_SECONDS = 60

_UNSET: Any = object()


class CommandError(ValueError):
    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


# --- the overlay ---


def has_pending(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM commands WHERE status = 'pending' LIMIT 1").fetchone() is not None


def has_pending_after(conn: sqlite3.Connection, after: int) -> bool:
    row = conn.execute("SELECT 1 FROM commands WHERE status = 'pending' AND id > ? LIMIT 1", (after,)).fetchone()
    return row is not None


def rebuild_view(conn: sqlite3.Connection) -> None:
    """The timeline = the phone's intervals + the unconfirmed web commands, in order."""
    conn.execute("DELETE FROM intervals")
    rows = []
    for row in conn.execute("SELECT data FROM entities WHERE entity_type = 'intervals' AND is_deleted = 0"):
        item = json.loads(row["data"])
        rows.append((item[0], item[1], item[2], item[3]))
    conn.executemany("INSERT INTO intervals (id, time, activity_id, note) VALUES (?, ?, ?, ?)", rows)
    for cmd in conn.execute("SELECT * FROM commands WHERE status = 'pending' ORDER BY id").fetchall():
        if cmd["op"] == "create":
            conn.execute(
                "INSERT OR REPLACE INTO intervals (id, time, activity_id, note, command_id) VALUES (?, ?, ?, ?, ?)",
                (-cmd["id"], cmd["time"], cmd["activity_id"], cmd["note"], cmd["id"]),
            )
        elif cmd["op"] == "update":
            conn.execute(
                "UPDATE intervals SET time = ?, activity_id = ?, note = ?, command_id = ? WHERE id = ?",
                (cmd["time"], cmd["activity_id"], cmd["note"], cmd["id"], cmd["target_id"]),
            )
        elif cmd["op"] == "delete":
            conn.execute("DELETE FROM intervals WHERE id = ?", (cmd["target_id"],))


def last_command_time(conn: sqlite3.Connection) -> Optional[int]:
    row = conn.execute(
        "SELECT MAX(created_at) AS t FROM commands WHERE status IN ('pending', 'applied')"
    ).fetchone()
    return row["t"]


# --- the phone's side ---


def fetch_for_phone(conn: sqlite3.Connection, after: int) -> list[dict[str, Any]]:
    """Commands the phone has not applied yet. Once fetched they can no longer be edited."""
    rows = conn.execute(
        "SELECT * FROM commands WHERE status = 'pending' AND id > ? ORDER BY id", (after,)
    ).fetchall()
    conn.execute(
        "UPDATE commands SET sent_at = ? WHERE status = 'pending' AND id > ? AND sent_at IS NULL",
        (int(clock.time()), after),
    )
    return [
        {
            "id": r["id"],
            "op": r["op"],
            "target_id": r["target_id"],
            "time": r["time"],
            "activity_id": r["activity_id"],
            "note": r["note"],
        }
        for r in rows
    ]


def confirm_from_snapshot(conn: sqlite3.Connection, kv: Optional[dict[str, list]], now: int) -> bool:
    """Read the phone's own record of applied commands out of its snapshot."""
    record = (kv or {}).get(PHONE_STATE_KEY)
    if record is None or len(record) < 2:
        return False
    try:
        state = json.loads(record[1])
        last = int(state.get("last", 0))
        failed = {int(k): str(v) for k, v in (state.get("failed") or {}).items()}
    except (ValueError, TypeError, AttributeError):
        return False
    rows = conn.execute("SELECT id FROM commands WHERE status = 'pending' AND id <= ?", (last,)).fetchall()
    for row in rows:
        error = failed.get(row["id"])
        conn.execute(
            "UPDATE commands SET status = ?, error = ?, done_at = ? WHERE id = ?",
            ("failed" if error is not None else "applied", error, now, row["id"]),
        )
    return bool(rows)


# --- the web's side ---


def _check_time(conn: sqlite3.Connection, time: Any, except_id: Optional[int] = None) -> int:
    if not isinstance(time, int) or isinstance(time, bool) or time <= 0:
        raise CommandError("Некорректное время")
    if time > clock.time() + MAX_CLOCK_SKEW_SECONDS:
        raise CommandError("Время в будущем")
    taken = conn.execute("SELECT id FROM intervals WHERE time = ?", (time,)).fetchall()
    if any(row["id"] != except_id for row in taken):
        raise CommandError("На это время уже есть запись", status=409)
    return time


def _check_activity(conn: sqlite3.Connection, activity_id: Any) -> int:
    row = conn.execute(
        "SELECT 1 FROM entities WHERE entity_type = 'activities' AND entity_id = ? AND is_deleted = 0",
        (str(activity_id),),
    ).fetchone()
    if row is None:
        raise CommandError("Такой активности нет")
    return int(activity_id)


def _view_row(conn: sqlite3.Connection, interval_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM intervals WHERE id = ?", (interval_id,)).fetchone()
    if row is None:
        raise CommandError("Записи нет", status=404)
    return row


def _own_command(conn: sqlite3.Connection, interval_id: int) -> sqlite3.Row:
    """The create command behind an interval that exists only on the web so far."""
    cmd = conn.execute("SELECT * FROM commands WHERE id = ? AND status = 'pending'", (-interval_id,)).fetchone()
    if cmd is None:
        raise CommandError("Записи нет", status=404)
    if cmd["sent_at"] is not None:
        raise CommandError("Запись уже ушла на телефон. Её можно будет изменить после синхронизации", status=409)
    return cmd


def create_interval(
    conn: sqlite3.Connection,
    activity_id: Any,
    note: Optional[str] = None,
    time: Optional[int] = None,
    source: str = "web",
    entry_id: Optional[int] = None,
) -> int:
    """Start an activity now, or add an interval in the past. Returns the interval id in the timeline."""
    now = int(clock.time())
    activity_id = _check_activity(conn, activity_id)
    time = _check_time(conn, time if time is not None else now)
    cur = conn.execute(
        "INSERT INTO commands (created_at, op, time, activity_id, note, source, entry_id) "
        "VALUES (?, 'create', ?, ?, ?, ?, ?)",
        (now, time, activity_id, notes.with_text(None, note), source, entry_id),
    )
    rebuild_view(conn)
    return -int(cur.lastrowid)


def update_interval(
    conn: sqlite3.Connection,
    interval_id: int,
    activity_id: Any = _UNSET,
    note: Any = _UNSET,
    time: Any = _UNSET,
    source: str = "web",
    entry_id: Optional[int] = None,
) -> None:
    """Change the activity, the note text or the start of an interval."""
    row = _view_row(conn, interval_id)
    new_activity = row["activity_id"] if activity_id is _UNSET else _check_activity(conn, activity_id)
    new_time = row["time"] if time is _UNSET else _check_time(conn, time, except_id=interval_id)
    # The app's own markers inside the note (timer and so on) are kept.
    new_note = row["note"] if note is _UNSET else notes.with_text(row["note"], note)
    now = int(clock.time())

    if interval_id < 0:
        cmd = _own_command(conn, interval_id)
        conn.execute(
            "UPDATE commands SET time = ?, activity_id = ?, note = ? WHERE id = ?",
            (new_time, new_activity, new_note, cmd["id"]),
        )
    else:
        editable = conn.execute(
            "SELECT id FROM commands WHERE status = 'pending' AND op = 'update' AND target_id = ? "
            "AND sent_at IS NULL ORDER BY id DESC LIMIT 1",
            (interval_id,),
        ).fetchone()
        if editable is not None:
            conn.execute(
                "UPDATE commands SET time = ?, activity_id = ?, note = ?, created_at = ? WHERE id = ?",
                (new_time, new_activity, new_note, now, editable["id"]),
            )
        else:
            conn.execute(
                "INSERT INTO commands (created_at, op, target_id, time, activity_id, note, source, entry_id) "
                "VALUES (?, 'update', ?, ?, ?, ?, ?, ?)",
                (now, interval_id, new_time, new_activity, new_note, source, entry_id),
            )
    rebuild_view(conn)


def delete_interval(
    conn: sqlite3.Connection,
    interval_id: int,
    source: str = "web",
    entry_id: Optional[int] = None,
) -> None:
    _view_row(conn, interval_id)
    if conn.execute("SELECT COUNT(*) AS n FROM intervals").fetchone()["n"] <= 1:
        raise CommandError("Единственную запись удалить нельзя", status=409)
    now = int(clock.time())
    if interval_id < 0:
        cmd = _own_command(conn, interval_id)
        conn.execute("UPDATE commands SET status = 'cancelled', done_at = ? WHERE id = ?", (now, cmd["id"]))
    else:
        # Edits the phone has not fetched yet are pointless now.
        conn.execute(
            "UPDATE commands SET status = 'cancelled', done_at = ? "
            "WHERE status = 'pending' AND op = 'update' AND target_id = ? AND sent_at IS NULL",
            (now, interval_id),
        )
        conn.execute(
            "INSERT INTO commands (created_at, op, target_id, source, entry_id) VALUES (?, 'delete', ?, ?, ?)",
            (now, interval_id, source, entry_id),
        )
    rebuild_view(conn)


def dismiss(conn: sqlite3.Connection, command_id: int) -> None:
    """Cancel a command the phone has not fetched yet, or hide a failed one."""
    cmd = conn.execute("SELECT * FROM commands WHERE id = ?", (command_id,)).fetchone()
    if cmd is None:
        raise CommandError("Команды нет", status=404)
    now = int(clock.time())
    if cmd["status"] == "failed":
        conn.execute("UPDATE commands SET status = 'cancelled', done_at = ? WHERE id = ?", (now, command_id))
    elif cmd["status"] == "pending" and cmd["sent_at"] is None:
        conn.execute("UPDATE commands SET status = 'cancelled', done_at = ? WHERE id = ?", (now, command_id))
        rebuild_view(conn)
    elif cmd["status"] == "pending":
        raise CommandError("Команда уже ушла на телефон", status=409)
    else:
        raise CommandError("Команда уже выполнена", status=409)


def listing(conn: sqlite3.Connection, limit: int = 50) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM commands WHERE status != 'cancelled' ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    return [dict(r) for r in rows]
