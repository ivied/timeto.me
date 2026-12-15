from __future__ import annotations

import time
from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

SYNC_TOKEN = "test-sync-token-0123456789abcdefghijklmnop"
READ_TOKEN = "test-read-token-0123456789abcdefghijklmnop"
WEB_KEY = "test-web-key-0123456789abcdefghijklmnopqrs"
WEB = {"X-Timeto-Web": "1"}  # what the web app's own script sends with every change
WRITE = {"Authorization": f"Bearer {SYNC_TOKEN}"}
READ = {"Authorization": f"Bearer {READ_TOKEN}"}

TZ = "Europe/Berlin"


def ts(text: str, tz: str = TZ) -> int:
    """'2026-12-10 09:30' in the given zone -> unix seconds."""
    return int(datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=ZoneInfo(tz)).timestamp())


def activity(id: int, name: str, parent_id: Optional[int] = None) -> list:
    # Same column order as ActivityDb.backupable__backup() in the app.
    return [id, parent_id, 0, name, None, 2700, "{}", "icon", "0", "0,0,0,255", 0, 300, 0, ""]


ACTIVITIES = [
    activity(1, "Sleep"),
    activity(2, "Work"),
    activity(3, "Massage", parent_id=2),
    activity(4, "Writing", parent_id=2),
    activity(5, "Other"),
]


def snapshot(intervals: list, at: Optional[int] = None, **overrides: Any) -> dict:
    """A backup in the shape Backup.create() produces in the app."""
    body = {
        "version": 1,
        "type": "sync",
        "time": at if at is not None else int(time.time()),
        "system": {"build": 629, "version": "2026.12.11", "os": "android-36", "device": "Test Phone", "flavor": "base"},
        "activities": ACTIVITIES,
        "intervals": intervals,
        "task_folders": [[1, "Today", 1]],
        "tasks": [[1765000000, "Call the studio", 1]],
        "checklists": [],
        "checklist_items": [],
        "shortcuts": [],
        "repeatings": [],
        "events": [],
        "event_templates": [],
        "note_folders": [[1, 1784313581, 0, 1, "icon--pencil_note", "Notes"]],
        "notes": [[1, 1765000001, 0, 1, "A note"]],
        "kv": [["DAY_START_OFFSET_SECONDS", "0"], ["TOKEN", "app-account-token"], ["TOKEN_PASSWORD", "app-account-password"]],
    }
    body.update(overrides)
    return body


# One ordinary day and the morning after, local time. [id, time, activity_id, note]
DAY = [
    [10, ts("2026-12-09 23:00"), 1, None],          # Sleep, started the evening before
    [11, ts("2026-12-10 07:00"), 5, None],          # Other
    [12, ts("2026-12-10 09:00"), 3, "client A"],    # Massage
    [13, ts("2026-12-10 12:00"), 5, None],          # Other
    [14, ts("2026-12-10 14:00"), 4, "chapter 2"],   # Writing
    [15, ts("2026-12-10 18:00"), 5, None],          # Other
    [16, ts("2026-12-10 23:30"), 1, None],          # Sleep, still running at snapshot time
]
DAY_SNAPSHOT_AT = ts("2026-12-11 06:00")


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("TIMETO_DB_PATH", str(tmp_path / "timeto.db"))
    monkeypatch.setenv("TIMETO_SYNC_TOKEN", SYNC_TOKEN)
    monkeypatch.setenv("TIMETO_READ_TOKEN", READ_TOKEN)
    monkeypatch.setenv("TIMETO_TZ", TZ)
    from app.main import app

    with TestClient(app) as c:
        yield c


@pytest.fixture
def web(client, monkeypatch):
    """Client whose browser has opened the personal link, with one full day uploaded."""
    monkeypatch.setenv("TIMETO_WEB_KEY", WEB_KEY)
    r = client.put("/api/sync/backup", json=snapshot(DAY, at=DAY_SNAPSHOT_AT), headers=WRITE)
    assert r.status_code == 200, r.text
    assert client.post("/api/web/session", json={"key": WEB_KEY}).status_code == 204
    return client


@pytest.fixture
def day_client(client):
    """Client with one full day already uploaded."""
    r = client.put("/api/sync/backup", json=snapshot(DAY, at=DAY_SNAPSHOT_AT), headers=WRITE)
    assert r.status_code == 200, r.text
    return client
