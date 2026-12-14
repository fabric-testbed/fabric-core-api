"""Admin operations API (step 11b): operator surface over the 11a
fabric_operations control plane.

Reads: list (status/operation_type/resource_uuid filters, newest first) and
get-by-uuid, mirroring /admin/tasks authz (cookie-or-bearer gate, in-body
services-token or facility-operator check). Cancel is the only write:
pending -> cancelled through operations_utils.cancel_operation's guarded CAS
(confirmed decision 4: pending-only - a running operation has an executor
mid-flight, so its execution lease and the recovery sweep decide its fate;
reversal endpoints gate on WHY a state was entered, not on whether the
target state is executable). The request/result/error JSON documents were
redacted and size-capped at write time by operations_utils.sanitize_json,
so they are returned verbatim.
"""

from sqlalchemy.exc import IntegrityError

from swagger_server.api_logger import consoleLogger, metricsLogger
from swagger_server.database.db import db
from swagger_server.database.models.operations import EnumOperationStatus, FabricOperation
from swagger_server.models.admin_operations import AdminOperations  # noqa: E501
from swagger_server.models.admin_operations_details import AdminOperationsDetails
from swagger_server.models.admin_operations_one import AdminOperationsOne
from swagger_server.response_code.admin_email_controller import _no_content_response, _page_base
from swagger_server.response_code.admin_tasks_controller import _actor, _offset_page, _page_links, _rfc3339
from swagger_server.response_code.cors_response import cors_200, cors_400, cors_403, cors_404, cors_500
from swagger_server.response_code.decorators import login_or_token_required
from swagger_server.database.job_queue_ops import enqueue_job
from swagger_server.response_code.operations_utils import cancel_operation, retry_operation
from swagger_server.response_code.project_create_saga import PROJECT_CREATE_JOB_TYPE, \
    PROJECT_CREATE_LEASE_SECONDS, PROJECT_CREATE_OPERATION_TYPE
from swagger_server.response_code.project_mutations import PROJECT_MUTATION_JOB_TYPE, \
    PROJECT_MUTATION_LEASE_SECONDS, PROJECT_MUTATION_OPERATION_TYPES
from swagger_server.response_code.quotas_operations import OPERATION_TYPE_CREATE, OPERATION_TYPE_DELETE, \
    OPERATION_TYPE_UPDATE, QUOTAS_JOB_TYPE
from swagger_server.response_code.people_utils import get_person_by_login_claims
from swagger_server.response_code.vouch_utils import IdSourceEnum


# operation_type -> (job_type, lease_seconds) for admin retry re-enqueue.
# Only operation types with a registered job handler are retryable.
RETRY_JOB_SPECS = {
    OPERATION_TYPE_CREATE: (QUOTAS_JOB_TYPE, None),
    OPERATION_TYPE_UPDATE: (QUOTAS_JOB_TYPE, None),
    OPERATION_TYPE_DELETE: (QUOTAS_JOB_TYPE, None),
    PROJECT_CREATE_OPERATION_TYPE: (PROJECT_CREATE_JOB_TYPE, PROJECT_CREATE_LEASE_SECONDS),
}
RETRY_JOB_SPECS.update({
    operation_type: (PROJECT_MUTATION_JOB_TYPE, PROJECT_MUTATION_LEASE_SECONDS)
    for operation_type in PROJECT_MUTATION_OPERATION_TYPES
})


def _admin_operations_one(item: FabricOperation) -> AdminOperationsOne:
    """Map a FabricOperation row to an AdminOperationsOne response object."""
    operation = AdminOperationsOne()
    operation.created_at = _rfc3339(item.created_at)
    operation.current_step = item.current_step
    operation.error_json = item.error_json
    operation.idempotency_key = item.idempotency_key
    operation.lock_expires_at = _rfc3339(item.lock_expires_at)
    operation.lock_owner = item.lock_owner
    operation.operation_type = item.operation_type
    operation.request_json = item.request_json
    operation.requested_by_uuid = item.requested_by_uuid
    operation.resource_type = item.resource_type
    operation.resource_uuid = item.resource_uuid
    operation.result_json = item.result_json
    operation.status = item.status.name if item.status else None
    operation.updated_at = _rfc3339(item.updated_at)
    operation.uuid = item.uuid
    return operation


def _readmit_conflict_details(uuid: str, exc: Exception) -> str:
    return ("Admin Operations retry: operation uuid = '{0}' could not be "
            "re-admitted ({1}) - retry after the conflicting operation "
            "completes").format(uuid, type(exc).__name__)


@login_or_token_required
def admin_operations_get(status: str = None, operation_type: str = None, resource_uuid: str = None,
                         offset: int = None, limit: int = None) -> AdminOperations:  # noqa: E501
    """Get list of Fabric Operations

    Get list of Fabric Operations # noqa: E501

    :param status: operation status
    :type status: str
    :param operation_type: operation vocabulary key (e.g. quotas_create)
    :type operation_type: str
    :param resource_uuid: uuid of the resource the operation targets
    :type resource_uuid: str
    :param offset: number of items to skip before starting to collect the result set
    :type offset: int
    :param limit: maximum number of results to return per page (1 or more)
    :type limit: int

    :rtype: AdminOperations
    """
    # get api_user
    api_user, id_source = get_person_by_login_claims()
    if id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator():
        try:
            offset = 0 if offset is None else int(offset)
            limit = 5 if limit is None else int(limit)
            # build query - newest operations first
            query = FabricOperation.query
            if status:
                if str(status).casefold() not in [x.name for x in EnumOperationStatus]:
                    details = "Admin Operations GET: provide a valid status"
                    consoleLogger.error(details)
                    return cors_400(details=details)
                query = query.filter(
                    FabricOperation.status == EnumOperationStatus[str(status).casefold()])
            if operation_type:
                query = query.filter(FabricOperation.operation_type == operation_type)
            if resource_uuid:
                query = query.filter(FabricOperation.resource_uuid == resource_uuid)
            # get offset-based search results
            query = query.order_by(
                FabricOperation.created_at.desc(), FabricOperation.id.desc()
            )
            items, total = _offset_page(query, offset, limit)
            # set admin_operations response
            response = AdminOperations()
            response.results = [_admin_operations_one(item) for item in items]
            # set links
            base = _page_base('/admin/operations', {
                'status': status,
                'operation_type': operation_type,
                'resource_uuid': resource_uuid,
            })
            response.links = _page_links(base, offset, limit, total)
            # set offset, limit and size
            response.limit = limit
            response.offset = offset
            response.total = total
            response.size = len(response.results)
            response.type = 'admin_operations'
            return cors_200(response_body=response)
        except Exception as exc:
            details = 'Oops! something went wrong with admin_operations_get(): {0}'.format(exc)
            consoleLogger.error(details)
            return cors_500(details=details)
    else:
        return cors_403(
            details="Permission Denied: must be fabric service user or fabric facility operator",
        )


@login_or_token_required
def admin_operations_uuid_get(uuid: str) -> AdminOperationsDetails:  # noqa: E501
    """Get single Fabric Operation by UUID

    Get single Fabric Operation by UUID # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: AdminOperationsDetails
    """
    # get api_user
    api_user, id_source = get_person_by_login_claims()
    # the details endpoint ALSO admits the operation's requester (step 12d:
    # user-facing mutations poll their own 202 Location); list/cancel/retry
    # stay admin/services-only. Strangers still get 403 (no existence leak) -
    # only admins/services learn missing-vs-forbidden via 404.
    try:
        fab_operation = FabricOperation.query.filter_by(uuid=uuid).one_or_none()
        is_admin = id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator()
        is_requester = fab_operation is not None and fab_operation.requested_by_uuid \
            and api_user.uuid and str(api_user.uuid) == str(fab_operation.requested_by_uuid)
        if is_admin or is_requester:
            if not fab_operation:
                return cors_404(details="No match for Fabric Operation with uuid = '{0}'".format(uuid))
            # set admin_operations_details response
            response = AdminOperationsDetails()
            response.results = [_admin_operations_one(fab_operation)]
            response.size = len(response.results)
            response.status = 200
            response.type = 'admin_operations.details'
            return cors_200(response_body=response)
    except Exception as exc:
        details = 'Oops! something went wrong with admin_operations_uuid_get(): {0}'.format(exc)
        consoleLogger.error(details)
        return cors_500(details=details)
    else:
        return cors_403(
            details="Permission Denied: must be fabric service user or fabric facility operator",
        )


@login_or_token_required
def admin_operations_uuid_cancel_post(uuid: str):  # noqa: E501
    """Cancel a pending Fabric Operation by UUID

    Cancel a pending Fabric Operation by UUID (pending-only; a running
    operation's fate is decided by its execution lease and the recovery
    sweep, not this endpoint) # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: Status200OkNoContent
    """
    # get api_user
    api_user, id_source = get_person_by_login_claims()
    if id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator():
        try:
            # get FabricOperation by uuid
            fab_operation = FabricOperation.query.filter_by(uuid=uuid).one_or_none()
            if not fab_operation:
                return cors_404(details="No match for Fabric Operation with uuid = '{0}'".format(uuid))
            # guarded CAS: claims the row only while it is still pending
            cancelled = cancel_operation(
                fab_operation.id, cancelled_by=_actor(api_user, id_source))
            if cancelled is None:
                # the CAS lost or the row was never eligible; re-read for the detail
                current = FabricOperation.query.filter_by(uuid=uuid).one_or_none()
                status_name = current.status.name if current and current.status else None
                details = ("Admin Operations cancel: operation uuid = '{0}' is not in an eligible "
                           "state (status = '{1}', must be pending) - a running operation is "
                           "decided by its execution lease and the recovery sweep").format(
                    uuid, status_name)
                consoleLogger.error(details)
                return cors_400(details=details)
            # metrics log - Fabric operation cancelled:
            # 2026-07-12 12:00:00,000 Fabric operation opn:feed-beef cancel by usr:0000-0000-0000-0001
            log_msg = 'Fabric operation opn:{0} cancel by usr:{1}'.format(
                cancelled.uuid, _actor(api_user, id_source))
            metricsLogger.info(log_msg)
            return _no_content_response(
                "Fabric Operation: '{0}' has been cancelled".format(cancelled.uuid))
        except Exception as exc:
            db.session.rollback()
            details = 'Oops! something went wrong with admin_operations_uuid_cancel_post(): {0}'.format(exc)
            consoleLogger.error(details)
            return cors_500(details=details)
    else:
        return cors_403(
            details="Permission Denied: must be fabric service user or fabric facility operator",
        )


@login_or_token_required
def admin_operations_uuid_retry_post(uuid: str):  # noqa: E501
    """Retry a failed Fabric Operation by UUID

    Retry a failed Fabric Operation by UUID (failed-only guarded CAS back to
    pending; the operation's job is re-enqueued and the worker resumes from
    current_step) # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: Status200OkNoContent
    """
    # get api_user
    api_user, id_source = get_person_by_login_claims()
    if id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator():
        try:
            # get FabricOperation by uuid
            fab_operation = FabricOperation.query.filter_by(uuid=uuid).one_or_none()
            if not fab_operation:
                return cors_404(details="No match for Fabric Operation with uuid = '{0}'".format(uuid))
            job_spec = RETRY_JOB_SPECS.get(fab_operation.operation_type)
            if job_spec is None:
                details = ("Admin Operations retry: operation uuid = '{0}' has no registered "
                           "job handler for operation_type = '{1}'").format(
                    uuid, fab_operation.operation_type)
                consoleLogger.error(details)
                return cors_400(details=details)
            # guarded CAS: failed-only (the 10d rule - reversals gate on WHY);
            # commit=False so the pending flip and its job land atomically.
            # For resource mutations, the pending flip itself can hit the
            # active-operation index if another operation is already active.
            try:
                retried = retry_operation(
                    fab_operation.id, retried_by=_actor(api_user, id_source), commit=False)
            except IntegrityError as exc:
                db.session.rollback()
                details = _readmit_conflict_details(uuid, exc)
                consoleLogger.error(details)
                return cors_400(details=details)
            if retried is None:
                current = FabricOperation.query.filter_by(uuid=uuid).one_or_none()
                status_name = current.status.name if current and current.status else None
                details = ("Admin Operations retry: operation uuid = '{0}' is not in an eligible "
                           "state (status = '{1}', must be failed) - needs_reconciliation stays "
                           "operator/reconciler territory").format(uuid, status_name)
                consoleLogger.error(details)
                return cors_400(details=details)
            job_type, lease_seconds = job_spec
            payload = {'operation_uuid': fab_operation.uuid}
            if lease_seconds:
                payload['lease_seconds'] = lease_seconds
            try:
                enqueue_job(job_type, payload_json=payload, resource_key=fab_operation.uuid)
            except Exception as exc:
                # Keep the retry atomic: if job enqueue fails, roll the pending
                # flip back with it so there is no orphaned operation.
                db.session.rollback()
                details = _readmit_conflict_details(uuid, exc)
                consoleLogger.error(details)
                return cors_400(details=details)
            # metrics log - Fabric operation retried:
            # 2026-07-12 12:00:00,000 Fabric operation opn:feed-beef retry by usr:0000-0000-0000-0001
            log_msg = 'Fabric operation opn:{0} retry by usr:{1}'.format(
                fab_operation.uuid, _actor(api_user, id_source))
            metricsLogger.info(log_msg)
            return _no_content_response(
                "Fabric Operation: '{0}' has been re-admitted for retry from step '{1}'".format(
                    fab_operation.uuid, fab_operation.current_step))
        except Exception as exc:
            db.session.rollback()
            details = 'Oops! something went wrong with admin_operations_uuid_retry_post(): {0}'.format(exc)
            consoleLogger.error(details)
            return cors_500(details=details)
    else:
        return cors_403(
            details="Permission Denied: must be fabric service user or fabric facility operator",
        )
