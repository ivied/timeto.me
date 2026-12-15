"""Who may call what.

- sync token: the phone. Uploads snapshots, takes commands, reads.
- read token: scripts and agents that only read.
- agent token: reads, writes its own entries and proposals. Nothing of the phone's or the web's.
- web session: the owner's browser (see web.py).
"""

from __future__ import annotations

import hmac

from fastapi import HTTPException, Request

from . import config, web


def _bearer(request: Request) -> str:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status_code=401, detail="bearer token required", headers={"WWW-Authenticate": "Bearer"})
    return token.strip()


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def _is(token: str, expected: object) -> bool:
    return isinstance(expected, str) and _same(token, expected)


def require_write(request: Request) -> None:
    """The phone only."""
    if not _is(_bearer(request), config.sync_token()):
        raise HTTPException(status_code=403, detail="this token cannot do that")


def require_read(request: Request) -> None:
    if web.has_session(request):
        return  # the owner's browser
    token = _bearer(request)
    if _is(token, config.sync_token()) or _is(token, config.read_token()) or _is(token, config.agent_token()):
        return
    raise HTTPException(status_code=403, detail="invalid token")


def require_agent(request: Request) -> None:
    """The agent only: not the phone, not a read-only token, not the browser."""
    if not _is(_bearer(request), config.agent_token()):
        raise HTTPException(status_code=403, detail="this token cannot do that")
