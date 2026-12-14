"""The fabric_operations control plane, API half, re-homed for the port
(step 17 domain 5, 17f-3; amendment A4 boxes (c), (d)).

An async port of ``response_code/operations_utils.py`` (begin / start /
complete / fail, ``sanitize_json``, the admission advisory key) and of
``database/job_queue_ops.enqueue_job``, plus the request-header half of
``response_code/quotas_operations.py`` (``read_operation_headers``, the
Idempotency-Key cap, the ``api:<host>:<pid>`` lease owner, ``Location``).
The import fence forbids ``swagger_server.response_code``, so the logic is
re-implemented here statement for statement; the KEY DERIVATIONS are not --
``advisory_key`` and ``singleton_advisory_key`` are imported from the lean
``swagger_server.database`` layer, so both stacks lock the same integers
(pinned by test_fastapi_quotas_port).

A4(d), reproduced and not re-ordered:

* ``begin_operation``: an Idempotency-Key replay lookup BEFORE the lock;
  then, for a non-null ``resource_uuid`` only (PUT, DELETE; never POST),
  ``pg_advisory_xact_lock(active_operation_advisory_key(...))`` -- BLOCKING
  and transaction-scoped, never a try-lock -- a second replay lookup under
  it, the active-operation check, and the ``pending`` INSERT. ``commit=True``
  (sync) commits, which releases the lock; ``commit=False`` (async) only
  FLUSHES, so the lock and the uncommitted row stay in the transaction that
  ``enqueue_job`` commits.
* ``enqueue_job`` takes its own blocking singleton xact lock under the
  admission lock and its ONE commit carries the operation row and the job.
  Its IntegrityError branch rolls the whole session back (it would discard
  the uncommitted operation row, exactly as legacy; unreachable while the
  singleton key is a fresh uuid4).
* transitions are compare-and-set ``SELECT ... FOR UPDATE`` guarded by the
  expected status (and ``lock_owner`` for executor transitions).

Every function takes the request's ``AsyncSession`` first. The app's
sessions use ``expire_on_commit=False``; where legacy re-read a row after a
commit (Flask-SQLAlchemy expires on commit) and the re-read can change the
answer, the caller refreshes explicitly (see services/quotas.py).

The worker half (``quotas_job_handler``, the job consumer, the sweep) is NOT
here: it stays legacy (A4(c)).
"""

import json
import os
import socket
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from swagger_server.database.advisory_lock import advisory_key
from swagger_server.database.job_queue_ops import singleton_advisory_key
from swagger_server.database.models.job_queue import EnumJobStatus, JobQueue
from swagger_server.database.models.operations import (
    EnumOperationStatus,
    FabricOperation,
)

from fabric_api import config

# operations_utils.py constants, byte-identical (pinned equal)
OPERATIONS_ACTIVE_NAMESPACE = "fabric-core-api/operations-active"
_KEY_SEPARATOR = "\x1f"
DEFAULT_OPERATION_LEASE_SECONDS = 300
_DEFAULT_JSON_MAX_BYTES = 65536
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
ACTIVE_STATUSES = (
    EnumOperationStatus.pending,
    EnumOperationStatus.running,
)

# quotas_operations.py (17f-1, parity-cases Q5): counted in characters,
# after the strip
MAX_IDEMPOTENCY_KEY_LENGTH = 255


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def _finish(session, commit: bool) -> None:
    if commit:
        await session.commit()
    else:
        await session.flush()


async def _first_scalar(session, stmt):
    return (await session.execute(stmt)).scalars().first()


# --- request half -------------------------------------------------------------


def read_operation_headers(request) -> tuple:
    """(Idempotency-Key value or None, Prefer contains respond-async).

    Legacy's parse: the key is stripped and an empty one is no key; Prefer is
    split on COMMAS only, so ``respond-async;wait=5`` is sync (Q10)."""
    idempotency_key = request.headers.get("Idempotency-Key")
    if idempotency_key is not None:
        idempotency_key = idempotency_key.strip() or None
    prefer = request.headers.get("Prefer", "")
    respond_async = "respond-async" in [
        token.strip().casefold() for token in prefer.split(",")
    ]
    return idempotency_key, respond_async


def idempotency_key_too_long(idempotency_key) -> bool:
    return (
        idempotency_key is not None
        and len(idempotency_key) > MAX_IDEMPOTENCY_KEY_LENGTH
    )


def operation_location(operation_uuid: str) -> str:
    """``{CORE_API_SERVER_URL}/admin/operations/{uuid}`` -- read at call time
    (legacy reads the same env var at import; one stable env, same value)."""
    return "{0}/admin/operations/{1}".format(config.server_url(), operation_uuid)


def api_lock_owner() -> str:
    """This request process as ``api:host:pid`` (the legacy lease owner)."""
    return "api:{0}:{1}".format(socket.gethostname(), os.getpid())


# --- JSON hygiene ------------------------------------------------------------


def operations_json_max_bytes() -> int:
    return int(os.getenv("FABRIC_OPERATIONS_JSON_MAX_BYTES", _DEFAULT_JSON_MAX_BYTES))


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
    """Redact secret-bearing keys, then size-cap the whole document
    (verbatim port of operations_utils.sanitize_json)."""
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


# --- admission -----------------------------------------------------------------


def active_operation_advisory_key(resource_type: str, resource_uuid: str) -> int:
    """Advisory-lock key serializing admission for one resource -- the same
    derivation as operations_utils.active_operation_advisory_key."""
    return advisory_key(
        OPERATIONS_ACTIVE_NAMESPACE,
        "{0}{1}{2}".format(resource_type, _KEY_SEPARATOR, resource_uuid),
    )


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


async def _find_replay(session, operation_type, resource_uuid, idempotency_key):
    return await _first_scalar(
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


def _guarded_select(operation_id: int, status, lock_owner: str = None):
    stmt = select(FabricOperation).where(
        FabricOperation.id == int(operation_id),
        FabricOperation.status == status,
    )
    if lock_owner is not None:
        stmt = stmt.where(FabricOperation.lock_owner == lock_owner)
    return stmt.limit(1).with_for_update()


async def lock_admission(session, resource_type: str, resource_uuid: str) -> None:
    """The A4(d) admission lock: blocking, transaction-scoped."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:key)"),
        {"key": active_operation_advisory_key(resource_type, resource_uuid)},
    )


async def begin_operation(
    session,
    operation_type: str,
    resource_type: str,
    resource_uuid: str = None,
    requested_by_uuid: str = None,
    idempotency_key: str = None,
    request_json: dict = None,
    commit: bool = True,
) -> tuple:
    """Admit one operation; returns ``(operation, created, conflict)`` with
    legacy's three outcomes (replay / conflict / new ``pending`` row)."""
    if idempotency_key is not None:
        existing = await _find_replay(
            session, operation_type, resource_uuid, idempotency_key
        )
        if existing is not None:
            if commit:
                await session.commit()
            return existing, False, False
    if resource_uuid is not None:
        await lock_admission(session, resource_type, resource_uuid)
        if idempotency_key is not None:
            existing = await _find_replay(
                session, operation_type, resource_uuid, idempotency_key
            )
            if existing is not None:
                if commit:
                    await session.commit()
                return existing, False, False
        active = await _first_scalar(
            session, _active_operation_select(resource_type, resource_uuid)
        )
        if active is not None:
            if commit:
                await session.commit()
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
        await _finish(session, commit)
    except IntegrityError:
        await session.rollback()
        if idempotency_key is not None:
            existing = await _find_replay(
                session, operation_type, resource_uuid, idempotency_key
            )
            if existing is not None:
                if commit:
                    await session.commit()
                return existing, False, False
        if resource_uuid is not None:
            active = await _first_scalar(
                session, _active_operation_select(resource_type, resource_uuid)
            )
            if active is not None:
                if commit:
                    await session.commit()
                return active, False, True
        raise
    return operation, True, False


# --- transitions ---------------------------------------------------------------


async def start_operation(
    session,
    operation_id: int,
    lock_owner: str,
    lease_seconds: int = DEFAULT_OPERATION_LEASE_SECONDS,
    now: datetime = None,
    commit: bool = True,
):
    """CAS pending -> running, taking the execution lease for ``lock_owner``."""
    now = _utcnow() if now is None else now
    operation = await _first_scalar(
        session, _guarded_select(operation_id, EnumOperationStatus.pending)
    )
    if operation is None:
        if commit:
            await session.commit()
        return None
    operation.status = EnumOperationStatus.running
    operation.lock_owner = lock_owner
    operation.lock_expires_at = now + timedelta(seconds=int(lease_seconds))
    operation.updated_at = now
    await _finish(session, commit)
    return operation


async def complete_operation(
    session,
    operation_id: int,
    lock_owner: str,
    result_json: dict = None,
    now: datetime = None,
    commit: bool = True,
):
    """CAS running -> succeeded, guarded by ``lock_owner``; None = lease lost."""
    now = _utcnow() if now is None else now
    operation = await _first_scalar(
        session,
        _guarded_select(operation_id, EnumOperationStatus.running, lock_owner),
    )
    if operation is None:
        if commit:
            await session.commit()
        return None
    operation.status = EnumOperationStatus.succeeded
    operation.result_json = sanitize_json(result_json)
    operation.error_json = None
    operation.lock_owner = None
    operation.lock_expires_at = None
    operation.updated_at = now
    await _finish(session, commit)
    return operation


async def fail_operation(
    session,
    operation_id: int,
    lock_owner: str,
    error_json: dict = None,
    now: datetime = None,
    commit: bool = True,
):
    """CAS running -> failed, guarded by ``lock_owner``; None = lease lost."""
    now = _utcnow() if now is None else now
    operation = await _first_scalar(
        session,
        _guarded_select(operation_id, EnumOperationStatus.running, lock_owner),
    )
    if operation is None:
        if commit:
            await session.commit()
        return None
    operation.status = EnumOperationStatus.failed
    operation.error_json = sanitize_json(error_json)
    operation.lock_owner = None
    operation.lock_expires_at = None
    operation.updated_at = now
    await _finish(session, commit)
    return operation


# --- job_queue (the producer half of job_queue_ops.enqueue_job) -----------------


def _active_singleton_select(job_type: str, resource_key: str):
    return (
        select(JobQueue)
        .where(
            JobQueue.job_type == job_type,
            JobQueue.resource_key == resource_key,
            JobQueue.status.in_([EnumJobStatus.queued, EnumJobStatus.claimed]),
        )
        .order_by(JobQueue.id.asc())
        .limit(1)
    )


async def enqueue_job(
    session,
    job_type: str,
    payload_json: dict = None,
    resource_key: str = None,
    priority: int = 0,
    run_after: datetime = None,
    max_attempts: int = 5,
    commit: bool = True,
) -> tuple:
    """Enqueue a job and return ``(job, created)`` -- legacy's structure:
    singleton xact lock (blocking) + active-singleton dedupe when keyed, the
    INSERT, one commit; the IntegrityError branch rolls the session back."""
    if resource_key is not None:
        await session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": singleton_advisory_key(job_type, resource_key)},
        )
        existing = await _first_scalar(
            session, _active_singleton_select(job_type, resource_key)
        )
        if existing is not None:
            if commit:
                await session.commit()
            return existing, False

    job = JobQueue(
        uuid=str(uuid4()),
        job_type=job_type,
        payload_json=payload_json,
        priority=priority,
        resource_key=resource_key,
        max_attempts=max_attempts,
        status=EnumJobStatus.queued,
        # the app clock, as legacy: claim eligibility compares run_after
        # against an app-supplied now
        run_after=_utcnow() if run_after is None else run_after,
    )
    session.add(job)
    try:
        await _finish(session, commit)
    except IntegrityError:
        await session.rollback()
        if resource_key is None:
            raise
        existing = await _first_scalar(
            session, _active_singleton_select(job_type, resource_key)
        )
        if existing is None:
            raise
        if commit:
            await session.commit()
        return existing, False
    return job, True


__all__ = [
    "ACTIVE_STATUSES",
    "DEFAULT_OPERATION_LEASE_SECONDS",
    "MAX_IDEMPOTENCY_KEY_LENGTH",
    "OPERATIONS_ACTIVE_NAMESPACE",
    "active_operation_advisory_key",
    "api_lock_owner",
    "begin_operation",
    "complete_operation",
    "enqueue_job",
    "fail_operation",
    "idempotency_key_too_long",
    "lock_admission",
    "operation_location",
    "read_operation_headers",
    "sanitize_json",
    "start_operation",
]
