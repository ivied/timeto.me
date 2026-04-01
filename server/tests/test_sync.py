"""Tests for the TimeTo Operational Sync Server."""

from __future__ import annotations

import os
import tempfile
import time

import pytest
from fastapi.testclient import TestClient

# Override DB path before importing app
_tmp = tempfile.mkdtemp()
os.environ["SYNC_DB_PATH"] = os.path.join(_tmp, "test_sync.db")

from app import config  # noqa: E402
from app.database import init_db, reset_connection  # noqa: E402
from app.main import app  # noqa: E402

config.SYNC_DB_PATH = os.environ["SYNC_DB_PATH"]

client = TestClient(app)


@pytest.fixture(autouse=True)
def _fresh_db(tmp_path):
    """Each test gets a fresh database."""
    db_path = str(tmp_path / "test.db")
    config.SYNC_DB_PATH = db_path
    os.environ["SYNC_DB_PATH"] = db_path
    reset_connection()
    init_db()
    yield
    reset_connection()


# ---------------------------------------------------------------------------
# Device Registration
# ---------------------------------------------------------------------------


def test_register_device():
    resp = client.post(
        "/api/sync/register",
        json={"device_id": "dev-1", "device_name": "iPhone", "platform": "ios"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["device_id"] == "dev-1"
    assert data["registered"] is True
    assert data["current_version"] == 0


def test_register_device_twice():
    """Re-registering same device should update name, not create duplicate."""
    client.post(
        "/api/sync/register",
        json={"device_id": "dev-1", "device_name": "iPhone", "platform": "ios"},
    )
    resp = client.post(
        "/api/sync/register",
        json={"device_id": "dev-1", "device_name": "iPhone Pro", "platform": "ios"},
    )
    assert resp.status_code == 200
    assert resp.json()["registered"] is False


# ---------------------------------------------------------------------------
# Push Single Operation
# ---------------------------------------------------------------------------


def test_push_single_operation():
    _register("dev-1")
    resp = client.post(
        "/api/sync/push",
        json={
            "device_id": "dev-1",
            "operations": [
                {
                    "op_type": "create",
                    "entity_type": "tasks",
                    "entity_id": "task-1",
                    "data": {"title": "Buy milk"},
                    "timestamp": time.time(),
                    "client_op_id": "cop-1",
                }
            ],
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["version"] == 1
    assert data["operations_applied"] == 1
    assert data["conflicts"] == []


# ---------------------------------------------------------------------------
# Push Batch Operations
# ---------------------------------------------------------------------------


def test_push_batch_operations():
    _register("dev-1")
    now = time.time()
    resp = client.post(
        "/api/sync/push",
        json={
            "device_id": "dev-1",
            "operations": [
                {
                    "op_type": "create",
                    "entity_type": "tasks",
                    "entity_id": "t-1",
                    "data": {"title": "Task 1"},
                    "timestamp": now,
                },
                {
                    "op_type": "create",
                    "entity_type": "tasks",
                    "entity_id": "t-2",
                    "data": {"title": "Task 2"},
                    "timestamp": now + 1,
                },
                {
                    "op_type": "create",
                    "entity_type": "goals",
                    "entity_id": "g-1",
                    "data": {"title": "Goal 1"},
                    "timestamp": now + 2,
                },
            ],
        },
    )
    assert resp.status_code == 200
    assert resp.json()["version"] == 3
    assert resp.json()["operations_applied"] == 3


# ---------------------------------------------------------------------------
# Pull Since Version
# ---------------------------------------------------------------------------


def test_pull_since_version():
    _register("dev-1")
    _register("dev-2")

    # dev-1 pushes 3 ops
    now = time.time()
    client.post(
        "/api/sync/push",
        json={
            "device_id": "dev-1",
            "operations": [
                {"op_type": "create", "entity_type": "tasks", "entity_id": f"t-{i}", "data": {"title": f"T{i}"}, "timestamp": now + i}
                for i in range(3)
            ],
        },
    )

    # dev-2 pulls since version 1 → should get ops 2,3
    resp = client.get("/api/sync/pull", params={"device_id": "dev-2", "since_version": 1})
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["operations"]) == 2
    assert data["operations"][0]["version"] == 2
    assert data["operations"][1]["version"] == 3
    assert data["current_version"] == 3


# ---------------------------------------------------------------------------
# Conflict: Same entity modified by two devices → last-write-wins
# ---------------------------------------------------------------------------


def test_conflict_last_write_wins():
    _register("dev-1")
    _register("dev-2")

    now = time.time()

    # dev-1 creates a task
    client.post(
        "/api/sync/push",
        json={
            "device_id": "dev-1",
            "operations": [
                {"op_type": "create", "entity_type": "tasks", "entity_id": "t-1", "data": {"title": "Original"}, "timestamp": now}
            ],
        },
    )

    # dev-2 updates same task with a LATER timestamp (without pulling first → conflict)
    resp = client.post(
        "/api/sync/push",
        json={
            "device_id": "dev-2",
            "operations": [
                {"op_type": "update", "entity_type": "tasks", "entity_id": "t-1", "data": {"title": "Updated by dev-2"}, "timestamp": now + 10}
            ],
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["conflicts"]) == 1
    assert data["conflicts"][0]["resolution"] == "last-write-wins"
    assert data["conflicts"][0]["winning_device_id"] == "dev-2"

    # State should reflect dev-2's update
    state_resp = client.get("/api/sync/state")
    entities = state_resp.json()["entities"]
    task = [e for e in entities if e["entity_id"] == "t-1"][0]
    assert task["data"]["title"] == "Updated by dev-2"
    assert task["is_deleted"] is False


# ---------------------------------------------------------------------------
# Conflict: Delete vs Edit → delete wins
# ---------------------------------------------------------------------------


def test_conflict_delete_wins():
    _register("dev-1")
    _register("dev-2")

    now = time.time()

    # dev-1 creates a task
    client.post(
        "/api/sync/push",
        json={
            "device_id": "dev-1",
            "operations": [
                {"op_type": "create", "entity_type": "tasks", "entity_id": "t-1", "data": {"title": "To be deleted"}, "timestamp": now}
            ],
        },
    )

    # dev-2 deletes the task (without pulling → conflict with dev-1's create)
    resp = client.post(
        "/api/sync/push",
        json={
            "device_id": "dev-2",
            "operations": [
                {"op_type": "delete", "entity_type": "tasks", "entity_id": "t-1", "data": None, "timestamp": now + 5}
            ],
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["conflicts"]) == 1
    assert data["conflicts"][0]["resolution"] == "delete-wins"

    # State should show entity as deleted
    state_resp = client.get("/api/sync/state")
    entities = state_resp.json()["entities"]
    task = [e for e in entities if e["entity_id"] == "t-1"][0]
    assert task["is_deleted"] is True


# ---------------------------------------------------------------------------
# Full State Endpoint
# ---------------------------------------------------------------------------


def test_full_state():
    _register("dev-1")
    now = time.time()
    client.post(
        "/api/sync/push",
        json={
            "device_id": "dev-1",
            "operations": [
                {"op_type": "create", "entity_type": "tasks", "entity_id": "t-1", "data": {"title": "A"}, "timestamp": now},
                {"op_type": "create", "entity_type": "goals", "entity_id": "g-1", "data": {"title": "B"}, "timestamp": now + 1},
            ],
        },
    )

    resp = client.get("/api/sync/state")
    assert resp.status_code == 200
    data = resp.json()
    assert data["version"] == 2
    assert len(data["entities"]) == 2


# ---------------------------------------------------------------------------
# Snapshot Creation and Retrieval
# ---------------------------------------------------------------------------


def test_snapshot_creation_and_retrieval():
    _register("dev-1")
    now = time.time()

    # Push — creates snapshot at version 1
    client.post(
        "/api/sync/push",
        json={
            "device_id": "dev-1",
            "operations": [
                {"op_type": "create", "entity_type": "tasks", "entity_id": "t-1", "data": {"title": "Snap"}, "timestamp": now}
            ],
        },
    )

    resp = client.get("/api/sync/snapshot/1")
    assert resp.status_code == 200
    data = resp.json()
    assert data["version"] == 1
    assert len(data["state"]) == 1
    assert data["state"][0]["entity_id"] == "t-1"


def test_snapshot_not_found():
    resp = client.get("/api/sync/snapshot/999")
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# KV BACKUP_SYNC_URL excluded from sync
# ---------------------------------------------------------------------------


def test_kv_backup_sync_url_excluded():
    _register("dev-1")
    now = time.time()

    resp = client.post(
        "/api/sync/push",
        json={
            "device_id": "dev-1",
            "operations": [
                {"op_type": "create", "entity_type": "kv", "entity_id": "BACKUP_SYNC_URL", "data": {"value": "https://example.com"}, "timestamp": now},
                {"op_type": "create", "entity_type": "kv", "entity_id": "THEME", "data": {"value": "dark"}, "timestamp": now + 1},
            ],
        },
    )
    assert resp.status_code == 200
    # Only THEME should be applied (version 1), BACKUP_SYNC_URL skipped
    assert resp.json()["version"] == 1

    state_resp = client.get("/api/sync/state")
    entities = state_resp.json()["entities"]
    ids = [e["entity_id"] for e in entities]
    assert "THEME" in ids
    assert "BACKUP_SYNC_URL" not in ids


# ---------------------------------------------------------------------------
# Health Check
# ---------------------------------------------------------------------------


def test_health_check():
    resp = client.get("/api/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"


# ---------------------------------------------------------------------------
# Push to unregistered device → 404
# ---------------------------------------------------------------------------


def test_push_unregistered_device():
    resp = client.post(
        "/api/sync/push",
        json={
            "device_id": "unknown",
            "operations": [
                {"op_type": "create", "entity_type": "tasks", "entity_id": "t-1", "data": {}, "timestamp": time.time()}
            ],
        },
    )
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _register(device_id: str, name: str | None = None, platform: str = "test"):
    client.post(
        "/api/sync/register",
        json={"device_id": device_id, "device_name": name or device_id, "platform": platform},
    )
