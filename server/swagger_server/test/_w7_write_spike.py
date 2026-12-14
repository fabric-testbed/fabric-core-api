"""W7b -- async port of the project personnel-add saga step (SPIKE ONLY).

Measured against the sync original in
``swagger_server/test/test_w7_write_spike_live.py``. See
``docs/step17-w7-plan.md`` for the four questions this exists to answer.

**Not a shipping module.** It is not mounted by ``fabric_api.main``, carries no
authorization of its own, and must never appear in an nginx ``$fastapi_route``
map. W7c decides whether any of it becomes the real port.

The port is deliberately NOT a rewrite. Two findings from W7a's reconnaissance
shaped it, and both are results in their own right:

1. **The operations control plane needed no conversion at all.**
   ``operations_utils`` has zero ``Model.query`` sites -- it is already
   ``select()`` + a caller-supplied ``session`` -- so ``begin_operation`` /
   ``start_operation`` / ``advance_operation_step`` / ``complete_operation``
   are reused VERBATIM through ``AsyncSession.run_sync``. The greenlet bridge
   dispatches their I/O through the async driver, so this is not a thread and
   not a blocked loop. Same for ``emit_domain_event``, which only calls
   ``session.add``. The conversion surface is the 7 sites in
   ``project_mutations.py`` that hardcode ``db.session``.

2. **``ensure_person_role`` cannot be offloaded whole.** It interleaves two
   HTTP calls with ORM writes on the caller's session, and a threadpool hop
   cannot carry an AsyncSession -- offloading the function would put the local
   row in a different transaction from the membership it justifies, silently
   breaking the atomicity W7 is here to protect. The seam has to be cut
   between the remote half and the local half: HTTP in the threadpool, rows on
   the async session. That split is the Q2 answer, not an implementation
   detail.
"""

from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from swagger_server.database.models.events import DomainEvent
from swagger_server.database.models.operations import FabricOperation
from swagger_server.database.models.people import (
    FabricGroups,
    FabricPeople,
    FabricRoles,
)
from swagger_server.database.models.projects import FabricProjects, projects_members
from swagger_server.response_code.operations_utils import (
    advance_operation_step,
    begin_operation,
    complete_operation,
    fail_operation,
    start_operation,
)

OPERATIONS_RESOURCE_TYPE = "projects"
OP_MEMBERS = "project_members_update"
LEASE_SECONDS = 300
_ROLE_STATUS = "Active"
_ROLE_AFFILIATION = "member"


class SpikeStepError(RuntimeError):
    """Domain failure carrying the HTTP status the producer should return."""

    def __init__(self, http_status: int, details: str):
        super().__init__(details)
        self.http_status = http_status
        self.details = details


def _registry_ensure_remote(co_person_id: int, co_cou_id: int) -> int:
    """The REMOTE half of ensure_person_role, and nothing else.

    Runs in a worker thread. Touches no session by construction: it is handed
    two integers and returns one, so there is no way for it to smuggle ORM
    state across the hop. The local FabricRoles staging its sync counterpart
    performs stays on the async session in ``_ensure_role_row`` below.
    """
    from swagger_server.response_code.registry_client import (
        _client,
        _registry_id,
        find_person_role_id,
    )

    role_id = find_person_role_id(co_person_id, co_cou_id)
    if role_id is not None:
        return role_id
    created = _client().coperson_roles_add(
        coperson_id=co_person_id,
        cou_id=co_cou_id,
        status=_ROLE_STATUS,
        affiliation=_ROLE_AFFILIATION,
    )
    role_id = _registry_id((created or {}).get("Id"))
    if not role_id:
        raise SpikeStepError(
            500,
            "ensure_person_role: coperson_roles_add(person={0}, cou={1}) returned no Id".format(
                co_person_id, co_cou_id
            ),
        )
    return role_id


async def _one(session, stmt):
    return (await session.execute(stmt)).scalars().first()


async def _ensure_role_row(session, person, group, co_person_role_id):
    role = await _one(
        session,
        select(FabricRoles).where(
            FabricRoles.co_cou_id == group.co_cou_id,
            FabricRoles.people_id == person.id,
        ),
    )
    if role is not None:
        return role
    role = FabricRoles(
        affiliation=_ROLE_AFFILIATION,
        co_cou_id=group.co_cou_id,
        co_person_id=person.co_person_id,
        co_person_role_id=co_person_role_id,
        description=group.description,
        name=group.name,
        people_id=person.id,
        status=_ROLE_STATUS,
    )
    session.add(role)
    await session.flush()
    return role


async def _add_member_step(session, project, person, actor):
    """The async twin of ``_personnel_add_step``; returns a post-commit thunk.

    Membership is tested and written through the junction table directly. The
    sync original goes through ``project.project_members.append(person)``,
    which on a ``lazy='subquery'`` relationship materialises every existing
    member to add one -- invisible to query COUNT (it is a single query) and
    the reason W7a measured a third fixture size.
    """
    already = await session.execute(
        select(projects_members.c.people_id).where(
            projects_members.c.people_id == person.id,
            projects_members.c.projects_id == project.id,
        )
    )
    if already.first() is not None:
        return None  # idempotent re-entry, same as the sync step

    group = await _one(
        session,
        select(FabricGroups).where(FabricGroups.name == "{0}-pm".format(project.uuid)),
    )
    if group is None:
        raise SpikeStepError(
            500,
            "No '-pm' FabricGroups mirror row for project '{0}'".format(project.uuid),
        )

    # The one blocking call on the path, and the only thing offloaded.
    co_person_role_id = await run_in_threadpool(
        _registry_ensure_remote, person.co_person_id, group.co_cou_id
    )
    await _ensure_role_row(session, person, group, co_person_role_id)

    await session.execute(
        projects_members.insert().values(people_id=person.id, projects_id=project.id)
    )

    # Same transaction, no commit -- emit_domain_event's contract, reproduced
    # rather than imported only because the payload shape belongs to
    # emit_project_email_event, which is Flask-session bound.
    session.add(
        DomainEvent(
            uuid=str(uuid4()),
            event_type="project_add_member",
            subject_type="projects",
            subject_uuid=str(project.uuid),
            actor_uuid=str(actor.uuid),
            payload_json={
                "email": {
                    "template_key": "project_add_member",
                    "recipients": [
                        {
                            "email": person.preferred_email,
                            "people_uuid": str(person.uuid),
                        }
                    ],
                    "context": {
                        "project_info": "{0} ({1})".format(
                            project.name, str(project.uuid)
                        ),
                        "people_info": "{0} ({1})".format(
                            actor.display_name, str(actor.uuid)
                        ),
                    },
                    "promotional": True,
                }
            },
        )
    )
    await session.flush()

    stamped = datetime.now(timezone.utc)

    def _fire():
        # Deliberately inert in the spike: the sync twin calls add_core_api_event
        # here. What is being measured is WHEN this runs, not what it does.
        return stamped

    return _fire


async def run_member_add(
    session,
    project_uuid: str,
    requested_by_uuid: str,
    person_uuid: str,
    lock_owner: str,
    idempotency_key: str = None,
):
    """Admit and run one member-add. Returns ``(http_status, body)``.

    Transaction boundaries mirror the sync saga exactly: admission commits,
    the step commits with its cursor advance, completion commits. Anything
    else would make the A/B a comparison of two different designs.
    """
    payload = {
        "project_uuid": project_uuid,
        "requested_by_uuid": requested_by_uuid,
        "add": [person_uuid],
        "remove": [],
    }

    operation, created, conflict = await session.run_sync(
        lambda s: begin_operation(
            operation_type=OP_MEMBERS,
            resource_type=OPERATIONS_RESOURCE_TYPE,
            resource_uuid=project_uuid,
            requested_by_uuid=requested_by_uuid,
            idempotency_key=idempotency_key,
            request_json=payload,
            session=s,
            commit=False,
        )
    )
    if conflict:
        await session.commit()
        return 423, {
            "details": "Project: uuid = '{0}' has an active operation '{1}'".format(
                project_uuid, operation.uuid
            )
        }
    if not created:
        await session.commit()
        result = operation.result_json or {}
        return result.get("http_status", 200), result.get("response_body", {})
    await session.commit()

    started = await session.run_sync(
        lambda s: start_operation(
            operation.id, lock_owner, lease_seconds=LEASE_SECONDS, session=s
        )
    )
    if started is None:
        return 409, {
            "details": "operation {0} was not startable".format(operation.uuid)
        }

    step_name = "member:add:{0}".format(person_uuid)
    try:
        project = await _one(
            session, select(FabricProjects).where(FabricProjects.uuid == project_uuid)
        )
        if project is None:
            raise SpikeStepError(
                404, "No match for Project with uuid = '{0}'".format(project_uuid)
            )
        person = await _one(
            session, select(FabricPeople).where(FabricPeople.uuid == person_uuid)
        )
        if person is None:
            raise SpikeStepError(
                404, "No match for People with uuid = '{0}'".format(person_uuid)
            )
        actor = await _one(
            session,
            select(FabricPeople).where(FabricPeople.uuid == requested_by_uuid),
        )
        if actor is None:
            raise SpikeStepError(
                404, "No match for People with uuid = '{0}'".format(requested_by_uuid)
            )

        post_commit = await _add_member_step(session, project, person, actor)
        advanced = await session.run_sync(
            lambda s: advance_operation_step(
                operation.id, lock_owner, step_name, session=s, commit=False
            )
        )
        if advanced is None:
            await session.rollback()
            return 500, {"details": "lost the lease at step '{0}'".format(step_name)}
        await session.commit()
        if post_commit is not None:
            post_commit()
    except SpikeStepError as exc:
        await session.rollback()
        await session.run_sync(
            lambda s: fail_operation(
                operation.id,
                lock_owner,
                error_json={
                    "http_status": exc.http_status,
                    "details": exc.details,
                    "failed_step": step_name,
                },
                session=s,
            )
        )
        return exc.http_status, {"details": exc.details}
    except Exception as exc:  # noqa: BLE001 -- parity with the sync runner
        await session.rollback()
        details = "member add step failed: {0}".format(exc)
        await session.run_sync(
            lambda s: fail_operation(
                operation.id,
                lock_owner,
                error_json={
                    "http_status": 500,
                    "details": details,
                    "failed_step": step_name,
                },
                session=s,
            )
        )
        return 500, {"details": details}

    body = {
        "results": [
            {
                "details": "Project: '{0}' has been successfully updated".format(
                    project.name
                )
            }
        ],
        "size": 1,
        "status": 200,
        "type": "no_content",
    }
    completed = await session.run_sync(
        lambda s: complete_operation(
            operation.id,
            lock_owner,
            result_json={"http_status": 200, "response_body": body},
            session=s,
            commit=False,
        )
    )
    if completed is None:
        await session.rollback()
        return 500, {"details": "lost the lease before completion"}
    await session.commit()
    return 200, body


async def active_operation_count(session, project_uuid: str) -> int:
    """Test helper: how many operations exist for the resource."""
    rows = await session.execute(
        select(FabricOperation.id).where(FabricOperation.resource_uuid == project_uuid)
    )
    return len(rows.all())
