"""SQLite storage. One connection per request, WAL mode."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Iterator, Optional

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- One row per upload that changed something.
CREATE TABLE IF NOT EXISTS syncs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at INTEGER NOT NULL,   -- server unix time
    backup_time INTEGER NOT NULL,   -- phone unix time when the snapshot was made
    is_partial  INTEGER NOT NULL,   -- 1 = only the latest intervals were sent
    created     INTEGER NOT NULL,
    updated     INTEGER NOT NULL,
    deleted     INTEGER NOT NULL,
    system      TEXT                -- JSON: app build, version, os, device
);

-- Current state of every record of every collection, exactly as the app backs it up.
CREATE TABLE IF NOT EXISTS entities (
    entity_type TEXT NOT NULL,      -- backup collection: intervals, activities, tasks, ...
    entity_id   TEXT NOT NULL,
    data        TEXT NOT NULL,      -- JSON array, same shape as in the app backup
    sync_id     INTEGER NOT NULL,   -- last sync that changed the row
    is_deleted  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (entity_type, entity_id)
);

-- What changed and when. Grows only with real changes, not with every upload.
CREATE TABLE IF NOT EXISTS changes (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    sync_id     INTEGER NOT NULL,
    op          TEXT NOT NULL,      -- create | update | delete
    entity_type TEXT NOT NULL,
    entity_id   TEXT NOT NULL,
    data        TEXT                -- new value; for delete, the last known value
);
CREATE INDEX IF NOT EXISTS changes_sync ON changes(sync_id);

-- The timeline: the phone's intervals with the web changes it has not confirmed yet on top.
CREATE TABLE IF NOT EXISTS intervals (
    id          INTEGER PRIMARY KEY,  -- the phone's id; negative = created on the web, not on the phone yet
    time        INTEGER NOT NULL,     -- unix start; the interval ends where the next one starts
    activity_id INTEGER NOT NULL,
    note        TEXT,
    command_id  INTEGER               -- the unconfirmed web command that shaped this row
);
CREATE INDEX IF NOT EXISTS intervals_time ON intervals(time);

-- Changes made on the web. The phone fetches them, applies them to its own
-- database and confirms them with its next snapshot.
CREATE TABLE IF NOT EXISTS commands (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  INTEGER NOT NULL,
    op          TEXT NOT NULL,        -- create | update | delete
    target_id   INTEGER,              -- the phone's interval id for update and delete
    time        INTEGER,
    activity_id INTEGER,
    note        TEXT,
    status      TEXT NOT NULL DEFAULT 'pending',  -- pending | applied | failed | cancelled
    sent_at     INTEGER,              -- when the phone fetched it; from then on it cannot be edited
    done_at     INTEGER,
    error       TEXT,
    source      TEXT NOT NULL DEFAULT 'web',  -- web = the owner in the browser, agent = an agent's entry
    entry_id    INTEGER               -- the agent entry this command belongs to
);
CREATE INDEX IF NOT EXISTS commands_status ON commands(status);

-- A stretch of time written by an agent, or by the owner accepting an agent's proposal.
-- It becomes one or two commands: start the activity, and at the end resume what ran before.
CREATE TABLE IF NOT EXISTS agent_entries (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    key                TEXT NOT NULL UNIQUE,   -- idempotency key from the agent
    created_at         INTEGER NOT NULL,
    updated_at         INTEGER NOT NULL,
    origin             TEXT NOT NULL,          -- agent | proposal
    proposal_id        INTEGER,
    activity_id        INTEGER NOT NULL,
    start_time         INTEGER NOT NULL,
    end_time           INTEGER,
    return_activity_id INTEGER NOT NULL,       -- what was running before and resumes at end_time
    reason             TEXT,
    status             TEXT NOT NULL,          -- pending | applied | failed | changed_by_user | cancelled_by_user | withdrawn
    error              TEXT,
    start_interval_id  INTEGER,                -- timeline ids; negative until the phone confirms
    end_interval_id    INTEGER,
    final              TEXT                    -- JSON {activity_id, start, end}: what stood there after the owner's change
);
CREATE INDEX IF NOT EXISTS agent_entries_status ON agent_entries(status);
CREATE INDEX IF NOT EXISTS agent_entries_start ON agent_entries(start_time);

-- "Switch to X since 14:05?" The owner answers yes, yes with changes, or no.
CREATE TABLE IF NOT EXISTS proposals (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    key           TEXT NOT NULL UNIQUE,
    created_at    INTEGER NOT NULL,
    updated_at    INTEGER NOT NULL,
    activity_id   INTEGER NOT NULL,
    start_time    INTEGER NOT NULL,
    end_time      INTEGER,
    reason        TEXT,
    expires_at    INTEGER NOT NULL,
    status        TEXT NOT NULL,               -- pending | accepted | rejected | expired | superseded | withdrawn
    answered_at   INTEGER,
    answered_via  TEXT,                        -- web | phone | the channel an agent relayed the answer from
    accepted      TEXT,                        -- JSON {activity_id, start, end} the owner agreed to
    is_adjusted   INTEGER NOT NULL DEFAULT 0,  -- the owner changed the activity or the time
    entry_id      INTEGER,
    superseded_by INTEGER
);
CREATE INDEX IF NOT EXISTS proposals_status ON proposals(status);

-- Everything that happened to the agent's entries and proposals, in order. The agent learns from it.
CREATE TABLE IF NOT EXISTS agent_events (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    at        INTEGER NOT NULL,
    kind      TEXT NOT NULL,                   -- entry | proposal
    object_id INTEGER NOT NULL,
    key       TEXT NOT NULL,
    status    TEXT NOT NULL,
    detail    TEXT                             -- JSON
);

-- Full snapshots in the app's own backup format, gzip: one per day, last N days.
CREATE TABLE IF NOT EXISTS backups (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at INTEGER NOT NULL,
    backup_time INTEGER NOT NULL,
    day         INTEGER NOT NULL,   -- received_at in whole UTC days
    body        BLOB NOT NULL
);
"""


def connect() -> sqlite3.Connection:
    path = config.db_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


# Columns added after the first deployment: (table, column, definition).
ADDED_COLUMNS = [
    ("commands", "source", "TEXT NOT NULL DEFAULT 'web'"),
    ("commands", "entry_id", "INTEGER"),
]


def init_db() -> None:
    conn = connect()
    try:
        # An older database has the tables but not the newer columns, and
        # CREATE TABLE IF NOT EXISTS leaves such a table as it is.
        for table, column, definition in ADDED_COLUMNS:
            existing = [row["name"] for row in conn.execute(f"PRAGMA table_info({table})")]
            if existing and column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        conn.executescript(SCHEMA)
    finally:
        conn.close()


@contextmanager
def reader() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def writer() -> Iterator[sqlite3.Connection]:
    """A single write transaction: everything is applied or nothing is."""
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def get_meta(conn: sqlite3.Connection, key: str) -> Optional[str]:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
