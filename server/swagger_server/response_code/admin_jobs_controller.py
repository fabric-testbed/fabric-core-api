"""Admin surface for the durable worker queue (W2).

Closes the step-8c scoping oversight: `job_queue` shipped without the admin
surface every sibling table got (`/admin/tasks`, `/admin/task-runs`,
`/admin/operations`, `/admin/email/*`). Completes DoD #5.

Shape follows those siblings rather than the plan's literal `PATCH /{uuid}`:
state transitions are POST action sub-resources, each carrying its own guard
and status vocabulary. A single PATCH would multiplex distinct transitions, and
a generic field-setter over a queue row invites setting `status` directly --
which is exactly how the attempt-budget trap below gets missed.

Two rules the transitions enforce, both learned from the queue's own mechanics:

  * **A live lease is the mutex.** Claimed rows are protected by a lease, not a
    row lock (`claim_job` commits before the handler runs), so an admin write
    against a live lease races a running handler with no coordination -> 423.
  * **Retry resets the attempt budget.** `fail_job` dead-letters at
    `attempts >= max_attempts`, so requeueing a capped job without resetting
    would be a silent no-op.
"""

from sqlalchemy.exc import IntegrityError

from swagger_server.api_logger import consoleLogger, metricsLogger
from swagger_server.database.db import db
from swagger_server.database.job_queue_ops import (
    ADMIN_CANCELLABLE_STATUSES,
    ADMIN_RETRYABLE_STATUSES,
    admin_cancel_job,
    admin_retry_job,
    lease_is_live,
)
from swagger_server.database.models.job_queue import EnumJobStatus, JobQueue
from swagger_server.models.admin_jobs import AdminJobs  # noqa: E501
from swagger_server.models.admin_jobs_details import AdminJobsDetails
from swagger_server.models.admin_jobs_one import AdminJobsOne
from swagger_server.response_code.admin_email_controller import _page_base
from swagger_server.response_code.admin_tasks_controller import (
    _actor,
    _offset_page,
    _page_links,
    _rfc3339,
)
from swagger_server.response_code.cors_response import (
    cors_200,
    cors_200_no_content,
    cors_400,
    cors_403,
    cors_404,
    cors_409,
    cors_423,
    cors_500,
)
from swagger_server.response_code.decorators import login_or_token_required
from swagger_server.response_code.people_utils import get_person_by_login_claims
from swagger_server.response_code.vouch_utils import IdSourceEnum

_PERMISSION_DETAILS = (
    "User does not have permission to administer jobs: "
    "requires facility-operator role or a services token"
)


def _admin_jobs_one(job: JobQueue) -> AdminJobsOne:
    one = AdminJobsOne()
    one.uuid = job.uuid
    one.job_type = job.job_type
    one.status = job.status.name if job.status is not None else None
    one.attempts = job.attempts
    one.max_attempts = job.max_attempts
    one.priority = job.priority
    one.resource_key = job.resource_key
    one.enqueued_at = _rfc3339(job.enqueued_at)
    one.run_after = _rfc3339(job.run_after)
    one.finished_at = _rfc3339(job.finished_at)
    one.locked_by = job.locked_by
    one.locked_until = _rfc3339(job.locked_until)
    # The failure detail is the entire reason an operator opens this endpoint;
    # withholding it would send them to the database anyway.
    one.last_error_json = job.last_error_json
    return one


def _lease_details(job: JobQueue) -> str:
    return (
        "Job uuid = '{0}' is claimed by worker '{1}' until {2}; the lease is the "
        "mutex on a running job. Wait for it to finish or for the stale-lease "
        "sweep to recover it."
    ).format(job.uuid, job.locked_by, _rfc3339(job.locked_until))


def _wrong_status_details(job: JobQueue, allowed, action: str) -> str:
    return ("Job uuid = '{0}' has status = '{1}'; {2} requires status in {3}").format(
        job.uuid,
        job.status.name if job.status is not None else None,
        action,
        sorted(status.name for status in allowed),
    )


@login_or_token_required
def admin_jobs_get(
    status: str = None, job_type: str = None, offset: int = None, limit: int = None
) -> AdminJobs:  # noqa: E501
    """Get list of Jobs

    Get list of durable worker queue Jobs # noqa: E501

    :param status: job status
    :type status: str
    :param job_type: job type discriminator
    :type job_type: str
    :param offset: number of items to skip before starting to collect the result set
    :type offset: int
    :param limit: maximum number of results to return per page (1 or more)
    :type limit: int

    :rtype: AdminJobs
    """
    api_user, id_source = get_person_by_login_claims()
    if not (
        id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator()
    ):
        return cors_403(details=_PERMISSION_DETAILS)
    try:
        offset = 0 if offset is None else int(offset)
        limit = 5 if limit is None else int(limit)
        query = JobQueue.query
        if status:
            try:
                query = query.filter(JobQueue.status == EnumJobStatus[status])
            except KeyError:
                return cors_400(
                    details="Invalid status = '{0}'; expected one of {1}".format(
                        status, [member.name for member in EnumJobStatus]
                    )
                )
        if job_type:
            query = query.filter(JobQueue.job_type == job_type)
        # Newest first: an operator opening this is looking at what just broke.
        query = query.order_by(JobQueue.enqueued_at.desc(), JobQueue.id.desc())
        items, total = _offset_page(query, offset, limit)
        response = AdminJobs()
        response.results = [_admin_jobs_one(item) for item in items]
        base = _page_base(
            "/admin/jobs",
            {
                "status": status,
                "job_type": job_type,
            },
        )
        response.links = _page_links(base, offset, limit, total)
        response.limit = limit
        response.offset = offset
        response.total = total
        response.size = len(response.results)
        response.type = "admin_jobs"
        return cors_200(response_body=response)
    except Exception as exc:
        details = "Oops! something went wrong with admin_jobs_get(): {0}".format(exc)
        consoleLogger.error(details)
        return cors_500(details=details)


@login_or_token_required
def admin_jobs_uuid_get(uuid: str) -> AdminJobsDetails:  # noqa: E501
    """Get single Job by UUID

    Get single durable worker queue Job by UUID # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: AdminJobsDetails
    """
    api_user, id_source = get_person_by_login_claims()
    if not (
        id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator()
    ):
        return cors_403(details=_PERMISSION_DETAILS)
    try:
        job = JobQueue.query.filter_by(uuid=uuid).one_or_none()
        if not job:
            return cors_404(details="No match for Job with uuid = '{0}'".format(uuid))
        response = AdminJobsDetails()
        response.results = [_admin_jobs_one(job)]
        response.size = 1
        response.status = 200
        response.type = "admin_jobs.details"
        return cors_200(response_body=response)
    except Exception as exc:
        details = "Oops! something went wrong with admin_jobs_uuid_get(): {0}".format(
            exc
        )
        consoleLogger.error(details)
        return cors_500(details=details)


@login_or_token_required
def admin_jobs_uuid_retry_post(uuid: str):  # noqa: E501
    """Retry a dead-lettered or failed Job by UUID

    Retry a dead-lettered or failed Job by UUID (requeued with a fresh attempt
    budget) # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: Status200OkNoContent
    """
    api_user, id_source = get_person_by_login_claims()
    if not (
        id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator()
    ):
        return cors_403(details=_PERMISSION_DETAILS)
    try:
        job = JobQueue.query.filter_by(uuid=uuid).one_or_none()
        if not job:
            return cors_404(details="No match for Job with uuid = '{0}'".format(uuid))
        if lease_is_live(job):
            return cors_423(details=_lease_details(job))
        try:
            retried = admin_retry_job(job.id)
        except IntegrityError:
            # uq_job_queue_singleton (job_type, resource_key) WHERE status IN
            # ('queued','claimed'): a NEWER active job already owns this
            # (type, key). A non-idempotent conflict, not a server error.
            db.session.rollback()
            details = (
                "Job uuid = '{0}' cannot be requeued: another active job already "
                "holds job_type = '{1}' with resource_key = '{2}'"
            ).format(uuid, job.job_type, job.resource_key)
            consoleLogger.error(details)
            return cors_409(details=details)
        if retried is None:
            # The guarded CAS matched nothing -- re-read to say WHY.
            current = JobQueue.query.filter_by(uuid=uuid).one_or_none()
            if current is None:
                return cors_404(
                    details="No match for Job with uuid = '{0}'".format(uuid)
                )
            if lease_is_live(current):
                return cors_423(details=_lease_details(current))
            return cors_409(
                details=_wrong_status_details(
                    current, ADMIN_RETRYABLE_STATUSES, "retry"
                )
            )
        metricsLogger.info(
            "Worker job job:{0} retry by usr:{1}".format(
                retried.uuid, _actor(api_user, id_source)
            )
        )
        return cors_200_no_content(
            details="Job uuid = '{0}' requeued with a fresh attempt budget".format(uuid)
        )
    except Exception as exc:
        details = (
            "Oops! something went wrong with admin_jobs_uuid_retry_post(): {0}".format(
                exc
            )
        )
        consoleLogger.error(details)
        return cors_500(details=details)


@login_or_token_required
def admin_jobs_uuid_cancel_post(uuid: str):  # noqa: E501
    """Cancel a queued Job by UUID

    Cancel a queued Job by UUID (queued-only guarded transition to a terminal
    failed state) # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: Status200OkNoContent
    """
    api_user, id_source = get_person_by_login_claims()
    if not (
        id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator()
    ):
        return cors_403(details=_PERMISSION_DETAILS)
    try:
        job = JobQueue.query.filter_by(uuid=uuid).one_or_none()
        if not job:
            return cors_404(details="No match for Job with uuid = '{0}'".format(uuid))
        if lease_is_live(job):
            return cors_423(details=_lease_details(job))
        cancelled = admin_cancel_job(
            job.id,
            error_json={
                "error": "cancelled by administrator",
                "cancelled_by": getattr(api_user, "uuid", None)
                if id_source is not IdSourceEnum.SERVICES.value
                else "services-token",
            },
        )
        if cancelled is None:
            current = JobQueue.query.filter_by(uuid=uuid).one_or_none()
            if current is None:
                return cors_404(
                    details="No match for Job with uuid = '{0}'".format(uuid)
                )
            if lease_is_live(current):
                return cors_423(details=_lease_details(current))
            return cors_409(
                details=_wrong_status_details(
                    current, ADMIN_CANCELLABLE_STATUSES, "cancel"
                )
            )
        metricsLogger.info(
            "Worker job job:{0} cancel by usr:{1}".format(
                cancelled.uuid, _actor(api_user, id_source)
            )
        )
        return cors_200_no_content(details="Job uuid = '{0}' cancelled".format(uuid))
    except Exception as exc:
        details = (
            "Oops! something went wrong with admin_jobs_uuid_cancel_post(): {0}".format(
                exc
            )
        )
        consoleLogger.error(details)
        return cors_500(details=details)
