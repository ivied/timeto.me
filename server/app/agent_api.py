"""HTTP API for an agent: what is running now, its own entries, proposals and what became of them."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from fastapi.concurrency import run_in_threadpool

from . import agent, db, timeline
from .auth import require_agent, require_read

router = APIRouter()

MAX_WAIT_SECONDS = 50
POLL_SECONDS = 0.4


def refusal(e: agent.AgentError) -> HTTPException:
    return HTTPException(status_code=e.status, detail={"code": e.code, "message": str(e), **e.extra})


def _fields(body: dict[str, Any], names: tuple[str, ...]) -> dict[str, Any]:
    unknown = set(body) - set(names) - {"key"}
    if unknown:
        raise HTTPException(
            status_code=422, detail={"code": "unknown_field", "message": f"unknown fields: {sorted(unknown)}"}
        )
    return {name: body[name] for name in names if name in body}


# --- what is running now ---


def _current() -> dict[str, Any]:
    with db.reader() as conn:
        return timeline.current(conn)


def _current_etag() -> str:
    with db.reader() as conn:
        return timeline.current_etag(conn)


@router.get("/api/now", dependencies=[Depends(require_read)])
async def now(
    etag: Optional[str] = Query(None, max_length=100),
    wait: float = Query(0, ge=0, le=MAX_WAIT_SECONDS),
) -> dict[str, Any]:
    """The running activity, since when, and how fresh the phone's data is.

    etag + wait: hold the request until the running record is no longer the one
    with this etag (the owner switched, or the phone confirmed a pending record),
    or until `wait` seconds have passed.
    """
    deadline = time.monotonic() + wait
    while etag is not None and time.monotonic() < deadline:
        if await run_in_threadpool(_current_etag) != etag:
            break
        await asyncio.sleep(POLL_SECONDS)
    return await run_in_threadpool(_current)


# --- entries ---


@router.post("/api/agent/entries", dependencies=[Depends(require_agent)])
def create_entry(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Write a stretch of time: {key, activity_id, start, end?, reason?}. Times are unix seconds.

    With `end`, the activity that was running before `start` resumes at `end`.
    The same key always returns the same entry and writes nothing twice.
    """
    fields = _fields(body, ("activity_id", "start", "end", "reason"))
    try:
        with db.writer() as conn:
            row, created = agent.create_entry(
                conn, body.get("key"), fields.get("activity_id"), fields.get("start"),
                end=fields.get("end"), reason=fields.get("reason"),
            )
            return {"created": created, "entry": agent.entry_json(conn, row)}
    except agent.AgentError as e:
        raise refusal(e)


@router.get("/api/agent/entries", dependencies=[Depends(require_agent)])
def list_entries(
    status: Optional[str] = Query(None),
    after_id: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
) -> dict[str, Any]:
    with db.reader() as conn:
        return {"entries": agent.list_entries(conn, status, after_id, limit)}


@router.get("/api/agent/entries/{entry_id}", dependencies=[Depends(require_agent)])
def get_entry(entry_id: int) -> dict[str, Any]:
    try:
        with db.reader() as conn:
            return {"entry": agent.entry_json(conn, agent._entry(conn, entry_id))}
    except agent.AgentError as e:
        raise refusal(e)


@router.patch("/api/agent/entries/{entry_id}", dependencies=[Depends(require_agent)])
def update_entry(entry_id: int, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Correct the agent's own entry: any of activity_id, start, end, reason."""
    fields = _fields(body, ("activity_id", "start", "end", "reason"))
    if not fields:
        raise HTTPException(status_code=422, detail={"code": "nothing_to_change", "message": "no fields given"})
    try:
        with db.writer() as conn:
            return {"entry": agent.entry_json(conn, agent.update_entry(conn, entry_id, **fields))}
    except agent.AgentError as e:
        raise refusal(e)


@router.delete("/api/agent/entries/{entry_id}", dependencies=[Depends(require_agent)])
def withdraw_entry(entry_id: int) -> dict[str, Any]:
    """Take the agent's own entry back."""
    try:
        with db.writer() as conn:
            return {"entry": agent.entry_json(conn, agent.withdraw_entry(conn, entry_id))}
    except agent.AgentError as e:
        raise refusal(e)


# --- proposals ---


@router.post("/api/agent/proposals", dependencies=[Depends(require_agent)])
def create_proposal(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Ask the owner: {key, activity_id, start, end?, reason?, expires_at?}.

    A new proposal about the same stretch of time replaces the earlier one.
    Without expires_at a proposal lives 15 minutes.
    """
    fields = _fields(body, ("activity_id", "start", "end", "reason", "expires_at"))
    try:
        with db.writer() as conn:
            row, created = agent.create_proposal(
                conn, body.get("key"), fields.get("activity_id"), fields.get("start"),
                end=fields.get("end"), reason=fields.get("reason"), expires_at=fields.get("expires_at"),
            )
            return {"created": created, "proposal": agent.proposal_json(row)}
    except agent.AgentError as e:
        raise refusal(e)


@router.get("/api/agent/proposals", dependencies=[Depends(require_agent)])
def list_proposals(
    status: Optional[str] = Query(None),
    after_id: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
) -> dict[str, Any]:
    with db.writer() as conn:
        agent.expire_proposals(conn)
        return {"proposals": agent.list_proposals(conn, status, after_id, limit)}


@router.get("/api/agent/proposals/{proposal_id}", dependencies=[Depends(require_agent)])
def get_proposal(proposal_id: int) -> dict[str, Any]:
    try:
        with db.writer() as conn:
            agent.expire_proposals(conn)
            return {"proposal": agent.proposal_json(agent._proposal(conn, proposal_id))}
    except agent.AgentError as e:
        raise refusal(e)


@router.delete("/api/agent/proposals/{proposal_id}", dependencies=[Depends(require_agent)])
def withdraw_proposal(proposal_id: int) -> dict[str, Any]:
    try:
        with db.writer() as conn:
            return {"proposal": agent.proposal_json(agent.withdraw_proposal(conn, proposal_id))}
    except agent.AgentError as e:
        raise refusal(e)


@router.post("/api/agent/proposals/{proposal_id}/answer", dependencies=[Depends(require_agent)])
def relay_answer(proposal_id: int, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Pass on the answer the owner gave in another channel, a messenger for example.

    {answer: "accept" | "reject", via: "<channel>", activity_id?, start?, end?}
    The three optional fields are what the owner changed when he said yes.
    This is for the owner's own answer only; to write without asking, use entries.
    """
    fields = _fields(body, ("answer", "via", "activity_id", "start", "end"))
    answer, via = fields.pop("answer", None), fields.pop("via", None)
    if answer not in ("accept", "reject"):
        raise HTTPException(status_code=422, detail={"code": "bad_answer", "message": "'answer' is accept or reject"})
    if not isinstance(via, str) or not via.strip() or len(via) > 40 or via.strip() in ("web", "phone"):
        raise HTTPException(
            status_code=422,
            detail={"code": "bad_via", "message": "'via' names the channel the owner answered in, e.g. telegram"},
        )
    try:
        with db.writer() as conn:
            agent._require_enabled(conn)
            row = agent.answer_proposal(conn, proposal_id, answer == "accept", via.strip(), **fields)
            return {"proposal": agent.proposal_json(row)}
    except agent.AgentError as e:
        raise refusal(e)


# --- what became of them ---


def _events(after: int, limit: int) -> list[dict[str, Any]]:
    with db.writer() as conn:
        agent.expire_proposals(conn)
        return agent.events_after(conn, after, limit)


@router.get("/api/agent/events", dependencies=[Depends(require_agent)])
async def events(
    after: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    wait: float = Query(0, ge=0, le=MAX_WAIT_SECONDS),
) -> dict[str, Any]:
    """Every change of state of the agent's entries and proposals, oldest first.

    after: the id of the last event already seen. wait: hold the request until there is a newer one.
    """
    deadline = time.monotonic() + wait
    while True:
        found = await run_in_threadpool(_events, after, limit)
        if found or time.monotonic() >= deadline:
            return {"events": found}
        await asyncio.sleep(POLL_SECONDS)
