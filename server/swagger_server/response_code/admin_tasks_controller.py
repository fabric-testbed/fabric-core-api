import os
from datetime import datetime, timezone

from swagger_server.api_logger import consoleLogger, metricsLogger
from swagger_server.database.db import db
from swagger_server.database.job_queue_ops import DEFAULT_LEASE_SECONDS, enqueue_job
from swagger_server.database.models.tasks import EnumTaskRunStatus, TaskDefinition, TaskRun
from swagger_server.models.admin_task_runs import AdminTaskRuns  # noqa: E501
from swagger_server.models.admin_task_runs_details import AdminTaskRunsDetails
from swagger_server.models.admin_task_runs_one import AdminTaskRunsOne
from swagger_server.models.admin_tasks import AdminTasks  # noqa: E501
from swagger_server.models.admin_tasks_details import AdminTasksDetails
from swagger_server.models.admin_tasks_one import AdminTasksOne
from swagger_server.models.admin_tasks_patch import AdminTasksPatch  # noqa: E501
from swagger_server.models.status200_ok_no_content import Status200OkNoContent, \
    Status200OkNoContentResults  # noqa: E501
from swagger_server.models.status200_ok_paginated import Status200OkPaginatedLinks
from swagger_server.response_code.cors_response import cors_200, cors_400, cors_403, cors_404, cors_500
from swagger_server.response_code.decorators import login_or_token_required
from swagger_server.response_code.people_utils import get_person_by_login_claims
from swagger_server.response_code.run_now import RUN_NOW_JOB_TYPE, TASK_EXECUTORS
from swagger_server.response_code.vouch_utils import IdSourceEnum

# Constants
_SERVER_URL = os.getenv('CORE_API_SERVER_URL', '')
_DEFAULT_RUN_NOW_LEASE_SECONDS = 3600


def _actor(api_user, id_source) -> str:
    """Audit identity: person uuid when known, else the token id_source."""
    return str(api_user.uuid) if api_user and api_user.uuid else str(id_source)


def _rfc3339(value):
    """JSON date-time string for OpenAPI format: date-time fields (shared by
    the admin mappers; str(datetime) emits a space separator RFC3339 forbids)."""
    return value.isoformat() if value else None


def _positive_int_or_default(value, default_value: int) -> int:
    try:
        resolved = int(value)
    except (TypeError, ValueError):
        return int(default_value)
    return resolved if resolved > 0 else int(default_value)


def _positive_interval_seconds(value) -> int | None:
    """Return positive interval seconds, or None when the value is invalid."""
    try:
        resolved = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return resolved if resolved > 0 else None


def _run_now_lease_seconds(task: TaskDefinition) -> int:
    """Lease long enough for non-idempotent run-now tasks to finish normally."""
    default_lease = _positive_int_or_default(
        os.getenv('RUN_NOW_DEFAULT_LEASE_SECONDS'),
        _DEFAULT_RUN_NOW_LEASE_SECONDS,
    )
    task_lease = _positive_int_or_default(task.max_runtime, default_lease)
    return max(task_lease, DEFAULT_LEASE_SECONDS)


def _page_links(base: str, offset: int, limit: int, total: int) -> Status200OkPaginatedLinks:
    links = Status200OkPaginatedLinks()
    url_offset_limit = '{0}offset={1}&limit={2}'
    if total > 0:
        last_offset = int(((total - 1) // limit) * limit)
        links.first = url_offset_limit.format(base, 0, limit)
        links.last = url_offset_limit.format(base, last_offset, limit)
    links.next = url_offset_limit.format(base, int(offset + limit), limit) \
        if offset + limit < total else None
    links.prev = url_offset_limit.format(base, max(int(offset - limit), 0), limit) \
        if offset > 0 and total > 0 else None
    return links


def _offset_page(query, offset: int, limit: int):
    """Return ``(items, total)`` using true offset semantics."""
    offset = 0 if offset is None else int(offset)
    limit = 5 if limit is None else int(limit)
    total = query.count()
    items = query.offset(offset).limit(limit).all()
    return items, total


def _admin_tasks_one(item: TaskDefinition) -> AdminTasksOne:
    """Map a TaskDefinition row to an AdminTasksOne response object."""
    task = AdminTasksOne()
    task.created = _rfc3339(item.created)
    task.description = item.description
    task.enabled = item.enabled
    task.last_run_at = _rfc3339(item.last_run_at)
    task.max_runtime = item.max_runtime
    task.modified = _rfc3339(item.modified)
    task.name = item.name
    task.next_run_at = _rfc3339(item.next_run_at)
    task.schedule_expr = item.schedule_expr
    task.schedule_kind = item.schedule_kind.name if item.schedule_kind else None
    task.singleton_key = item.singleton_key
    task.uuid = item.uuid
    return task


def _admin_task_runs_one(item: TaskRun) -> AdminTaskRunsOne:
    """Map a TaskRun row to an AdminTaskRunsOne response object."""
    run = AdminTaskRunsOne()
    run.error_json = item.error_json
    run.finished_at = _rfc3339(item.finished_at)
    run.result_json = item.result_json
    run.started_at = _rfc3339(item.started_at)
    run.status = item.status.name if item.status else None
    run.task = item.task_definition.singleton_key if item.task_definition else None
    run.uuid = item.uuid
    run.worker_id = item.worker_id
    return run


@login_or_token_required
def admin_tasks_get(offset: int = None, limit: int = None) -> AdminTasks:  # noqa: E501
    """Get list of Task Definitions

    Get list of Task Definitions # noqa: E501

    :param offset: number of items to skip before starting to collect the result set
    :type offset: int
    :param limit: maximum number of results to return per page (1 or more)
    :type limit: int

    :rtype: AdminTasks
    """
    # get api_user
    api_user, id_source = get_person_by_login_claims()
    if id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator():
        try:
            offset = 0 if offset is None else int(offset)
            limit = 5 if limit is None else int(limit)
            # get offset-based search results
            query = TaskDefinition.query.order_by(
                TaskDefinition.name
            )
            items, total = _offset_page(query, offset, limit)
            # set admin_tasks response
            response = AdminTasks()
            response.results = [_admin_tasks_one(item) for item in items]
            # set links
            base = '{0}/admin/tasks?'.format(_SERVER_URL)
            response.links = _page_links(base, offset, limit, total)
            # set offset, limit and size
            response.limit = limit
            response.offset = offset
            response.total = total
            response.size = len(response.results)
            response.type = 'admin_tasks'
            return cors_200(response_body=response)
        except Exception as exc:
            details = 'Oops! something went wrong with admin_tasks_get(): {0}'.format(exc)
            consoleLogger.error(details)
            return cors_500(details=details)
    else:
        return cors_403(
            details="Permission Denied: must be fabric service user or fabric facility operator",
        )


@login_or_token_required
def admin_tasks_name_get(name: str) -> AdminTasksDetails:  # noqa: E501
    """Get single Task Definition by name

    Get single Task Definition by name # noqa: E501

    :param name: task name
    :type name: str

    :rtype: AdminTasksDetails
    """
    # get api_user
    api_user, id_source = get_person_by_login_claims()
    if id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator():
        try:
            # get TaskDefinition by name
            fab_task = TaskDefinition.query.filter_by(name=name).one_or_none()
            if not fab_task:
                return cors_404(details="No match for Task with name = '{0}'".format(name))
            # set admin_tasks_details response
            response = AdminTasksDetails()
            response.results = [_admin_tasks_one(fab_task)]
            response.size = len(response.results)
            response.status = 200
            response.type = 'admin_tasks.details'
            return cors_200(response_body=response)
        except Exception as exc:
            details = 'Oops! something went wrong with admin_tasks_name_get(): {0}'.format(exc)
            consoleLogger.error(details)
            return cors_500(details=details)
    else:
        return cors_403(
            details="Permission Denied: must be fabric service user or fabric facility operator",
        )


@login_or_token_required
def admin_tasks_name_patch(name: str, body=None):  # noqa: E501
    """Update single Task Definition by name

    Update single Task Definition by name # noqa: E501

    :param name: task name
    :type name: str
    :param body: Update a Task Definition
    :type body: dict | bytes

    :rtype: Status200OkNoContent
    """
    # get api_user
    api_user, id_source = get_person_by_login_claims()
    if id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator():
        try:
            # get TaskDefinition by name
            fab_task = TaskDefinition.query.filter_by(name=name).one_or_none()
            if not fab_task:
                return cors_404(details="No match for Task with name = '{0}'".format(name))
            if body is None:
                details = "Admin Tasks PATCH: provide a valid JSON request body"
                consoleLogger.error(details)
                return cors_400(details=details)
            fab_task_modified = False
            # check for description
            if body.description is not None:
                fab_task.description = body.description
                fab_task_modified = True
                consoleLogger.info('UPDATE: TaskDefinition: name={0}, description={1}'.format(
                    fab_task.name, fab_task.description))
            # check for enabled
            if body.enabled is not None:
                fab_task.enabled = bool(body.enabled)
                fab_task_modified = True
                consoleLogger.info('UPDATE: TaskDefinition: name={0}, enabled={1}'.format(
                    fab_task.name, fab_task.enabled))
            # check for max_runtime
            if body.max_runtime is not None:
                if not isinstance(body.max_runtime, int) or isinstance(body.max_runtime, bool) \
                        or body.max_runtime <= 0:
                    details = "Admin Tasks PATCH: provide a positive integer max_runtime"
                    consoleLogger.error(details)
                    return cors_400(details=details)
                fab_task.max_runtime = body.max_runtime
                fab_task_modified = True
                consoleLogger.info('UPDATE: TaskDefinition: name={0}, max_runtime={1}'.format(
                    fab_task.name, fab_task.max_runtime))
            # check for schedule_expr
            if body.schedule_expr is not None:
                schedule_expr = str(body.schedule_expr).strip()
                if len(schedule_expr) == 0:
                    details = "Admin Tasks PATCH: provide a non-empty schedule_expr"
                    consoleLogger.error(details)
                    return cors_400(details=details)
                if fab_task.schedule_kind and fab_task.schedule_kind.name == 'interval' \
                        and _positive_interval_seconds(schedule_expr) is None:
                    details = "Admin Tasks PATCH: schedule_expr must be positive interval seconds for task '{0}'".format(
                        fab_task.name)
                    consoleLogger.error(details)
                    return cors_400(details=details)
                fab_task.schedule_expr = schedule_expr
                fab_task_modified = True
                consoleLogger.info('UPDATE: TaskDefinition: name={0}, schedule_expr={1}'.format(
                    fab_task.name, fab_task.schedule_expr))
            # save modified task
            if fab_task_modified:
                # TimestampMixin.modified onupdate default is frozen at import time,
                # so stamp the modification time and actor explicitly.
                fab_task.modified = datetime.now(timezone.utc)
                fab_task.modified_by_uuid = str(api_user.uuid) if api_user.uuid else None
                db.session.commit()
                # metrics log - Task modified:
                # 2026-07-02 12:00:00,000 Task event task:ssh_key_expiry modify by usr:0000-0000-0000-0001
                log_msg = 'Task event task:{0} modify by usr:{1}'.format(
                    fab_task.singleton_key, _actor(api_user, id_source))
                metricsLogger.info(log_msg)
            # create response
            patch_info = Status200OkNoContentResults()
            patch_info.details = "Task: '{0}' has been successfully updated".format(fab_task.name)
            response = Status200OkNoContent()
            response.results = [patch_info]
            response.size = len(response.results)
            response.status = 200
            response.type = 'no_content'
            return cors_200(response_body=response)
        except Exception as exc:
            db.session.rollback()
            details = 'Oops! something went wrong with admin_tasks_name_patch(): {0}'.format(exc)
            consoleLogger.error(details)
            return cors_500(details=details)
    else:
        return cors_403(
            details="Permission Denied: must be fabric service user or fabric facility operator",
        )


@login_or_token_required
def admin_tasks_name_runs_post(name: str):  # noqa: E501
    """Request an immediate run of a Task Definition by name

    Request an immediate run of a Task Definition by name (enqueues a job_queue
    job consumed by the worker; works even when the task is disabled) # noqa: E501

    :param name: task name
    :type name: str

    :rtype: Status200OkNoContent
    """
    # get api_user
    api_user, id_source = get_person_by_login_claims()
    if id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator():
        try:
            # get TaskDefinition by name
            fab_task = TaskDefinition.query.filter_by(name=name).one_or_none()
            if not fab_task:
                return cors_404(details="No match for Task with name = '{0}'".format(name))
            # verify a run-now executor is registered for this task
            if fab_task.singleton_key not in TASK_EXECUTORS:
                details = "Admin Tasks POST: no run-now executor registered for task '{0}'".format(
                    fab_task.name)
                consoleLogger.error(details)
                return cors_400(details=details)
            # enqueue run-now job - singleton per task: an already queued/claimed
            # job for this task is returned instead of enqueuing a duplicate
            job, created = enqueue_job(
                job_type=RUN_NOW_JOB_TYPE,
                resource_key=fab_task.singleton_key,
                payload_json={
                    'singleton_key': fab_task.singleton_key,
                    'task_name': fab_task.name,
                    'requested_by': _actor(api_user, id_source),
                    'lease_seconds': _run_now_lease_seconds(fab_task),
                },
            )
            # metrics log - Task run-now requested:
            # 2026-07-02 12:00:00,000 Task event task:ssh_key_expiry run-now job:feed-beef created:True by usr:0000-0000-0000-0001
            log_msg = 'Task event task:{0} run-now job:{1} created:{2} by usr:{3}'.format(
                fab_task.singleton_key, job.uuid, created, _actor(api_user, id_source))
            metricsLogger.info(log_msg)
            if created:
                details = "Task: '{0}' run-now request enqueued as job:{1}".format(fab_task.name, job.uuid)
            else:
                details = "Task: '{0}' run-now request already pending as job:{1}".format(fab_task.name, job.uuid)
            # create response
            post_info = Status200OkNoContentResults()
            post_info.details = details
            response = Status200OkNoContent()
            response.results = [post_info]
            response.size = len(response.results)
            response.status = 200
            response.type = 'no_content'
            return cors_200(response_body=response)
        except Exception as exc:
            db.session.rollback()
            details = 'Oops! something went wrong with admin_tasks_name_runs_post(): {0}'.format(exc)
            consoleLogger.error(details)
            return cors_500(details=details)
    else:
        return cors_403(
            details="Permission Denied: must be fabric service user or fabric facility operator",
        )


@login_or_token_required
def admin_task_runs_get(task: str = None, status: str = None, offset: int = None,
                        limit: int = None) -> AdminTaskRuns:  # noqa: E501
    """Get list of Task Runs

    Get list of Task Runs # noqa: E501

    :param task: task singleton key
    :type task: str
    :param status: task run status
    :type status: str
    :param offset: number of items to skip before starting to collect the result set
    :type offset: int
    :param limit: maximum number of results to return per page (1 or more)
    :type limit: int

    :rtype: AdminTaskRuns
    """
    # get api_user
    api_user, id_source = get_person_by_login_claims()
    if id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator():
        try:
            offset = 0 if offset is None else int(offset)
            limit = 5 if limit is None else int(limit)
            # build query - newest runs first
            query = TaskRun.query
            if task:
                fab_task = TaskDefinition.query.filter_by(singleton_key=task).one_or_none()
                if not fab_task:
                    return cors_404(details="No match for Task with singleton_key = '{0}'".format(task))
                query = query.filter(TaskRun.task_definition_id == fab_task.id)
            if status:
                if str(status).casefold() not in [x.name for x in EnumTaskRunStatus]:
                    details = "Admin Task Runs GET: provide a valid status"
                    consoleLogger.error(details)
                    return cors_400(details=details)
                query = query.filter(TaskRun.status == EnumTaskRunStatus[str(status).casefold()])
            # get offset-based search results
            query = query.order_by(
                TaskRun.started_at.desc(), TaskRun.id.desc()
            )
            items, total = _offset_page(query, offset, limit)
            # set admin_task_runs response
            response = AdminTaskRuns()
            response.results = [_admin_task_runs_one(item) for item in items]
            # set links
            base = '{0}/admin/task-runs?'.format(_SERVER_URL)
            if task:
                base = '{0}task={1}&'.format(base, task)
            if status:
                base = '{0}status={1}&'.format(base, status)
            response.links = _page_links(base, offset, limit, total)
            # set offset, limit and size
            response.limit = limit
            response.offset = offset
            response.total = total
            response.size = len(response.results)
            response.type = 'admin_task_runs'
            return cors_200(response_body=response)
        except Exception as exc:
            details = 'Oops! something went wrong with admin_task_runs_get(): {0}'.format(exc)
            consoleLogger.error(details)
            return cors_500(details=details)
    else:
        return cors_403(
            details="Permission Denied: must be fabric service user or fabric facility operator",
        )


@login_or_token_required
def admin_task_runs_uuid_get(uuid: str) -> AdminTaskRunsDetails:  # noqa: E501
    """Get single Task Run by UUID

    Get single Task Run by UUID # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: AdminTaskRunsDetails
    """
    # get api_user
    api_user, id_source = get_person_by_login_claims()
    if id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator():
        try:
            # get TaskRun by uuid
            fab_run = TaskRun.query.filter_by(uuid=uuid).one_or_none()
            if not fab_run:
                return cors_404(details="No match for Task Run with uuid = '{0}'".format(uuid))
            # set admin_task_runs_details response
            response = AdminTaskRunsDetails()
            response.results = [_admin_task_runs_one(fab_run)]
            response.size = len(response.results)
            response.status = 200
            response.type = 'admin_task_runs.details'
            return cors_200(response_body=response)
        except Exception as exc:
            details = 'Oops! something went wrong with admin_task_runs_uuid_get(): {0}'.format(exc)
            consoleLogger.error(details)
            return cors_500(details=details)
    else:
        return cors_403(
            details="Permission Denied: must be fabric service user or fabric facility operator",
        )
