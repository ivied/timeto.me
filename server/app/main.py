"""FastAPI application for the TimeTo Operational Sync Server."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncGenerator

from fastapi import FastAPI, HTTPException, Query

from . import database as db
from .models import (
    DeviceRegisterRequest,
    DeviceRegisterResponse,
    EntityState,
    HealthResponse,
    OperationOut,
    PullResponse,
    PushRequest,
    PushResponse,
    SnapshotResponse,
    StateResponse,
)
from .sync_engine import apply_operations


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    db.init_db()
    yield


app = FastAPI(
    title="TimeTo Sync Server",
    description="Operational sync server for TimeTo — delta-based synchronisation across devices.",
    version="0.1.0",
    lifespan=lifespan,
)


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@app.post("/api/sync/register", response_model=DeviceRegisterResponse)
async def register_device(req: DeviceRegisterRequest):
    """Register (or re-register) a device."""
    is_new = db.register_device(req.device_id, req.device_name, req.platform)
    version = db.get_current_version()
    return DeviceRegisterResponse(
        device_id=req.device_id,
        registered=is_new,
        current_version=version,
    )


@app.post("/api/sync/push", response_model=PushResponse)
async def push_operations(req: PushRequest):
    """Receive operation deltas from a device."""
    device = db.get_device(req.device_id)
    if device is None:
        raise HTTPException(status_code=404, detail=f"Device {req.device_id} not registered")

    final_version, conflicts = apply_operations(req.device_id, req.operations)

    return PushResponse(
        version=final_version,
        operations_applied=len(req.operations),
        conflicts=conflicts,
    )


@app.get("/api/sync/pull", response_model=PullResponse)
async def pull_operations(
    device_id: str = Query(...),
    since_version: int = Query(0),
):
    """Return all operations since a given version."""
    device = db.get_device(device_id)
    if device is None:
        raise HTTPException(status_code=404, detail=f"Device {device_id} not registered")

    ops = db.get_operations_since(since_version)
    current_version = db.get_current_version()

    # Update device's last sync version
    db.update_device_sync_version(device_id, current_version)

    return PullResponse(
        operations=[
            OperationOut(
                id=o["id"],
                version=o["version"],
                device_id=o["device_id"],
                op_type=o["op_type"],
                entity_type=o["entity_type"],
                entity_id=o["entity_id"],
                data=o["data"],
                timestamp=o["timestamp"],
                client_op_id=o.get("client_op_id"),
                created_at=o["created_at"],
            )
            for o in ops
        ],
        current_version=current_version,
    )


@app.get("/api/sync/state", response_model=StateResponse)
async def get_state():
    """Full current state (merged from all operations)."""
    state = db.get_full_state()
    version = db.get_current_version()
    return StateResponse(
        version=version,
        entities=[
            EntityState(
                entity_type=e["entity_type"],
                entity_id=e["entity_id"],
                data=e["data"],
                last_version=e["last_version"],
                is_deleted=bool(e["is_deleted"]),
            )
            for e in state
        ],
    )


@app.get("/api/sync/snapshot/{version}", response_model=SnapshotResponse)
async def get_snapshot(version: int):
    """Get a specific snapshot for rollback."""
    snap = db.get_snapshot(version)
    if snap is None:
        raise HTTPException(status_code=404, detail=f"Snapshot for version {version} not found")

    return SnapshotResponse(
        version=version,
        state=[
            EntityState(
                entity_type=e["entity_type"],
                entity_id=e["entity_id"],
                data=e.get("data"),
                last_version=e["last_version"],
                is_deleted=bool(e["is_deleted"]),
            )
            for e in snap["state"]
        ],
        created_at=snap["created_at"],
    )


@app.get("/api/health", response_model=HealthResponse)
async def health_check():
    """Health check."""
    return HealthResponse(
        status="ok",
        version=db.get_current_version(),
        devices=db.count_devices(),
        operations=db.count_operations(),
    )
