from __future__ import annotations

import copy
import gzip
import json
import time

from .conftest import ACTIVITIES, DAY, DAY_SNAPSHOT_AT, READ, WRITE, activity, snapshot, ts


def put(client, body, **params):
    return client.put("/api/sync/backup", json=body, headers=WRITE, params=params)


def interval_ids(client, include_deleted=False):
    r = client.get("/api/entities/intervals", headers=READ, params={"include_deleted": include_deleted})
    return {int(rec["id"]) for rec in r.json()["records"]}


def test_first_upload_stores_every_collection(client):
    r = put(client, snapshot(DAY, at=DAY_SNAPSHOT_AT))
    assert r.status_code == 200
    body = r.json()
    assert body["changed"] is True and body["is_partial"] is False
    assert body["counts"]["intervals"] == 7 and body["counts"]["activities"] == 5
    assert body["deleted"] == 0 and body["updated"] == 0

    types = {t["entity_type"]: t["live"] for t in client.get("/api/entities", headers=READ).json()["types"]}
    assert types == {
        "activities": 5, "intervals": 7, "task_folders": 1, "tasks": 1,
        "note_folders": 1, "notes": 1, "kv": 1,
    }
    tasks = client.get("/api/entities/tasks", headers=READ).json()["records"]
    assert tasks == [{"id": "1765000000", "data": [1765000000, "Call the studio", 1], "is_deleted": False}]


def test_same_data_again_changes_nothing_but_moves_data_as_of(day_client):
    later = DAY_SNAPSHOT_AT + 600
    r = put(day_client, snapshot(DAY, at=later))
    assert r.status_code == 200
    assert r.json()["changed"] is False and r.json()["sync_id"] is None
    status = day_client.get("/api/sync/status", headers=READ).json()
    assert status["data_as_of"] == later
    assert status["last_change"]["sync_id"] == 1  # no new change set


def test_edits_and_deletes_reach_the_server(day_client):
    edited = copy.deepcopy(DAY)
    edited[2][2] = 4                      # 09:00 was Massage, the user re-labelled it Writing
    edited[2][3] = "actually writing"
    del edited[4]                         # the 14:00 interval was deleted in the app
    edited.append([17, ts("2026-12-11 07:00"), 5, None])
    r = put(day_client, snapshot(edited, at=DAY_SNAPSHOT_AT + 3600 * 2))
    assert (r.json()["created"], r.json()["updated"], r.json()["deleted"]) == (1, 1, 1)

    assert interval_ids(day_client) == {10, 11, 12, 13, 15, 16, 17}
    assert 14 in interval_ids(day_client, include_deleted=True)  # kept as deleted, not lost

    day = day_client.get("/api/summary", headers=READ, params={"from": "2026-12-10"}).json()
    by_name = {a["activity"]: a["seconds"] for a in day["activities"]}
    assert "Massage" not in by_name
    assert by_name["Writing"] == 3 * 3600          # only the re-labelled 09:00-12:00
    assert by_name["Other"] == (2 + 6 + 5.5) * 3600  # 12:00 now runs until 18:00


def test_a_deleted_record_can_come_back(day_client):
    without = [i for i in DAY if i[0] != 13]
    assert put(day_client, snapshot(without, at=DAY_SNAPSHOT_AT + 60)).json()["deleted"] == 1
    r = put(day_client, snapshot(DAY, at=DAY_SNAPSHOT_AT + 120))
    assert r.json()["created"] == 1
    assert 13 in interval_ids(day_client)


def test_partial_upload_leaves_older_intervals_alone(day_client):
    # The phone sends only its 3 latest intervals; interval 15 inside that window was deleted.
    window = [i for i in DAY if i[0] in (14, 16)] + [[17, ts("2026-12-11 07:00"), 5, None]]
    r = put(day_client, snapshot(window, at=DAY_SNAPSHOT_AT + 3600 * 2), intervals_limit=3)
    body = r.json()
    assert body["is_partial"] is True
    assert (body["created"], body["deleted"]) == (1, 1)
    assert interval_ids(day_client) == {10, 11, 12, 13, 14, 16, 17}
    # Partial uploads are not kept as restorable backups.
    assert day_client.get("/api/sync/status", headers=READ).json()["backups_kept"] == 1


def test_limit_larger_than_the_data_is_a_full_upload(day_client):
    without_first = DAY[1:]
    r = put(day_client, snapshot(without_first, at=DAY_SNAPSHOT_AT + 60), intervals_limit=1000)
    assert r.json()["is_partial"] is False
    assert r.json()["deleted"] == 1
    assert 10 not in interval_ids(day_client)


def test_other_collections_follow_the_phone(day_client):
    r = put(
        day_client,
        snapshot(
            DAY,
            at=DAY_SNAPSHOT_AT + 60,
            tasks=[[1765000000, "Call the studio tomorrow", 1], [1765000500, "New task", 1]],
            notes=[],
            activities=ACTIVITIES + [activity(6, "Reading")],
        ),
    )
    assert (r.json()["created"], r.json()["updated"], r.json()["deleted"]) == (2, 1, 1)
    types = {t["entity_type"]: (t["live"], t["deleted"]) for t in day_client.get("/api/entities", headers=READ).json()["types"]}
    assert types["tasks"] == (2, 0) and types["notes"] == (0, 1) and types["activities"] == (6, 0)


def test_a_collection_the_server_has_never_seen_is_stored_too(day_client):
    r = put(day_client, snapshot(DAY, at=DAY_SNAPSHOT_AT + 60, habits=[[1, "new in a future app version"]]))
    assert r.json()["created"] == 1
    assert day_client.get("/api/entities/habits", headers=READ).json()["records"][0]["data"][1].startswith("new")


def test_app_account_credentials_never_land_on_the_server(day_client):
    kv = day_client.get("/api/entities/kv", headers=READ).json()["records"]
    assert [rec["id"] for rec in kv] == ["DAY_START_OFFSET_SECONDS"]
    backup = day_client.get("/api/backup/latest", headers=READ).text
    assert "app-account-token" not in backup and "app-account-password" not in backup


def test_latest_backup_is_restorable_by_the_app(day_client):
    sent = snapshot(DAY, at=DAY_SNAPSHOT_AT)
    got = day_client.get("/api/backup/latest", headers=READ).json()
    sent["kv"] = [["DAY_START_OFFSET_SECONDS", "0"]]
    assert got == sent


def test_one_backup_per_day_is_kept(day_client):
    for minute in (1, 2, 3):
        extra = DAY + [[20 + minute, DAY_SNAPSHOT_AT + minute * 60, 5, None]]
        assert put(day_client, snapshot(extra, at=DAY_SNAPSHOT_AT + minute * 60 + 1)).status_code == 200
    assert day_client.get("/api/sync/status", headers=READ).json()["backups_kept"] == 1
    assert len(day_client.get("/api/backup/latest", headers=READ).json()["intervals"]) == 8


def test_gzip_upload(client):
    raw = gzip.compress(json.dumps(snapshot(DAY, at=DAY_SNAPSHOT_AT)).encode())
    r = client.put("/api/sync/backup", content=raw, headers={**WRITE, "Content-Encoding": "gzip"})
    assert r.status_code == 200 and r.json()["counts"]["intervals"] == 7


def test_status_reports_freshness_and_device(day_client):
    put(day_client, snapshot(DAY, at=DAY_SNAPSHOT_AT + 60), tz="Asia/Tbilisi")
    status = day_client.get("/api/sync/status", headers=READ).json()
    assert status["data_as_of"] == DAY_SNAPSHOT_AT + 60
    assert abs(status["last_received_at"] - time.time()) < 60
    assert status["tz"] == "Asia/Tbilisi"
    assert status["system"]["version"] == "2026.12.11"
    assert status["counts"]["intervals"] == 7


# --- uploads the server must refuse, leaving the data untouched ---


def assert_refused(client, response, status):
    assert response.status_code == status, response.text
    assert interval_ids(client) == {i[0] for i in DAY}
    assert client.get("/api/sync/status", headers=READ).json()["data_as_of"] == DAY_SNAPSHOT_AT


def test_empty_intervals_do_not_wipe_the_server(day_client):
    assert_refused(day_client, put(day_client, snapshot([], at=DAY_SNAPSHOT_AT + 60)), 422)


def test_missing_activities_are_refused(day_client):
    assert_refused(day_client, put(day_client, snapshot(DAY, at=DAY_SNAPSHOT_AT + 60, activities=[])), 422)


def test_backup_of_an_old_app_version_is_refused(day_client):
    old = snapshot(DAY, at=DAY_SNAPSHOT_AT + 60)
    old["goals"] = old.pop("activities")
    r = put(day_client, old)
    assert "old app version" in r.json()["detail"]
    assert_refused(day_client, r, 422)


def test_interval_in_the_old_column_order_is_refused(day_client):
    # Before the app's schema change an interval was [id, timer, note, goal_id].
    old_shape = [[ts("2026-12-10 09:00"), 2700, None, 3]]
    assert_refused(day_client, put(day_client, snapshot(old_shape, at=DAY_SNAPSHOT_AT + 60)), 422)


def test_older_snapshot_does_not_roll_the_data_back(day_client):
    assert_refused(day_client, put(day_client, snapshot(DAY[:3], at=DAY_SNAPSHOT_AT - 60)), 409)


def test_snapshot_from_the_future_is_refused(day_client):
    assert_refused(day_client, put(day_client, snapshot(DAY, at=int(time.time()) + 7 * 86400)), 422)


def test_garbage_is_refused(day_client):
    bad = day_client.put("/api/sync/backup", content=b"not json", headers=WRITE)
    assert_refused(day_client, bad, 400)
    assert_refused(day_client, put(day_client, [1, 2, 3]), 422)
    assert_refused(day_client, put(day_client, snapshot(DAY, at=DAY_SNAPSHOT_AT + 60, tasks=["oops"])), 422)
    bad_tz = put(day_client, snapshot(DAY, at=DAY_SNAPSHOT_AT + 60), tz="Mars/Olympus")
    assert_refused(day_client, bad_tz, 422)


def test_too_large_upload_is_refused(day_client, monkeypatch):
    monkeypatch.setenv("TIMETO_MAX_BODY_MB", "0")
    assert_refused(day_client, put(day_client, snapshot(DAY, at=DAY_SNAPSHOT_AT + 60)), 413)
