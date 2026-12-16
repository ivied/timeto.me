"""Entries and proposals from an agent.

An agent watches what the owner is doing and fills the places where he forgot
to switch the activity. It can write a stretch of time by itself (an entry) or
ask first (a proposal). Everything it does goes to the phone through the same
commands as the web app, is marked as automatic, and can be undone by the owner.

The agent only ever touches what it wrote itself, and it gets a precise account
of what became of it: this is what it learns from.
"""

from __future__ import annotations

import json
import sqlite3
import time as clock
from datetime import timedelta
from typing import Any, Optional

from . import commands, db, timeline

MAX_CLOCK_SKEW_SECONDS = commands.MAX_CLOCK_SKEW_SECONDS

# How long an applied entry is watched for the owner's changes.
WATCH_SECONDS = 7 * 86_400

# How many of the app's days back a stretch may start, today included:
# what the agent writes on its own, and what the owner is asked about first.
OWN_DAYS_BACK = 1
CONFIRMED_DAYS_BACK = 6

DEFAULT_PROPOSAL_TTL_SECONDS = 15 * 60
MAX_PROPOSAL_TTL_SECONDS = 86_400

MAX_KEY_LENGTH = 200
MAX_REASON_LENGTH = 500

ACTIVE = ("pending", "applied")

_UNSET: Any = object()


class AgentError(ValueError):
    """A refusal the agent can act on: a machine-readable code, a message and details."""

    def __init__(self, code: str, message: str, status: int = 422, **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.extra = extra


# --- the switch ---


def is_enabled(conn: sqlite3.Connection) -> bool:
    return db.get_meta(conn, "agent_enabled") != "0"


def set_enabled(conn: sqlite3.Connection, enabled: bool) -> None:
    db.set_meta(conn, "agent_enabled", "1" if enabled else "0")


def _require_enabled(conn: sqlite3.Connection) -> None:
    if not is_enabled(conn):
        raise AgentError("agent_disabled", "the owner has switched the agent off: reading only", status=403)


# --- events ---


def _event(conn: sqlite3.Connection, kind: str, row: sqlite3.Row, detail: Optional[dict] = None) -> None:
    conn.execute(
        "INSERT INTO agent_events (at, kind, object_id, key, status, detail) VALUES (?, ?, ?, ?, ?, ?)",
        (
            int(clock.time()),
            kind,
            row["id"],
            row["key"],
            row["status"],
            json.dumps(detail, ensure_ascii=False) if detail else None,
        ),
    )


def events_after(conn: sqlite3.Connection, after: int, limit: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM agent_events WHERE id > ? ORDER BY id LIMIT ?", (after, limit)
    ).fetchall()
    return [
        {
            "id": r["id"],
            "at": r["at"],
            "kind": r["kind"],
            "object_id": r["object_id"],
            "key": r["key"],
            "status": r["status"],
            "detail": json.loads(r["detail"]) if r["detail"] else None,
        }
        for r in rows
    ]


def has_events_after(conn: sqlite3.Connection, after: int) -> bool:
    return conn.execute("SELECT 1 FROM agent_events WHERE id > ? LIMIT 1", (after,)).fetchone() is not None


# --- what an agent may write ---


def earliest_start(conn: sqlite3.Connection, confirmed: bool = False) -> int:
    """How far back a stretch may start, counted in the app's days.

    On its own an agent reaches no further than the start of yesterday. A
    proposal is answered by the owner, so it may be about any day of the last
    week: that is how a forgotten day gets written afterwards.
    """
    tz = timeline.resolve_tz(conn, None)
    offset = timeline.day_start_offset(conn)
    first_day = timeline.today(tz, offset) - timedelta(days=CONFIRMED_DAYS_BACK if confirmed else OWN_DAYS_BACK)
    return timeline.day_bounds(first_day, tz, offset)[0]


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_text(name: str, value: Any, limit: int, required: bool) -> Optional[str]:
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise AgentError("bad_" + name, f"'{name}' must be a non-empty string of at most {limit} characters")
    return value.strip()


class Plan:
    """How a stretch fits into the timeline."""

    def __init__(self, resumes: int, takes_over: Optional[int], needs_return: bool) -> None:
        self.resumes = resumes            # the activity that goes on after the stretch
        self.takes_over = takes_over      # an agent's return record sitting exactly at `start`, to be reused
        self.needs_return = needs_return  # False when another record already starts exactly at `end`


def _return_record_owner(conn: sqlite3.Connection, interval_id: int) -> Optional[sqlite3.Row]:
    """The active entry whose "resume what ran before" record this is, if it is one."""
    return conn.execute(
        "SELECT * FROM agent_entries WHERE status IN ('pending', 'applied') AND end_interval_id = ?", (interval_id,)
    ).fetchone()


def _plan(
    conn: sqlite3.Connection,
    activity_id: Any,
    start: Any,
    end: Any,
    own_ids: tuple[int, ...] = (),
    adjacent: bool = True,
    confirmed: bool = False,
    start_is_new: bool = True,
) -> Plan:
    """Check a stretch [start, end) of an activity and work out how it joins its neighbours.

    The stretch may only cut into one existing record. If other records start
    inside it, the owner (or anyone) has already said what happened there, and
    that is not the agent's to overwrite.

    Stretches may touch, so that a whole day can be written as a chain:
    - a record that starts exactly at `end` is not inside the stretch; the
      stretch simply ends there and no return record is written;
    - if what sits exactly at `start` is the return record of an earlier
      stretch (written by this server, not by the owner), the new stretch takes
      that record over instead of colliding with it.
    """
    now = int(clock.time())
    if not _is_int(activity_id):
        raise AgentError("bad_activity", "'activity_id' must be an integer")
    known = conn.execute(
        "SELECT 1 FROM entities WHERE entity_type = 'activities' AND entity_id = ? AND is_deleted = 0",
        (str(activity_id),),
    ).fetchone()
    if known is None:
        raise AgentError("unknown_activity", f"there is no activity {activity_id}; see GET /api/activities")
    if not _is_int(start):
        raise AgentError("bad_start", "'start' must be unix seconds")
    if start > now + MAX_CLOCK_SKEW_SECONDS:
        raise AgentError("start_in_future", "'start' is in the future", now=now)
    limit = earliest_start(conn, confirmed)
    if start_is_new and start < limit:
        days = "the last week; today and six days before it" if confirmed else "yesterday"
        raise AgentError("start_too_early", f"'start' is before the start of {days}", earliest_start=limit)
    if end is not None:
        if not _is_int(end) or end <= start:
            raise AgentError("bad_end", "'end' must be unix seconds after 'start'")
        if end > now + MAX_CLOCK_SKEW_SECONDS:
            raise AgentError("end_in_future", "'end' is in the future; leave it out for an open stretch", now=now)

    marks = ",".join("?" * len(own_ids))
    not_own = f" AND id NOT IN ({marks})" if own_ids else ""

    def rows(where: str, *args: Any) -> list[sqlite3.Row]:
        return conn.execute(
            f"SELECT id, time, activity_id FROM intervals WHERE {where}{not_own} ORDER BY time, id", (*args, *own_ids)
        ).fetchall()

    def conflict(found: list[sqlite3.Row]) -> AgentError:
        return AgentError(
            "overlaps_records",
            "other records start inside this stretch; write around them",
            status=409,
            conflicts=[{"interval_id": r["id"], "start": r["time"], "activity_id": r["activity_id"]} for r in found],
        )

    before = conn.execute(
        f"SELECT * FROM intervals WHERE time < ?{not_own} ORDER BY time DESC, id DESC LIMIT 1", (start, *own_ids)
    ).fetchone()
    if before is None:
        raise AgentError("nothing_before", "nothing was tracked before 'start'")

    at_start = rows("time = ?", start)
    takes_over: Optional[int] = None
    resumes = before["activity_id"]
    if at_start:
        if not adjacent or len(at_start) > 1 or _return_record_owner(conn, at_start[0]["id"]) is None:
            raise conflict(at_start)  # the owner's record, or the start of another stretch
        takes_over = at_start[0]["id"]
        resumes = at_start[0]["activity_id"]  # what the earlier stretch was returning to
        if resumes == activity_id:
            raise AgentError(
                "already_running", "this activity is already the one recorded at 'start'", status=409, since=start
            )

    if end is not None:
        inside = rows("time > ? AND time < ?", start, end)
        if inside:
            raise conflict(inside)
    at_end = rows("time = ?", end) if end is not None else []
    if at_end and not adjacent:
        raise conflict(at_end)

    if before["activity_id"] == activity_id:
        raise AgentError(
            "already_running",
            "this activity is already the one recorded just before 'start'; extend that stretch instead",
            status=409,
            since=before["time"],
        )
    return Plan(resumes=resumes, takes_over=takes_over, needs_return=end is not None and not at_end)


# --- entries ---


def _entry(conn: sqlite3.Connection, entry_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM agent_entries WHERE id = ?", (entry_id,)).fetchone()
    if row is None:
        raise AgentError("not_found", f"there is no entry {entry_id}", status=404)
    return row


def entry_json(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    waiting = conn.execute(
        "SELECT COUNT(*) AS n, SUM(sent_at IS NOT NULL) AS sent FROM commands "
        "WHERE entry_id = ? AND status = 'pending'",
        (row["id"],),
    ).fetchone()
    return {
        "id": row["id"],
        "key": row["key"],
        "origin": row["origin"],
        "proposal_id": row["proposal_id"],
        "status": row["status"],
        "activity_id": row["activity_id"],
        "start": row["start_time"],
        "end": row["end_time"],
        "return_activity_id": row["return_activity_id"],
        "reason": row["reason"],
        "error": row["error"],
        "final": json.loads(row["final"]) if row["final"] else None,
        "taken_by_phone": bool(waiting["n"]) and bool(waiting["sent"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def list_entries(
    conn: sqlite3.Connection, status: Optional[str], after_id: int, limit: int
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM agent_entries WHERE id > ?" + (" AND status = ?" if status else "") + " ORDER BY id LIMIT ?",
        (after_id, status, limit) if status else (after_id, limit),
    ).fetchall()
    return [entry_json(conn, r) for r in rows]


def create_entry(
    conn: sqlite3.Connection,
    key: Any,
    activity_id: Any,
    start: Any,
    end: Any = None,
    reason: Any = None,
    origin: str = "agent",
    proposal_id: Optional[int] = None,
) -> tuple[sqlite3.Row, bool]:
    """Write a stretch of time. Returns (entry, created); the same key gives the same entry back."""
    key = _check_text("key", key, MAX_KEY_LENGTH, required=True)
    reason = _check_text("reason", reason, MAX_REASON_LENGTH, required=False)
    existing = conn.execute("SELECT * FROM agent_entries WHERE key = ?", (key,)).fetchone()
    if existing is not None:
        return existing, False
    if origin == "agent":
        _require_enabled(conn)
    plan = _plan(conn, activity_id, start, end, confirmed=origin == "proposal")
    resumes = plan.resumes

    now = int(clock.time())
    cur = conn.execute(
        "INSERT INTO agent_entries (key, created_at, updated_at, origin, proposal_id, activity_id, start_time, "
        "end_time, return_activity_id, reason, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')",
        (key, now, now, origin, proposal_id, activity_id, start, end, resumes, reason),
    )
    entry_id = int(cur.lastrowid)
    # One transaction: start the activity, and at the end resume what ran before.
    try:
        if plan.takes_over is None:
            start_id = commands.create_interval(conn, activity_id, time=start, source="agent", entry_id=entry_id)
        else:
            # The earlier stretch ends exactly here. Its return record becomes the
            # start of this one: the same moment, another activity.
            start_id = plan.takes_over
            commands.update_interval(conn, start_id, activity_id=activity_id, source="agent", entry_id=entry_id)
            conn.execute(
                "UPDATE agent_entries SET end_interval_id = NULL, updated_at = ? WHERE end_interval_id = ?",
                (now, start_id),
            )
            if start_id < 0:  # not on the phone yet: this entry now waits for that command
                conn.execute("UPDATE commands SET entry_id = ? WHERE id = ?", (entry_id, -start_id))
        end_id = (
            commands.create_interval(conn, resumes, time=end, source="agent", entry_id=entry_id)
            if plan.needs_return
            else None
        )
    except commands.CommandError as e:
        raise AgentError("refused", str(e), status=e.status)
    conn.execute(
        "UPDATE agent_entries SET start_interval_id = ?, end_interval_id = ? WHERE id = ?",
        (start_id, end_id, entry_id),
    )
    row = _entry(conn, entry_id)
    _event(conn, "entry", row)
    return row, True


def _own(conn: sqlite3.Connection, entry_id: int) -> sqlite3.Row:
    """An entry the agent may still change: its own, and not yet touched by the owner."""
    _require_enabled(conn)
    row = _entry(conn, entry_id)
    if row["origin"] != "agent":
        raise AgentError("not_yours", "the owner accepted this as a proposal; it is his now", status=409)
    if row["status"] not in ACTIVE:
        raise AgentError("not_yours", f"this entry is {row['status']}; it cannot be changed", status=409)
    taken = conn.execute(
        "SELECT 1 FROM commands WHERE entry_id = ? AND status = 'pending' AND sent_at IS NOT NULL LIMIT 1",
        (entry_id,),
    ).fetchone()
    if taken is not None:
        raise AgentError(
            "taken_by_phone", "the phone is applying this entry right now; retry after its next sync", status=409
        )
    return row


def _interval_ids(row: sqlite3.Row) -> tuple[int, ...]:
    return tuple(i for i in (row["start_interval_id"], row["end_interval_id"]) if i is not None)


def update_entry(
    conn: sqlite3.Connection,
    entry_id: int,
    activity_id: Any = _UNSET,
    start: Any = _UNSET,
    end: Any = _UNSET,
    reason: Any = _UNSET,
) -> sqlite3.Row:
    """The agent corrects its own entry: another activity, start or end; an open entry may get an end."""
    row = _own(conn, entry_id)
    new_activity = row["activity_id"] if activity_id is _UNSET else activity_id
    new_start = row["start_time"] if start is _UNSET else start
    new_end = row["end_time"] if end is _UNSET else end
    new_reason = row["reason"] if reason is _UNSET else _check_text("reason", reason, MAX_REASON_LENGTH, False)
    if row["end_time"] is not None and new_end is None:
        raise AgentError("bad_end", "an end cannot be removed; delete the entry and write a new one")
    is_joined = row["end_time"] is not None and row["end_interval_id"] is None
    if is_joined and new_end != row["end_time"]:
        raise AgentError(
            "joined", "this stretch ends where the next record starts; its end cannot be moved on its own", status=409
        )
    own = _interval_ids(row)
    if is_joined:
        # The record that starts exactly at its end is its boundary, not a conflict.
        own += tuple(
            r["id"] for r in conn.execute("SELECT id FROM intervals WHERE time = ?", (row["end_time"],)).fetchall()
        )
    # Where the stretch already starts was allowed when it was written; only a new start is checked again.
    resumes = _plan(
        conn, new_activity, new_start, new_end, own_ids=own, adjacent=False, start_is_new=new_start != row["start_time"]
    ).resumes

    try:
        if (new_activity, new_start) != (row["activity_id"], row["start_time"]):
            commands.update_interval(
                conn, row["start_interval_id"], activity_id=new_activity, time=new_start,
                source="agent", entry_id=entry_id,
            )
        end_id = row["end_interval_id"]
        if is_joined:
            resumes = row["return_activity_id"]
        elif end_id is None and new_end is not None:
            end_id = commands.create_interval(conn, resumes, time=new_end, source="agent", entry_id=entry_id)
        elif end_id is not None and (new_end, resumes) != (row["end_time"], row["return_activity_id"]):
            commands.update_interval(
                conn, end_id, activity_id=resumes, time=new_end, source="agent", entry_id=entry_id
            )
    except commands.CommandError as e:
        raise AgentError("refused", str(e), status=e.status)

    waiting = conn.execute(
        "SELECT 1 FROM commands WHERE entry_id = ? AND status = 'pending' LIMIT 1", (entry_id,)
    ).fetchone()
    conn.execute(
        "UPDATE agent_entries SET activity_id = ?, start_time = ?, end_time = ?, return_activity_id = ?, "
        "reason = ?, end_interval_id = ?, status = ?, updated_at = ? WHERE id = ?",
        (
            new_activity, new_start, new_end, resumes, new_reason, end_id,
            "pending" if waiting is not None else row["status"], int(clock.time()), entry_id,
        ),
    )
    row = _entry(conn, entry_id)
    _event(conn, "entry", row, {"updated": {"activity_id": new_activity, "start": new_start, "end": new_end}})
    return row


def _remove_intervals(conn: sqlite3.Connection, row: sqlite3.Row, source: str) -> None:
    def exists(interval_id: Optional[int]) -> bool:
        if interval_id is None:
            return False
        return conn.execute("SELECT 1 FROM intervals WHERE id = ?", (interval_id,)).fetchone() is not None

    if exists(row["end_interval_id"]):
        commands.delete_interval(conn, row["end_interval_id"], source=source, entry_id=row["id"])
    start_id = row["start_interval_id"]
    if not exists(start_id):
        return
    # A stretch that ends exactly where this one starts has no return record of
    # its own: this start is its boundary. Take the activity away, keep the boundary.
    joined = conn.execute(
        "SELECT * FROM agent_entries WHERE status IN ('pending', 'applied') AND id != ? "
        "AND end_time = ? AND end_interval_id IS NULL",
        (row["id"], row["start_time"]),
    ).fetchone()
    if joined is None:
        commands.delete_interval(conn, start_id, source=source, entry_id=row["id"])
    else:
        commands.update_interval(
            conn, start_id, activity_id=joined["return_activity_id"], source=source, entry_id=joined["id"]
        )
        conn.execute("UPDATE agent_entries SET end_interval_id = ? WHERE id = ?", (start_id, joined["id"]))


def _close(
    conn: sqlite3.Connection, row: sqlite3.Row, status: str, final: Optional[dict] = None, error: Optional[str] = None
) -> sqlite3.Row:
    conn.execute(
        "UPDATE agent_entries SET status = ?, final = ?, error = COALESCE(?, error), updated_at = ? WHERE id = ?",
        (status, json.dumps(final) if final else None, error, int(clock.time()), row["id"]),
    )
    row = _entry(conn, row["id"])
    detail: dict[str, Any] = {}
    if final:
        detail["final"] = final
    if error:
        detail["error"] = error
    _event(conn, "entry", row, detail or None)
    return row


def withdraw_entry(conn: sqlite3.Connection, entry_id: int) -> sqlite3.Row:
    """The agent takes its own entry back."""
    row = _own(conn, entry_id)
    try:
        _remove_intervals(conn, row, source="agent")
    except commands.CommandError as e:
        raise AgentError("refused", str(e), status=e.status)
    return _close(conn, row, "withdrawn")


def cancel_by_owner(conn: sqlite3.Connection, entry_id: int) -> sqlite3.Row:
    """The owner undoes an automatic record with one touch. May raise commands.CommandError."""
    row = _entry(conn, entry_id)
    if row["status"] not in ACTIVE:
        raise AgentError("not_active", "Эта запись уже отменена или изменена", status=409)
    _remove_intervals(conn, row, source="web")
    return _close(conn, row, "cancelled_by_user")


def _final(conn: sqlite3.Connection, start_interval_id: int) -> Optional[dict]:
    """What stands in the timeline in place of an entry: activity, start and where it ends."""
    row = conn.execute("SELECT * FROM intervals WHERE id = ?", (start_interval_id,)).fetchone()
    if row is None:
        return None
    following = conn.execute(
        "SELECT time FROM intervals WHERE time > ? ORDER BY time, id LIMIT 1", (row["time"],)
    ).fetchone()
    return {
        "activity_id": row["activity_id"],
        "start": row["time"],
        "end": following["time"] if following is not None else None,
    }


def entry_of_interval(conn: sqlite3.Connection, interval_id: int) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM agent_entries WHERE status IN ('pending', 'applied') "
        "AND (start_interval_id = ? OR end_interval_id = ?)",
        (interval_id, interval_id),
    ).fetchone()


def owner_touched(conn: sqlite3.Connection, row: Optional[sqlite3.Row], deleted_interval_id: Optional[int]) -> None:
    """The owner edited or deleted, on the web, a record an agent had written.

    From this moment it is the owner's record: the agent may not change it,
    and it learns what the owner put there instead.
    """
    if row is None:
        return
    if deleted_interval_id is not None and deleted_interval_id == row["start_interval_id"]:
        _close(conn, row, "cancelled_by_user")
    else:
        _close(conn, row, "changed_by_user", final=_final(conn, row["start_interval_id"]))


def _phone_interval(conn: sqlite3.Connection, interval_id: Optional[int]) -> Optional[list]:
    if interval_id is None or interval_id < 0:
        return None
    row = conn.execute(
        "SELECT data FROM entities WHERE entity_type = 'intervals' AND entity_id = ? AND is_deleted = 0",
        (str(interval_id),),
    ).fetchone()
    return json.loads(row["data"]) if row is not None else None


def _phone_id_at(conn: sqlite3.Connection, time: Optional[int], activity_id: int) -> Optional[int]:
    if time is None:
        return None
    row = conn.execute(
        "SELECT id FROM intervals WHERE time = ? AND activity_id = ? AND id > 0", (time, activity_id)
    ).fetchone()
    return row["id"] if row is not None else None


def reconcile(conn: sqlite3.Connection, now: int) -> None:
    """After a snapshot from the phone: settle what became of the agent's entries."""
    for row in conn.execute("SELECT * FROM agent_entries WHERE status = 'pending'").fetchall():
        cmds = conn.execute(
            "SELECT * FROM commands WHERE entry_id = ? AND status != 'cancelled' ORDER BY id", (row["id"],)
        ).fetchall()
        if any(c["status"] == "pending" for c in cmds):
            continue  # the phone has not confirmed everything yet
        unresolved = [i for i in (row["start_interval_id"], row["end_interval_id"]) if i is not None and i < 0]
        if any(
            conn.execute("SELECT 1 FROM commands WHERE id = ? AND status = 'pending'", (-i,)).fetchone()
            for i in unresolved
        ):
            continue  # one of its records is still on its way under another entry's name
        failed = [c for c in cmds if c["status"] == "failed"]
        was_applied = row["start_interval_id"] is not None and row["start_interval_id"] > 0
        if failed and was_applied:
            # A correction of an entry that is already on the phone did not go through:
            # the entry stays as the phone has it.
            start = _phone_interval(conn, row["start_interval_id"])
            end = _phone_interval(conn, row["end_interval_id"])
            if start is not None:
                conn.execute(
                    "UPDATE agent_entries SET activity_id = ?, start_time = ?, end_time = ? WHERE id = ?",
                    (start[2], start[1], end[1] if end is not None else None, row["id"]),
                )
            _close(conn, _entry(conn, row["id"]), "applied", error=failed[0]["error"] or "refused by the phone")
        elif failed:
            # Half an entry is worse than none: take back the part the phone did apply.
            for c in cmds:
                if c["status"] == "applied" and c["op"] == "create":
                    interval_id = _phone_id_at(conn, c["time"], c["activity_id"])
                    if interval_id is not None:
                        commands.delete_interval(conn, interval_id, source="agent", entry_id=row["id"])
            _close(conn, row, "failed", error=failed[0]["error"] or "refused by the phone")
        else:
            start_id = row["start_interval_id"]
            if start_id is None or start_id < 0:
                start_id = _phone_id_at(conn, row["start_time"], row["activity_id"])
            end_id = row["end_interval_id"]
            if end_id is not None and end_id < 0:
                end_id = _phone_id_at(conn, row["end_time"], row["return_activity_id"])
            if start_id is None or (row["end_interval_id"] is not None and end_id is None):
                _close(conn, row, "failed", error="the phone confirmed it, but the record is not in its data")
                continue
            conn.execute(
                "UPDATE agent_entries SET start_interval_id = ?, end_interval_id = ? WHERE id = ?",
                (start_id, end_id, row["id"]),
            )
            _close(conn, _entry(conn, row["id"]), "applied")

    # Did the owner change or delete, in the app, something an agent wrote?
    watched = conn.execute(
        "SELECT * FROM agent_entries WHERE status = 'applied' AND start_time >= ?", (now - WATCH_SECONDS,)
    ).fetchall()
    for row in watched:
        start = _phone_interval(conn, row["start_interval_id"])
        if start is None:
            _close(conn, row, "cancelled_by_user")
            continue
        changed = (start[1], start[2]) != (row["start_time"], row["activity_id"])
        if row["end_interval_id"] is not None:
            end = _phone_interval(conn, row["end_interval_id"])
            changed = changed or end is None or (end[1], end[2]) != (row["end_time"], row["return_activity_id"])
        if changed:
            _close(conn, row, "changed_by_user", final=_final(conn, row["start_interval_id"]))


# --- proposals ---


def _proposal(conn: sqlite3.Connection, proposal_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
    if row is None:
        raise AgentError("not_found", f"there is no proposal {proposal_id}", status=404)
    return row


def proposal_json(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "key": row["key"],
        "status": row["status"],
        "activity_id": row["activity_id"],
        "start": row["start_time"],
        "end": row["end_time"],
        "reason": row["reason"],
        "expires_at": row["expires_at"],
        "answered_at": row["answered_at"],
        "answered_via": row["answered_via"],
        "accepted": json.loads(row["accepted"]) if row["accepted"] else None,
        "is_adjusted": bool(row["is_adjusted"]),
        "entry_id": row["entry_id"],
        "superseded_by": row["superseded_by"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def list_proposals(
    conn: sqlite3.Connection, status: Optional[str], after_id: int, limit: int
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM proposals WHERE id > ?" + (" AND status = ?" if status else "") + " ORDER BY id LIMIT ?",
        (after_id, status, limit) if status else (after_id, limit),
    ).fetchall()
    return [proposal_json(r) for r in rows]


def _set_proposal(conn: sqlite3.Connection, proposal_id: int, status: str, detail: Optional[dict] = None, **fields: Any) -> sqlite3.Row:
    fields = {"status": status, "updated_at": int(clock.time()), **fields}
    conn.execute(
        "UPDATE proposals SET " + ", ".join(f"{name} = ?" for name in fields) + " WHERE id = ?",
        (*fields.values(), proposal_id),
    )
    row = _proposal(conn, proposal_id)
    _event(conn, "proposal", row, detail)
    return row


def expire_proposals(conn: sqlite3.Connection) -> None:
    now = int(clock.time())
    for row in conn.execute("SELECT id FROM proposals WHERE status = 'pending' AND expires_at <= ?", (now,)).fetchall():
        _set_proposal(conn, row["id"], "expired")


def create_proposal(
    conn: sqlite3.Connection,
    key: Any,
    activity_id: Any,
    start: Any,
    end: Any = None,
    reason: Any = None,
    expires_at: Any = None,
) -> tuple[sqlite3.Row, bool]:
    """Ask the owner. A new proposal about the same stretch of time replaces the earlier one."""
    key = _check_text("key", key, MAX_KEY_LENGTH, required=True)
    reason = _check_text("reason", reason, MAX_REASON_LENGTH, required=False)
    expire_proposals(conn)
    existing = conn.execute("SELECT * FROM proposals WHERE key = ?", (key,)).fetchone()
    if existing is not None:
        return existing, False
    _require_enabled(conn)
    now = int(clock.time())
    if expires_at is None:
        expires_at = now + DEFAULT_PROPOSAL_TTL_SECONDS
    if not _is_int(expires_at) or not now < expires_at <= now + MAX_PROPOSAL_TTL_SECONDS:
        raise AgentError("bad_expires_at", "'expires_at' must be unix seconds within the next 24 hours", now=now)
    _plan(conn, activity_id, start, end, confirmed=True)  # no point asking about what could not be written

    cur = conn.execute(
        "INSERT INTO proposals (key, created_at, updated_at, activity_id, start_time, end_time, reason, expires_at, "
        "status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending')",
        (key, now, now, activity_id, start, end, reason, expires_at),
    )
    new_id = int(cur.lastrowid)
    far = 2**62
    for old in conn.execute("SELECT * FROM proposals WHERE status = 'pending' AND id != ?", (new_id,)).fetchall():
        overlaps = old["start_time"] < (end if end is not None else far) and start < (
            old["end_time"] if old["end_time"] is not None else far
        )
        if overlaps:
            _set_proposal(conn, old["id"], "superseded", {"superseded_by": new_id}, superseded_by=new_id)
    row = _proposal(conn, new_id)
    _event(conn, "proposal", row)
    return row, True


def withdraw_proposal(conn: sqlite3.Connection, proposal_id: int) -> sqlite3.Row:
    _require_enabled(conn)
    expire_proposals(conn)
    row = _proposal(conn, proposal_id)
    if row["status"] != "pending":
        raise AgentError("not_pending", f"this proposal is {row['status']}", status=409)
    return _set_proposal(conn, proposal_id, "withdrawn")


def answer_proposal(
    conn: sqlite3.Connection,
    proposal_id: int,
    accept: bool,
    via: str,
    activity_id: Any = _UNSET,
    start: Any = _UNSET,
    end: Any = _UNSET,
) -> sqlite3.Row:
    """The owner's answer, from whichever channel it came: yes, yes with changes, or no.

    An accepted proposal becomes an entry. If it can no longer be written
    (the timeline moved on), the error is raised and the proposal stays open.
    """
    expire_proposals(conn)
    row = _proposal(conn, proposal_id)
    if row["status"] != "pending":
        raise AgentError("not_pending", f"this proposal is {row['status']}", status=409)
    now = int(clock.time())
    if not accept:
        return _set_proposal(conn, proposal_id, "rejected", {"via": via}, answered_at=now, answered_via=via)

    accepted = {
        "activity_id": row["activity_id"] if activity_id is _UNSET else activity_id,
        "start": row["start_time"] if start is _UNSET else start,
        "end": row["end_time"] if end is _UNSET else end,
    }
    is_adjusted = accepted != {"activity_id": row["activity_id"], "start": row["start_time"], "end": row["end_time"]}
    entry, _ = create_entry(
        conn,
        key=f"proposal:{proposal_id}",
        activity_id=accepted["activity_id"],
        start=accepted["start"],
        end=accepted["end"],
        reason=row["reason"],
        origin="proposal",
        proposal_id=proposal_id,
    )
    return _set_proposal(
        conn,
        proposal_id,
        "accepted",
        {"accepted": accepted, "is_adjusted": is_adjusted, "entry_id": entry["id"], "via": via},
        answered_at=now,
        answered_via=via,
        accepted=json.dumps(accepted),
        is_adjusted=int(is_adjusted),
        entry_id=entry["id"],
    )
