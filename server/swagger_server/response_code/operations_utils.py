"""fabric_operations control-plane primitives (step 11a).

Persisted operation records for request mutations: begin (with
Idempotency-Key replay and one-active-operation-per-resource conflict
detection), guarded status transitions, execution leases, and sweep recovery.
No endpoint behavior changes here - producers adopt the record in step 11c,
COmanage sagas in step 12.

Semantics, mirroring database/job_queue_ops.py:

* ``begin_operation`` serializes per-resource admission with a
  transaction-scoped advisory lock backed by the partial-unique
  ``uq_fabric_operations_active`` index, so a second conflicting request
  deterministically sees the active operation (the producer maps it to 423)
  instead of racing to an IntegrityError.
* Idempotency-Key replay is a lookup against the split partial-unique
  indexes (mutations key on (operation_type, resource_uuid, idempotency_key);
  creates on (operation_type, idempotency_key) with a NULL resource_uuid).
  ``resource_uuid`` is IMMUTABLE after insert - a create records the uuid of
  the resource it made in ``result_json``, never by backfilling the column,
  or replay lookups (and the partial indexes) would shift out from under it.
* Transitions are compare-and-set: single-row ``FOR UPDATE`` guarded by the
  expected current status (and ``lock_owner`` for executor transitions).
  Blocking is safe here because operation rows are only ever locked for the
  microseconds of a transition - execution itself is covered by the LEASE
  (lock_owner/lock_expires_at), never by a held row lock, per the Phase-5
  rule that no transaction stays open across external work.
* There is NO lease heartbeat (none exists for job_queue either): executors
  take a generous lease up front; ``recover_expired_operations`` moves a
  running row past its lease to ``needs_reconciliation`` (the executor died
  mid-flight - whether the domain mutation landed needs operator eyes, so it
  is NOT auto-failed), and a pending row older than the pending TTL to
  ``failed`` (it never started; without this an orphaned pending row would
  hold the active-operation index and wedge its resource forever).

JSON hygiene: everything persisted through ``sanitize_json`` - keys that
look secret-bearing are redacted recursively, then the whole document is
size-capped (oversize payloads are replaced by a truncation marker, never
stored). This module deliberately imports only the DB layer so the worker
and tests can import it without deployment env.
"""

import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from swagger_server.database.advisory_lock import advisory_key
from swagger_server.database.db import db
from swagger_server.database.models.operations import (
    EnumOperationStatus,
    FabricOperation,
)

OPERATIONS_ACTIVE_NAMESPACE = "fabric-core-api/operations-active"
_KEY_SEPARATOR = "\x1f"

DEFAULT_OPERATION_LEASE_SECONDS = 300
_DEFAULT_JSON_MAX_BYTES = 65536
_DEFAULT_PENDING_TTL_SECONDS = 3600
_DEFAULT_RECOVER_LIMIT = 100

# Substrings (casefolded) that mark a JSON key as secret-bearing.
_REDACT_KEY_MARKERS = (
    "token",
    "secret",
    "password",
    "authorization",
    "cookie",
    "credential",
    "bearer",
)
REDACTED = "[REDACTED]"

TERMINAL_STATUSES = (
    EnumOperationStatus.succeeded,
    EnumOperationStatus.failed,
    EnumOperationStatus.cancelled,
)
ACTIVE_STATUSES = (
    EnumOperationStatus.pending,
    EnumOperationStatus.running,
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _session_or_default(session):
    return db.session if session is None else session


def _finish(session, commit: bool) -> None:
    if commit:
        session.commit()
    else:
        session.flush()


def _first_scalar(session, stmt):
    return session.execute(stmt).scalars().first()


def _all_scalars(session, stmt):
    return session.execute(stmt).scalars().all()


def operations_json_max_bytes() -> int:
    return int(os.getenv("FABRIC_OPERATIONS_JSON_MAX_BYTES", _DEFAULT_JSON_MAX_BYTES))


def operations_pending_ttl_seconds() -> int:
    return int(
        os.getenv("FABRIC_OPERATIONS_PENDING_TTL_SECONDS", _DEFAULT_PENDING_TTL_SECONDS)
    )


def active_operation_advisory_key(resource_type: str, resource_uuid: str) -> int:
    """Advisory-lock key serializing admission for one resource."""
    return advisory_key(
        OPERATIONS_ACTIVE_NAMESPACE,
        "{0}{1}{2}".format(resource_type, _KEY_SEPARATOR, resource_uuid),
    )


def _redact(value):
    if isinstance(value, dict):
        return {
            key: (
                REDACTED
                if any(marker in str(key).casefold() for marker in _REDACT_KEY_MARKERS)
                else _redact(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


def sanitize_json(value):
    """Redact secret-bearing keys, then size-cap the whole document.

    Returns None unchanged; an oversize document is REPLACED by a truncation
    marker (partial secrets must never survive a naive string cut).
    """
    if value is None:
        return None
    redacted = _redact(value)
    encoded = json.dumps(redacted, default=str).encode()
    if len(encoded) > operations_json_max_bytes():
        return {
            "truncated": True,
            "reason": "payload exceeded FABRIC_OPERATIONS_JSON_MAX_BYTES",
            "size_bytes": len(encoded),
        }
    return redacted


def _replay_select(operation_type: str, resource_uuid, idempotency_key: str):
    stmt = select(FabricOperation).where(
        FabricOperation.operation_type == operation_type,
        FabricOperation.idempotency_key == idempotency_key,
    )
    if resource_uuid is None:
        stmt = stmt.where(FabricOperation.resource_uuid.is_(None))
    else:
        stmt = stmt.where(FabricOperation.resource_uuid == resource_uuid)
    return stmt.limit(1)


def _find_replay(session, operation_type: str, resource_uuid, idempotency_key: str):
    return _first_scalar(
        session, _replay_select(operation_type, resource_uuid, idempotency_key)
    )


def _active_operation_select(resource_type: str, resource_uuid: str):
    return (
        select(FabricOperation)
        .where(
            FabricOperation.resource_type == resource_type,
            FabricOperation.resource_uuid == resource_uuid,
            FabricOperation.status.in_(ACTIVE_STATUSES),
        )
        .limit(1)
    )


def get_active_operation(resource_type: str, resource_uuid: str, session=None):
    """Read-only pending/running lookup for request-path prechecks (step 13a).

    Advisory only: it lets a handler refuse a request with 423 BEFORE any local
    commit. Saga-backed producers still enforce the conflict authoritatively
    inside begin_operation under the admission lock.
    """
    session = _session_or_default(session)
    return _first_scalar(
        session, _active_operation_select(resource_type, resource_uuid)
    )


def _guarded_select(
    operation_id: int,
    status: EnumOperationStatus,
    lock_owner: str | None = None,
):
    stmt = select(FabricOperation).where(
        FabricOperation.id == int(operation_id),
        FabricOperation.status == status,
    )
    if lock_owner is not None:
        stmt = stmt.where(FabricOperation.lock_owner == lock_owner)
    return stmt.limit(1).with_for_update()


def begin_operation(
    operation_type: str,
    resource_type: str,
    resource_uuid: str | None = None,
    requested_by_uuid: str | None = None,
    idempotency_key: str | None = None,
    request_json: dict[str, Any] | None = None,
    session=None,
    commit: bool = True,
) -> tuple[FabricOperation, bool, bool]:
    """Admit one operation; returns ``(operation, created, conflict)``.

    * replay (idempotency_key seen before): the ORIGINAL operation,
      ``created=False, conflict=False`` - the producer returns its recorded
      outcome instead of re-executing.
    * conflict (another operation is active on the resource): the BLOCKING
      operation, ``created=False, conflict=True`` - the producer maps this
      to 423.
    * otherwise: a new ``pending`` row, ``created=True, conflict=False``.

    Creates pass ``resource_uuid=None``: they are never resource-conflicted
    (the domain's own uniqueness rules arbitrate concurrent creates) and
    dedupe purely on (operation_type, idempotency_key).
    """
    session = _session_or_default(session)
    if idempotency_key is not None:
        existing = _find_replay(session, operation_type, resource_uuid, idempotency_key)
        if existing is not None:
            if commit:
                session.commit()
            return existing, False, False
    if resource_uuid is not None:
        session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": active_operation_advisory_key(resource_type, resource_uuid)},
        )
        if idempotency_key is not None:
            existing = _find_replay(
                session, operation_type, resource_uuid, idempotency_key
            )
            if existing is not None:
                if commit:
                    session.commit()
                return existing, False, False
        active = _first_scalar(
            session, _active_operation_select(resource_type, resource_uuid)
        )
        if active is not None:
            if commit:
                session.commit()
            return active, False, True

    operation = FabricOperation(
        uuid=str(uuid4()),
        operation_type=operation_type,
        resource_type=resource_type,
        resource_uuid=resource_uuid,
        requested_by_uuid=requested_by_uuid,
        idempotency_key=idempotency_key,
        request_json=sanitize_json(request_json),
        status=EnumOperationStatus.pending,
    )
    session.add(operation)
    try:
        _finish(session, commit)
    except IntegrityError:
        session.rollback()
        if idempotency_key is not None:
            existing = _find_replay(
                session, operation_type, resource_uuid, idempotency_key
            )
            if existing is not None:
                if commit:
                    session.commit()
                return existing, False, False
        if resource_uuid is not None:
            active = _first_scalar(
                session, _active_operation_select(resource_type, resource_uuid)
            )
            if active is not None:
                if commit:
                    session.commit()
                return active, False, True
        raise
    return operation, True, False


def start_operation(
    operation_id: int,
    lock_owner: str,
    lease_seconds: int = DEFAULT_OPERATION_LEASE_SECONDS,
    now: datetime | None = None,
    session=None,
    commit: bool = True,
) -> FabricOperation | None:
    """CAS pending -> running, taking the execution lease for ``lock_owner``.

    Returns None when the row is not pending any more (cancelled by an admin,
    failed by the pending-TTL sweep, or already started by another executor).
    """
    session = _session_or_default(session)
    now = _utcnow() if now is None else now
    operation = _first_scalar(
        session, _guarded_select(operation_id, EnumOperationStatus.pending)
    )
    if operation is None:
        if commit:
            session.commit()
        return None
    operation.status = EnumOperationStatus.running
    operation.lock_owner = lock_owner
    operation.lock_expires_at = now + timedelta(seconds=int(lease_seconds))
    operation.updated_at = now
    _finish(session, commit)
    return operation


def advance_operation_step(
    operation_id: int,
    lock_owner: str,
    step: str,
    now: datetime | None = None,
    session=None,
    commit: bool = True,
) -> FabricOperation | None:
    """CAS the saga cursor (current_step) forward, guarded by running +
    lock_owner - a resumed operation re-enters at this cursor, so it must
    only ever advance under a live lease.

    Same discipline as the terminal transitions (the step-11c rule): when
    the caller's session carries staged domain state, pass commit=False,
    CHECK the return, and roll the staged state back on a lost guard - None
    means the lease was lost (the sweep may already have moved the row to
    needs_reconciliation) and this executor's work must not be recorded.
    """
    session = _session_or_default(session)
    now = _utcnow() if now is None else now
    operation = _first_scalar(
        session,
        _guarded_select(operation_id, EnumOperationStatus.running, lock_owner),
    )
    if operation is None:
        if commit:
            session.commit()
        return None
    operation.current_step = step
    operation.updated_at = now
    _finish(session, commit)
    return operation


def complete_operation(
    operation_id: int,
    lock_owner: str,
    result_json: dict[str, Any] | None = None,
    now: datetime | None = None,
    session=None,
    commit: bool = True,
) -> FabricOperation | None:
    """CAS running -> succeeded, guarded by ``lock_owner``.

    Returns None when the guard fails - typically the lease expired and the
    recovery sweep already moved the row to needs_reconciliation; the late
    executor must treat that as "my outcome was not recorded".
    """
    session = _session_or_default(session)
    now = _utcnow() if now is None else now
    operation = _first_scalar(
        session,
        _guarded_select(operation_id, EnumOperationStatus.running, lock_owner),
    )
    if operation is None:
        if commit:
            session.commit()
        return None
    operation.status = EnumOperationStatus.succeeded
    operation.result_json = sanitize_json(result_json)
    operation.error_json = None
    operation.lock_owner = None
    operation.lock_expires_at = None
    operation.updated_at = now
    _finish(session, commit)
    return operation


def fail_operation(
    operation_id: int,
    lock_owner: str,
    error_json: dict[str, Any] | None = None,
    now: datetime | None = None,
    session=None,
    commit: bool = True,
) -> FabricOperation | None:
    """CAS running -> failed, guarded by ``lock_owner`` (same None semantics
    as complete_operation)."""
    session = _session_or_default(session)
    now = _utcnow() if now is None else now
    operation = _first_scalar(
        session,
        _guarded_select(operation_id, EnumOperationStatus.running, lock_owner),
    )
    if operation is None:
        if commit:
            session.commit()
        return None
    operation.status = EnumOperationStatus.failed
    operation.error_json = sanitize_json(error_json)
    operation.lock_owner = None
    operation.lock_expires_at = None
    operation.updated_at = now
    _finish(session, commit)
    return operation


def cancel_operation(
    operation_id: int,
    cancelled_by: str | None = None,
    now: datetime | None = None,
    session=None,
    commit: bool = True,
) -> FabricOperation | None:
    """CAS pending -> cancelled (confirmed decision: pending-only - a running
    operation has an executor mid-flight; its lease, not an admin POST,
    decides its fate). Returns None when the row is not pending."""
    session = _session_or_default(session)
    now = _utcnow() if now is None else now
    operation = _first_scalar(
        session, _guarded_select(operation_id, EnumOperationStatus.pending)
    )
    if operation is None:
        if commit:
            session.commit()
        return None
    operation.status = EnumOperationStatus.cancelled
    operation.error_json = {
        "reason": "cancelled by administrator",
        "by": cancelled_by,
    }
    operation.updated_at = now
    _finish(session, commit)
    return operation


def retry_operation(
    operation_id: int,
    retried_by: str | None = None,
    now: datetime | None = None,
    session=None,
    commit: bool = True,
) -> FabricOperation | None:
    """CAS failed -> pending for an admin-triggered resume (step 12b).

    FAILED-ONLY by the 10d rule (gate reversals on WHY the state was
    entered): a failed saga resumes from its preserved current_step with
    idempotent steps; needs_reconciliation stays operator/reconciler
    territory and cancelled/succeeded are final. error_json is kept during
    the re-admitted pending/running window for audit, then the next terminal
    transition clears/overwrites it; the caller re-enqueues the operation's
    job after a non-None return.
    """
    session = _session_or_default(session)
    now = _utcnow() if now is None else now
    operation = _first_scalar(
        session, _guarded_select(operation_id, EnumOperationStatus.failed)
    )
    if operation is None:
        if commit:
            session.commit()
        return None
    operation.status = EnumOperationStatus.pending
    operation.lock_owner = None
    operation.lock_expires_at = None
    operation.updated_at = now
    if isinstance(operation.error_json, dict):
        operation.error_json = dict(operation.error_json, retried_by=retried_by)
    _finish(session, commit)
    return operation


def _expired_running_select(now: datetime, limit: int):
    return (
        select(FabricOperation)
        .where(
            FabricOperation.status == EnumOperationStatus.running,
            FabricOperation.lock_expires_at.is_not(None),
            FabricOperation.lock_expires_at <= now,
        )
        .order_by(FabricOperation.lock_expires_at.asc(), FabricOperation.id.asc())
        .limit(limit)
        .with_for_update(skip_locked=True)
    )


def _expired_pending_select(now: datetime, ttl_seconds: int, limit: int):
    return (
        select(FabricOperation)
        .where(
            FabricOperation.status == EnumOperationStatus.pending,
            FabricOperation.created_at <= now - timedelta(seconds=ttl_seconds),
        )
        .order_by(FabricOperation.created_at.asc(), FabricOperation.id.asc())
        .limit(limit)
        .with_for_update(skip_locked=True)
    )


def recover_expired_operations(
    now: datetime | None = None,
    limit: int = _DEFAULT_RECOVER_LIMIT,
    session=None,
    commit: bool = True,
) -> dict[str, int]:
    """Sweep abandoned operations (leader-scheduled beside the job_queue
    stale-lease sweep).

    * running past its lease -> needs_reconciliation: the executor died
      mid-flight and whether the domain mutation landed is unknown - an
      operator (or a step-12 reconciler) must decide, so it is deliberately
      NOT auto-failed and NOT auto-retried.
    * pending past the pending TTL -> failed: it never started (e.g. its
      async job dead-lettered before claiming it); left alone it would hold
      uq_fabric_operations_active and wedge its resource forever.
    """
    session = _session_or_default(session)
    now = _utcnow() if now is None else now
    stats = {"reconciliation": 0, "expired_pending": 0}

    for operation in _all_scalars(session, _expired_running_select(now, int(limit))):
        operation.status = EnumOperationStatus.needs_reconciliation
        operation.error_json = {
            "reason": "execution lease expired (executor died mid-flight)",
            "lock_owner": operation.lock_owner,
            "lock_expires_at": (
                operation.lock_expires_at.isoformat()
                if operation.lock_expires_at
                else None
            ),
        }
        operation.lock_owner = None
        operation.lock_expires_at = None
        operation.updated_at = now
        stats["reconciliation"] += 1

    ttl_seconds = operations_pending_ttl_seconds()
    for operation in _all_scalars(
        session, _expired_pending_select(now, ttl_seconds, int(limit))
    ):
        operation.status = EnumOperationStatus.failed
        operation.error_json = {
            "reason": "operation never started (pending TTL exceeded)",
            "pending_ttl_seconds": ttl_seconds,
        }
        operation.updated_at = now
        stats["expired_pending"] += 1

    if any(stats.values()):
        _finish(session, commit)
    elif commit:
        session.commit()
    return stats
