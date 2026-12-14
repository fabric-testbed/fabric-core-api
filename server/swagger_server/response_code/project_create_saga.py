"""Project-create saga (step 12b): the first multi-step COmanage workflow on
the fabric_operations control plane, per the Phase-6 script.

Ordered idempotent steps, each committing its own state TOGETHER with the
current_step cursor advance (advance_operation_step commit=False + one
db.session.commit()): a resumed operation re-enters after the recorded
cursor and every step is re-entrant by construction (registry_client's
ensure_* pre-check existence; local steps guard on what already exists).
External COU ids are persisted onto the project row IN the same step that
created them - the legacy flow held co_cou_id_pm/po/tk in memory until a
later batched commit, so a crash stranded orphan COUs with no linkage.

Failure posture is forward-only (confirmed decision 3): a failed step
records http_status/details/failed_step on the operation and execution
stops; POST /admin/operations/{uuid}/retry re-admits (failed -> pending)
and the job resumes from the cursor. No automatic compensation.

Dual-mode per 11c: the request path runs the saga inline by default (200,
legacy response shape rendered by the controller); Prefer: respond-async
enqueues a job (operation row + job in ONE commit) and returns 202 +
Location. The recorded result is {'http_status': 200, 'project_uuid': ...}
- a create's full details body is request-layer-only (its mapper needs the
heavy import chain), so a replayed success renders the CURRENT
representation via the controller (REST-idiomatic for creates), flagged by
the RENDER_PROJECT sentinel.

Lean module (worker-imported): no people_utils/decorators/vouch_utils/
comanage_utils; the registry is reached only through registry_client.
"""

import os
import socket
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from swagger_server.api_logger import consoleLogger, metricsLogger
from swagger_server.database.db import db
from swagger_server.database.job_queue_ops import enqueue_job
from swagger_server.database.models.core_api_metrics import EnumEvents, EnumEventTypes
from swagger_server.database.models.operations import EnumOperationStatus, FabricOperation
from swagger_server.database.models.people import FabricGroups, FabricPeople
from swagger_server.database.models.preferences import EnumPreferenceTypes, FabricPreferences
from swagger_server.database.models.profiles import FabricProfilesProjects
from swagger_server.database.models.projects import EnumProjectTypes, FabricProjects, ProjectsTags
from swagger_server.database.models.quotas import EnumResourceTypes, EnumResourceUnits, FabricQuotas
from swagger_server.response_code import PROJECTS_PREFERENCES, PROJECTS_PROFILE_PREFERENCES
from swagger_server.response_code.core_api_utils import add_core_api_event
from swagger_server.response_code.events_utils import emit_project_email_event
from swagger_server.response_code.operations_utils import advance_operation_step, begin_operation, \
    complete_operation, fail_operation, start_operation
from swagger_server.response_code.quotas_operations import _accepted_response, _error_response, \
    read_operation_headers
from swagger_server.response_code.registry_client import ensure_cou, ensure_person_role

PROJECT_CREATE_OPERATION_TYPE = 'project_create'
OPERATIONS_RESOURCE_TYPE = 'projects'

# job_queue job_type for async/retried project creates. The lease covers the
# worst case of the registry's per-call ceiling (timeout x retries) across
# the saga's external steps.
PROJECT_CREATE_JOB_TYPE = 'project_create'
PROJECT_CREATE_LEASE_SECONDS = 900

# Sentinel outcome: the controller renders the project's details response
# (the mapper lives on the heavy request-path import chain, not here).
RENDER_PROJECT = 'render-project-details'


class SagaTerminalTransitionError(RuntimeError):
    """Raised when the executor lost its lease before recording an outcome."""


def _api_lock_owner() -> str:
    return 'api:{0}:{1}'.format(socket.gethostname(), os.getpid())


# ---------------------------------------------------------------------------
# Saga steps - each stages state on db.session and NEVER commits; the runner
# lands step state + cursor in one commit. Each step is idempotent.
# ---------------------------------------------------------------------------


def _get_person(uuid: str) -> FabricPeople:
    person = db.session.query(FabricPeople).filter_by(uuid=uuid).one_or_none()
    if person is None:
        raise SagaStepError(404, "No match for Person with uuid = '{0}'".format(uuid))
    return person


def _get_project(payload: dict) -> FabricProjects:
    return db.session.query(FabricProjects).filter_by(
        uuid=payload['project_uuid']).one_or_none()


class SagaStepError(Exception):
    """A deterministic domain failure inside a step (http_status + details)."""

    def __init__(self, http_status: int, details: str):
        super().__init__(details)
        self.http_status = http_status
        self.details = details


def _step_local_project(payload: dict) -> None:
    """Create the local project row (non-active, review-required) and stage
    the project_create email event to ride this step's commit (10c rule)."""
    if _get_project(payload) is not None:
        return
    now = datetime.now(timezone.utc)
    creator = _get_person(payload['created_by_uuid'])
    project_lead = _get_person(payload['project_lead'])
    fab_project = FabricProjects()
    fab_project.active = False
    fab_project.created = now
    fab_project.created_by_uuid = str(creator.uuid)
    fab_project.description = payload.get('description')
    fab_project.expires_on = now + timedelta(days=float(os.getenv('PROJECTS_RENEWAL_PERIOD_IN_DAYS')))
    fab_project.facility = os.getenv('CORE_API_DEFAULT_FACILITY')
    fab_project.is_locked = False
    fab_project.is_public = payload.get('is_public')
    fab_project.project_lead = project_lead
    fab_project.modified = now
    fab_project.modified_by_uuid = str(creator.uuid)
    fab_project.name = payload.get('name')
    # payload.get(): operation rows persisted before project_type joined the
    # payload replay through this same path, and must keep creating research
    # projects rather than KeyError-ing mid-saga.
    fab_project.project_type = EnumProjectTypes[payload.get('project_type') or 'research']
    fab_project.retired_date = None
    fab_project.review_required = True
    fab_project.uuid = payload['project_uuid']
    db.session.add(fab_project)
    emit_project_email_event(event_type='project_create', fab_project=fab_project,
                             recipient=creator)
    db.session.flush()


def _cou_step(payload: dict, suffix: str, attr: str) -> None:
    """ensure the '<uuid>-<suffix>' COU and persist its id onto the project
    row IN THIS STEP (legacy held ids in memory until a later commit)."""
    fab_project = _get_project(payload)
    cou_id = ensure_cou(
        name='{0}-{1}'.format(payload['project_uuid'], suffix),
        description=fab_project.name,
        parent_cou_id=int(os.getenv('COU_ID_PROJECTS')),
    )
    setattr(fab_project, attr, cou_id)
    db.session.flush()


def _step_cou_pm(payload: dict) -> None:
    _cou_step(payload, 'pm', 'co_cou_id_pm')


def _step_cou_po(payload: dict) -> None:
    _cou_step(payload, 'po', 'co_cou_id_po')


def _step_cou_tk(payload: dict) -> None:
    _cou_step(payload, 'tk', 'co_cou_id_tk')


def _step_local_placeholders(payload: dict) -> None:
    """Preferences, profile (+its preferences), Slice.Multisite tag, and the
    per-resource-type quota placeholders - staged in ONE step commit (the
    legacy flow spent ~30 commits here, 17 of them one per quota row)."""
    now = datetime.now(timezone.utc)
    fab_project = _get_project(payload)
    if not fab_project.preferences:
        for option in PROJECTS_PREFERENCES.options:
            pref = FabricPreferences()
            pref.created = now
            pref.key = option
            pref.modified = now
            pref.value = True
            pref.type = EnumPreferenceTypes.projects
            pref.projects_id = fab_project.id
            db.session.add(pref)
            fab_project.preferences.append(pref)
    if not fab_project.profile:
        fab_profile = FabricProfilesProjects()
        fab_profile.created = now
        fab_profile.modified = now
        fab_profile.projects = fab_project
        fab_profile.uuid = str(uuid4())
        db.session.add(fab_profile)
        db.session.flush()  # profile id for its preference rows
        for option in PROJECTS_PROFILE_PREFERENCES.options:
            pref = FabricPreferences()
            pref.created = now
            pref.key = option
            pref.modified = now
            pref.value = True
            pref.type = EnumPreferenceTypes.profiles_projects
            pref.profiles_projects_id = fab_profile.id
            db.session.add(pref)
            fab_profile.preferences.append(pref)
    for tag in ['Slice.Multisite']:
        fab_tag = db.session.query(ProjectsTags).filter(
            ProjectsTags.projects_id == fab_project.id, ProjectsTags.tag == tag).one_or_none()
        if not fab_tag:
            fab_tag = ProjectsTags()
            fab_tag.projects_id = fab_project.id
            fab_tag.tag = tag
            fab_project.tags.append(fab_tag)
    if db.session.query(FabricQuotas).filter_by(project_uuid=fab_project.uuid).count() == 0:
        for resource_type in [r.name for r in EnumResourceTypes]:
            fab_quota = FabricQuotas()
            fab_quota.created_at = now
            fab_quota.project_uuid = fab_project.uuid
            fab_quota.quota_limit = 0.0
            fab_quota.quota_used = 0.0
            fab_quota.resource_type = resource_type
            fab_quota.resource_unit = EnumResourceUnits.hours.name
            fab_quota.updated_at = now
            fab_quota.uuid = str(uuid4())
            db.session.add(fab_quota)
    db.session.flush()


def _step_role_creator(payload: dict) -> None:
    """Creator junction membership (no registry role since v1.10.0) + the
    project_add_creator email riding this step's commit."""
    fab_project = _get_project(payload)
    creator = _get_person(payload['created_by_uuid'])
    if creator.is_project_creator(project_uuid=fab_project.uuid):
        return
    fab_project.project_creators.append(creator)
    emit_project_email_event(event_type='project_add_creator', fab_project=fab_project,
                             recipient=creator, actor=creator)
    db.session.flush()


def _step_role_owner_lead(payload: dict) -> None:
    """Registry role for the lead in the -po COU + owners junction + lead
    approval, with the project_add_owner/project_add_lead emails riding this
    step's commit."""
    fab_project = _get_project(payload)
    creator = _get_person(payload['created_by_uuid'])
    project_lead = _get_person(payload['project_lead'])
    if project_lead.is_project_owner(project_uuid=fab_project.uuid):
        project_lead.project_lead_approved = True
        db.session.flush()
        return
    fab_group = db.session.query(FabricGroups).filter_by(
        co_cou_id=fab_project.co_cou_id_po).one_or_none()
    if fab_group is None:
        raise SagaStepError(500, 'project_create: no -po FabricGroups mirror row for {0}'.format(
            fab_project.uuid))
    ensure_person_role(project_lead, fab_group)
    fab_project.project_owners.append(project_lead)
    emit_project_email_event(event_type='project_add_owner', fab_project=fab_project,
                             recipient=project_lead, actor=creator)
    emit_project_email_event(event_type='project_add_lead', fab_project=fab_project,
                             recipient=project_lead)
    project_lead.project_lead_approved = True
    db.session.flush()


SAGA_STEPS = [
    ('local:project', _step_local_project),
    ('cou:pm', _step_cou_pm),
    ('cou:po', _step_cou_po),
    ('cou:tk', _step_cou_tk),
    ('local:placeholders', _step_local_placeholders),
    ('role:creator', _step_role_creator),
    ('role:owner-lead', _step_role_owner_lead),
]

_STEP_INDEX = {name: idx for idx, (name, _fn) in enumerate(SAGA_STEPS)}


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


def _analytics_events(payload: dict) -> None:
    """Legacy add_core_api_event calls (own commits, analytics only) fired
    once after the saga completes - project_create + add_creator + add_owner."""
    fab_project = _get_project(payload)
    common = dict(
        event_type=EnumEventTypes.projects.name,
        event_triggered_by=payload['created_by_uuid'],
        project_is_public=fab_project.is_public,
        project_uuid=fab_project.uuid,
    )
    add_core_api_event(event=EnumEvents.project_create.name,
                       event_date=fab_project.created,
                       people_uuid=payload['created_by_uuid'], **common)
    add_core_api_event(event=EnumEvents.project_add_creator.name,
                       event_date=datetime.now(timezone.utc),
                       people_uuid=payload['created_by_uuid'], **common)
    add_core_api_event(event=EnumEvents.project_add_owner.name,
                       event_date=datetime.now(timezone.utc),
                       people_uuid=payload['project_lead'], **common)


def run_project_create_saga(operation: FabricOperation, lock_owner: str) -> tuple:
    """Drive the saga from the recorded cursor; returns (http_status, body).

    Each step: stage -> advance cursor (commit=False, CHECK the return) ->
    one commit. Deterministic domain failures record http_status/details/
    failed_step and stop (forward-only; admin retry resumes). A lost lease
    raises SagaTerminalTransitionError after rolling staged state back.
    """
    payload = operation.request_json if isinstance(operation.request_json, dict) else {}
    resume_after = _STEP_INDEX.get(operation.current_step, -1)
    for index, (name, fn) in enumerate(SAGA_STEPS):
        if index <= resume_after:
            continue
        try:
            fn(payload)
            advanced = advance_operation_step(operation.id, lock_owner, name, commit=False)
            if advanced is None:
                db.session.rollback()
                raise SagaTerminalTransitionError(
                    "project_create operation '{0}' lost its lease at step '{1}'".format(
                        operation.uuid, name))
            db.session.commit()
        except SagaTerminalTransitionError:
            raise
        except SagaStepError as exc:
            db.session.rollback()
            _record_failure(operation, lock_owner, exc.http_status, exc.details, name)
            return exc.http_status, exc.details
        except Exception as exc:
            db.session.rollback()
            details = "project_create step '{0}' failed: {1}".format(name, exc)
            _record_failure(operation, lock_owner, 500, details, name)
            return 500, details
    result_json = {'http_status': 200, 'project_uuid': payload['project_uuid']}
    completed = complete_operation(operation.id, lock_owner, result_json=result_json, commit=False)
    if completed is None:
        db.session.rollback()
        raise SagaTerminalTransitionError(
            "project_create operation '{0}' lost its lease before completion".format(operation.uuid))
    db.session.commit()
    _analytics_events(payload)
    metricsLogger.info('Project event prj:{0} create by usr:{1}'.format(
        payload['project_uuid'], payload['created_by_uuid']))
    return 200, result_json


def _record_failure(operation, lock_owner, http_status, details, step_name) -> None:
    consoleLogger.error(details)
    failed = fail_operation(
        operation.id, lock_owner,
        error_json={'http_status': http_status, 'details': details, 'failed_step': step_name},
        commit=False,
    )
    if failed is None:
        db.session.rollback()
        raise SagaTerminalTransitionError(
            "project_create operation '{0}' lost its lease recording failure".format(operation.uuid))
    db.session.commit()


# ---------------------------------------------------------------------------
# Producer (request path) + worker job handler
# ---------------------------------------------------------------------------


def _replay_outcome(operation: FabricOperation):
    if operation.status is EnumOperationStatus.succeeded:
        result_json = operation.result_json if isinstance(operation.result_json, dict) else {}
        project_uuid = result_json.get('project_uuid')
        if project_uuid:
            # a create's details body is request-layer-only: render the
            # CURRENT representation (REST-idiomatic replay for creates)
            return (RENDER_PROJECT, project_uuid)
        return _error_response(500, "project_create operation '{0}' succeeded but recorded "
                                    "no project_uuid".format(operation.uuid))
    if operation.status in (EnumOperationStatus.pending, EnumOperationStatus.running):
        return _accepted_response(operation)
    if operation.status is EnumOperationStatus.failed:
        error_json = operation.error_json if isinstance(operation.error_json, dict) else {}
        http_status = error_json.get('http_status') if isinstance(error_json.get('http_status'), int) else 500
        details = error_json.get('details') or \
            "project_create operation '{0}' previously failed".format(operation.uuid)
        return _error_response(http_status, details)
    if operation.status is EnumOperationStatus.cancelled:
        return _error_response(400, "project_create operation '{0}' was cancelled by an "
                                    "administrator; retry with a new Idempotency-Key".format(operation.uuid))
    return _error_response(500, "project_create operation '{0}' outcome is unknown "
                                "(needs reconciliation)".format(operation.uuid))


def replay_project_create_operation_if_present():
    """Return an Idempotency-Key replay before request-body existence checks.

    A create replay must reproduce the original operation outcome even if the
    caller's current body references mutable rows that no longer exist.
    """
    idempotency_key, _respond_async = read_operation_headers()
    if idempotency_key is None:
        return None
    operation = FabricOperation.query.filter_by(
        operation_type=PROJECT_CREATE_OPERATION_TYPE,
        resource_uuid=None,
        idempotency_key=idempotency_key,
    ).one_or_none()
    if operation is None:
        return None
    return _replay_outcome(operation)


def run_project_create_operation(requested_by_uuid: str, payload: dict):
    """Admit and (sync) run or (async) enqueue one project create.

    Returns either a cors response or the (RENDER_PROJECT, project_uuid)
    sentinel - the controller renders the legacy details body for the
    latter (its mapper needs the heavy request-path import chain).
    """
    idempotency_key, respond_async = read_operation_headers()
    if idempotency_key is None:
        consoleLogger.warning(
            'project_create without Idempotency-Key: replay protection disabled')
    operation, created, conflict = begin_operation(
        operation_type=PROJECT_CREATE_OPERATION_TYPE,
        resource_type=OPERATIONS_RESOURCE_TYPE,
        resource_uuid=None,
        requested_by_uuid=requested_by_uuid,
        idempotency_key=idempotency_key,
        request_json=payload,
        commit=not respond_async,
    )
    if not created:
        # creates never resource-conflict (resource_uuid is NULL); any
        # not-created outcome is an Idempotency-Key replay
        return _replay_outcome(operation)
    if respond_async:
        enqueue_job(
            PROJECT_CREATE_JOB_TYPE,
            payload_json={'operation_uuid': operation.uuid,
                          'lease_seconds': PROJECT_CREATE_LEASE_SECONDS},
            resource_key=operation.uuid,
        )
        # ^ commit=True: operation row + job land atomically
        return _accepted_response(operation)
    lock_owner = _api_lock_owner()
    started = start_operation(operation.id, lock_owner,
                              lease_seconds=PROJECT_CREATE_LEASE_SECONDS)
    if started is None:
        db.session.expire_all()
        refreshed = db.session.query(FabricOperation).filter_by(uuid=operation.uuid).one_or_none()
        return _replay_outcome(refreshed if refreshed is not None else operation)
    try:
        http_status, body = run_project_create_saga(operation, lock_owner)
    except SagaTerminalTransitionError as exc:
        return _error_response(500, str(exc))
    if http_status == 200:
        return (RENDER_PROJECT, body['project_uuid'])
    return _error_response(http_status, body)


def project_create_job_handler(application, job) -> None:
    """job_queue handler (async admits + admin retries). Domain outcomes are
    recorded on the operation and the job succeeds; only infrastructure
    problems raise into job retry/dead-letter."""
    payload = job.payload_json or {}
    operation_uuid = payload.get('operation_uuid')
    if not operation_uuid:
        raise ValueError('project_create job id={0} has no operation_uuid'.format(job.id))
    operation = db.session.query(FabricOperation).filter_by(uuid=operation_uuid).one_or_none()
    if operation is None:
        raise ValueError('project_create job id={0}: no operation uuid={1}'.format(
            job.id, operation_uuid))
    lock_owner = job.locked_by or 'worker:{0}:{1}'.format(socket.gethostname(), os.getpid())
    started = start_operation(operation.id, lock_owner,
                              lease_seconds=PROJECT_CREATE_LEASE_SECONDS)
    if started is None:
        consoleLogger.info(
            'project_create operation opn:{0} not started by job id={1} (status = {2})'.format(
                operation.uuid, job.id,
                operation.status.name if operation.status else None))
        return
    run_project_create_saga(operation, lock_owner)
