"""Async quotas readers, the quotas_core mutations and the dual-mode producer
-- step 17 domain 5 (17f-3).

Ported from response_code/quotas_controller.py (the reads and the POST
pre-validation), quotas_core.py (the three mutations) and the API half of
quotas_operations.py (``run_quota_operation``, ``execute_quota_operation``,
the replay / accepted / error responses). All three legacy modules are
unchanged; the import fence forbids them, so they are re-homed here and the
control-plane primitives live in ``fabric_api.services.operations``.

**Transactions, as legacy (A4(d); parity-cases §3).** A sync write is three
commits on ``fabric_operations``, on the request's own session:

1. admission -- the auth reads, the handler's pre-check, the replay lookups,
   the admission lock (PUT/DELETE) and the ``pending`` INSERT, committed by
   ``begin_operation(commit=True)``, which releases the lock;
2. ``start_operation`` -- pending -> running with the lease, committed;
3. the mutation, staged and FLUSHED by ``execute_quota_*``, and the
   terminal transition (``complete_operation``/``fail_operation`` with
   ``commit=False``) -- ONE commit carries both. A domain error rolls the
   staged mutation back first, so a refusal still records a ``failed`` row.

A managed service token's ``last_used_at`` stamp is written before all of
that, in its own session (``deps.auth`` -> ``record_managed_token_use``).
An async write is ``begin_operation(commit=False)`` (flush only, the lock
held) + ``enqueue_job`` whose one commit lands the operation and the job.
The legacy worker drains the job (A4(c)).

**Where legacy re-read a row after a commit.** Flask-SQLAlchemy expires
every instance on commit; this app's sessions do not. Two re-reads change
answers and are reproduced with an explicit refresh:

* the executor reads ``request_json`` back FROM THE DATABASE after the
  lease commit -- the JSONB round trip normalizes numbers (``-0.0`` comes
  back ``0.0``; parity-cases §12.4 is the same road), and both the stored
  quota and a POST's 200 body are built from the re-read payload;
* the 202's ``status = '<name>'`` is read after the enqueue commit.

**Quirks reproduced on purpose** (O4; parity-cases §8): Q3 PUT admitted
before its body checks, Q7 replay ignores body and caller, Q8 the
401-on-list / 403-elsewhere deny split, Q9 token writes carry no
requested_by, Q10 ``respond-async;wait=5`` is sync, Q11 same-value PUT bumps
``updated_at``, Q12 POST's dead limit check, Q13 ``project_uuid=""`` lists
everything, Q14 ``people.active`` never consulted, Q15 the 202's
``message: "No Content"``, Q17 the page-floored offset. Q16
(``print(id_source)``) is dropped: stdout only, never on the wire.
"""

import math
from copy import deepcopy
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import raiseload

from swagger_server.api_logger import consoleLogger, metricsLogger
from swagger_server.database.models.operations import (
    EnumOperationStatus,
    FabricOperation,
)
from swagger_server.database.models.projects import FabricProjects
from swagger_server.database.models.quotas import (
    EnumResourceTypes,
    EnumResourceUnits,
    FabricQuotas,
)

from fabric_api import config, responses
from fabric_api.services import operations as ops

OPERATION_TYPE_CREATE = "quotas_create"
OPERATION_TYPE_UPDATE = "quotas_update"
OPERATION_TYPE_DELETE = "quotas_delete"
OPERATIONS_RESOURCE_TYPE = "quotas"
# job_queue job_type the legacy worker's quotas_job_handler consumes
QUOTAS_JOB_TYPE = "quotas_operation"

DENIED_DETAILS = (
    "Permission Denied: must be fabric service user or fabric facility operator"
)

_RESOURCE_TYPE_NAMES = [x.name for x in EnumResourceTypes]
_RESOURCE_UNIT_NAMES = [x.name for x in EnumResourceUnits]


# --- the guard ------------------------------------------------------------------


def may_access(identity) -> bool:
    """``id_source is IdSourceEnum.SERVICES.value or
    api_user.is_facility_operator()`` -- the same test on all five ops.
    The token class is the claim source (an equality: legacy's ``is`` holds
    only because both sides are the enum's own string); the role test does
    not consult ``people.active`` (Q14)."""
    return identity.source == "token-services" or identity.is_facility_operator()


def requested_by(identity):
    """``str(api_user.uuid) if api_user and api_user.uuid else None`` -- NULL
    for every token and an unknown sub (Q9)."""
    return identity.person_uuid or None


# --- shapes ----------------------------------------------------------------------


def quota_one(row: FabricQuotas) -> dict:
    return {
        "created_at": row.created_at.isoformat(),
        "project_uuid": row.project_uuid,
        "quota_limit": row.quota_limit,
        "quota_used": row.quota_used,
        "resource_type": {
            "name": row.resource_type.name,
            "value": row.resource_type.value,
        },
        "resource_unit": row.resource_unit.value,
        "updated_at": row.updated_at.isoformat(),
        "uuid": row.uuid,
    }


def quota_details_dict(row: FabricQuotas) -> dict:
    """quotas.details body for one quota (quotas_core / quotas_uuid_get)."""
    return {
        "results": [quota_one(row)],
        "size": 1,
        "status": 200,
        "type": "quotas.details",
    }


def no_content_dict(details: str) -> dict:
    """quotas_core.no_content_dict (no ``message`` key: stored and replayed
    as built)."""
    return {
        "results": [{"details": details}],
        "size": 1,
        "status": 200,
        "type": "no_content",
    }


async def _one_or_none(session, stmt):
    """``Query.one_or_none()``: a duplicate is MultipleResultsFound -> 500 (Q6)."""
    return (await session.execute(stmt)).scalars().one_or_none()


def _project_select(project_uuid):
    return (
        select(FabricProjects)
        .where(FabricProjects.uuid == project_uuid)
        .options(raiseload("*"))
    )


def _quota_select(uuid):
    return select(FabricQuotas).where(FabricQuotas.uuid == uuid)


# --- quotas_get / quotas_uuid_get --------------------------------------------------


class QuotaReadNotFound(Exception):
    def __init__(self, details: str):
        super().__init__(details)
        self.details = details


async def list_quotas(session, offset: int, limit: int, project_uuid) -> dict:
    page = int((offset + limit) / limit)
    if project_uuid:
        project = await _one_or_none(session, _project_select(project_uuid))
        if project is None:
            raise QuotaReadNotFound(
                "No match for Project with uuid = '{0}'".format(project_uuid)
            )
        filters = [FabricQuotas.project_uuid == project.uuid]
    else:
        # legacy: `FabricQuotas.project_uuid is not None` is the Python
        # literal True -- no SQL predicate at all
        filters = []
    rows = (
        (
            await session.execute(
                select(FabricQuotas)
                .where(*filters)
                # Q1 (17f-1): pg_enum order, then id
                .order_by(FabricQuotas.resource_type, FabricQuotas.id)
                .limit(limit)
                .offset((page - 1) * limit)
            )
        )
        .scalars()
        .all()
    )
    total = (
        await session.scalar(
            select(func.count()).select_from(FabricQuotas).where(*filters)
        )
    ) or 0
    results = [quota_one(row) for row in rows]
    # flask_sqlalchemy Pagination: pages = ceil(total / per_page), 0 when
    # total is 0; has_next = page < pages; has_prev = page > 1
    pages = -(-total // limit) if total else 0
    has_next = page < pages
    has_prev = page > 1
    server_url = config.server_url()
    base = (
        "{0}/quotas?".format(server_url)
        if not project_uuid
        else "{0}/quotas?project_uuid={1}&".format(server_url, project_uuid)
    )
    url_offset_limit = "{0}offset={1}&limit={2}"
    links = {
        "first": url_offset_limit.format(base, 0, limit) if pages > 0 else None,
        "last": url_offset_limit.format(base, int((pages - 1) * limit), limit)
        if pages > 0
        else None,
        "next": url_offset_limit.format(base, int(offset + limit), limit)
        if has_next
        else None,
        "prev": url_offset_limit.format(base, int(offset - limit), limit)
        if has_prev
        else None,
    }
    return {
        "limit": limit,
        "links": links,
        "offset": offset,
        "results": results,
        "size": len(results),
        "status": 200,
        "total": total,
        "type": "quotas",
    }


async def find_quota(session, uuid):
    return await _one_or_none(session, _quota_select(uuid))


def quota_not_found_details(uuid) -> str:
    return "No match for Quota with uuid = '{0}'".format(uuid)


# --- quotas_post pre-validation (the controller, before admission) -----------------


class QuotaPreValidationError(Exception):
    def __init__(self, status: int, details: str, log: bool):
        super().__init__(details)
        self.status = status
        self.details = details
        self.log = log


async def prevalidate_post(session, payload: dict) -> None:
    """quotas_controller.quotas_post's checks, in its order: project (400
    empty / 404 missing), limit (dead for every number, Q12), type, unit.
    Raises before any operation row; logs the 400s as legacy does."""
    project_uuid = payload.get("project_uuid")
    if project_uuid and len(project_uuid) != 0:
        if await _one_or_none(session, _project_select(project_uuid)) is None:
            raise QuotaPreValidationError(
                404,
                "No match for Project with uuid = '{0}'".format(project_uuid),
                log=False,
            )
    else:
        raise QuotaPreValidationError(
            400, "Quotas POST: provide a valid project uuid", log=True
        )
    quota_limit = payload.get("quota_limit")
    if not quota_limit and not math.isclose(float(quota_limit), 0.0):
        raise QuotaPreValidationError(
            400, "Quotas POST: provide a valid quota limit", log=True
        )
    resource_type = payload.get("resource_type")
    if not resource_type or str(resource_type).casefold() not in _RESOURCE_TYPE_NAMES:
        raise QuotaPreValidationError(
            400, "Quotas POST: provide a valid resource_type", log=True
        )
    resource_unit = payload.get("resource_unit")
    if not resource_unit or str(resource_unit).casefold() not in _RESOURCE_UNIT_NAMES:
        raise QuotaPreValidationError(
            400, "Quotas POST: provide a valid resource_unit", log=True
        )


# --- quotas_core, async --------------------------------------------------------------


class QuotaOperationError(Exception):
    """Base domain error; http_status maps to the legacy response vocabulary."""

    http_status = 500

    def __init__(self, details: str):
        super().__init__(details)
        self.details = details


class QuotaValidationError(QuotaOperationError):
    http_status = 400


class QuotaNotFoundError(QuotaOperationError):
    http_status = 404


class QuotaConflictError(QuotaOperationError):
    http_status = 409


class QuotaOperationTerminalTransitionError(RuntimeError):
    """The executor lost its operation lease before recording the outcome."""


async def _require_project(session, project_uuid):
    if not project_uuid or len(str(project_uuid)) == 0:
        raise QuotaValidationError("Quotas: provide a valid project uuid")
    project = await _one_or_none(session, _project_select(project_uuid))
    if project is None:
        raise QuotaNotFoundError(
            "No match for Project with uuid = '{0}'".format(project_uuid)
        )
    return project


def _validate_resource_type(value):
    if not value or str(value).casefold() not in _RESOURCE_TYPE_NAMES:
        raise QuotaValidationError("Quotas: provide a valid resource_type")
    return EnumResourceTypes[str(value).casefold()]


def _validate_resource_unit(value):
    if not value or str(value).casefold() not in _RESOURCE_UNIT_NAMES:
        raise QuotaValidationError("Quotas: provide a valid resource_unit")
    return EnumResourceUnits[str(value).casefold()]


def _conflict_details(project_uuid, resource_type, resource_unit) -> str:
    return (
        "Quotas: a quota for project_uuid = '{0}' with resource_type = '{1}' and "
        "resource_unit = '{2}' already exists"
    ).format(project_uuid, resource_type, resource_unit)


async def execute_quota_create(session, payload: dict) -> dict:
    """Stage a new quota row; returns the quotas.details body (no commit)."""
    await _require_project(session, payload.get("project_uuid"))
    if payload.get("quota_limit") is None:
        raise QuotaValidationError("Quotas: provide a valid quota limit")
    _validate_resource_type(payload.get("resource_type"))
    _validate_resource_unit(payload.get("resource_unit"))
    now = datetime.now(timezone.utc)
    row = FabricQuotas()
    row.created_at = now
    row.project_uuid = payload.get("project_uuid")
    row.quota_limit = payload.get("quota_limit")
    row.quota_used = payload.get("quota_used") if payload.get("quota_used") else 0.0
    row.resource_type = _validate_resource_type(payload.get("resource_type"))
    row.resource_unit = _validate_resource_unit(payload.get("resource_unit"))
    row.updated_at = now
    row.uuid = str(uuid4())
    # the 409 names the canonical names; captured before the flush (an async
    # session cannot lazy-load after the rollback)
    attempted = (row.project_uuid, row.resource_type.name, row.resource_unit.name)
    body = quota_details_dict(row)
    session.add(row)
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        raise QuotaConflictError(_conflict_details(*attempted))
    return body


async def execute_quota_update(session, uuid: str, payload: dict) -> dict:
    """Stage legacy PUT field updates; returns the no_content body (no commit).
    Floats only for the numbers (the codegen coercion already made every
    HTTP number a float, Q4); None/'' skipped; a modified row -- even to the
    same value -- gets a fresh updated_at (Q11).

    populate_existing: the router loaded this row before admission, and the
    session does not expire on commit. Legacy's session expires at the
    admission and lease commits, so its executor reads the row afresh; without
    the refresh a PUT that sets a column back to its pre-admission value, after
    another request committed a different one, would be skipped by the unit of
    work (200, write lost) and Q2's attempted key would name stale values."""
    row = await _one_or_none(
        session, _quota_select(uuid).execution_options(populate_existing=True)
    )
    if row is None:
        raise QuotaNotFoundError(quota_not_found_details(uuid))
    modified = False
    project_uuid = payload.get("project_uuid")
    if project_uuid not in (None, ""):
        await _require_project(session, project_uuid)
        row.project_uuid = project_uuid
        modified = True
    if isinstance(payload.get("quota_limit"), float):
        row.quota_limit = payload.get("quota_limit")
        modified = True
    if isinstance(payload.get("quota_used"), float):
        row.quota_used = payload.get("quota_used")
        modified = True
    resource_type = payload.get("resource_type")
    if resource_type not in (None, ""):
        row.resource_type = _validate_resource_type(resource_type)
        modified = True
    resource_unit = payload.get("resource_unit")
    if resource_unit not in (None, ""):
        row.resource_unit = _validate_resource_unit(resource_unit)
        modified = True
    row_uuid = str(row.uuid)
    if modified:
        row.updated_at = datetime.now(timezone.utc)
        # Q2 (17f-1): the ATTEMPTED key, captured before the flush
        attempted = (row.project_uuid, row.resource_type.name, row.resource_unit.name)
        try:
            await session.flush()
        except IntegrityError:
            await session.rollback()
            raise QuotaConflictError(_conflict_details(*attempted))
    return no_content_dict(
        "Quotas: '{0}' has been successfully updated".format(row_uuid)
    )


async def execute_quota_delete(session, uuid: str) -> dict:
    """Stage a quota delete; returns the no_content body (no commit). Read
    afresh, as legacy's expired session does (see execute_quota_update)."""
    row = await _one_or_none(
        session, _quota_select(uuid).execution_options(populate_existing=True)
    )
    if row is None:
        raise QuotaNotFoundError(quota_not_found_details(uuid))
    details = "Quota: '{0}' has been successfully deleted".format(str(row.uuid))
    await session.delete(row)
    await session.flush()
    return no_content_dict(details)


async def _execute_create(session, resource_uuid, payload):
    return await execute_quota_create(session, payload)


async def _execute_update(session, resource_uuid, payload):
    return await execute_quota_update(session, resource_uuid, payload)


async def _execute_delete(session, resource_uuid, payload):
    return await execute_quota_delete(session, resource_uuid)


_EXECUTORS = {
    OPERATION_TYPE_CREATE: _execute_create,
    OPERATION_TYPE_UPDATE: _execute_update,
    OPERATION_TYPE_DELETE: _execute_delete,
}


# --- responses (quotas_operations.py) ---------------------------------------------------


def json_response(request, status_code: int, body: dict):
    """A stored/plain dict body serialized exactly like cors_200 (indent mode
    keeps nulls, compact strips them)."""
    return responses.success(request, deepcopy(body), status_code=status_code)


def error_response(request, status_code: int, details: str):
    """quotas_operations._error_response: 400/404/409 as themselves, anything
    else logged and answered as the generic 500."""
    if status_code == 400:
        return responses.error(request, 400, "Bad Request", details)
    if status_code == 404:
        return responses.error(request, 404, "Not Found", details)
    if status_code == 409:
        return responses.error(request, 409, "Conflict", details)
    consoleLogger.error(details)
    return responses.error(request, 500, "Internal Server Error", details)


def accepted_response(request, operation_uuid: str, status):
    """202 + Location for an admitted (or still in-flight replayed) operation.
    The codegen Status200OkNoContentResults default ``message`` rides along
    (Q15)."""
    location = ops.operation_location(operation_uuid)
    body = {
        "results": [
            {
                "details": (
                    "Quotas operation '{0}' accepted (status = '{1}'); poll {2}"
                ).format(operation_uuid, status.name if status else None, location),
                "message": "No Content",
            }
        ],
        "size": 1,
        "status": 202,
        "type": "no_content",
    }
    response = responses.success(request, body, status_code=202)
    response.headers["Location"] = location
    return response


def replay_response(request, operation: FabricOperation):
    """The recorded outcome of a replayed Idempotency-Key: succeeded -> the
    stored 200 body; pending/running -> 202; failed -> the stored status;
    cancelled -> 400; needs_reconciliation -> 500."""
    location = ops.operation_location(operation.uuid)
    if operation.status is EnumOperationStatus.succeeded:
        result_json = (
            operation.result_json if isinstance(operation.result_json, dict) else {}
        )
        body = result_json.get("response_body")
        if isinstance(body, dict):
            return json_response(request, 200, body)
        return json_response(
            request,
            200,
            {
                "results": [
                    {
                        "details": "Quotas operation '{0}' previously succeeded; result body "
                        "unavailable, inspect {1}".format(operation.uuid, location)
                    }
                ],
                "size": 1,
                "status": 200,
                "type": "no_content",
            },
        )
    if operation.status in (EnumOperationStatus.pending, EnumOperationStatus.running):
        return accepted_response(request, operation.uuid, operation.status)
    if operation.status is EnumOperationStatus.failed:
        error_json = (
            operation.error_json if isinstance(operation.error_json, dict) else {}
        )
        status_code = (
            error_json.get("http_status")
            if isinstance(error_json.get("http_status"), int)
            else 500
        )
        details = error_json.get(
            "details"
        ) or "Quotas operation '{0}' previously failed; inspect {1}".format(
            operation.uuid, location
        )
        return error_response(request, status_code, details)
    if operation.status is EnumOperationStatus.cancelled:
        return responses.error(
            request,
            400,
            "Bad Request",
            "Quotas operation '{0}' was cancelled by an administrator; "
            "retry with a new Idempotency-Key".format(operation.uuid),
        )
    return error_response(
        request,
        500,
        "Quotas operation '{0}' outcome is unknown (needs reconciliation); "
        "inspect {1}".format(operation.uuid, location),
    )


def _terminal_transition_lost_details(operation_uuid: str) -> str:
    return (
        "Quotas operation '{0}' lost its execution lease before recording the "
        "outcome; inspect {1}"
    ).format(operation_uuid, ops.operation_location(operation_uuid))


# --- the producer ---------------------------------------------------------------------


async def replay_quota_operation_if_present(
    request, session, operation_type, resource_uuid
):
    """DELETE's replay BEFORE its 404 pre-check: a retried key replays the
    recorded 200 after the row is gone. Not capped (a lookup cannot fail)."""
    idempotency_key, _respond_async = ops.read_operation_headers(request)
    if idempotency_key is None:
        return None
    operation = await _one_or_none(
        session,
        select(FabricOperation).where(
            FabricOperation.operation_type == operation_type,
            FabricOperation.resource_uuid == resource_uuid,
            FabricOperation.idempotency_key == idempotency_key,
        ),
    )
    if operation is None:
        return None
    return replay_response(request, operation)


async def execute_quota_operation(session, operation: FabricOperation, lock_owner: str):
    """Drive a running operation through the mutation; ``(status, body or
    details)``. Mutation + terminal transition share one commit; a domain
    error rolls the mutation back and records ``failed``."""
    # legacy reads the row back after the lease commit (expire-on-commit):
    # request_json takes the JSONB round trip before the executor sees it
    await session.refresh(operation)
    operation_id = operation.id
    operation_uuid = operation.uuid
    operation_type = operation.operation_type
    requested_by_uuid = operation.requested_by_uuid
    executor = _EXECUTORS[operation_type]
    payload = operation.request_json if isinstance(operation.request_json, dict) else {}
    try:
        body = await executor(session, operation.resource_uuid, payload)
        completed = await ops.complete_operation(
            session,
            operation_id,
            lock_owner,
            result_json={"http_status": 200, "response_body": body},
            commit=False,
        )
        if completed is None:
            await session.rollback()
            raise QuotaOperationTerminalTransitionError(
                _terminal_transition_lost_details(operation_uuid)
            )
        await session.commit()
        metricsLogger.info(
            "Quotas operation opn:{0} {1} succeeded by usr:{2}".format(
                operation_uuid, operation_type, requested_by_uuid or "token"
            )
        )
        return 200, body
    except QuotaOperationTerminalTransitionError:
        raise
    except QuotaOperationError as exc:
        await session.rollback()
        failed = await ops.fail_operation(
            session,
            operation_id,
            lock_owner,
            error_json={"http_status": exc.http_status, "details": exc.details},
            commit=False,
        )
        if failed is None:
            await session.rollback()
            raise QuotaOperationTerminalTransitionError(
                _terminal_transition_lost_details(operation_uuid)
            )
        await session.commit()
        consoleLogger.error(
            "Quotas operation opn:{0} {1} failed ({2}): {3}".format(
                operation_uuid, operation_type, exc.http_status, exc.details
            )
        )
        return exc.http_status, exc.details
    except Exception as exc:
        await session.rollback()
        details = "Oops! something went wrong with {0}(): {1}".format(
            operation_type, exc
        )
        failed = await ops.fail_operation(
            session,
            operation_id,
            lock_owner,
            error_json={"http_status": 500, "details": details},
            commit=False,
        )
        if failed is None:
            await session.rollback()
            raise QuotaOperationTerminalTransitionError(
                _terminal_transition_lost_details(operation_uuid)
            )
        await session.commit()
        consoleLogger.error(details)
        return 500, details


async def run_quota_operation(
    request,
    session,
    operation_type: str,
    resource_uuid,
    requested_by_uuid,
    payload: dict,
):
    """Admit and (sync) execute or (async) enqueue one quotas mutation."""
    idempotency_key, respond_async = ops.read_operation_headers(request)
    if ops.idempotency_key_too_long(idempotency_key):
        # refused before admission: no operation row, no job, in either mode
        details = "Quotas: Idempotency-Key exceeds {0} characters".format(
            ops.MAX_IDEMPOTENCY_KEY_LENGTH
        )
        consoleLogger.error(details)
        return responses.error(request, 400, "Bad Request", details)
    # A4(d): async admits with commit=False so the operation row and its job
    # land in ONE commit (enqueue_job below)
    operation, created, conflict = await ops.begin_operation(
        session,
        operation_type=operation_type,
        resource_type=OPERATIONS_RESOURCE_TYPE,
        resource_uuid=resource_uuid,
        requested_by_uuid=requested_by_uuid,
        idempotency_key=idempotency_key,
        request_json=payload,
        commit=not respond_async,
    )
    if not created and not conflict:
        return replay_response(request, operation)
    if conflict:
        details = (
            "Quotas: uuid = '{0}' has an active operation '{1}' (status = '{2}'); "
            "retry after it completes - inspect {3}"
        ).format(
            resource_uuid,
            operation.uuid,
            operation.status.name if operation.status else None,
            ops.operation_location(operation.uuid),
        )
        consoleLogger.error(details)
        return responses.error(request, 423, "Locked", details)
    if respond_async:
        operation_uuid = operation.uuid
        await ops.enqueue_job(
            session,
            QUOTAS_JOB_TYPE,
            payload_json={"operation_uuid": operation_uuid},
            resource_key=operation_uuid,
        )
        # ^ commit=True: the admitted operation AND its job, atomically.
        # Legacy reads the status back after that commit.
        await session.refresh(operation)
        return accepted_response(request, operation.uuid, operation.status)
    lock_owner = ops.api_lock_owner()
    operation_uuid = operation.uuid
    started = await ops.start_operation(
        session,
        operation.id,
        lock_owner,
        lease_seconds=ops.DEFAULT_OPERATION_LEASE_SECONDS,
    )
    if started is None:
        # the freshly admitted record is no longer pending (admin cancel race)
        refreshed = await _one_or_none(
            session,
            select(FabricOperation)
            .where(FabricOperation.uuid == operation_uuid)
            .execution_options(populate_existing=True),
        )
        return replay_response(
            request, refreshed if refreshed is not None else operation
        )
    try:
        status_code, body_or_details = await execute_quota_operation(
            session, operation, lock_owner
        )
    except QuotaOperationTerminalTransitionError as exc:
        return error_response(request, 500, str(exc))
    if status_code == 200:
        return json_response(request, 200, body_or_details)
    return error_response(request, status_code, body_or_details)
