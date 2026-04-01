"""Configuration for the TimeTo Sync Server."""

import os

# Database
SYNC_DB_PATH = os.environ.get("SYNC_DB_PATH", "data/sync.db")

# Snapshot retention: how many snapshots to keep (0 = unlimited)
SNAPSHOT_RETENTION = int(os.environ.get("SNAPSHOT_RETENTION", "0"))

# KV keys excluded from sync
EXCLUDED_KV_KEYS = {"BACKUP_SYNC_URL"}

# Server
HOST = os.environ.get("SYNC_HOST", "0.0.0.0")
PORT = int(os.environ.get("SYNC_PORT", "8080"))
