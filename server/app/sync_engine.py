"""Core sync logic: apply operations, detect conflicts, create snapshots."""

from __future__ import annotations

from typing import Optional

from . import config, database as db
from .models import ConflictInfo, OperationItem


def apply_operations(
    device_id: str,
    operations: list[OperationItem],
) -> tuple[int, list[ConflictInfo]]:
    """
    Apply a batch of operations from a device.

    Returns (final_version, conflicts).
    Each operation increments the global version by 1.
    After the batch, a snapshot of current_state is saved.
    """
    conflicts: list[ConflictInfo] = []
    final_version = db.get_current_version()

    # Get device info for conflict detection
    device = db.get_device(device_id)
    device_last_version = device["last_sync_version"] if device else 0

    for op in operations:
        # --- Exclude BACKUP_SYNC_URL from KV sync ---
        if op.entity_type == "kv" and op.entity_id == "BACKUP_SYNC_URL":
            continue

        final_version += 1

        # --- Conflict detection ---
        existing = db.get_entity_state(op.entity_type, op.entity_id)
        conflict_info: Optional[ConflictInfo] = None

        if existing is not None and existing["last_version"] > device_last_version:
            # Entity was modified since this device last pulled.
            # Check if it was modified by a *different* device.
            last_mod = db.get_last_modifier(op.entity_type, op.entity_id, device_id)
            if last_mod is not None:
                conflict_info = _resolve_conflict(
                    op=op,
                    device_id=device_id,
                    existing=existing,
                    last_mod=last_mod,
                    version=final_version,
                )

        # --- Apply operation ---
        op_id = db.insert_operation(
            version=final_version,
            device_id=device_id,
            op_type=op.op_type,
            entity_type=op.entity_type,
            entity_id=op.entity_id,
            data=op.data,
            timestamp=op.timestamp,
            client_op_id=op.client_op_id,
        )

        if conflict_info is not None:
            # Determine winner
            if conflict_info.resolution == "delete-wins":
                # The delete always wins
                if op.op_type == "delete":
                    _apply_to_state(op, final_version)
                else:
                    # existing delete wins — don't apply this edit
                    pass
            else:
                # last-write-wins: incoming op wins because it has a later timestamp
                # (if incoming had earlier timestamp, conflict_info would reflect that
                #  and we'd keep existing — but we still record the operation)
                _apply_to_state(op, final_version)
            conflicts.append(conflict_info)
        else:
            _apply_to_state(op, final_version)

    # Update device's last sync version
    if final_version > 0:
        db.update_device_sync_version(device_id, final_version)

    # Create snapshot after batch
    if final_version > 0:
        state = db.get_full_state()
        db.save_snapshot(final_version, state)

    return final_version, conflicts


def _apply_to_state(op: OperationItem, version: int) -> None:
    """Apply a single operation to current_state."""
    if op.op_type == "delete":
        db.upsert_entity_state(
            entity_type=op.entity_type,
            entity_id=op.entity_id,
            data=op.data,
            version=version,
            is_deleted=True,
        )
    else:
        db.upsert_entity_state(
            entity_type=op.entity_type,
            entity_id=op.entity_id,
            data=op.data,
            version=version,
            is_deleted=False,
        )


def _resolve_conflict(
    op: OperationItem,
    device_id: str,
    existing: dict,
    last_mod: dict,
    version: int,
) -> ConflictInfo:
    """
    Resolve a conflict between incoming op and existing state.

    Rules:
    1. Delete wins over edit (tombstone).
    2. Otherwise, last-write-wins by operation timestamp.
    """
    last_mod_device = last_mod["device_id"]

    # Rule 1: delete wins
    if op.op_type == "delete" and last_mod.get("op_type") != "delete":
        db.record_conflict(
            version=version,
            entity_type=op.entity_type,
            entity_id=op.entity_id,
            winning_op_id=0,  # will be filled after insert
            losing_device_id=last_mod_device,
            losing_data=last_mod.get("data"),
            resolution="delete-wins",
        )
        return ConflictInfo(
            entity_type=op.entity_type,
            entity_id=op.entity_id,
            winning_device_id=device_id,
            losing_device_id=last_mod_device,
            resolution="delete-wins",
        )

    if last_mod.get("op_type") == "delete" and op.op_type != "delete":
        db.record_conflict(
            version=version,
            entity_type=op.entity_type,
            entity_id=op.entity_id,
            winning_op_id=last_mod["id"],
            losing_device_id=device_id,
            losing_data=op.data,
            resolution="delete-wins",
        )
        return ConflictInfo(
            entity_type=op.entity_type,
            entity_id=op.entity_id,
            winning_device_id=last_mod_device,
            losing_device_id=device_id,
            resolution="delete-wins",
        )

    # Rule 2: last-write-wins
    if op.timestamp >= last_mod["timestamp"]:
        # Incoming wins
        db.record_conflict(
            version=version,
            entity_type=op.entity_type,
            entity_id=op.entity_id,
            winning_op_id=0,
            losing_device_id=last_mod_device,
            losing_data=last_mod.get("data"),
            resolution="last-write-wins",
        )
        return ConflictInfo(
            entity_type=op.entity_type,
            entity_id=op.entity_id,
            winning_device_id=device_id,
            losing_device_id=last_mod_device,
            resolution="last-write-wins",
        )
    else:
        # Existing wins (earlier timestamp on incoming)
        db.record_conflict(
            version=version,
            entity_type=op.entity_type,
            entity_id=op.entity_id,
            winning_op_id=last_mod["id"],
            losing_device_id=device_id,
            losing_data=op.data,
            resolution="last-write-wins",
        )
        return ConflictInfo(
            entity_type=op.entity_type,
            entity_id=op.entity_id,
            winning_device_id=last_mod_device,
            losing_device_id=device_id,
            resolution="last-write-wins",
        )
