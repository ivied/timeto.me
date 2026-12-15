"""Accept a snapshot from the phone and bring the server state in line with it.

The phone is the single source of truth. It uploads the same JSON the app writes
as its own backup; the server works out what was created, changed and deleted.
"""

from __future__ import annotations

import gzip
import json
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from . import agent, commands, config, db

# Collections the timeline is built from. Everything else is stored as is.
INTERVALS = "intervals"
ACTIVITIES = "activities"

# The app account credentials have no business on this server.
SECRET_KV_KEYS = {"TOKEN", "TOKEN_PASSWORD"}

MAX_CLOCK_SKEW_SECONDS = 86_400


class SnapshotError(ValueError):
    """The upload is not a snapshot this server can trust."""


class StaleSnapshot(Exception):
    """The upload is older than what the server already has."""


@dataclass
class SyncResult:
    sync_id: Optional[int]
    is_partial: bool
    data_as_of: int
    created: int = 0
    updated: int = 0
    deleted: int = 0
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def changed(self) -> bool:
        return bool(self.created or self.updated or self.deleted)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def parse_snapshot(payload: Any) -> tuple[int, dict[str, dict[str, list]]]:
    """Validate the upload. Returns (snapshot time, {collection: {id: record}})."""
    if not isinstance(payload, dict):
        raise SnapshotError("snapshot must be a JSON object")
    backup_time = payload.get("time")
    if not _is_int(backup_time) or backup_time <= 0:
        raise SnapshotError("snapshot has no valid 'time'")
    if backup_time > time.time() + MAX_CLOCK_SKEW_SECONDS:
        raise SnapshotError("snapshot 'time' is in the future")
    if ACTIVITIES not in payload and "goals" in payload:
        raise SnapshotError("snapshot comes from an old app version (goals instead of activities)")

    collections: dict[str, dict[str, list]] = {}
    for name, value in payload.items():
        if not isinstance(value, list):
            continue  # meta: version, type, time, system
        records: dict[str, list] = {}
        for item in value:
            if not isinstance(item, list) or not item or not (_is_int(item[0]) or isinstance(item[0], str)):
                raise SnapshotError(f"'{name}' has a record that is not an array starting with an id")
            records[str(item[0])] = item
        collections[name] = records

    # An installed app always has at least one activity and one interval.
    # An empty list means a broken client, not "the user deleted everything".
    for required in (INTERVALS, ACTIVITIES):
        if not collections.get(required):
            raise SnapshotError(f"snapshot has no '{required}'")

    for item in collections[INTERVALS].values():
        # [id, time, activity_id, note]
        if not (
            len(item) >= 4
            and _is_int(item[0])
            and _is_int(item[1])
            and _is_int(item[2])
            and (item[3] is None or isinstance(item[3], str))
        ):
            raise SnapshotError("an interval is not [id, time, activity_id, note]")
    for item in collections[ACTIVITIES].values():
        # [id, parent_id, type_id, name, ...]
        if not (
            len(item) >= 4
            and _is_int(item[0])
            and (item[1] is None or _is_int(item[1]))
            and isinstance(item[3], str)
        ):
            raise SnapshotError("an activity is not [id, parent_id, type_id, name, ...]")

    if "kv" in collections:
        for key in SECRET_KV_KEYS:
            collections["kv"].pop(key, None)

    return backup_time, collections


def apply_snapshot(
    payload: Any,
    intervals_limit: Optional[int] = None,
    tz: Optional[str] = None,
) -> SyncResult:
    """Apply a snapshot in one transaction.

    intervals_limit: the phone sent only its latest N intervals. If the list is
    that long, older intervals are simply not in the upload and are left alone.
    """
    backup_time, collections = parse_snapshot(payload)
    intervals = collections[INTERVALS]
    is_partial = intervals_limit is not None and len(intervals) >= intervals_limit
    # The app cuts the list by time. Records at the cut-off second may be
    # incomplete, so deletions are trusted only strictly after it.
    partial_from = min(item[1] for item in intervals.values()) if is_partial else None

    now = int(time.time())
    with db.writer() as conn:
        data_as_of = db.get_meta(conn, "data_as_of")
        if data_as_of is not None and backup_time < int(data_as_of):
            raise StaleSnapshot(f"server already has a snapshot from {data_as_of}")

        result = SyncResult(sync_id=None, is_partial=is_partial, data_as_of=backup_time)
        changes: list[tuple[str, str, str, str]] = []  # op, type, id, data

        for name, incoming in collections.items():
            existing = {
                row["entity_id"]: row
                for row in conn.execute(
                    "SELECT entity_id, data, is_deleted FROM entities WHERE entity_type = ?", (name,)
                )
            }
            for entity_id, item in incoming.items():
                data = _dump(item)
                row = existing.get(entity_id)
                if row is None or row["is_deleted"]:
                    changes.append(("create", name, entity_id, data))
                elif row["data"] != data:
                    changes.append(("update", name, entity_id, data))
            for entity_id, row in existing.items():
                if row["is_deleted"] or entity_id in incoming:
                    continue
                if name == INTERVALS and partial_from is not None:
                    if json.loads(row["data"])[1] <= partial_from:
                        continue  # outside of what the phone sent
                changes.append(("delete", name, entity_id, row["data"]))
            result.counts[name] = len(incoming)

        if changes:
            system = payload.get("system")
            cur = conn.execute(
                "INSERT INTO syncs (received_at, backup_time, is_partial, created, updated, deleted, system) "
                "VALUES (?, ?, ?, 0, 0, 0, ?)",
                (now, backup_time, int(is_partial), _dump(system) if system is not None else None),
            )
            sync_id = cur.lastrowid
            result.sync_id = sync_id
            _write_changes(conn, sync_id, changes)
            result.created = sum(1 for c in changes if c[0] == "create")
            result.updated = sum(1 for c in changes if c[0] == "update")
            result.deleted = sum(1 for c in changes if c[0] == "delete")
            conn.execute(
                "UPDATE syncs SET created = ?, updated = ?, deleted = ? WHERE id = ?",
                (result.created, result.updated, result.deleted, sync_id),
            )

        # Web commands: the phone confirms the ones it applied inside the snapshot itself.
        confirmed = commands.confirm_from_snapshot(conn, collections.get("kv"), now)
        if confirmed or commands.has_pending(conn):
            commands.rebuild_view(conn)
        # What became of the agent's entries: applied, refused, or changed by the owner in the app.
        agent.reconcile(conn, now)

        db.set_meta(conn, "data_as_of", str(backup_time))
        db.set_meta(conn, "last_received_at", str(now))
        if isinstance(payload.get("system"), dict):
            db.set_meta(conn, "system", _dump(payload["system"]))
        if tz:
            db.set_meta(conn, "tz", tz)
        if not is_partial:
            db.set_meta(conn, "last_full_at", str(now))
            _store_backup(conn, payload, collections, backup_time, now)

    return result


def _write_changes(conn: sqlite3.Connection, sync_id: int, changes: list[tuple[str, str, str, str]]) -> None:
    conn.executemany(
        "INSERT INTO changes (sync_id, op, entity_type, entity_id, data) VALUES (?, ?, ?, ?, ?)",
        [(sync_id, op, name, entity_id, data) for op, name, entity_id, data in changes],
    )
    upserts = [(name, entity_id, data, sync_id) for op, name, entity_id, data in changes if op != "delete"]
    deletes = [(sync_id, name, entity_id) for op, name, entity_id, _ in changes if op == "delete"]
    conn.executemany(
        "INSERT INTO entities (entity_type, entity_id, data, sync_id, is_deleted) VALUES (?, ?, ?, ?, 0) "
        "ON CONFLICT(entity_type, entity_id) DO UPDATE SET "
        "data = excluded.data, sync_id = excluded.sync_id, is_deleted = 0",
        upserts,
    )
    conn.executemany(
        "UPDATE entities SET is_deleted = 1, sync_id = ? WHERE entity_type = ? AND entity_id = ?",
        deletes,
    )

    interval_rows = []
    for op, name, entity_id, data in changes:
        if name == INTERVALS and op != "delete":
            item = json.loads(data)
            interval_rows.append((item[0], item[1], item[2], item[3]))
    conn.executemany(
        "INSERT OR REPLACE INTO intervals (id, time, activity_id, note) VALUES (?, ?, ?, ?)",
        interval_rows,
    )
    conn.executemany(
        "DELETE FROM intervals WHERE id = ?",
        [(int(entity_id),) for _, name, entity_id in deletes if name == INTERVALS],
    )


def _store_backup(
    conn: sqlite3.Connection,
    payload: dict,
    collections: dict[str, dict[str, list]],
    backup_time: int,
    now: int,
) -> None:
    """Keep the full snapshot in the app's own backup format: one per day, last N days."""
    keep = config.backups_keep()
    if keep <= 0:
        return
    body = dict(payload)
    if "kv" in body:
        body["kv"] = list(collections["kv"].values())  # without the secret keys
    day = now // 86_400
    conn.execute("DELETE FROM backups WHERE day = ?", (day,))
    conn.execute(
        "INSERT INTO backups (received_at, backup_time, day, body) VALUES (?, ?, ?, ?)",
        (now, backup_time, day, gzip.compress(_dump(body).encode("utf-8"))),
    )
    conn.execute(
        "DELETE FROM backups WHERE day NOT IN (SELECT DISTINCT day FROM backups ORDER BY day DESC LIMIT ?)",
        (keep,),
    )
