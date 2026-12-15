"""Where the time went: intervals with activity names, per day and per range."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import date, datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import commands, config, db, notes

MAX_RANGE_DAYS = 400


class QueryError(ValueError):
    pass


def resolve_tz(conn: sqlite3.Connection, requested: Optional[str]) -> ZoneInfo:
    """Time zone from the request, else the one the phone reported, else the server default."""
    name = requested or db.get_meta(conn, "tz") or config.default_tz()
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise QueryError(f"unknown time zone: {name}")


def day_start_offset(conn: sqlite3.Connection) -> int:
    """The app's own 'day starts at' setting, in seconds after midnight."""
    row = conn.execute(
        "SELECT data FROM entities WHERE entity_type = 'kv' AND entity_id = 'DAY_START_OFFSET_SECONDS' "
        "AND is_deleted = 0"
    ).fetchone()
    if row is None:
        return 0
    try:
        return int(json.loads(row["data"])[1])
    except (ValueError, TypeError, IndexError):
        return 0


def day_bounds(day: date, tz: ZoneInfo, offset: int) -> tuple[int, int]:
    """Unix [start, end) of the app day: local midnight plus the day start offset."""
    start = datetime(day.year, day.month, day.day, tzinfo=tz)
    nxt = day + timedelta(days=1)
    end = datetime(nxt.year, nxt.month, nxt.day, tzinfo=tz)
    return int(start.timestamp()) + offset, int(end.timestamp()) + offset


def today(tz: ZoneInfo, offset: int) -> date:
    return datetime.fromtimestamp(time.time() - offset, tz).date()


def parse_range(
    conn: sqlite3.Connection,
    date_from: Optional[str],
    date_to: Optional[str],
    tz_name: Optional[str],
) -> tuple[date, date, ZoneInfo, int]:
    tz = resolve_tz(conn, tz_name)
    offset = day_start_offset(conn)
    try:
        first = date.fromisoformat(date_from) if date_from else today(tz, offset)
        last = date.fromisoformat(date_to) if date_to else first
    except ValueError:
        raise QueryError("dates must be YYYY-MM-DD")
    if last < first:
        raise QueryError("'to' is before 'from'")
    if (last - first).days >= MAX_RANGE_DAYS:
        raise QueryError(f"range is longer than {MAX_RANGE_DAYS} days")
    return first, last, tz, offset


def _color(item: list) -> Optional[str]:
    """The activity colour from the app ('r,g,b,a' with 0-255 parts) as a CSS colour."""
    try:
        r, g, b, a = (int(part) for part in str(item[9]).split(","))
    except (IndexError, ValueError):
        return None
    if not all(0 <= part <= 255 for part in (r, g, b, a)):
        return None
    return f"rgba({r},{g},{b},{round(a / 255, 2)})"


def load_activities(conn: sqlite3.Connection) -> dict[int, dict[str, Any]]:
    """All activities, deleted ones included: old intervals may still point at them."""
    raw: dict[int, list] = {}
    deleted: set[int] = set()
    for row in conn.execute("SELECT data, is_deleted FROM entities WHERE entity_type = 'activities'"):
        item = json.loads(row["data"])
        raw[item[0]] = item
        if row["is_deleted"]:
            deleted.add(item[0])

    def path(activity_id: int) -> list[str]:
        names: list[str] = []
        seen: set[int] = set()
        current: Optional[int] = activity_id
        while current is not None and current in raw and current not in seen:
            seen.add(current)
            names.append(notes.text_of(raw[current][3]) or raw[current][3])
            current = raw[current][1]
        return list(reversed(names))

    return {
        activity_id: {
            "id": activity_id,
            "parent_id": item[1],
            "name": notes.text_of(item[3]) or item[3],
            "path": path(activity_id),
            "color": _color(item),
            "is_deleted": activity_id in deleted,
        }
        for activity_id, item in raw.items()
    }


def data_as_of(conn: sqlite3.Connection) -> Optional[int]:
    value = db.get_meta(conn, "data_as_of")
    return int(value) if value is not None else None


def known_until(conn: sqlite3.Connection, live: bool = False) -> Optional[int]:
    """Up to what moment the running interval is counted.

    By default: the last word from the phone or from the web, because the
    server knows nothing about what happened after it. live=True trusts that
    the running interval is still running right now.
    """
    phone = data_as_of(conn)
    if phone is None:
        return None
    if live:
        return max(phone, int(time.time()))
    return max(phone, commands.last_command_time(conn) or 0)


def segments(conn: sqlite3.Connection, start: int, end: int, until: Optional[int]) -> list[dict[str, Any]]:
    """Pieces of intervals inside [start, end).

    An interval lasts until the next one starts. The last interval is still
    running and is counted up to `until`.
    """
    if until is None:
        return []
    rows = conn.execute(
        "SELECT * FROM intervals WHERE time <= ? ORDER BY time DESC, id DESC LIMIT 1", (start,)
    ).fetchall()
    rows += conn.execute(
        "SELECT * FROM intervals WHERE time > ? AND time < ? ORDER BY time, id", (start, end)
    ).fetchall()
    following = conn.execute(
        "SELECT time FROM intervals WHERE time >= ? ORDER BY time, id LIMIT 1", (end,)
    ).fetchone()

    result = []
    for index, row in enumerate(rows):
        if index + 1 < len(rows):
            interval_end, running = rows[index + 1]["time"], False
        elif following is not None:
            interval_end, running = following["time"], False
        else:
            interval_end, running = until, True
        seg_start = max(row["time"], start)
        seg_end = min(interval_end, end)
        if seg_end < seg_start or (seg_end == seg_start and not running):
            continue  # an interval started this very second is still shown as running
        result.append(
            {
                "interval_id": row["id"],
                "activity_id": row["activity_id"],
                "note": notes.text_of(row["note"]),
                "is_pending": row["command_id"] is not None,
                "interval_start": row["time"],
                "start": seg_start,
                "end": seg_end,
                "seconds": seg_end - seg_start,
                "is_running": running,
            }
        )
    return result


def auto_marks(conn: sqlite3.Connection, before: int) -> dict[int, dict[str, Any]]:
    """Records written by an agent and not touched by the owner since: interval id -> who and why."""
    marks: dict[int, dict[str, Any]] = {}
    rows = conn.execute(
        "SELECT * FROM agent_entries WHERE status IN ('pending', 'applied') AND start_time < ? AND start_time >= ?",
        (before, before - 60 * 86_400),
    )
    for row in rows:
        for interval_id, role in ((row["start_interval_id"], "start"), (row["end_interval_id"], "return")):
            if interval_id is not None:
                marks[interval_id] = {
                    "entry_id": row["id"],
                    "role": role,  # start = the activity the agent wrote; return = what resumes after it
                    "origin": row["origin"],  # agent = written by itself; proposal = the owner said yes
                    "reason": row["reason"],
                }
    return marks


def current_etag(conn: sqlite3.Connection) -> str:
    """Changes whenever the running record changes: another activity, another start, confirmed by the phone."""
    row = conn.execute("SELECT id, time, activity_id FROM intervals ORDER BY time DESC, id DESC LIMIT 1").fetchone()
    return f"{row['id']}:{row['time']}:{row['activity_id']}" if row is not None else "none"


def current(conn: sqlite3.Connection) -> dict[str, Any]:
    """What is running right now, since when, and how fresh the phone's data is."""
    tz = resolve_tz(conn, None)
    phone = data_as_of(conn)
    received = db.get_meta(conn, "last_received_at")
    result: dict[str, Any] = {
        "etag": current_etag(conn),
        "now_ts": int(time.time()),
        "tz": tz.key,
        "data_as_of": _iso(phone, tz) if phone is not None else None,
        "data_as_of_ts": phone,
        "last_received_at_ts": int(received) if received is not None else None,
        "agent_enabled": db.get_meta(conn, "agent_enabled") != "0",
        "interval": None,
    }
    row = conn.execute("SELECT * FROM intervals ORDER BY time DESC, id DESC LIMIT 1").fetchone()
    if row is not None:
        result["interval"] = {
            "interval_id": row["id"],
            **_activity_fields(load_activities(conn), row["activity_id"]),
            "since": _iso(row["time"], tz),
            "since_ts": row["time"],
            "note": notes.text_of(row["note"]),
            "is_pending": row["command_id"] is not None,
            "auto": auto_marks(conn, row["time"] + 1).get(row["id"]),
        }
    return result


def _iso(ts: int, tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(ts, tz).isoformat()


def _activity_fields(activities: dict[int, dict[str, Any]], activity_id: int) -> dict[str, Any]:
    activity = activities.get(activity_id)
    if activity is None:
        return {"activity_id": activity_id, "activity": None, "activity_path": []}
    return {"activity_id": activity_id, "activity": activity["name"], "activity_path": activity["path"]}


def _header(conn: sqlite3.Connection, first: date, last: date, tz: ZoneInfo, offset: int) -> dict[str, Any]:
    phone = data_as_of(conn)
    return {
        "from": first.isoformat(),
        "to": last.isoformat(),
        "tz": tz.key,
        "day_start_offset_seconds": offset,
        "data_as_of": _iso(phone, tz) if phone is not None else None,
        "now": _iso(int(time.time()), tz),
    }


def timeline(
    conn: sqlite3.Connection, first: date, last: date, tz: ZoneInfo, offset: int, live: bool = False
) -> dict[str, Any]:
    activities = load_activities(conn)
    until = known_until(conn, live)
    start, _ = day_bounds(first, tz, offset)
    _, end = day_bounds(last, tz, offset)
    marks = auto_marks(conn, end)
    items = []
    for seg in segments(conn, start, end, until):
        items.append(
            {
                "start": _iso(seg["start"], tz),
                "end": _iso(seg["end"], tz),
                "start_ts": seg["start"],
                "end_ts": seg["end"],
                "interval_start_ts": seg["interval_start"],
                "interval_start": _iso(seg["interval_start"], tz),
                "seconds": seg["seconds"],
                **_activity_fields(activities, seg["activity_id"]),
                "note": seg["note"],
                "is_running": seg["is_running"],
                "is_pending": seg["is_pending"],
                "auto": marks.get(seg["interval_id"]),
                "interval_id": seg["interval_id"],
            }
        )
    return {**_header(conn, first, last, tz, offset), "intervals": items}


def _totals(segs: list[dict[str, Any]], activities: dict[int, dict[str, Any]]) -> tuple[int, list[dict[str, Any]]]:
    by_activity: dict[int, int] = {}
    for seg in segs:
        by_activity[seg["activity_id"]] = by_activity.get(seg["activity_id"], 0) + seg["seconds"]
    total = sum(by_activity.values())
    rows = [
        {
            **_activity_fields(activities, activity_id),
            "seconds": seconds,
            "hours": round(seconds / 3600, 2),
            "share": round(seconds / total, 4) if total else 0,
        }
        for activity_id, seconds in sorted(by_activity.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    return total, rows


def summary(
    conn: sqlite3.Connection, first: date, last: date, tz: ZoneInfo, offset: int, live: bool = False
) -> dict[str, Any]:
    """Seconds per activity for the whole range and for every day in it."""
    activities = load_activities(conn)
    until = known_until(conn, live)
    days = []
    all_segs: list[dict[str, Any]] = []
    day = first
    while day <= last:
        start, end = day_bounds(day, tz, offset)
        segs = segments(conn, start, end, until)
        all_segs += segs
        total, rows = _totals(segs, activities)
        days.append({"date": day.isoformat(), "total_seconds": total, "activities": rows})
        day += timedelta(days=1)
    total, rows = _totals(all_segs, activities)
    return {**_header(conn, first, last, tz, offset), "total_seconds": total, "activities": rows, "days": days}
