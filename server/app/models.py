"""Pydantic models for request/response."""

from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, Field


# --- Request models ---


class DeviceRegisterRequest(BaseModel):
    device_id: str
    device_name: str
    platform: str  # e.g. "ios", "android", "jvm"


class OperationItem(BaseModel):
    op_type: str  # create | update | delete
    entity_type: str  # intervals, goals, tasks, checklists, ...
    entity_id: str
    data: Optional[dict[str, Any]] = None
    timestamp: float  # client-side epoch seconds
    client_op_id: Optional[str] = None


class PushRequest(BaseModel):
    device_id: str
    operations: list[OperationItem] = Field(..., min_length=1)


# --- Response models ---


class DeviceRegisterResponse(BaseModel):
    device_id: str
    registered: bool
    current_version: int


class ConflictInfo(BaseModel):
    entity_type: str
    entity_id: str
    winning_device_id: str
    losing_device_id: str
    resolution: str  # "last-write-wins" | "delete-wins"


class PushResponse(BaseModel):
    version: int  # version after applying the batch
    operations_applied: int
    conflicts: list[ConflictInfo] = []


class OperationOut(BaseModel):
    id: int
    version: int
    device_id: str
    op_type: str
    entity_type: str
    entity_id: str
    data: Optional[dict[str, Any]] = None
    timestamp: float
    client_op_id: Optional[str] = None
    created_at: str


class PullResponse(BaseModel):
    operations: list[OperationOut]
    current_version: int


class EntityState(BaseModel):
    entity_type: str
    entity_id: str
    data: Optional[dict[str, Any]] = None
    last_version: int
    is_deleted: bool


class StateResponse(BaseModel):
    version: int
    entities: list[EntityState]


class SnapshotResponse(BaseModel):
    version: int
    state: list[EntityState]
    created_at: str


class HealthResponse(BaseModel):
    status: str
    version: int
    devices: int
    operations: int
