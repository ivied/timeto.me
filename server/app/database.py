"""SQLite storage layer for the sync server."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Generator, Optional

from . import config


_local = threading.local()


def _get_connection() -> sqlite3.Connection:
    """Get a thread-local SQLite connection."""
    if not hasattr(_local, "conn") or _local.conn is None:
        os.makedirs(os.path.dirname(config.SYNC_DB_PATH) or ".", exist_ok=True)
        conn = sqlite3.connect(config.SYNC_DB_PATH)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        _local.conn = conn
    return _local.conn


def reset_connection() -> None:
    """Close and reset thread-local connection (useful for tests)."""
    if hasattr(_local, "conn") and _local.conn is not None:
        _local.conn.close()
        _local.conn = None


@contextmanager
def get_db() -> Generator[sqlite3.Connection, None, None]:
    """Context manager that yields a connection and commits on success."""
    conn = _get_connection()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def init_db() -> None:
    """Create tables if they don't exist."""
    with get_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS devices (
                device_id   TEXT PRIMARY KEY,
                device_name TEXT NOT NULL,
                platform    TEXT NOT NULL,
                registered_at TEXT NOT NULL,
                last_sync_version INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS operations (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                version      INTEGER UNIQUE NOT NULL,
                device_id    TEXT NOT NULL,
                op_type      TEXT NOT NULL,
                entity_type  TEXT NOT NULL,
                entity_id    TEXT NOT NULL,
                data         TEXT,
                timestamp    REAL NOT NULL,
                client_op_id TEXT,
                created_at   TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS snapshots (
                version    INTEGER PRIMARY KEY,
                state      TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS conflicts (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                version         INTEGER NOT NULL,
                entity_type     TEXT NOT NULL,
                entity_id       TEXT NOT NULL,
                winning_op_id   INTEGER NOT NULL,
                losing_device_id TEXT NOT NULL,
                losing_data     TEXT,
                resolution      TEXT NOT NULL,
                created_at      TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS current_state (
                entity_type  TEXT NOT NULL,
                entity_id    TEXT NOT NULL,
                data         TEXT,
                last_version INTEGER NOT NULL,
                is_deleted   INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (entity_type, entity_id)
            );
            """
        )


# ---------------------------------------------------------------------------
# Device helpers
# ---------------------------------------------------------------------------

def register_device(device_id: str, device_name: str, platform: str) -> bool:
    """Register a device. Returns True if newly created."""
    now = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        existing = conn.execute(
            "SELECT device_id FROM devices WHERE device_id = ?", (device_id,)
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE devices SET device_name = ?, platform = ? WHERE device_id = ?",
                (device_name, platform, device_id),
            )
            return False
        conn.execute(
            "INSERT INTO devices (device_id, device_name, platform, registered_at, last_sync_version) VALUES (?, ?, ?, ?, 0)",
            (device_id, device_name, platform, now),
        )
        return True


def get_device(device_id: str) -> Optional[dict]:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM devices WHERE device_id = ?", (device_id,)).fetchone()
        return dict(row) if row else None


def update_device_sync_version(device_id: str, version: int) -> None:
    with get_db() as conn:
        conn.execute(
            "UPDATE devices SET last_sync_version = ? WHERE device_id = ?",
            (version, device_id),
        )


def count_devices() -> int:
    with get_db() as conn:
        row = conn.execute("SELECT COUNT(*) as cnt FROM devices").fetchone()
        return row["cnt"]


# ---------------------------------------------------------------------------
# Operation helpers
# ---------------------------------------------------------------------------

def get_current_version() -> int:
    with get_db() as conn:
        row = conn.execute("SELECT COALESCE(MAX(version), 0) as v FROM operations").fetchone()
        return row["v"]


def insert_operation(
    version: int,
    device_id: str,
    op_type: str,
    entity_type: str,
    entity_id: str,
    data: Optional[dict],
    timestamp: float,
    client_op_id: Optional[str],
) -> int:
    """Insert an operation row. Returns the row id."""
    now = datetime.now(timezone.utc).isoformat()
    data_json = json.dumps(data) if data is not None else None
    with get_db() as conn:
        cur = conn.execute(
            """INSERT INTO operations
               (version, device_id, op_type, entity_type, entity_id, data, timestamp, client_op_id, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (version, device_id, op_type, entity_type, entity_id, data_json, timestamp, client_op_id, now),
        )
        return cur.lastrowid  # type: ignore[return-value]


def get_operations_since(since_version: int) -> list[dict]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM operations WHERE version > ? ORDER BY version ASC",
            (since_version,),
        ).fetchall()
        result = []
        for row in rows:
            d = dict(row)
            if d["data"] is not None:
                d["data"] = json.loads(d["data"])
            result.append(d)
        return result


def count_operations() -> int:
    with get_db() as conn:
        row = conn.execute("SELECT COUNT(*) as cnt FROM operations").fetchone()
        return row["cnt"]


# ---------------------------------------------------------------------------
# Current state helpers
# ---------------------------------------------------------------------------

def get_entity_state(entity_type: str, entity_id: str) -> Optional[dict]:
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM current_state WHERE entity_type = ? AND entity_id = ?",
            (entity_type, entity_id),
        ).fetchone()
        if row is None:
            return None
        d = dict(row)
        if d["data"] is not None:
            d["data"] = json.loads(d["data"])
        return d


def upsert_entity_state(
    entity_type: str,
    entity_id: str,
    data: Optional[dict],
    version: int,
    is_deleted: bool = False,
) -> None:
    data_json = json.dumps(data) if data is not None else None
    with get_db() as conn:
        conn.execute(
            """INSERT INTO current_state (entity_type, entity_id, data, last_version, is_deleted)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(entity_type, entity_id)
               DO UPDATE SET data = excluded.data, last_version = excluded.last_version, is_deleted = excluded.is_deleted""",
            (entity_type, entity_id, data_json, version, int(is_deleted)),
        )


def get_full_state() -> list[dict]:
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM current_state ORDER BY entity_type, entity_id").fetchall()
        result = []
        for row in rows:
            d = dict(row)
            if d["data"] is not None:
                d["data"] = json.loads(d["data"])
            result.append(d)
        return result


# ---------------------------------------------------------------------------
# Snapshot helpers
# ---------------------------------------------------------------------------

def save_snapshot(version: int, state: list[dict]) -> None:
    now = datetime.now(timezone.utc).isoformat()
    state_json = json.dumps(state, ensure_ascii=False)
    with get_db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO snapshots (version, state, created_at) VALUES (?, ?, ?)",
            (version, state_json, now),
        )


def get_snapshot(version: int) -> Optional[dict]:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM snapshots WHERE version = ?", (version,)).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["state"] = json.loads(d["state"])
        return d


# ---------------------------------------------------------------------------
# Conflict helpers
# ---------------------------------------------------------------------------

def record_conflict(
    version: int,
    entity_type: str,
    entity_id: str,
    winning_op_id: int,
    losing_device_id: str,
    losing_data: Optional[dict],
    resolution: str,
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    losing_json = json.dumps(losing_data) if losing_data is not None else None
    with get_db() as conn:
        conn.execute(
            """INSERT INTO conflicts
               (version, entity_type, entity_id, winning_op_id, losing_device_id, losing_data, resolution, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (version, entity_type, entity_id, winning_op_id, losing_device_id, losing_json, resolution, now),
        )


def get_last_modifier(entity_type: str, entity_id: str, exclude_device: str) -> Optional[dict]:
    """Get the last operation that modified this entity from a different device."""
    with get_db() as conn:
        row = conn.execute(
            """SELECT * FROM operations
               WHERE entity_type = ? AND entity_id = ? AND device_id != ?
               ORDER BY version DESC LIMIT 1""",
            (entity_type, entity_id, exclude_device),
        ).fetchone()
        if row is None:
            return None
        d = dict(row)
        if d["data"] is not None:
            d["data"] = json.loads(d["data"])
        return d
