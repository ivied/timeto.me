from __future__ import annotations

import pytest

from .conftest import DAY, DAY_SNAPSHOT_AT, READ, WRITE, snapshot, ts

H = 3600


def get(client, path, **params):
    r = client.get(path, headers=READ, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_timeline_of_a_day(day_client):
    body = get(day_client, "/api/timeline", **{"from": "2026-12-10"})
    assert body["tz"] == "Europe/Berlin"
    assert body["data_as_of"] == "2026-12-11T06:00:00+01:00"
    rows = [(i["start"][11:16], i["end"][11:16], i["activity"], i["seconds"]) for i in body["intervals"]]
    assert rows == [
        ("00:00", "07:00", "Sleep", 7 * H),      # started the evening before, cut at midnight
        ("07:00", "09:00", "Other", 2 * H),
        ("09:00", "12:00", "Massage", 3 * H),
        ("12:00", "14:00", "Other", 2 * H),
        ("14:00", "18:00", "Writing", 4 * H),
        ("18:00", "23:30", "Other", 5.5 * H),
        ("23:30", "00:00", "Sleep", 0.5 * H),    # cut at midnight
    ]
    massage = body["intervals"][2]
    assert massage["activity_path"] == ["Work", "Massage"]
    assert massage["note"] == "client A"
    assert massage["start"] == "2026-12-10T09:00:00+01:00"
    assert massage["interval_id"] == 12
    assert sum(i["seconds"] for i in body["intervals"]) == 24 * H


def test_summary_of_a_day_accounts_for_all_24_hours(day_client):
    body = get(day_client, "/api/summary", **{"from": "2026-12-10"})
    assert body["total_seconds"] == 24 * H
    by_name = {a["activity"]: a for a in body["activities"]}
    assert by_name["Other"]["seconds"] == 9.5 * H
    assert by_name["Sleep"]["seconds"] == 7.5 * H
    assert by_name["Writing"]["seconds"] == 4 * H
    assert by_name["Massage"]["seconds"] == 3 * H
    assert by_name["Massage"]["hours"] == 3.0
    assert by_name["Massage"]["share"] == 0.125
    assert [a["activity"] for a in body["activities"]] == ["Other", "Sleep", "Writing", "Massage"]
    assert len(body["days"]) == 1 and body["days"][0]["total_seconds"] == 24 * H


def test_running_interval_is_counted_only_until_the_last_snapshot(day_client):
    # Snapshot was taken at 06:00 on the 11th; the server knows nothing after that.
    body = get(day_client, "/api/timeline", **{"from": "2026-12-11"})
    assert len(body["intervals"]) == 1
    last = body["intervals"][0]
    assert (last["activity"], last["seconds"], last["is_running"]) == ("Sleep", 6 * H, True)
    assert last["end"] == "2026-12-11T06:00:00+01:00"
    assert get(day_client, "/api/summary", **{"from": "2026-12-11"})["total_seconds"] == 6 * H


def test_week_summary_has_totals_and_days(day_client):
    body = get(day_client, "/api/summary", **{"from": "2026-12-07", "to": "2026-12-13"})
    assert [d["date"] for d in body["days"]] == [f"2026-12-{d:02d}" for d in range(7, 14)]
    totals = {d["date"]: d["total_seconds"] for d in body["days"]}
    assert totals["2026-12-08"] == 0             # nothing tracked yet
    assert totals["2026-12-09"] == 1 * H         # 23:00-24:00
    assert totals["2026-12-10"] == 24 * H
    assert totals["2026-12-11"] == 6 * H         # until the snapshot
    assert totals["2026-12-12"] == 0             # after the snapshot: unknown, not "Sleep"
    assert body["total_seconds"] == 31 * H
    by_name = {a["activity"]: a["seconds"] for a in body["activities"]}
    assert by_name["Sleep"] == (1 + 7.5 + 6) * H


def test_day_boundaries_follow_the_requested_time_zone(day_client):
    # 09:00 in Berlin is 12:00 in Tbilisi.
    body = get(day_client, "/api/timeline", **{"from": "2026-12-10", "tz": "Asia/Tbilisi"})
    massage = next(i for i in body["intervals"] if i["activity"] == "Massage")
    assert massage["start"] == "2026-12-10T12:00:00+04:00"
    # Tracking began at 23:00 Berlin on the 9th, which is 02:00 on the 10th in Tbilisi.
    assert body["intervals"][0]["start"] == "2026-12-10T02:00:00+04:00"
    assert body["intervals"][-1]["end"] == "2026-12-11T00:00:00+04:00"


def test_time_zone_reported_by_the_phone_becomes_the_default(day_client):
    r = day_client.put(
        "/api/sync/backup", json=snapshot(DAY, at=DAY_SNAPSHOT_AT + 60), headers=WRITE, params={"tz": "Asia/Tbilisi"}
    )
    assert r.status_code == 200
    assert get(day_client, "/api/timeline", **{"from": "2026-12-10"})["tz"] == "Asia/Tbilisi"


def test_the_apps_day_start_setting_moves_the_day(client):
    # In the app the day starts at 04:00, so sleeping until 07:00 belongs to the previous day until 04:00.
    kv = [["DAY_START_OFFSET_SECONDS", str(4 * H)]]
    client.put("/api/sync/backup", json=snapshot(DAY, at=DAY_SNAPSHOT_AT, kv=kv), headers=WRITE)
    body = get(client, "/api/timeline", **{"from": "2026-12-10"})
    assert body["day_start_offset_seconds"] == 4 * H
    assert body["intervals"][0]["start"] == "2026-12-10T04:00:00+01:00"
    assert body["intervals"][-1]["end"] == "2026-12-11T04:00:00+01:00"
    assert sum(i["seconds"] for i in body["intervals"]) == 24 * H


def test_day_with_a_clock_change_is_23_hours(client):
    # Europe/Berlin springs forward on 2026-03-29.
    intervals = [[1, ts("2026-03-28 12:00"), 5, None], [2, ts("2026-03-30 12:00"), 5, None]]
    client.put("/api/sync/backup", json=snapshot(intervals, at=ts("2026-03-30 13:00")), headers=WRITE)
    assert get(client, "/api/summary", **{"from": "2026-03-29"})["total_seconds"] == 23 * H


def test_activity_that_no_longer_exists_keeps_its_name(day_client):
    from .conftest import ACTIVITIES

    without_massage = [a for a in ACTIVITIES if a[3] != "Massage"]
    day_client.put(
        "/api/sync/backup", json=snapshot(DAY, at=DAY_SNAPSHOT_AT + 60, activities=without_massage), headers=WRITE
    )
    body = get(day_client, "/api/timeline", **{"from": "2026-12-10"})
    assert body["intervals"][2]["activity"] == "Massage"
    listed = {a["name"]: a["is_deleted"] for a in get(day_client, "/api/activities")["activities"]}
    assert listed["Massage"] is True and listed["Work"] is False


def test_empty_server_answers_with_empty_data(client):
    body = get(client, "/api/summary", **{"from": "2026-12-10"})
    assert body["total_seconds"] == 0 and body["data_as_of"] is None
    assert get(client, "/api/timeline")["intervals"] == []


@pytest.mark.parametrize(
    "params",
    [
        {"from": "10.12.2026"},
        {"from": "2026-12-10", "to": "2026-12-01"},
        {"from": "2020-01-01", "to": "2026-12-10"},
        {"from": "2026-12-10", "tz": "Mars/Olympus"},
    ],
)
def test_bad_queries_are_rejected(day_client, params):
    for path in ("/api/timeline", "/api/summary"):
        assert day_client.get(path, headers=READ, params=params).status_code == 422
