from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from .conftest import DAY, DAY_SNAPSHOT_AT, READ, WRITE, snapshot

PROTECTED_GET = [
    "/api/sync/status",
    "/api/timeline",
    "/api/summary",
    "/api/activities",
    "/api/entities",
    "/api/entities/intervals",
    "/api/backup/latest",
]


@pytest.mark.parametrize("path", PROTECTED_GET)
def test_reading_needs_a_token(day_client, path):
    assert day_client.get(path).status_code == 401
    assert day_client.get(path, headers={"Authorization": "Bearer wrong-token"}).status_code == 403
    assert day_client.get(path, headers={"Authorization": "Basic abc"}).status_code == 401
    assert day_client.get(path, headers=READ).status_code == 200
    assert day_client.get(path, headers=WRITE).status_code == 200


def test_upload_needs_the_sync_token(client):
    body = snapshot(DAY, at=DAY_SNAPSHOT_AT)
    assert client.put("/api/sync/backup", json=body).status_code == 401
    assert client.put("/api/sync/backup", json=body, headers={"Authorization": "Bearer wrong"}).status_code == 403
    # The agents' token reads but must not be able to overwrite the data.
    assert client.put("/api/sync/backup", json=body, headers=READ).status_code == 403
    assert client.get("/api/sync/status", headers=READ).json()["data_as_of"] is None
    assert client.put("/api/sync/backup", json=body, headers=WRITE).status_code == 200


def test_health_is_open_and_says_nothing(day_client):
    r = day_client.get("/api/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/"])
def test_nothing_else_is_served(client, path):
    assert client.get(path).status_code == 404


@pytest.mark.parametrize("token", [None, "short"])
def test_server_does_not_start_without_a_real_token(tmp_path, monkeypatch, token):
    monkeypatch.setenv("TIMETO_DB_PATH", str(tmp_path / "timeto.db"))
    if token is None:
        monkeypatch.delenv("TIMETO_SYNC_TOKEN", raising=False)
    else:
        monkeypatch.setenv("TIMETO_SYNC_TOKEN", token)
    from app.config import ConfigError
    from app.main import app

    with pytest.raises(ConfigError):
        with TestClient(app):
            pass
