"""Configuration, read from the environment. Secrets live in .env, never in git."""

from __future__ import annotations

import os
from typing import Optional

MIN_TOKEN_LENGTH = 32


class ConfigError(RuntimeError):
    pass


def db_path() -> str:
    return os.environ.get("TIMETO_DB_PATH", "data/timeto.db")


def sync_token() -> str:
    """Token of the phone: may upload and read. Required, the server refuses to start without it."""
    token = os.environ.get("TIMETO_SYNC_TOKEN", "")
    if len(token) < MIN_TOKEN_LENGTH:
        raise ConfigError(
            f"TIMETO_SYNC_TOKEN is not set or shorter than {MIN_TOKEN_LENGTH} characters. "
            "Generate one: python3 -c 'import secrets; print(secrets.token_urlsafe(32))'"
        )
    return token


def read_token() -> Optional[str]:
    """Optional read-only token for agents: can read, cannot upload."""
    token = os.environ.get("TIMETO_READ_TOKEN", "")
    if not token:
        return None
    if len(token) < MIN_TOKEN_LENGTH:
        raise ConfigError(f"TIMETO_READ_TOKEN is shorter than {MIN_TOKEN_LENGTH} characters.")
    return token


def agent_token() -> Optional[str]:
    """Optional token of an agent: reads, writes its own entries and makes proposals.

    It cannot upload snapshots, take the phone's commands or open the web app.
    """
    token = os.environ.get("TIMETO_AGENT_TOKEN", "")
    if not token:
        return None
    if len(token) < MIN_TOKEN_LENGTH:
        raise ConfigError(f"TIMETO_AGENT_TOKEN is shorter than {MIN_TOKEN_LENGTH} characters.")
    return token


def web_key() -> Optional[str]:
    """Secret of the owner's personal link to the web app. Without it there is no web app."""
    key = os.environ.get("TIMETO_WEB_KEY", "")
    if not key:
        return None
    if len(key) < MIN_TOKEN_LENGTH:
        raise ConfigError(f"TIMETO_WEB_KEY is shorter than {MIN_TOKEN_LENGTH} characters.")
    return key


def default_tz() -> str:
    """Used for day boundaries until the phone reports its own time zone."""
    return os.environ.get("TIMETO_TZ", "UTC")


def backups_keep() -> int:
    """How many full raw backups to keep (they are restorable in the app)."""
    return int(os.environ.get("TIMETO_BACKUPS_KEEP", "30"))


def max_body_bytes() -> int:
    return int(os.environ.get("TIMETO_MAX_BODY_MB", "64")) * 1024 * 1024
