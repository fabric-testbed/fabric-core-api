"""Quotas operation producer (step 11c): the first adopter of the 11a
fabric_operations control plane, dual-mode per the step-11 plan.

Request flow (called by the quotas handlers AFTER authz and pre-validation):

* ``begin_operation`` admits exactly one operation per (Idempotency-Key,
  operation scope): a REPLAY returns the original recorded outcome instead
  of re-executing; an ACTIVE operation on the same quota returns 423 (the
  first cors_423 caller - the status was declared but never emitted).
* Sync default (unchanged contract): the mutation executes inline inside
  the operation record - start -> quotas_core execute (stage + flush) ->
  complete/fail. The mutation and the record's terminal transition share
  ONE commit, so state + outcome land atomically.
* ``Prefer: respond-async`` opts in to 202: the operation is admitted, a
  job_queue job (singleton per operation uuid) carries its handle, and the
  worker's ``quotas_job_handler`` drives the SAME record through the same
  quotas_core mutation. The caller polls Location: /admin/operations/{uuid}.

Headers are read via flask.request.headers (decorators.py precedent): the
spec declares no in:header parameters, strict_validation is off, and the
request-shape pins inspect only query/path.

This module stays lean (no people_utils/decorators import chain) because
worker.py imports it to register the job handler.
"""

import json
import os
import socket
from copy import deepcopy

from flask import request

from swagger_server.api_logger import consoleLogger, metricsLogger
from swagger_server.database.db import db
from swagger_server.database.job_queue_ops import enqueue_job
from swagger_server.database.models.operations import EnumOperationStatus, FabricOperation
from swagger_server.models.status200_ok_no_content import Status200OkNoContent, \
    Status200OkNoContentResults  # noqa: E501
from swagger_server.response_code.cors_response import _INDENT, cors_202, cors_400, cors_404, cors_409, \
    cors_423, cors_500, cors_response, delete_none
from swagger_server.response_code.operations_utils import DEFAULT_OPERATION_LEASE_SECONDS, \
    begin_operation, complete_operation, fail_operation, start_operation
from swagger_server.response_code.quotas_core import QuotaOperationError, execute_quota_create, \
    execute_quota_delete, execute_quota_update

# Constants
_SERVER_URL = os.getenv('CORE_API_SERVER_URL', '')

OPERATION_TYPE_CREATE = 'quotas_create'
OPERATION_TYPE_UPDATE = 'quotas_update'
OPERATION_TYPE_DELETE = 'quotas_delete'
OPERATIONS_RESOURCE_TYPE = 'quotas'

# job_queue job_type produced by Prefer: respond-async quotas mutations.
QUOTAS_JOB_TYPE = 'quotas_operation'

# operation_type -> quotas_core executor(resource_uuid, payload) -> body dict
_EXECUTORS = {
    OPERATION_TYPE_CREATE: lambda resource_uuid, payload: execute_quota_create(payload),
    OPERATION_TYPE_UPDATE: lambda resource_uuid, payload: execute_quota_update(resource_uuid, payload),
    OPERATION_TYPE_DELETE: lambda resource_uuid, payload: execute_quota_delete(resource_uuid),
}


# Idempotency-Key cap for the quotas writers (step 17f-1, parity-cases Q5).
# The key is indexed by uq_fabric_operations_idem_*; past the btree row limit
# (~2.7 kB) the admission INSERT raised ProgramLimitExceeded and the handler
# answered 500. Counted in characters, after the strip.
MAX_IDEMPOTENCY_KEY_LENGTH = 255


class QuotaOperationTerminalTransitionError(RuntimeError):
    """Raised when the executor lost its operation lease before recording outcome."""


def read_operation_headers() -> tuple:
    """(Idempotency-Key value or None, Prefer contains respond-async)."""
    idempotency_key = request.headers.get('Idempotency-Key')
    if idempotency_key is not None:
        idempotency_key = idempotency_key.strip() or None
    prefer = request.headers.get('Prefer', '')
    respond_async = 'respond-async' in [token.strip().casefold() for token in prefer.split(',')]
    return idempotency_key, respond_async


def operation_location(operation_uuid: str) -> str:
    return '{0}/admin/operations/{1}'.format(_SERVER_URL, operation_uuid)


def _json_response(status_code: int, body: dict) -> cors_response:
    """Serialize a stored/plain dict body exactly like cors_200 serializes
    model.to_dict() output (indent mode retains nulls; compact mode strips)."""
    payload = deepcopy(body)
    return cors_response(
        req=request,
        status_code=status_code,
        body=json.dumps(payload, indent=_INDENT, sort_keys=True)
        if _INDENT != 0 else json.dumps(delete_none(payload), sort_keys=True),
    )


def _accepted_response(operation: FabricOperation) -> cors_response:
    """202 + Location for an admitted (or still in-flight replayed) operation."""
    location = operation_location(operation.uuid)
    result = Status200OkNoContentResults()
    result.details = ("Quotas operation '{0}' accepted (status = '{1}'); poll {2}").format(
        operation.uuid, operation.status.name if operation.status else None, location)
    response = Status200OkNoContent()
    response.results = [result]
    response.size = len(response.results)
    response.status = 202
    response.type = 'no_content'
    return cors_202(response_body=response, location=location)


def _error_response(status_code: int, details: str) -> cors_response:
    if status_code == 400:
        return cors_400(details=details)
    if status_code == 404:
        return cors_404(details=details)
    if status_code == 409:
        return cors_409(details=details)
    consoleLogger.error(details)
    return cors_500(details=details)


def _replay_response(operation: FabricOperation) -> cors_response:
    """Reproduce the recorded outcome of a replayed Idempotency-Key.

    succeeded -> the captured 200 body; failed -> the captured error status +
    details; still in flight -> 202 + Location (an async retry); cancelled ->
    400 (the caller must mint a new key); needs_reconciliation -> 500 with
    the operation handle (outcome unknown - operator territory).
    """
    location = operation_location(operation.uuid)
    if operation.status is EnumOperationStatus.succeeded:
        result_json = operation.result_json if isinstance(operation.result_json, dict) else {}
        body = result_json.get('response_body')
        if isinstance(body, dict):
            return _json_response(200, body)
        # size-capped or legacy record without a captured body
        return _json_response(200, {
            'results': [{'details': "Quotas operation '{0}' previously succeeded; result body "
                                    "unavailable, inspect {1}".format(operation.uuid, location)}],
            'size': 1, 'status': 200, 'type': 'no_content'})
    if operation.status in (EnumOperationStatus.pending, EnumOperationStatus.running):
        return _accepted_response(operation)
    if operation.status is EnumOperationStatus.failed:
        error_json = operation.error_json if isinstance(operation.error_json, dict) else {}
        status_code = error_json.get('http_status') if isinstance(error_json.get('http_status'), int) else 500
        details = error_json.get('details') or \
            "Quotas operation '{0}' previously failed; inspect {1}".format(operation.uuid, location)
        return _error_response(status_code, details)
    if operation.status is EnumOperationStatus.cancelled:
        return cors_400(details="Quotas operation '{0}' was cancelled by an administrator; "
                                "retry with a new Idempotency-Key".format(operation.uuid))
    # needs_reconciliation: the executor died mid-flight; outcome unknown
    return _error_response(
        500,
        "Quotas operation '{0}' outcome is unknown (needs reconciliation); "
        "inspect {1}".format(operation.uuid, location),
    )


def _api_lock_owner() -> str:
    """Identify this request process as ``api:host:pid`` for operation leases."""
    return 'api:{0}:{1}'.format(socket.gethostname(), os.getpid())


def _terminal_transition_lost_details(operation: FabricOperation) -> str:
    return ("Quotas operation '{0}' lost its execution lease before recording the "
            "outcome; inspect {1}").format(operation.uuid, operation_location(operation.uuid))


def replay_quota_operation_if_present(operation_type: str, resource_uuid):
    """Return an Idempotency-Key replay response for a previously admitted
    operation, without creating a new operation.

    DELETE needs this before its existence pre-check: once a delete succeeds the
    quota row is gone, but retrying the same Idempotency-Key must still replay
    the recorded 200 instead of short-circuiting to 404.
    """
    idempotency_key, _respond_async = read_operation_headers()
    if idempotency_key is None:
        return None
    operation = FabricOperation.query.filter_by(
        operation_type=operation_type,
        resource_uuid=resource_uuid,
        idempotency_key=idempotency_key,
    ).one_or_none()
    if operation is None:
        return None
    return _replay_response(operation)


def execute_quota_operation(operation: FabricOperation, lock_owner: str) -> tuple:
    """Drive a running operation through the quotas_core mutation.

    Returns ``(http_status, body_or_details)``. The staged mutation and the
    record's terminal transition share one commit; a domain error rolls the
    staged mutation back and records the failure on the operation. Never
    raises for domain outcomes - the operation record IS the outcome.
    """
    executor = _EXECUTORS[operation.operation_type]
    payload = operation.request_json if isinstance(operation.request_json, dict) else {}
    try:
        body = executor(operation.resource_uuid, payload)
        completed = complete_operation(
            operation.id, lock_owner,
            result_json={'http_status': 200, 'response_body': body},
            commit=False,
        )
        if completed is None:
            db.session.rollback()
            raise QuotaOperationTerminalTransitionError(
                _terminal_transition_lost_details(operation))
        db.session.commit()
        # metrics log - Quotas operation succeeded:
        # 2026-07-12 12:00:00,000 Quotas operation opn:feed-beef quotas_create succeeded by usr:...
        metricsLogger.info('Quotas operation opn:{0} {1} succeeded by usr:{2}'.format(
            operation.uuid, operation.operation_type, operation.requested_by_uuid or 'token'))
        return 200, body
    except QuotaOperationTerminalTransitionError:
        raise
    except QuotaOperationError as exc:
        db.session.rollback()
        failed = fail_operation(
            operation.id, lock_owner,
            error_json={'http_status': exc.http_status, 'details': exc.details},
            commit=False,
        )
        if failed is None:
            db.session.rollback()
            raise QuotaOperationTerminalTransitionError(
                _terminal_transition_lost_details(operation))
        db.session.commit()
        consoleLogger.error('Quotas operation opn:{0} {1} failed ({2}): {3}'.format(
            operation.uuid, operation.operation_type, exc.http_status, exc.details))
        return exc.http_status, exc.details
    except Exception as exc:
        db.session.rollback()
        details = 'Oops! something went wrong with {0}(): {1}'.format(operation.operation_type, exc)
        failed = fail_operation(
            operation.id, lock_owner,
            error_json={'http_status': 500, 'details': details},
            commit=False,
        )
        if failed is None:
            db.session.rollback()
            raise QuotaOperationTerminalTransitionError(
                _terminal_transition_lost_details(operation))
        db.session.commit()
        consoleLogger.error(details)
        return 500, details


def run_quota_operation(operation_type: str, resource_uuid, requested_by_uuid, payload: dict) -> cors_response:
    """Admit and (sync) execute or (async) enqueue one quotas mutation."""
    idempotency_key, respond_async = read_operation_headers()
    if idempotency_key is not None and len(idempotency_key) > MAX_IDEMPOTENCY_KEY_LENGTH:
        # refused before admission: no operation row, no job, in either mode
        details = "Quotas: Idempotency-Key exceeds {0} characters".format(MAX_IDEMPOTENCY_KEY_LENGTH)
        consoleLogger.error(details)
        return cors_400(details=details)
    # async admits with commit=False so the operation row and its job_queue
    # job land in ONE commit (enqueue_job below) - no orphaned-pending window
    # between "operation admitted" and "job exists" (the pending-TTL sweep
    # would otherwise be the only recovery for a crash between two commits)
    operation, created, conflict = begin_operation(
        operation_type=operation_type,
        resource_type=OPERATIONS_RESOURCE_TYPE,
        resource_uuid=resource_uuid,
        requested_by_uuid=requested_by_uuid,
        idempotency_key=idempotency_key,
        request_json=payload,
        commit=not respond_async,
    )
    if not created and not conflict:
        return _replay_response(operation)
    if conflict:
        details = ("Quotas: uuid = '{0}' has an active operation '{1}' (status = '{2}'); "
                   "retry after it completes - inspect {3}").format(
            resource_uuid, operation.uuid, operation.status.name if operation.status else None,
            operation_location(operation.uuid))
        consoleLogger.error(details)
        return cors_423(details=details)
    if respond_async:
        enqueue_job(
            QUOTAS_JOB_TYPE,
            payload_json={'operation_uuid': operation.uuid},
            resource_key=operation.uuid,
        )
        # ^ commit=True: persists the admitted operation AND its job atomically
        return _accepted_response(operation)
    lock_owner = _api_lock_owner()
    started = start_operation(operation.id, lock_owner, lease_seconds=DEFAULT_OPERATION_LEASE_SECONDS)
    if started is None:
        # the freshly admitted record is no longer pending (admin cancel race)
        db.session.expire_all()
        refreshed = FabricOperation.query.filter_by(uuid=operation.uuid).one_or_none()
        return _replay_response(refreshed if refreshed is not None else operation)
    try:
        status_code, body_or_details = execute_quota_operation(operation, lock_owner)
    except QuotaOperationTerminalTransitionError as exc:
        return _error_response(500, str(exc))
    if status_code == 200:
        return _json_response(200, body_or_details)
    return _error_response(status_code, body_or_details)


def quotas_job_handler(application, job) -> None:
    """job_queue handler for QUOTAS_JOB_TYPE jobs (Prefer: respond-async).

    Domain outcomes (success OR deterministic failure) are recorded on the
    operation record and the job succeeds - retrying a mutation whose failure
    is deterministic just repeats it, and mid-flight recovery belongs to the
    lease + sweep, not job retry. The handler raises only for infrastructure
    problems (missing payload/operation) so the consumer's retry/backoff and
    dead-letter still cover genuinely broken jobs.
    """
    payload = job.payload_json or {}
    operation_uuid = payload.get('operation_uuid')
    if not operation_uuid:
        raise ValueError('quotas_operation job id={0} has no operation_uuid'.format(job.id))
    operation = FabricOperation.query.filter_by(uuid=operation_uuid).one_or_none()
    if operation is None:
        raise ValueError('quotas_operation job id={0}: no operation uuid={1}'.format(
            job.id, operation_uuid))
    lock_owner = job.locked_by or 'worker:{0}:{1}'.format(socket.gethostname(), os.getpid())
    started = start_operation(operation.id, lock_owner, lease_seconds=DEFAULT_OPERATION_LEASE_SECONDS)
    if started is None:
        # cancelled before execution, swept, or already driven by another
        # claimer - the operation record already tells the caller why
        consoleLogger.info(
            'Quotas operation opn:{0} not started by job id={1} (status = {2})'.format(
                operation.uuid, job.id,
                operation.status.name if operation.status else None))
        return
    execute_quota_operation(operation, lock_owner)
