"""Project mutation sagas (step 12d part 2): personnel, token-holders, lead
change, rename, and retire become operation-record sagas on the 11a control
plane, dual-mode per 11c.

One job type ('project_mutation') covers every operation_type here; the
handler dispatches by the operation's recorded type. Step lists are built
DYNAMICALLY from the operation's request_json - per-person step names like
'member:add:<uuid>' - and the payload is fully resolved AT ADMISSION (batch
operations store their computed add/remove lists), so a resumed operation
re-derives the identical step list and continues after current_step.

Per-person steps keep the legacy per-person emit+commit granularity (10c
rule: the email event rides the commit that persists the membership).
Registry role writes go through registry_client.ensure_person_role /
remove_person_role - closing the legacy split-brain where a retried
coperson_roles_add double-created the registry role. Analytics events
(add_core_api_event commits its own txn) fire via post-commit callbacks so
they can never flush staged step state early.

The active-operation index replaces the legacy is_locked lock-wrap as the
real mutex: a second mutation against a project with an active operation
gets 423 (the first emitters for the 423 these endpoints have declared
since Wave 1). is_locked remains a derived/user-facing flag only.

Lean module (worker-imported): no people_utils/decorators/vouch_utils/
comanage_utils.
"""

import os
import socket
from datetime import datetime, timezone

from swagger_server.api_logger import consoleLogger, metricsLogger
from swagger_server.database.db import db
from swagger_server.database.job_queue_ops import enqueue_job
from swagger_server.database.models.core_api_metrics import EnumEvents, EnumEventTypes
from swagger_server.database.models.operations import EnumOperationStatus, FabricOperation
from swagger_server.database.models.people import FabricGroups, FabricPeople
from swagger_server.database.models.projects import FabricProjects
from swagger_server.response_code.core_api_utils import add_core_api_event
from swagger_server.response_code.events_utils import emit_project_email_event
from swagger_server.response_code.operations_utils import advance_operation_step, begin_operation, \
    complete_operation, fail_operation, get_active_operation, start_operation
from swagger_server.response_code.project_create_saga import SagaStepError, SagaTerminalTransitionError
from swagger_server.response_code.cors_response import cors_403
from swagger_server.response_code.quotas_operations import _accepted_response, _error_response, \
    _json_response, read_operation_headers
from swagger_server.response_code.registry_client import ensure_person_role, remove_person_role, rename_cou

OPERATIONS_RESOURCE_TYPE = 'projects'
PROJECT_MUTATION_JOB_TYPE = 'project_mutation'
PROJECT_MUTATION_LEASE_SECONDS = 900

OP_MEMBERS = 'project_members_update'
OP_OWNERS = 'project_owners_update'
OP_CREATORS = 'project_creators_update'
OP_TOKEN_HOLDERS = 'project_token_holders_update'
OP_LEAD = 'project_lead_update'
OP_RENAME = 'project_rename'
OP_RETIRE = 'project_retire'

PERSONNEL_OPERATION_TYPES = (OP_MEMBERS, OP_OWNERS, OP_CREATORS, OP_TOKEN_HOLDERS)
PROJECT_MUTATION_OPERATION_TYPES = PERSONNEL_OPERATION_TYPES + (OP_LEAD, OP_RENAME, OP_RETIRE)

# operation_type -> (junction attr, COU suffix or None, add/remove event types,
# is_* membership guard). Creators have NO registry COU (v1.10.0 decoupling).
_PERSONNEL = {
    OP_MEMBERS: ('project_members', 'pm', 'project_add_member', 'project_remove_member', 'is_project_member'),
    OP_OWNERS: ('project_owners', 'po', 'project_add_owner', 'project_remove_owner', 'is_project_owner'),
    OP_CREATORS: ('project_creators', None, 'project_add_creator', 'project_remove_creator', 'is_project_creator'),
    OP_TOKEN_HOLDERS: ('token_holders', 'tk', 'project_add_tokenholder', 'project_remove_tokenholder', 'is_token_holder'),
}
_EVENT_ENUM = {
    'project_add_member': EnumEvents.project_add_member,
    'project_remove_member': EnumEvents.project_remove_member,
    'project_add_owner': EnumEvents.project_add_owner,
    'project_remove_owner': EnumEvents.project_remove_owner,
    'project_add_creator': EnumEvents.project_add_creator,
    'project_remove_creator': EnumEvents.project_remove_creator,
    'project_add_tokenholder': EnumEvents.project_add_tokenholder,
    'project_remove_tokenholder': EnumEvents.project_remove_tokenholder,
}


def _api_lock_owner() -> str:
    return 'api:{0}:{1}'.format(socket.gethostname(), os.getpid())


def _get_project(payload: dict) -> FabricProjects:
    project = db.session.query(FabricProjects).filter_by(
        uuid=payload['project_uuid']).one_or_none()
    if project is None:
        raise SagaStepError(404, "No match for Project with uuid = '{0}'".format(
            payload['project_uuid']))
    return project


def _get_person(uuid: str) -> FabricPeople:
    person = db.session.query(FabricPeople).filter_by(uuid=uuid).one_or_none()
    if person is None:
        raise SagaStepError(404, "No match for People with uuid = '{0}'".format(uuid))
    return person


def _get_group(project: FabricProjects, suffix: str) -> FabricGroups:
    group = db.session.query(FabricGroups).filter_by(
        name='{0}-{1}'.format(project.uuid, suffix)).one_or_none()
    if group is None:
        raise SagaStepError(500, "No '-{0}' FabricGroups mirror row for project '{1}'".format(
            suffix, project.uuid))
    return group


def _analytics(event_name: str, payload: dict, people_uuid: str, is_public):
    def _fire():
        add_core_api_event(
            event=_EVENT_ENUM[event_name].name,
            event_date=datetime.now(timezone.utc),
            event_triggered_by=payload['requested_by_uuid'],
            event_type=EnumEventTypes.projects.name,
            people_uuid=people_uuid,
            project_is_public=is_public,
            project_uuid=payload['project_uuid'],
        )
    return _fire


def _personnel_add_step(operation_type: str, person_uuid: str):
    junction, suffix, add_event, _rm, guard = _PERSONNEL[operation_type]

    def _step(payload: dict):
        project = _get_project(payload)
        person = _get_person(person_uuid)
        if getattr(person, guard)(project_uuid=str(project.uuid)):
            return None  # already a member: idempotent re-entry
        if operation_type == OP_TOKEN_HOLDERS and not (
                person.is_project_creator(project_uuid=str(project.uuid))
                or person.is_project_member(project_uuid=str(project.uuid))
                or person.is_project_owner(project_uuid=str(project.uuid))):
            raise SagaStepError(400, "People: '{0}' is not a creator/member/owner of "
                                     "project '{1}'".format(person_uuid, project.uuid))
        if suffix is not None:
            ensure_person_role(person, _get_group(project, suffix))
        getattr(project, junction).append(person)
        actor = _get_person(payload['requested_by_uuid'])
        emit_project_email_event(event_type=add_event, fab_project=project,
                                 recipient=person, actor=actor)
        db.session.flush()
        metricsLogger.info('Project event prj:{0} modify-add {1} usr:{2} by usr:{3}'.format(
            project.uuid, junction.split('_')[-1][:-1], person.uuid, payload['requested_by_uuid']))
        return _analytics(add_event, payload, person_uuid, project.is_public)
    return _step


def _personnel_remove_step(operation_type: str, person_uuid: str):
    junction, suffix, _add, remove_event, guard = _PERSONNEL[operation_type]

    def _step(payload: dict):
        project = _get_project(payload)
        person = _get_person(person_uuid)
        if not getattr(person, guard)(project_uuid=str(project.uuid)):
            return None  # already absent: idempotent re-entry
        if suffix is not None:
            from swagger_server.database.models.people import FabricRoles
            group = _get_group(project, suffix)
            role = db.session.query(FabricRoles).filter_by(
                co_cou_id=group.co_cou_id, people_id=person.id).one_or_none()
            if role is not None:
                remove_person_role(role.co_person_role_id)
        getattr(project, junction).remove(person)
        actor = _get_person(payload['requested_by_uuid'])
        emit_project_email_event(event_type=remove_event, fab_project=project,
                                 recipient=person, actor=actor)
        db.session.flush()
        metricsLogger.info('Project event prj:{0} modify-remove {1} usr:{2} by usr:{3}'.format(
            project.uuid, junction.split('_')[-1][:-1], person.uuid, payload['requested_by_uuid']))
        return _analytics(remove_event, payload, person_uuid, project.is_public)
    return _step


def _lead_step(payload: dict):
    project = _get_project(payload)
    new_lead = _get_person(payload['new_lead_uuid'])
    if project.project_lead is not None and str(project.project_lead.uuid) == str(new_lead.uuid):
        return None  # idempotent re-entry
    if not new_lead.is_project_owner(project_uuid=str(project.uuid)):
        raise SagaStepError(400, "People: '{0}' must be an owner of project '{1}' to "
                                 "become lead".format(new_lead.uuid, project.uuid))
    actor = _get_person(payload['requested_by_uuid'])
    old_lead = project.project_lead
    project.project_lead = new_lead
    if old_lead is not None:
        emit_project_email_event(event_type='project_remove_lead', fab_project=project,
                                 recipient=old_lead, actor=actor)
    emit_project_email_event(event_type='project_add_lead', fab_project=project,
                             recipient=new_lead, actor=actor)
    db.session.flush()
    metricsLogger.info('Project event prj:{0} modify lead usr:{1} by usr:{2}'.format(
        project.uuid, new_lead.uuid, payload['requested_by_uuid']))
    return None


def _rename_cou_step(suffix: str):
    def _step(payload: dict):
        project = _get_project(payload)
        group = _get_group(project, suffix)
        # legacy semantics: the project name lives in the COU DESCRIPTION;
        # COU names stay '<uuid>-pm/-po/-tk' forever
        rename_cou(group.co_cou_id, description=payload['name'])
        return None
    return _step


def _rename_local_step(payload: dict):
    project = _get_project(payload)
    project.name = payload['name']
    db.session.flush()
    metricsLogger.info("Project event prj:{0} modify name '{1}' by usr:{2}".format(
        project.uuid, payload['name'], payload['requested_by_uuid']))
    return None


def _retire_step(payload: dict):
    project = _get_project(payload)
    now = datetime.now(timezone.utc)
    project.active = False
    if project.expires_on is None or project.expires_on > now:
        project.expires_on = now
    project.is_locked = True
    project.modified = now
    # legacy wrote non-columns retired_on/modified_by, so retired_date never
    # persisted and projects_set_active could resurrect a retired project
    project.modified_by_uuid = payload['requested_by_uuid']
    project.retired_date = now
    project.review_required = False
    actor = _get_person(payload['requested_by_uuid'])
    emit_project_email_event(event_type='project_retire', fab_project=project,
                             recipient=project.project_lead, actor=actor)
    db.session.flush()
    metricsLogger.info('Project event prj:{0} retire by usr:{1}'.format(
        project.uuid, payload['requested_by_uuid']))

    def _fire():
        add_core_api_event(
            event=EnumEvents.project_retire.name,
            event_date=now,
            event_triggered_by=payload['requested_by_uuid'],
            event_type=EnumEventTypes.projects.name,
            people_uuid=payload['requested_by_uuid'],
            project_is_public=project.is_public,
            project_uuid=payload['project_uuid'],
        )
    return _fire


def _short(operation_type: str) -> str:
    return {OP_MEMBERS: 'member', OP_OWNERS: 'owner', OP_CREATORS: 'creator',
            OP_TOKEN_HOLDERS: 'tokenholder'}[operation_type]


def build_steps(operation_type: str, payload: dict) -> list:
    """(name, fn) list derived ONLY from the stable request_json payload."""
    if operation_type in PERSONNEL_OPERATION_TYPES:
        short = _short(operation_type)
        steps = []
        for uuid in payload.get('add', []):
            steps.append(('{0}:add:{1}'.format(short, uuid),
                          _personnel_add_step(operation_type, uuid)))
        for uuid in payload.get('remove', []):
            steps.append(('{0}:remove:{1}'.format(short, uuid),
                          _personnel_remove_step(operation_type, uuid)))
        return steps
    if operation_type == OP_LEAD:
        return [('lead:change', _lead_step)]
    if operation_type == OP_RENAME:
        return [('rename:pm', _rename_cou_step('pm')),
                ('rename:po', _rename_cou_step('po')),
                ('rename:tk', _rename_cou_step('tk')),
                ('rename:local', _rename_local_step)]
    if operation_type == OP_RETIRE:
        return [('retire:local', _retire_step)]
    raise ValueError('unknown project mutation operation_type: {0!r}'.format(operation_type))


def run_project_mutation_saga(operation: FabricOperation, lock_owner: str) -> tuple:
    """Drive the mutation from the recorded cursor; returns (status, body)."""
    payload = operation.request_json if isinstance(operation.request_json, dict) else {}
    steps = build_steps(operation.operation_type, payload)
    index = {name: i for i, (name, _fn) in enumerate(steps)}
    resume_after = index.get(operation.current_step, -1)
    for i, (name, fn) in enumerate(steps):
        if i <= resume_after:
            continue
        try:
            post_commit = fn(payload)
            advanced = advance_operation_step(operation.id, lock_owner, name, commit=False)
            if advanced is None:
                db.session.rollback()
                raise SagaTerminalTransitionError(
                    "{0} operation '{1}' lost its lease at step '{2}'".format(
                        operation.operation_type, operation.uuid, name))
            db.session.commit()
            if post_commit is not None:
                post_commit()
        except SagaTerminalTransitionError:
            raise
        except SagaStepError as exc:
            db.session.rollback()
            _record_failure(operation, lock_owner, exc.http_status, exc.details, name)
            return exc.http_status, exc.details
        except Exception as exc:
            db.session.rollback()
            details = "{0} step '{1}' failed: {2}".format(operation.operation_type, name, exc)
            _record_failure(operation, lock_owner, 500, details, name)
            return 500, details
    verb = 'retired' if operation.operation_type == OP_RETIRE else 'updated'
    body = {
        'results': [{'details': "Project: '{0}' has been successfully {1}".format(
            payload.get('project_name') or payload['project_uuid'], verb)}],
        'size': 1, 'status': 200, 'type': 'no_content',
    }
    completed = complete_operation(
        operation.id, lock_owner,
        result_json={'http_status': 200, 'response_body': body}, commit=False)
    if completed is None:
        db.session.rollback()
        raise SagaTerminalTransitionError(
            "{0} operation '{1}' lost its lease before completion".format(
                operation.operation_type, operation.uuid))
    db.session.commit()
    return 200, body


def _record_failure(operation, lock_owner, http_status, details, step_name) -> None:
    consoleLogger.error(details)
    failed = fail_operation(
        operation.id, lock_owner,
        error_json={'http_status': http_status, 'details': details, 'failed_step': step_name},
        commit=False)
    if failed is None:
        db.session.rollback()
        raise SagaTerminalTransitionError(
            "{0} operation '{1}' lost its lease recording failure".format(
                operation.operation_type, operation.uuid))
    db.session.commit()


def _replay_outcome(operation: FabricOperation):
    if operation.status is EnumOperationStatus.succeeded:
        result_json = operation.result_json if isinstance(operation.result_json, dict) else {}
        body = result_json.get('response_body')
        if isinstance(body, dict):
            return _json_response(200, body)
        return _error_response(500, "operation '{0}' succeeded but recorded no "
                                    "body".format(operation.uuid))
    if operation.status in (EnumOperationStatus.pending, EnumOperationStatus.running):
        return _accepted_response(operation)
    if operation.status is EnumOperationStatus.failed:
        error_json = operation.error_json if isinstance(operation.error_json, dict) else {}
        status = error_json.get('http_status') if isinstance(error_json.get('http_status'), int) else 500
        return _error_response(status, error_json.get('details') or
                               "operation '{0}' previously failed".format(operation.uuid))
    if operation.status is EnumOperationStatus.cancelled:
        return _error_response(400, "operation '{0}' was cancelled by an administrator; "
                                    "retry with a new Idempotency-Key".format(operation.uuid))
    return _error_response(500, "operation '{0}' outcome is unknown (needs "
                                "reconciliation)".format(operation.uuid))


def _safe_user_flag(api_user, flag_name: str) -> bool:
    checker = getattr(api_user, flag_name, None)
    if not callable(checker):
        return False
    try:
        return bool(checker())
    except TypeError:
        return False


def _can_replay_operation(operation: FabricOperation, api_user) -> bool:
    if api_user is None:
        return False
    requested_by_uuid = getattr(operation, 'requested_by_uuid', None)
    api_user_uuid = getattr(api_user, 'uuid', None)
    if requested_by_uuid and api_user_uuid and str(requested_by_uuid) == str(api_user_uuid):
        return True
    return _safe_user_flag(api_user, 'is_facility_operator') or \
        _safe_user_flag(api_user, 'is_project_admin')


def replay_project_mutation_if_present(operation_type: str, project_uuid: str, api_user=None):
    """Idempotency-Key replay for a previously admitted mutation, checked
    BEFORE any mutable-state validation (the 12b rule: a replayed key must
    reach its recorded outcome even when the current request body no longer
    validates). Replay is still identity-bound: only the original requester
    or an elevated project/facility admin may see the recorded outcome."""
    idempotency_key, _respond_async = read_operation_headers()
    if idempotency_key is None:
        return None
    operation = db.session.query(FabricOperation).filter_by(
        operation_type=operation_type,
        resource_uuid=project_uuid,
        idempotency_key=idempotency_key,
    ).one_or_none()
    if operation is None:
        return None
    if not _can_replay_operation(operation, api_user):
        return cors_403(details="Permission Denied: Idempotency-Key replay is limited to the "
                                "operation requester or an administrator")
    return _replay_outcome(operation)


def project_locked_response(project_uuid: str):
    """423 precheck for LOCAL project mutations (step 13a): refuse the whole
    request while the project has an active operation, BEFORE any local commit
    can partially apply. Advisory/UX only - saga-backed paths still enforce the
    conflict inside begin_operation under the admission lock."""
    from swagger_server.response_code.cors_response import cors_423

    active = get_active_operation(OPERATIONS_RESOURCE_TYPE, project_uuid)
    if active is None:
        return None
    details = ("Project: uuid = '{0}' has an active operation '{1}' (status = '{2}'); "
               "retry after it completes").format(
        project_uuid, active.uuid, active.status.name if active.status else None)
    consoleLogger.error(details)
    return cors_423(details=details)


def run_project_mutation(operation_type: str, project_uuid: str, requested_by_uuid: str,
                         payload: dict, honor_respond_async: bool = True, api_user=None):
    """Admit and (sync) run or (async) enqueue one project mutation. The
    payload must already be fully resolved (batch diffs computed) and carry
    project_uuid/requested_by_uuid; conflict -> the first project-family 423."""
    from swagger_server.response_code.cors_response import cors_423

    idempotency_key, respond_async = read_operation_headers()
    respond_async = respond_async and honor_respond_async
    operation, created, conflict = begin_operation(
        operation_type=operation_type,
        resource_type=OPERATIONS_RESOURCE_TYPE,
        resource_uuid=project_uuid,
        requested_by_uuid=requested_by_uuid,
        idempotency_key=idempotency_key,
        request_json=payload,
        commit=not respond_async,
    )
    if not created and not conflict:
        if not _can_replay_operation(operation, api_user):
            return cors_403(details="Permission Denied: Idempotency-Key replay is limited to the "
                                    "operation requester or an administrator")
        return _replay_outcome(operation)
    if conflict:
        details = ("Project: uuid = '{0}' has an active operation '{1}' (status = '{2}'); "
                   "retry after it completes").format(
            project_uuid, operation.uuid, operation.status.name if operation.status else None)
        consoleLogger.error(details)
        return cors_423(details=details)
    if respond_async:
        enqueue_job(
            PROJECT_MUTATION_JOB_TYPE,
            payload_json={'operation_uuid': operation.uuid,
                          'lease_seconds': PROJECT_MUTATION_LEASE_SECONDS},
            resource_key=operation.uuid,
        )
        return _accepted_response(operation)
    lock_owner = _api_lock_owner()
    started = start_operation(operation.id, lock_owner,
                              lease_seconds=PROJECT_MUTATION_LEASE_SECONDS)
    if started is None:
        db.session.expire_all()
        refreshed = db.session.query(FabricOperation).filter_by(uuid=operation.uuid).one_or_none()
        return _replay_outcome(refreshed if refreshed is not None else operation)
    try:
        status, body = run_project_mutation_saga(operation, lock_owner)
    except SagaTerminalTransitionError as exc:
        return _error_response(500, str(exc))
    if status == 200:
        return _json_response(200, body)
    return _error_response(status, body)


def project_mutation_job_handler(application, job) -> None:
    """job_queue handler (async admits + admin retries); domain outcomes are
    recorded on the operation, only infrastructure problems raise."""
    payload = job.payload_json or {}
    operation_uuid = payload.get('operation_uuid')
    if not operation_uuid:
        raise ValueError('project_mutation job id={0} has no operation_uuid'.format(job.id))
    operation = db.session.query(FabricOperation).filter_by(uuid=operation_uuid).one_or_none()
    if operation is None:
        raise ValueError('project_mutation job id={0}: no operation uuid={1}'.format(
            job.id, operation_uuid))
    lock_owner = job.locked_by or 'worker:{0}:{1}'.format(socket.gethostname(), os.getpid())
    started = start_operation(operation.id, lock_owner,
                              lease_seconds=PROJECT_MUTATION_LEASE_SECONDS)
    if started is None:
        consoleLogger.info(
            'project_mutation opn:{0} not started by job id={1} (status = {2})'.format(
                operation.uuid, job.id,
                operation.status.name if operation.status else None))
        return
    run_project_mutation_saga(operation, lock_owner)
