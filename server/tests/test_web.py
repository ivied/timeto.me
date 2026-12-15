from __future__ import annotations

import json
import time

import pytest

from app import notes

from .conftest import AGENT, DAY, DAY_SNAPSHOT_AT, READ, WEB, WEB_KEY, WRITE, snapshot, ts

H = 3600
MORNING = ts("2026-12-11 08:00")  # after the snapshot of the fixture day


def timeline(client, day="2026-12-11", **params):
    r = client.get("/api/timeline", params={"from": day, **params})
    assert r.status_code == 200, r.text
    return r.json()["intervals"]


def phone_state(last, failed=None):
    return ["SERVER_SYNC_STATE", json.dumps({"last": last, "failed": failed or {}})]


def phone_upload(client, intervals, at, last=None, failed=None):
    kv = [["DAY_START_OFFSET_SECONDS", "0"]]
    if last is not None:
        kv.append(phone_state(last, failed))
    r = client.put("/api/sync/backup", json=snapshot(intervals, at=at, kv=kv), headers=WRITE)
    assert r.status_code == 200, r.text
    return r.json()


def phone_fetch(client, after=0):
    r = client.get("/api/sync/commands", headers=WRITE, params={"after": after})
    assert r.status_code == 200, r.text
    return r.json()["commands"]


def commands(client):
    return client.get("/api/web/server").json()["commands"]


# --- access: no login form, but nothing without the personal link ---


def test_no_web_app_without_a_key(day_client):
    assert day_client.get("/").status_code == 404
    assert day_client.get("/open").status_code == 404
    assert day_client.get("/open.js").status_code == 404
    assert day_client.post("/api/web/session", json={"key": WEB_KEY}).status_code == 404


def test_personal_link_opens_the_app(client, monkeypatch):
    monkeypatch.setenv("TIMETO_WEB_KEY", WEB_KEY)
    assert client.get("/").status_code == 401
    assert "личную ссылку" in client.get("/").text
    for path in ("/static/app.js", "/api/web/server", "/api/web/tokens", "/api/summary"):
        assert client.get(path).status_code == 401, path
    # The page behind the link is public but empty; the key is traded for a session by its script.
    opener = client.get("/open")
    assert opener.status_code == 200 and "/open.js" in opener.text and WEB_KEY not in opener.text
    assert client.get("/open.js").status_code == 200
    for bad in ({"key": "wrong-key-wrong-key-wrong-key-wrong"}, {"key": None}, {}):
        assert client.post("/api/web/session", json=bad).status_code == 403
    assert client.get("/").status_code == 401

    r = client.post("/api/web/session", json={"key": WEB_KEY})
    assert r.status_code == 204
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie and WEB_KEY not in cookie

    page = client.get("/")
    assert page.status_code == 200 and "<title>TimeTo</title>" in page.text
    for name in ("app.js", "app.css", "icon.svg"):
        assert client.get(f"/static/{name}").status_code == 200
    assert client.get("/static/../config.py").status_code in (401, 404)
    assert client.get("/static/secret.txt").status_code == 404
    assert client.get("/api/summary").status_code == 200  # the browser reads without a token


def test_a_foreign_page_cannot_change_anything(web):
    # The browser attaches the cookie by itself, but never the app's own header.
    assert web.post("/api/web/intervals", json={"activity_id": 3}).status_code == 403
    assert web.delete("/api/web/intervals/12").status_code == 403
    assert web.patch("/api/web/intervals/12", json={"note": "x"}).status_code == 403
    assert commands(web) == []


def test_tokens_do_not_open_the_web_api(web):
    web.cookies.clear()
    for headers in (READ, WRITE):
        assert web.get("/api/web/server", headers=headers).status_code == 401
        assert web.post("/api/web/intervals", json={"activity_id": 3}, headers={**headers, **WEB}).status_code == 401


def test_agents_cannot_fetch_phone_commands(web):
    assert web.get("/api/sync/commands", headers=READ).status_code == 403
    web.cookies.clear()
    assert web.get("/api/sync/commands").status_code == 401


# --- logging time on the web ---


def test_starting_an_activity_on_the_web_shows_up_at_once(web):
    r = web.post("/api/web/intervals", json={"activity_id": 4, "note": "essay", "time": MORNING}, headers=WEB)
    assert r.status_code == 200 and r.json()["interval_id"] < 0
    rows = timeline(web)
    assert [(i["activity"], i["seconds"], i["is_pending"], i["is_running"]) for i in rows] == [
        ("Sleep", 8 * H, False, False),      # the phone's running interval now ends at 08:00
        ("Writing", 16 * H, True, True),
    ]
    assert rows[1]["note"] == "essay" and rows[1]["interval_id"] < 0
    # Agents see it too, with their own token.
    web.cookies.clear()
    day = web.get("/api/summary", headers=READ, params={"from": "2026-12-11"}).json()
    assert {a["activity"]: a["seconds"] for a in day["activities"]} == {"Writing": 16 * H, "Sleep": 8 * H}


def test_an_activity_started_this_second_is_already_running(web):
    web.post("/api/web/intervals", json={"activity_id": 3}, headers=WEB)
    for _ in range(3):  # whichever side of the second boundary the read lands on
        rows = web.get("/api/timeline", params={"live": 1}).json()["intervals"]
        assert (rows[-1]["activity"], rows[-1]["is_running"], rows[-1]["is_pending"]) == ("Massage", True, True)
        assert rows[-1]["seconds"] >= 0
    quiet = web.get("/api/timeline").json()["intervals"]
    assert (quiet[-1]["activity"], quiet[-1]["seconds"]) == ("Massage", 0)


def test_start_now_uses_the_server_clock(web):
    before = int(time.time())
    web.post("/api/web/intervals", json={"activity_id": 3}, headers=WEB)
    cmd = commands(web)[0]
    assert before <= cmd["time"] <= int(time.time()) and cmd["note"] is None


def test_the_phone_applies_the_change_and_confirms_it(web):
    web.post("/api/web/intervals", json={"activity_id": 4, "note": "essay", "time": MORNING}, headers=WEB)
    fetched = phone_fetch(web)
    assert [(c["op"], c["time"], c["activity_id"], c["note"]) for c in fetched] == [("create", MORNING, 4, "essay")]

    # The phone inserts the interval under its own id and uploads its state.
    result = phone_upload(web, DAY + [[17, MORNING, 4, "essay"]], at=MORNING + 60, last=fetched[0]["id"])
    assert result["created"] == 2  # the interval and the phone's own record of applied commands

    rows = timeline(web)
    assert [(i["interval_id"], i["activity"], i["is_pending"]) for i in rows] == [(16, "Sleep", False), (17, "Writing", False)]
    assert commands(web)[0]["status"] == "applied"
    assert phone_fetch(web) == []


def test_an_upload_that_did_not_apply_the_change_keeps_it_pending(web):
    web.post("/api/web/intervals", json={"activity_id": 4, "time": MORNING}, headers=WEB)
    phone_upload(web, DAY, at=MORNING + 60)             # an upload made before the phone fetched anything
    phone_upload(web, DAY, at=MORNING + 120, last=0)
    assert [(i["activity"], i["is_pending"]) for i in timeline(web)] == [("Sleep", False), ("Writing", True)]
    assert commands(web)[0]["status"] == "pending"
    assert len(phone_fetch(web)) == 1


def test_editing_a_phone_interval(web):
    # The phone's note carries the app's timer marker; the web edits only the text.
    phone_upload(web, DAY[:2] + [[12, DAY[2][1], 3, "client A #t2700"]] + DAY[3:], at=DAY_SNAPSHOT_AT + 60)
    assert timeline(web, "2026-12-10")[2]["note"] == "client A"

    r = web.patch("/api/web/intervals/12", json={"activity_id": 4, "note": "client B"}, headers=WEB)
    assert r.status_code == 200
    row = timeline(web, "2026-12-10")[2]
    assert (row["activity"], row["note"], row["is_pending"], row["interval_id"]) == ("Writing", "client B", True, 12)

    # A second edit before the phone fetched the first one is the same command.
    web.patch("/api/web/intervals/12", json={"time": ts("2026-12-10 09:30")}, headers=WEB)
    fetched = phone_fetch(web)
    assert [(c["op"], c["target_id"], c["time"], c["activity_id"], c["note"]) for c in fetched] == [
        ("update", 12, ts("2026-12-10 09:30"), 4, "client B #t2700")
    ]
    # After the phone fetched it, another edit is a new command, applied after the first.
    web.patch("/api/web/intervals/12", json={"note": None}, headers=WEB)
    later = phone_fetch(web, after=fetched[0]["id"])
    assert [(c["op"], c["note"]) for c in later] == [("update", "#t2700")]

    edited = DAY[:2] + [[12, ts("2026-12-10 09:30"), 4, "#t2700"]] + DAY[3:]
    phone_upload(web, edited, at=DAY_SNAPSHOT_AT + 120, last=later[0]["id"])
    row = timeline(web, "2026-12-10")[2]
    assert (row["start"][11:16], row["activity"], row["note"], row["is_pending"]) == ("09:30", "Writing", None, False)
    assert {c["status"] for c in commands(web)} == {"applied"}


def test_deleting_a_phone_interval(web):
    web.patch("/api/web/intervals/14", json={"note": "will be dropped"}, headers=WEB)
    assert web.delete("/api/web/intervals/14", headers=WEB).status_code == 200
    assert 14 not in [i["interval_id"] for i in timeline(web, "2026-12-10")]
    assert web.patch("/api/web/intervals/14", json={"note": "x"}, headers=WEB).status_code == 404

    fetched = phone_fetch(web)
    assert [(c["op"], c["target_id"]) for c in fetched] == [("delete", 14)]  # the unsent edit was dropped
    phone_upload(web, [i for i in DAY if i[0] != 14], at=DAY_SNAPSHOT_AT + 60, last=fetched[0]["id"])
    assert 14 not in [i["interval_id"] for i in timeline(web, "2026-12-10")]
    assert commands(web)[0]["status"] == "applied"


def test_a_web_only_interval_can_be_edited_and_cancelled_until_the_phone_takes_it(web):
    interval_id = web.post("/api/web/intervals", json={"activity_id": 4, "time": MORNING}, headers=WEB).json()["interval_id"]
    assert web.patch(f"/api/web/intervals/{interval_id}", json={"activity_id": 3, "note": "moved"}, headers=WEB).status_code == 200
    assert [(i["activity"], i["note"]) for i in timeline(web)][-1] == ("Massage", "moved")
    assert len(commands(web)) == 1

    assert web.delete(f"/api/web/intervals/{interval_id}", headers=WEB).status_code == 200
    assert [i["activity"] for i in timeline(web)] == ["Sleep"]
    assert phone_fetch(web) == []

    second = web.post("/api/web/intervals", json={"activity_id": 4, "time": MORNING}, headers=WEB).json()["interval_id"]
    phone_fetch(web)
    assert web.patch(f"/api/web/intervals/{second}", json={"note": "late"}, headers=WEB).status_code == 409
    assert web.delete(f"/api/web/intervals/{second}", headers=WEB).status_code == 409
    assert "после синхронизации" in web.delete(f"/api/web/intervals/{second}", headers=WEB).json()["detail"]


def test_a_change_the_phone_refused_is_rolled_back_and_reported(web):
    web.patch("/api/web/intervals/12", json={"activity_id": 4}, headers=WEB)
    cmd_id = phone_fetch(web)[0]["id"]
    phone_upload(web, DAY, at=DAY_SNAPSHOT_AT + 60, last=cmd_id, failed={str(cmd_id): "No activity"})

    row = timeline(web, "2026-12-10")[2]
    assert (row["activity"], row["is_pending"]) == ("Massage", False)  # back to what the phone has
    cmd = commands(web)[0]
    assert (cmd["status"], cmd["error"]) == ("failed", "No activity")

    assert web.delete(f"/api/web/commands/{cmd_id}", headers=WEB).status_code == 200
    assert commands(web) == []


def test_cancelling_a_change_from_the_server_page(web):
    web.patch("/api/web/intervals/12", json={"activity_id": 4}, headers=WEB)
    cmd_id = commands(web)[0]["id"]
    assert web.delete(f"/api/web/commands/{cmd_id}", headers=WEB).status_code == 200
    assert timeline(web, "2026-12-10")[2]["activity"] == "Massage"
    assert web.delete(f"/api/web/commands/{cmd_id}", headers=WEB).status_code == 409
    assert web.delete("/api/web/commands/999", headers=WEB).status_code == 404


@pytest.mark.parametrize(
    "body, status",
    [
        ({"activity_id": 99}, 422),                                   # no such activity
        ({}, 422),
        ({"activity_id": 3, "time": "yesterday"}, 422),
        ({"activity_id": 3, "time": int(time.time()) + 3600}, 422),   # in the future
        ({"activity_id": 3, "time": DAY[2][1]}, 409),                 # the app allows one interval per second
    ],
)
def test_bad_new_intervals_are_refused(web, body, status):
    assert web.post("/api/web/intervals", json=body, headers=WEB).status_code == status
    assert commands(web) == []


def test_bad_edits_are_refused(web):
    assert web.patch("/api/web/intervals/999", json={"note": "x"}, headers=WEB).status_code == 404
    assert web.patch("/api/web/intervals/12", json={}, headers=WEB).status_code == 422
    assert web.patch("/api/web/intervals/12", json={"activity_id": 99}, headers=WEB).status_code == 422
    assert web.patch("/api/web/intervals/12", json={"time": DAY[3][1]}, headers=WEB).status_code == 409
    assert web.delete("/api/web/intervals/999", headers=WEB).status_code == 404
    assert commands(web) == []


def test_the_only_interval_cannot_be_deleted(client, monkeypatch):
    monkeypatch.setenv("TIMETO_WEB_KEY", WEB_KEY)
    client.put("/api/sync/backup", json=snapshot(DAY[:1], at=DAY_SNAPSHOT_AT), headers=WRITE)
    client.post("/api/web/session", json={"key": WEB_KEY})
    assert client.delete("/api/web/intervals/10", headers=WEB).status_code == 409


def test_live_counts_the_running_interval_up_to_now(web):
    quiet = sum(i["seconds"] for i in timeline(web, "2026-12-11"))
    live = sum(i["seconds"] for i in timeline(web, "2026-12-11", live=1))
    assert quiet == 6 * H       # up to the phone's snapshot
    assert live == 24 * H       # the day is long over; Sleep is still "running"


# --- looking after the server ---


def test_server_page_data(web):
    info = web.get("/api/web/server").json()
    assert info["data_as_of"] == DAY_SNAPSHOT_AT
    assert info["db_bytes"] > 0 and info["has_read_token"] is True
    assert {c["entity_type"]: c["live"] for c in info["counts"]}["intervals"] == 7
    assert len(info["syncs"]) == 1 and info["syncs"][0]["created"] > 0
    assert len(info["backups"]) == 1

    tokens = web.get("/api/web/tokens").json()
    assert tokens == {
        "sync_token": WRITE["Authorization"][7:],
        "read_token": READ["Authorization"][7:],
        "agent_token": AGENT["Authorization"][7:],
    }

    backup = web.get(f"/api/web/backups/{info['backups'][0]['id']}")
    assert backup.status_code == 200
    assert backup.headers["content-disposition"].startswith('attachment; filename="timeto_2026_12_11_')
    assert len(backup.json()["intervals"]) == 7
    assert web.get("/api/web/backups/999").status_code == 404


# --- the app's markers inside notes ---


@pytest.mark.parametrize(
    "note, text",
    [
        (None, None),
        ("plain", "plain"),
        ("client A #t2700", "client A"),
        ("#t2700", None),
        ("write #c12 #s3 {{goal_4}} #important now", "write now"),
        ("#paused17_-30 rest ##pause_1765000000 #r1765000000_00123_1765000900 #e1765000000", "rest"),
        ("issue #42 and #tag stay", "issue #42 and #tag stay"),
    ],
)
def test_note_text(note, text):
    assert notes.text_of(note) == text


def test_note_markers_survive_an_edit():
    assert notes.with_text("client A #t2700 #c12", "client B") == "client B #t2700 #c12"
    assert notes.with_text("client A #t2700", None) == "#t2700"
    assert notes.with_text(None, "  new   note ") == "new note"
    assert notes.with_text(None, "") is None


def test_security_headers(web):
    for path in ("/", "/api/health", "/api/summary", "/open"):
        headers = web.get(path).headers
        assert headers["x-content-type-options"] == "nosniff", path
        assert headers["x-frame-options"] == "DENY"
        assert headers["referrer-policy"] == "no-referrer"
        assert "frame-ancestors 'none'" in headers["content-security-policy"]
    assert "strict-transport-security" not in web.get("/").headers  # plain http in tests


# --- the app on screen keeps a request open and gets web changes at once ---


def test_waiting_for_commands_returns_empty_after_the_wait(web):
    started = time.monotonic()
    r = web.get("/api/sync/commands", headers=WRITE, params={"after": 0, "wait": 1})
    assert r.json() == {"commands": []}
    assert 1 <= time.monotonic() - started < 3


def test_waiting_returns_at_once_when_a_change_is_already_there(web):
    web.post("/api/web/intervals", json={"activity_id": 4, "time": MORNING}, headers=WEB)
    started = time.monotonic()
    fetched = web.get("/api/sync/commands", headers=WRITE, params={"after": 0, "wait": 30}).json()["commands"]
    assert len(fetched) == 1 and time.monotonic() - started < 2
    # Everything up to this id is applied: the next wait is a real wait again.
    started = time.monotonic()
    again = web.get("/api/sync/commands", headers=WRITE, params={"after": fetched[0]["id"], "wait": 1}).json()
    assert again == {"commands": []} and time.monotonic() - started >= 1


def test_a_change_made_while_the_phone_waits_arrives_within_a_second(web):
    import threading

    def log_on_the_web():
        time.sleep(1)
        web.post("/api/web/intervals", json={"activity_id": 4, "time": MORNING}, headers=WEB)

    thread = threading.Thread(target=log_on_the_web)
    thread.start()
    started = time.monotonic()
    fetched = web.get("/api/sync/commands", headers=WRITE, params={"after": 0, "wait": 30}).json()["commands"]
    elapsed = time.monotonic() - started
    thread.join()
    assert [(c["op"], c["activity_id"]) for c in fetched] == [("create", 4)]
    assert 1 <= elapsed < 3


def test_wait_is_capped(web):
    assert web.get("/api/sync/commands", headers=WRITE, params={"wait": 600}).status_code == 422
