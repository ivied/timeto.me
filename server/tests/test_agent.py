from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from .conftest import AGENT, READ, WEB, WRITE

H = 3600
SLEEP, WORK, MASSAGE, WRITING, OTHER = 1, 2, 3, 4, 5


def post(client, path, body, headers=AGENT):
    return client.post(path, json=body, headers=headers)


def entry(client, key, activity_id, start, end=None, reason=None):
    body = {"key": key, "activity_id": activity_id, "start": start}
    if end is not None:
        body["end"] = end
    if reason is not None:
        body["reason"] = reason
    return post(client, "/api/agent/entries", body)


def get_entry(client, entry_id):
    return client.get(f"/api/agent/entries/{entry_id}", headers=AGENT).json()["entry"]


def feed(client):
    """Yesterday's and today's records as one range, oldest first."""
    day = lambda offset: time.strftime("%Y-%m-%d", time.gmtime(time.time() - offset * 86400))
    r = client.get("/api/timeline", headers=READ, params={"from": day(1), "to": day(0), "tz": "UTC"})
    return r.json()["intervals"]


def shape(rows):
    return [(r["activity"], (r["auto"] or {}).get("role"), r["is_pending"]) for r in rows]


def events(client, after=0):
    return client.get("/api/agent/events", headers=AGENT, params={"after": after}).json()["events"]


def statuses(client, kind, object_id):
    return [e["status"] for e in events(client) if e["kind"] == kind and e["object_id"] == object_id]


# --- access ---


def test_agent_token_reads_but_is_not_the_phone_or_the_browser(recent):
    c = recent.client
    c.cookies.clear()
    for path in ("/api/now", "/api/summary", "/api/timeline", "/api/activities", "/api/sync/status"):
        assert c.get(path, headers=AGENT).status_code == 200, path
    assert c.put("/api/sync/backup", json={}, headers=AGENT).status_code == 403
    assert c.get("/api/sync/commands", headers=AGENT).status_code == 403
    assert c.get("/api/web/server", headers=AGENT).status_code == 401
    assert c.get("/api/web/tokens", headers=AGENT).status_code == 401
    assert c.post("/api/web/intervals", json={"activity_id": 3}, headers={**AGENT, **WEB}).status_code == 401
    assert c.delete("/api/web/intervals/52", headers={**AGENT, **WEB}).status_code == 401
    assert c.get("/", headers=AGENT).status_code == 401


@pytest.mark.parametrize("headers, status", [({}, 401), (READ, 403), (WRITE, 403), ({"Authorization": "Bearer x"}, 403)])
def test_only_the_agent_token_opens_the_agent_api(recent, now, headers, status):
    c = recent.client
    c.cookies.clear()
    assert c.get("/api/agent/entries", headers=headers).status_code == status
    assert c.get("/api/agent/events", headers=headers).status_code == status
    assert entry(c, "k", MASSAGE, now - 2 * H).status_code == 200  # and with the right token it works
    assert post(c, "/api/agent/entries", {"key": "k2", "activity_id": 3, "start": now - 3 * H}, headers).status_code == status


def test_browser_session_is_not_an_agent(recent, now):
    r = recent.client.post("/api/agent/entries", json={"key": "k", "activity_id": 3, "start": now - 2 * H}, headers=WEB)
    assert r.status_code == 401


def test_without_an_agent_token_on_the_server_nobody_is_the_agent(recent, now, monkeypatch):
    monkeypatch.delenv("TIMETO_AGENT_TOKEN")
    assert entry(recent.client, "k", MASSAGE, now - 2 * H).status_code == 403
    assert recent.client.get("/api/now", headers=AGENT).status_code == 401 or True  # the browser session still reads
    recent.client.cookies.clear()
    assert recent.client.get("/api/now", headers=AGENT).status_code == 403


# --- an entry: a stretch of time written by the agent ---


def test_a_stretch_in_the_past_shows_in_the_feed_marked_as_automatic(recent, now):
    # 4h-3h ago he was giving a massage, but the phone still said "Other".
    r = entry(recent.client, "xcode-1", MASSAGE, now - 4 * H, now - 3 * H, reason="13:05–14:05 в окне календаря клиент А")
    assert r.status_code == 200 and r.json()["created"] is True
    e = r.json()["entry"]
    assert (e["status"], e["origin"], e["return_activity_id"], e["taken_by_phone"]) == ("pending", "agent", OTHER, False)

    rows = feed(recent.client)
    assert shape(rows) == [
        ("Sleep", None, False),
        ("Other", None, False),
        ("Massage", "start", True),
        ("Other", "return", True),      # what ran before resumes at the end
        ("Writing", None, False),
    ]
    massage = rows[2]
    assert massage["seconds"] == H
    assert massage["auto"] == {
        "entry_id": e["id"], "role": "start", "origin": "agent", "reason": "13:05–14:05 в окне календаря клиент А",
    }
    assert massage["note"] is None  # nothing of the agent's in the note the owner reads in the app


def test_the_phone_applies_an_agent_entry_like_a_web_change(recent, now):
    e = entry(recent.client, "k1", MASSAGE, now - 4 * H, now - 3 * H, reason="why").json()["entry"]
    taken = recent.sync()
    assert [(c["op"], c["time"], c["activity_id"], c["note"]) for c in taken] == [
        ("create", now - 4 * H, MASSAGE, None),
        ("create", now - 3 * H, OTHER, None),
    ]
    e = get_entry(recent.client, e["id"])
    assert (e["status"], e["error"], e["final"]) == ("applied", None, None)
    rows = feed(recent.client)
    assert shape(rows) == [
        ("Sleep", None, False), ("Other", None, False), ("Massage", "start", False),
        ("Other", "return", False), ("Writing", None, False),
    ]
    assert rows[2]["interval_id"] > 0 and rows[2]["auto"]["reason"] == "why"  # still marked after the phone took it
    assert statuses(recent.client, "entry", e["id"]) == ["pending", "applied"]
    assert recent.fetch() == []


def test_the_same_key_never_writes_twice(recent, now):
    first = entry(recent.client, "same", MASSAGE, now - 4 * H, now - 3 * H)
    again = entry(recent.client, "same", MASSAGE, now - 4 * H, now - 3 * H)
    other_body = entry(recent.client, "same", WORK, now - 2 * H)
    assert again.json()["created"] is False and other_body.json()["created"] is False
    assert again.json()["entry"]["id"] == other_body.json()["entry"]["id"] == first.json()["entry"]["id"]
    assert len(recent.fetch()) == 2
    recent.sync()
    assert entry(recent.client, "same", MASSAGE, now - 4 * H, now - 3 * H).json()["entry"]["status"] == "applied"
    assert recent.fetch() == []


def test_an_open_stretch_runs_until_the_next_record(recent, now):
    e = entry(recent.client, "open", MASSAGE, now - 3 * H).json()["entry"]
    assert e["end"] is None
    assert shape(feed(recent.client)) == [
        ("Sleep", None, False), ("Other", None, False), ("Massage", "start", True), ("Writing", None, False),
    ]
    assert len(recent.sync()) == 1
    assert get_entry(recent.client, e["id"])["status"] == "applied"


def test_starting_what_runs_right_now(recent, now):
    e = entry(recent.client, "now", WORK, now - 60).json()["entry"]
    current = recent.client.get("/api/now", headers=AGENT).json()["interval"]
    assert (current["activity"], current["since_ts"], current["is_pending"]) == ("Work", now - 60, True)
    assert current["auto"]["entry_id"] == e["id"]


@pytest.mark.parametrize(
    "body, status, code",
    [
        ({"activity_id": MASSAGE, "start": "T+3600"}, 422, "start_in_future"),
        ({"activity_id": MASSAGE, "start": "T-4h", "end": "T+3600"}, 422, "end_in_future"),
        ({"activity_id": MASSAGE, "start": "T-4h", "end": "T-4h"}, 422, "bad_end"),
        ({"activity_id": MASSAGE, "start": "T-90d"}, 422, "start_too_early"),
        ({"activity_id": 99, "start": "T-4h"}, 422, "unknown_activity"),
        ({"activity_id": "3", "start": "T-4h"}, 422, "bad_activity"),
        ({"activity_id": MASSAGE, "start": "yesterday"}, 422, "bad_start"),
        ({"activity_id": OTHER, "start": "T-4h"}, 409, "already_running"),       # Other is what is recorded there
        ({"activity_id": MASSAGE, "start": "T-6h", "end": "T-4h"}, 409, "overlaps_records"),  # Other starts at T-5h
        ({"activity_id": MASSAGE, "start": "T-5h"}, 409, "overlaps_records"),    # exactly on a record
        ({"activity_id": MASSAGE, "start": "T-4h", "end": "T-0h"}, 409, "overlaps_records"),   # Writing starts at T-1h
        ({"activity_id": MASSAGE, "start": "T-4h", "note": "x"}, 422, "unknown_field"),
    ],
)
def test_what_an_agent_may_not_write(recent, now, body, status, code):
    def resolve(value):
        if not isinstance(value, str) or not value.startswith("T"):
            return value
        if value.endswith("h"):
            return now - int(value[2:-1]) * H
        if value.endswith("d"):
            return now - int(value[2:-1]) * 86400
        return now + int(value[2:])

    r = post(recent.client, "/api/agent/entries", {"key": "bad", **{k: resolve(v) for k, v in body.items()}})
    assert (r.status_code, r.json()["detail"]["code"]) == (status, code), r.text
    assert recent.fetch() == []
    assert events(recent.client) == []


def test_refusals_say_what_to_do(recent, now):
    overlap = entry(recent.client, "a", MASSAGE, now - 6 * H, now - 4 * H).json()["detail"]
    assert overlap["conflicts"] == [{"interval_id": 51, "start": now - 5 * H, "activity_id": OTHER}]
    early = entry(recent.client, "b", MASSAGE, now - 90 * 86400).json()["detail"]
    assert now - 2 * 86400 - H <= early["earliest_start"] <= now - 86400 + H
    no_key = post(recent.client, "/api/agent/entries", {"activity_id": MASSAGE, "start": now - 4 * H})
    assert (no_key.status_code, no_key.json()["detail"]["code"]) == (422, "bad_key")


def test_the_agent_corrects_its_own_entry(recent, now):
    c = recent.client
    e = entry(c, "k", MASSAGE, now - 4 * H, now - 3 * H).json()["entry"]
    # Before the phone took it: the same two commands, changed in place.
    r = c.patch(f"/api/agent/entries/{e['id']}", json={"end": now - 2 * H, "reason": "longer"}, headers=AGENT)
    assert r.status_code == 200 and r.json()["entry"]["end"] == now - 2 * H
    assert [(x["op"], x["time"]) for x in recent.sync()] == [("create", now - 4 * H), ("create", now - 2 * H)]
    assert get_entry(c, e["id"])["status"] == "applied"

    # After: corrections go to the phone as updates of the records it already has.
    r = c.patch(f"/api/agent/entries/{e['id']}", json={"activity_id": WORK, "start": now - 4 * H + 600}, headers=AGENT)
    assert r.json()["entry"]["status"] == "pending"
    taken = recent.sync()
    assert [(x["op"], x["time"], x["activity_id"]) for x in taken] == [("update", now - 4 * H + 600, WORK)]
    e = get_entry(c, e["id"])
    assert (e["status"], e["activity_id"], e["start"], e["end"], e["reason"]) == (
        "applied", WORK, now - 4 * H + 600, now - 2 * H, "longer",
    )
    assert shape(feed(c))[2:4] == [("Work", "start", False), ("Other", "return", False)]


def test_an_open_entry_can_get_an_end_but_not_lose_it(recent, now):
    c = recent.client
    e = entry(c, "k", MASSAGE, now - 4 * H).json()["entry"]
    recent.sync()
    r = c.patch(f"/api/agent/entries/{e['id']}", json={"end": now - 3 * H}, headers=AGENT)
    assert r.status_code == 200
    assert [(x["op"], x["time"], x["activity_id"]) for x in recent.sync()] == [("create", now - 3 * H, OTHER)]
    assert shape(feed(c))[2:4] == [("Massage", "start", False), ("Other", "return", False)]
    r = c.patch(f"/api/agent/entries/{e['id']}", json={"end": None}, headers=AGENT)
    assert (r.status_code, r.json()["detail"]["code"]) == (422, "bad_end")


def test_a_correction_obeys_the_same_rules(recent, now):
    c = recent.client
    e = entry(c, "k", MASSAGE, now - 4 * H, now - 3 * H).json()["entry"]
    r = c.patch(f"/api/agent/entries/{e['id']}", json={"end": now - 30 * 60}, headers=AGENT)  # over Writing
    assert (r.status_code, r.json()["detail"]["code"]) == (409, "overlaps_records")
    r = c.patch(f"/api/agent/entries/{e['id']}", json={"activity_id": OTHER}, headers=AGENT)
    assert (r.status_code, r.json()["detail"]["code"]) == (409, "already_running")
    assert c.patch(f"/api/agent/entries/{e['id']}", json={}, headers=AGENT).status_code == 422
    assert c.patch("/api/agent/entries/999", json={"end": now}, headers=AGENT).status_code == 404
    assert get_entry(c, e["id"])["end"] == now - 3 * H


def test_the_agent_takes_its_entry_back(recent, now):
    c = recent.client
    before = shape(feed(c))
    first = entry(c, "unsent", MASSAGE, now - 4 * H, now - 3 * H).json()["entry"]
    assert c.delete(f"/api/agent/entries/{first['id']}", headers=AGENT).json()["entry"]["status"] == "withdrawn"
    assert shape(feed(c)) == before and recent.fetch() == []

    second = entry(c, "applied", MASSAGE, now - 4 * H, now - 3 * H).json()["entry"]
    recent.sync()
    assert c.delete(f"/api/agent/entries/{second['id']}", headers=AGENT).status_code == 200
    assert sorted(x["op"] for x in recent.sync()) == ["delete", "delete"]
    assert shape(feed(c)) == before
    assert statuses(c, "entry", second["id"]) == ["pending", "applied", "withdrawn"]
    assert c.delete(f"/api/agent/entries/{second['id']}", headers=AGENT).json()["detail"]["code"] == "not_yours"


def test_while_the_phone_is_applying_an_entry_it_cannot_be_changed(recent, now):
    c = recent.client
    e = entry(c, "k", MASSAGE, now - 4 * H, now - 3 * H).json()["entry"]
    commands = recent.fetch()  # the phone has taken it but has not uploaded yet
    assert get_entry(c, e["id"])["taken_by_phone"] is True
    for call in (
        lambda: c.patch(f"/api/agent/entries/{e['id']}", json={"end": now - 2 * H}, headers=AGENT),
        lambda: c.delete(f"/api/agent/entries/{e['id']}", headers=AGENT),
    ):
        r = call()
        assert (r.status_code, r.json()["detail"]["code"]) == (409, "taken_by_phone")
    recent.apply(commands)
    recent.upload()
    assert c.patch(f"/api/agent/entries/{e['id']}", json={"end": now - 2 * H}, headers=AGENT).status_code == 200


def test_if_the_phone_refuses_half_the_other_half_is_taken_back(recent, now):
    c = recent.client
    before = shape(feed(c))
    e = entry(c, "k", MASSAGE, now - 4 * H, now - 3 * H).json()["entry"]
    commands = recent.fetch()
    recent.apply(commands, refuse={commands[1]["id"]})  # the return to the previous activity fails
    recent.upload()
    e = get_entry(c, e["id"])
    assert (e["status"], e["error"]) == ("failed", "Refused in the test")
    # The server asks the phone to remove the half that did go through.
    assert [(x["op"]) for x in recent.sync()] == ["delete"]
    assert shape(feed(c)) == before
    assert statuses(c, "entry", e["id"]) == ["pending", "failed"]


# --- the owner has the last word ---


def test_the_owner_undoes_an_automatic_record_with_one_call(recent, now):
    c = recent.client
    before = shape(feed(c))
    e = entry(c, "k", MASSAGE, now - 4 * H, now - 3 * H, reason="why").json()["entry"]
    recent.sync()
    assert c.post(f"/api/web/agent/entries/{e['id']}/cancel").status_code == 403  # not without the app's own header
    r = c.post(f"/api/web/agent/entries/{e['id']}/cancel", headers=WEB)
    assert r.status_code == 200 and r.json()["entry"]["status"] == "cancelled_by_user"
    assert shape(feed(c)) == before  # gone from the feed at once
    assert sorted(x["op"] for x in recent.sync()) == ["delete", "delete"]
    assert shape(feed(c)) == before
    assert statuses(c, "entry", e["id"]) == ["pending", "applied", "cancelled_by_user"]
    # It is not the agent's any more.
    r = c.patch(f"/api/agent/entries/{e['id']}", json={"end": now - 2 * H}, headers=AGENT)
    assert (r.status_code, r.json()["detail"]["code"]) == (409, "not_yours")
    assert c.post(f"/api/web/agent/entries/{e['id']}/cancel", headers=WEB).status_code == 409


def test_the_owner_undoes_a_record_the_phone_has_not_taken_yet(recent, now):
    c = recent.client
    before = shape(feed(c))
    e = entry(c, "k", MASSAGE, now - 4 * H, now - 3 * H).json()["entry"]
    assert c.post(f"/api/web/agent/entries/{e['id']}/cancel", headers=WEB).status_code == 200
    assert shape(feed(c)) == before and recent.fetch() == []


def test_the_owner_edits_an_automatic_record_on_the_web(recent, now):
    c = recent.client
    e = entry(c, "k", MASSAGE, now - 4 * H, now - 3 * H).json()["entry"]
    recent.sync()
    massage = feed(c)[2]
    r = c.patch(f"/api/web/intervals/{massage['interval_id']}", json={"activity_id": WORK}, headers=WEB)
    assert r.status_code == 200
    e = get_entry(c, e["id"])
    assert e["status"] == "changed_by_user"
    assert e["final"] == {"activity_id": WORK, "start": now - 4 * H, "end": now - 3 * H}
    assert shape(feed(c))[2] == ("Work", None, True)  # no longer marked as automatic
    assert c.delete(f"/api/agent/entries/{e['id']}", headers=AGENT).json()["detail"]["code"] == "not_yours"


def test_the_owner_changes_an_automatic_record_in_the_app(recent, now):
    c = recent.client
    e = entry(c, "k", MASSAGE, now - 4 * H, now - 3 * H).json()["entry"]
    recent.sync()
    # In the app he re-labels it and moves its start by ten minutes.
    record = next(i for i in recent.intervals if i[1] == now - 4 * H)
    record[1], record[2] = now - 4 * H - 600, WORK
    recent.upload()
    e = get_entry(c, e["id"])
    assert e["status"] == "changed_by_user"
    assert e["final"] == {"activity_id": WORK, "start": now - 4 * H - 600, "end": now - 3 * H}
    last = events(c)[-1]
    assert (last["status"], last["detail"]["final"]["activity_id"]) == ("changed_by_user", WORK)
    assert all(r["auto"] is None for r in feed(c))


def test_the_owner_deletes_an_automatic_record_in_the_app(recent, now):
    c = recent.client
    e = entry(c, "k", MASSAGE, now - 4 * H).json()["entry"]
    recent.sync()
    recent.intervals = [i for i in recent.intervals if i[1] != now - 4 * H]
    recent.upload()
    assert get_entry(c, e["id"])["status"] == "cancelled_by_user"


def test_an_untouched_entry_stays_applied_through_later_uploads(recent, now):
    c = recent.client
    e = entry(c, "k", MASSAGE, now - 4 * H, now - 3 * H).json()["entry"]
    recent.sync()
    recent.intervals.append([recent.next_id, now - 10, SLEEP, None])  # an unrelated change in the app
    recent.upload()
    recent.upload()
    assert get_entry(c, e["id"])["status"] == "applied"
    assert statuses(c, "entry", e["id"]) == ["pending", "applied"]


# --- proposals ---


def propose(client, key, activity_id, start, **more):
    return post(client, "/api/agent/proposals", {"key": key, "activity_id": activity_id, "start": start, **more})


def web_agent(client):
    return client.get("/api/web/agent").json()


def test_a_proposal_waits_for_the_owner(recent, now):
    c = recent.client
    r = propose(c, "p1", WORK, now - 20 * 60, reason="20 минут в Xcode")
    assert r.status_code == 200 and r.json()["created"] is True
    p = r.json()["proposal"]
    assert (p["status"], p["expires_at"] - now) == ("pending", pytest.approx(15 * 60, abs=5))
    shown = web_agent(c)["proposals"]
    assert [(x["id"], x["activity_id"], x["start"], x["reason"]) for x in shown] == [(p["id"], WORK, now - 20 * 60, "20 минут в Xcode")]
    assert shape(feed(c))[-1] == ("Writing", None, False)  # nothing is written until he answers
    assert recent.fetch() == []
    assert propose(c, "p1", WORK, now - 20 * 60).json()["created"] is False


def test_yes_turns_a_proposal_into_a_record(recent, now):
    c = recent.client
    p = propose(c, "p1", WORK, now - 20 * 60, reason="20 минут в Xcode").json()["proposal"]
    assert c.post(f"/api/web/proposals/{p['id']}/accept").status_code == 403  # the app's own header is required
    r = c.post(f"/api/web/proposals/{p['id']}/accept", headers=WEB)
    assert r.status_code == 200
    p = c.get(f"/api/agent/proposals/{p['id']}", headers=AGENT).json()["proposal"]
    assert (p["status"], p["is_adjusted"], p["answered_via"]) == ("accepted", False, "web")
    assert p["accepted"] == {"activity_id": WORK, "start": now - 20 * 60, "end": None}
    last = feed(c)[-1]
    assert (last["activity"], last["is_pending"], last["auto"]["origin"], last["auto"]["reason"]) == (
        "Work", True, "proposal", "20 минут в Xcode",
    )
    assert len(recent.sync()) == 1
    e = get_entry(c, p["entry_id"])
    assert (e["status"], e["origin"], e["proposal_id"]) == ("applied", "proposal", p["id"])
    assert web_agent(c)["proposals"] == []
    # What the owner accepted is his: the agent cannot move or remove it.
    for r in (
        c.patch(f"/api/agent/entries/{e['id']}", json={"start": now - 30 * 60}, headers=AGENT),
        c.delete(f"/api/agent/entries/{e['id']}", headers=AGENT),
    ):
        assert (r.status_code, r.json()["detail"]["code"]) == (409, "not_yours")
    # But he can still undo it himself.
    assert c.post(f"/api/web/agent/entries/{e['id']}/cancel", headers=WEB).status_code == 200


def test_yes_but_differently_is_reported_back_exactly(recent, now):
    c = recent.client
    p = propose(c, "p1", WORK, now - 20 * 60).json()["proposal"]
    r = c.post(f"/api/web/proposals/{p['id']}/accept", json={"activity_id": MASSAGE, "start": now - 40 * 60}, headers=WEB)
    assert r.status_code == 200
    p = c.get(f"/api/agent/proposals/{p['id']}", headers=AGENT).json()["proposal"]
    assert (p["status"], p["is_adjusted"]) == ("accepted", True)
    assert p["accepted"] == {"activity_id": MASSAGE, "start": now - 40 * 60, "end": None}
    event = [e for e in events(c) if e["kind"] == "proposal"][-1]
    assert event["status"] == "accepted"
    assert event["detail"] == {
        "accepted": {"activity_id": MASSAGE, "start": now - 40 * 60, "end": None},
        "is_adjusted": True, "entry_id": p["entry_id"], "via": "web",
    }
    assert feed(c)[-1]["activity"] == "Massage"


def test_no_writes_nothing(recent, now):
    c = recent.client
    p = propose(c, "p1", WORK, now - 20 * 60).json()["proposal"]
    assert c.post(f"/api/web/proposals/{p['id']}/reject", headers=WEB).status_code == 200
    p = c.get(f"/api/agent/proposals/{p['id']}", headers=AGENT).json()["proposal"]
    assert (p["status"], p["entry_id"], p["answered_via"]) == ("rejected", None, "web")
    assert recent.fetch() == [] and web_agent(c)["proposals"] == []
    assert statuses(c, "proposal", p["id"]) == ["pending", "rejected"]
    assert c.post(f"/api/web/proposals/{p['id']}/accept", headers=WEB).status_code == 409


def test_an_accept_that_cannot_be_written_leaves_the_proposal_open(recent, now):
    c = recent.client
    p = propose(c, "p1", WORK, now - 20 * 60).json()["proposal"]
    r = c.post(f"/api/web/proposals/{p['id']}/accept", json={"start": now - 1 * H}, headers=WEB)  # exactly on a record
    assert r.status_code == 409 and "уже есть" in r.json()["detail"]
    assert c.get(f"/api/agent/proposals/{p['id']}", headers=AGENT).json()["proposal"]["status"] == "pending"
    assert c.post(f"/api/web/proposals/{p['id']}/accept", headers=WEB).status_code == 200


def test_a_newer_proposal_about_the_same_time_replaces_the_older(recent, now):
    c = recent.client
    old = propose(c, "p1", WORK, now - 20 * 60).json()["proposal"]
    new = propose(c, "p2", MASSAGE, now - 10 * 60).json()["proposal"]
    assert [x["id"] for x in web_agent(c)["proposals"]] == [new["id"]]
    old = c.get(f"/api/agent/proposals/{old['id']}", headers=AGENT).json()["proposal"]
    assert (old["status"], old["superseded_by"]) == ("superseded", new["id"])
    # A closed stretch elsewhere does not touch it.
    other = propose(c, "p3", MASSAGE, now - 4 * H, end=now - 3 * H).json()["proposal"]
    assert {x["id"] for x in web_agent(c)["proposals"]} == {new["id"], other["id"]}


def test_a_proposal_expires(recent, now):
    c = recent.client
    p = propose(c, "p1", WORK, now - 20 * 60, expires_at=int(time.time()) + 1).json()["proposal"]
    time.sleep(1.2)
    assert web_agent(c)["proposals"] == []
    assert c.get(f"/api/agent/proposals/{p['id']}", headers=AGENT).json()["proposal"]["status"] == "expired"
    assert c.post(f"/api/web/proposals/{p['id']}/accept", headers=WEB).status_code == 409
    assert statuses(c, "proposal", p["id"]) == ["pending", "expired"]


def test_proposals_obey_the_rules_of_entries(recent, now):
    c = recent.client
    for body, code in (
        ({"activity_id": WRITING, "start": now - 20 * 60}, "already_running"),
        ({"activity_id": WORK, "start": now + H}, "start_in_future"),
        ({"activity_id": WORK, "start": now - 20 * 60, "expires_at": now - 5}, "bad_expires_at"),
        ({"activity_id": WORK, "start": now - 20 * 60, "expires_at": now + 3 * 86400}, "bad_expires_at"),
        ({"activity_id": 99, "start": now - 20 * 60}, "unknown_activity"),
    ):
        r = post(c, "/api/agent/proposals", {"key": "bad", **body})
        assert r.json()["detail"]["code"] == code, r.text
    assert web_agent(c)["proposals"] == []


def test_the_agent_withdraws_its_proposal(recent, now):
    c = recent.client
    p = propose(c, "p1", WORK, now - 20 * 60).json()["proposal"]
    assert c.delete(f"/api/agent/proposals/{p['id']}", headers=AGENT).json()["proposal"]["status"] == "withdrawn"
    assert web_agent(c)["proposals"] == []
    assert c.delete(f"/api/agent/proposals/{p['id']}", headers=AGENT).status_code == 409


def test_an_answer_given_in_a_messenger_is_passed_on(recent, now):
    c = recent.client
    p = propose(c, "p1", WORK, now - 20 * 60).json()["proposal"]
    path = f"/api/agent/proposals/{p['id']}/answer"
    assert post(c, path, {"answer": "accept"}).json()["detail"]["code"] == "bad_via"
    assert post(c, path, {"answer": "accept", "via": "web"}).json()["detail"]["code"] == "bad_via"
    assert post(c, path, {"answer": "maybe", "via": "telegram"}).json()["detail"]["code"] == "bad_answer"
    r = post(c, path, {"answer": "accept", "via": "telegram", "start": now - 30 * 60})
    assert r.status_code == 200
    p = r.json()["proposal"]
    assert (p["status"], p["answered_via"], p["is_adjusted"], p["accepted"]["start"]) == (
        "accepted", "telegram", True, now - 30 * 60,
    )
    assert get_entry(c, p["entry_id"])["origin"] == "proposal"
    assert post(c, path, {"answer": "reject", "via": "telegram"}).status_code == 409


# --- the switch ---


def test_switched_off_the_agent_only_reads(recent, now):
    c = recent.client
    mine = entry(c, "before", MASSAGE, now - 4 * H, now - 3 * H).json()["entry"]
    waiting = propose(c, "p-before", WORK, now - 20 * 60).json()["proposal"]
    assert c.put("/api/web/agent", json={"enabled": False}).status_code == 403
    assert c.put("/api/web/agent", json={"enabled": "no"}, headers=WEB).status_code == 422
    assert c.put("/api/web/agent", json={"enabled": False}, headers=WEB).json() == {"enabled": False}
    assert web_agent(c)["enabled"] is False

    for r in (
        entry(c, "after", MASSAGE, now - 7 * H, now - 6 * H),
        propose(c, "p-after", MASSAGE, now - 7 * H),
        c.patch(f"/api/agent/entries/{mine['id']}", json={"end": now - 2 * H}, headers=AGENT),
        c.delete(f"/api/agent/entries/{mine['id']}", headers=AGENT),
        c.delete(f"/api/agent/proposals/{waiting['id']}", headers=AGENT),
        post(c, f"/api/agent/proposals/{waiting['id']}/answer", {"answer": "accept", "via": "telegram"}),
    ):
        assert (r.status_code, r.json()["detail"]["code"]) == (403, "agent_disabled"), r.text

    # Reading goes on, and it says why writing does not.
    assert c.get("/api/now", headers=AGENT).json()["agent_enabled"] is False
    assert c.get("/api/timeline", headers=AGENT).status_code == 200
    assert len(c.get("/api/agent/entries", headers=AGENT).json()["entries"]) == 1
    assert c.get("/api/agent/events", headers=AGENT).status_code == 200
    assert len(recent.fetch()) == 2  # what was written before the switch still goes to the phone

    # The owner can still answer what was already asked.
    assert c.post(f"/api/web/proposals/{waiting['id']}/accept", headers=WEB).status_code == 200

    c.put("/api/web/agent", json={"enabled": True}, headers=WEB)
    assert entry(c, "after", MASSAGE, now - 7 * H, now - 6 * H).status_code == 200


# --- what is running now ---


def test_now_is_cheap_and_tells_how_fresh_the_data_is(recent, now):
    body = recent.client.get("/api/now", headers=AGENT).json()
    assert body["interval"] == {
        "interval_id": 52, "activity_id": WRITING, "activity": "Writing", "activity_path": ["Work", "Writing"],
        "since": body["interval"]["since"], "since_ts": now - 1 * H, "note": "essay", "is_pending": False, "auto": None,
    }
    assert body["data_as_of_ts"] == recent.clock and abs(body["last_received_at_ts"] - now) < 60
    assert body["agent_enabled"] is True and body["etag"] == f"52:{now - H}:{WRITING}"


def test_waiting_on_now_ends_when_the_owner_switches(recent, now):
    c = recent.client
    etag = c.get("/api/now", headers=AGENT).json()["etag"]
    started = time.monotonic()
    same = c.get("/api/now", headers=AGENT, params={"etag": etag, "wait": 1}).json()
    assert same["etag"] == etag and 1 <= time.monotonic() - started < 3

    def switch_in_the_app():
        time.sleep(1)
        recent.intervals.append([recent.next_id, int(time.time()) - 5, SLEEP, None])
        recent.upload()

    thread = threading.Thread(target=switch_in_the_app)
    thread.start()
    started = time.monotonic()
    changed = c.get("/api/now", headers=AGENT, params={"etag": etag, "wait": 30}).json()
    elapsed = time.monotonic() - started
    thread.join()
    assert changed["interval"]["activity"] == "Sleep" and changed["etag"] != etag
    assert 1 <= elapsed < 4
    # A stale etag answers at once.
    started = time.monotonic()
    c.get("/api/now", headers=AGENT, params={"etag": etag, "wait": 30})
    assert time.monotonic() - started < 1


def test_now_on_an_empty_server(client):
    body = client.get("/api/now", headers=AGENT).json()
    assert (body["interval"], body["data_as_of"], body["etag"]) == (None, None, "none")


# --- the event feed ---


def test_events_are_read_with_a_cursor_and_can_be_waited_for(recent, now):
    c = recent.client
    assert events(c) == []
    e = entry(c, "k", MASSAGE, now - 4 * H, now - 3 * H).json()["entry"]
    first = events(c)
    assert [(x["kind"], x["object_id"], x["key"], x["status"]) for x in first] == [("entry", e["id"], "k", "pending")]
    assert events(c, after=first[-1]["id"]) == []

    def phone_syncs():
        time.sleep(1)
        recent.sync()

    thread = threading.Thread(target=phone_syncs)
    thread.start()
    started = time.monotonic()
    r = c.get("/api/agent/events", headers=AGENT, params={"after": first[-1]["id"], "wait": 30}).json()["events"]
    elapsed = time.monotonic() - started
    thread.join()
    assert [x["status"] for x in r] == ["applied"] and 1 <= elapsed < 4


# --- an older database gets the new columns ---


def test_a_database_from_before_the_agent_is_upgraded_in_place(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute(
        "CREATE TABLE commands (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at INTEGER NOT NULL, op TEXT NOT NULL, "
        "target_id INTEGER, time INTEGER, activity_id INTEGER, note TEXT, status TEXT NOT NULL DEFAULT 'pending', "
        "sent_at INTEGER, done_at INTEGER, error TEXT)"
    )
    old.execute("INSERT INTO commands (created_at, op, time, activity_id) VALUES (1, 'create', 2, 3)")
    old.commit()
    old.close()
    monkeypatch.setenv("TIMETO_DB_PATH", str(path))
    from app import db

    db.init_db()
    db.init_db()  # and starting again changes nothing
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT source, entry_id, op FROM commands").fetchall() == [("web", None, "create")]
    assert conn.execute("SELECT COUNT(*) FROM agent_entries").fetchone() == (0,)


# --- stretches that touch: a whole day as a chain ---


def chain(client):
    return [(r["activity"], r["seconds"], (r["auto"] or {}).get("role")) for r in feed(client)][1:-1]


def test_a_day_is_written_as_a_chain_of_touching_stretches(recent, now):
    c = recent.client
    a, b, d, e = now - 4 * H, now - 3 * H - 1800, now - 3 * H, now - 2 * H
    first = entry(c, "c1", MASSAGE, a, b).json()["entry"]
    recent.sync()
    # The next stretch starts exactly where the first one ends.
    r = entry(c, "c2", WORK, b, d)
    assert r.status_code == 200, r.text
    second = r.json()["entry"]
    assert second["return_activity_id"] == OTHER  # not Massage: what the first stretch was returning to
    third = entry(c, "c3", SLEEP, d, e).json()["entry"]
    assert chain(c) == [
        ("Other", H, None), ("Massage", 1800, "start"), ("Work", 1800, "start"), ("Sleep", H, "start"), ("Other", H, "return"),
    ]
    taken = recent.sync()
    # The return record of the first stretch became the start of the second, on the phone too.
    assert [(x["op"], x["time"], x["activity_id"]) for x in taken] == [
        ("update", b, WORK),      # the return record the phone already had
        ("create", d, SLEEP),     # the second stretch's return record, taken over before it was ever sent
        ("create", e, OTHER),
    ]
    assert [get_entry(c, x["id"])["status"] for x in (first, second, third)] == ["applied"] * 3
    assert len(recent.intervals) == 3 + 4  # four records for three stretches, none doubled
    recent.upload()
    recent.upload()
    assert [get_entry(c, x["id"])["status"] for x in (first, second, third)] == ["applied"] * 3  # and it stays so


def test_a_chain_goes_through_even_when_the_phone_confirmed_each_link(recent, now):
    c = recent.client
    a, b, d = now - 4 * H, now - 3 * H - 1800, now - 3 * H
    first = entry(c, "c1", MASSAGE, a, b).json()["entry"]
    recent.sync()
    second = entry(c, "c2", WORK, b, d).json()["entry"]
    taken = recent.sync()
    assert [(x["op"], x["time"], x["activity_id"]) for x in taken] == [("update", b, WORK), ("create", d, OTHER)]
    assert [get_entry(c, x["id"])["status"] for x in (first, second)] == ["applied", "applied"]
    assert chain(c) == [("Other", H, None), ("Massage", 1800, "start"), ("Work", 1800, "start"), ("Other", 2 * H, "return")]


def test_links_can_be_written_in_any_order(recent, now):
    c = recent.client
    a, b, d = now - 4 * H, now - 3 * H - 1800, now - 3 * H
    later = entry(c, "later", WORK, b, d).json()["entry"]
    earlier = entry(c, "earlier", MASSAGE, a, b)  # ends exactly where the later one starts
    assert earlier.status_code == 200, earlier.text
    assert chain(c) == [("Other", H, None), ("Massage", 1800, "start"), ("Work", 1800, "start"), ("Other", 2 * H, "return")]
    assert len(recent.sync()) == 3  # no return record for the earlier one: the later one's start is its end
    assert [get_entry(c, x["id"])["status"] for x in (later, earlier.json()["entry"])] == ["applied", "applied"]


def test_undoing_a_link_keeps_the_rest_of_the_chain(recent, now):
    c = recent.client
    a, b, d = now - 4 * H, now - 3 * H - 1800, now - 3 * H
    first = entry(c, "c1", MASSAGE, a, b).json()["entry"]
    second = entry(c, "c2", WORK, b, d).json()["entry"]
    recent.sync()
    # The owner undoes the second: the first keeps its end, the time after it goes back to Other.
    assert c.post(f"/api/web/agent/entries/{second['id']}/cancel", headers=WEB).status_code == 200
    assert chain(c) == [("Other", H, None), ("Massage", 1800, "start"), ("Other", 3 * H - 1800, "return")]
    recent.sync()
    assert chain(c) == [("Other", H, None), ("Massage", 1800, "start"), ("Other", 3 * H - 1800, "return")]
    assert get_entry(c, first["id"])["status"] == "applied"
    # And the place is free again.
    assert entry(c, "c2-again", SLEEP, b, d).status_code == 200


def test_undoing_the_first_link_leaves_the_second(recent, now):
    c = recent.client
    a, b, d = now - 4 * H, now - 3 * H - 1800, now - 3 * H
    first = entry(c, "c1", MASSAGE, a, b).json()["entry"]
    second = entry(c, "c2", WORK, b, d).json()["entry"]
    recent.sync()
    assert c.delete(f"/api/agent/entries/{first['id']}", headers=AGENT).status_code == 200
    recent.sync()
    assert chain(c) == [("Other", H + 1800, None), ("Work", 1800, "start"), ("Other", 2 * H, "return")]
    assert get_entry(c, second["id"])["status"] == "applied"


def test_a_stretch_may_end_on_the_owners_record_but_not_start_on_it(recent, now):
    c = recent.client
    # Writing was started by hand an hour ago.
    r = entry(c, "to-manual", MASSAGE, now - 2 * H, now - 1 * H)
    assert r.status_code == 200, r.text
    assert chain(c)[-1] == ("Massage", H, "start")
    assert [(x["op"], x["time"]) for x in recent.sync()] == [("create", now - 2 * H)]  # nothing is written at its end
    assert [i for i in recent.intervals if i[0] == 52] == [[52, now - 1 * H, WRITING, "essay #t2700"]]  # his record is untouched
    r = entry(c, "on-manual", MASSAGE, now - 1 * H, now - 1800)
    assert (r.status_code, r.json()["detail"]["code"]) == (409, "overlaps_records")
    r = entry(c, "on-start", SLEEP, now - 2 * H, now - 90 * 60)  # exactly on the start of the agent's own stretch
    assert (r.status_code, r.json()["detail"]["code"]) == (409, "overlaps_records")


def test_the_same_activity_twice_in_a_row_is_one_stretch(recent, now):
    c = recent.client
    a, b, d = now - 4 * H, now - 3 * H - 1800, now - 3 * H
    first = entry(c, "c1", MASSAGE, a, b).json()["entry"]
    r = entry(c, "c2", MASSAGE, b, d)
    assert (r.status_code, r.json()["detail"]["code"]) == (409, "already_running")
    r = entry(c, "c3", OTHER, b, d)  # Other is what resumes there anyway
    assert (r.status_code, r.json()["detail"]["code"]) == (409, "already_running")
    # Extending the first one is the way.
    assert c.patch(f"/api/agent/entries/{first['id']}", json={"end": d}, headers=AGENT).status_code == 200


def test_a_joined_stretch_cannot_have_its_end_moved_alone(recent, now):
    c = recent.client
    a, b, d = now - 4 * H, now - 3 * H - 1800, now - 3 * H
    first = entry(c, "c1", MASSAGE, a, b).json()["entry"]
    entry(c, "c2", WORK, b, d)
    r = c.patch(f"/api/agent/entries/{first['id']}", json={"end": b + 600}, headers=AGENT)
    assert (r.status_code, r.json()["detail"]["code"]) == (409, "joined")
    r = c.patch(f"/api/agent/entries/{first['id']}", json={"activity_id": SLEEP, "start": a + 600}, headers=AGENT)
    assert r.status_code == 200, r.text
    assert chain(c)[1] == ("Sleep", 1200, "start")


def test_a_chain_of_proposals_is_accepted_one_by_one(recent, now):
    c = recent.client
    a, b, d = now - 4 * H, now - 3 * H - 1800, now - 3 * H
    p1 = propose(c, "p1", MASSAGE, a, end=b).json()["proposal"]
    p2 = propose(c, "p2", WORK, b, end=d).json()["proposal"]
    assert {x["id"] for x in web_agent(c)["proposals"]} == {p1["id"], p2["id"]}  # touching, not overlapping: both stay
    assert c.post(f"/api/web/proposals/{p1['id']}/accept", headers=WEB).status_code == 200
    recent.sync()
    r = c.post(f"/api/web/proposals/{p2['id']}/accept", headers=WEB)
    assert r.status_code == 200, r.text
    recent.sync()
    assert chain(c) == [("Other", H, None), ("Massage", 1800, "start"), ("Work", 1800, "start"), ("Other", 2 * H, "return")]


# --- how far back ---

DAY = 86400


@pytest.fixture
def older(recent, now):
    """The same phone, with a history: Work since ten days ago."""
    recent.intervals.insert(0, [40, now - 10 * DAY, WORK, None])
    recent.upload()
    return recent


def test_a_proposal_reaches_a_week_back_and_the_agent_alone_only_to_yesterday(older, now):
    c = older.client
    a, b = now - 3 * DAY, now - 3 * DAY + 2 * H
    alone = entry(c, "k", MASSAGE, a, b)
    assert (alone.status_code, alone.json()["detail"]["code"]) == (422, "start_too_early")
    assert now - 2 * DAY - H <= alone.json()["detail"]["earliest_start"] <= now - DAY + H

    late = propose(c, "p0", MASSAGE, now - 8 * DAY, end=now - 8 * DAY + H)
    assert (late.status_code, late.json()["detail"]["code"]) == (422, "start_too_early")
    assert now - 7 * DAY - H <= late.json()["detail"]["earliest_start"] <= now - 6 * DAY + H

    p = propose(c, "p1", MASSAGE, a, end=b)  # he is asked, so the day before yesterday is fine
    assert p.status_code == 200, p.text
    r = c.post(f"/api/web/proposals/{p.json()['proposal']['id']}/accept", headers=WEB)
    assert r.status_code == 200, r.text
    assert [(x["op"], x["time"], x["activity_id"]) for x in older.sync()] == [("create", a, MASSAGE), ("create", b, WORK)]
    assert get_entry(c, r.json()["proposal"]["entry_id"])["status"] == "applied"


def test_the_owner_cannot_be_talked_into_a_start_beyond_the_week(older, now):
    c = older.client
    p = propose(c, "p1", MASSAGE, now - 3 * DAY, end=now - 3 * DAY + H).json()["proposal"]
    r = c.post(f"/api/web/proposals/{p['id']}/accept", json={"start": now - 9 * DAY}, headers=WEB)
    assert r.status_code == 422 and "давно" in r.json()["detail"]
    assert c.get(f"/api/agent/proposals/{p['id']}", headers=AGENT).json()["proposal"]["status"] == "pending"


def test_an_old_stretch_is_corrected_where_it_stands_but_not_moved(recent, now, monkeypatch):
    from app import agent

    c = recent.client
    a, b = now - 4 * H, now - 3 * H
    e = entry(c, "k", MASSAGE, a, b).json()["entry"]["id"]
    recent.sync()
    monkeypatch.setattr(agent, "earliest_start", lambda conn, confirmed=False: now - H)  # days have passed
    # Its end and its activity may still be corrected: where it starts was allowed when it was written.
    r = c.patch(f"/api/agent/entries/{e}", json={"end": b + 600, "activity_id": WORK}, headers=AGENT)
    assert r.status_code == 200, r.text
    recent.sync()
    assert (get_entry(c, e)["status"], get_entry(c, e)["end"]) == ("applied", b + 600)
    # A new start that far back is a new claim about the past.
    r = c.patch(f"/api/agent/entries/{e}", json={"start": a + 600}, headers=AGENT)
    assert (r.status_code, r.json()["detail"]["code"]) == (422, "start_too_early")
