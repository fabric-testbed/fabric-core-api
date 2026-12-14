"""Live tests for the step 12d part-3 project mutation sagas against a real
Postgres with a FAKE registry (no COmanage contacted), driven at producer
level per the 12b precedent: personnel add/remove end-to-end (including the
split-brain regression - a pre-existing registry role is ADOPTED, never
re-created), batch add+remove, mid-batch failure -> retry -> resume without
duplicates, the first project-family 423, async 202 through the worker, and
the lead/rename/retire flows (retire proves retired_date finally persists).

Skips cleanly unless PROJECT_MUTATIONS_TEST_DSN is set::

    export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
    docker run --rm -d --name pg -e POSTGRES_PASSWORD="$PGPW" -p 5433:5432 postgres:17
    PROJECT_MUTATIONS_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
        uv run pytest server/swagger_server/test/test_project_mutations_live.py -q
"""

import os
import shlex
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from requests.exceptions import HTTPError

_DSN = os.getenv("PROJECT_MUTATIONS_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live project-mutations test requires PROJECT_MUTATIONS_TEST_DSN (a reachable Postgres)",
)

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_THIS_DIR)))
_UTC = timezone.utc


def _configure_environment():
    from sqlalchemy.engine import make_url

    url = make_url(_DSN)
    path = os.path.join(_REPO_ROOT, "env.template")
    with open(path) as fh:
        for raw in fh:
            try:
                parts = shlex.split(raw, comments=True)
            except ValueError:
                continue
            if len(parts) != 2 or parts[0] != "export" or "=" not in parts[1]:
                continue
            key, _, value = parts[1].partition("=")
            os.environ.setdefault(key, value)
    os.environ["POSTGRES_USER"] = url.username or "postgres"
    os.environ["POSTGRES_PASSWORD"] = url.password or ""
    os.environ["POSTGRES_SERVER"] = url.host or "127.0.0.1"
    os.environ["POSTGRES_PORT"] = str(url.port or 5432)
    os.environ["POSTGRES_DB"] = url.database or "postgres"


class _FakeRegistry:
    """Wire-shaped fake; can fail the Nth coperson_roles_add call."""

    def __init__(self):
        self.roles = []
        self.roles_add_calls = 0
        self.roles_delete_calls = 0
        self.cous_edit_calls = 0
        self.fail_on_roles_add_call = None
        self._next_id = 900

    def _mint(self):
        self._next_id += 1
        return self._next_id

    def seed_role(self, co_person_id, co_cou_id):
        role_id = self._mint()
        self.roles.append(
            {
                "Id": str(role_id),
                "CouId": str(co_cou_id),
                "PersonId": str(co_person_id),
                "Status": "Active",
            }
        )
        return role_id

    def coperson_roles_view_per_coperson(self, coperson_id):
        return {
            "CoPersonRoles": [
                r for r in self.roles if int(r["PersonId"]) == int(coperson_id)
            ]
        }

    def coperson_roles_add(self, coperson_id, cou_id, status, affiliation):
        self.roles_add_calls += 1
        if self.fail_on_roles_add_call == self.roles_add_calls:
            raise HTTPError(response=SimpleNamespace(status_code=502))
        role_id = self._mint()
        self.roles.append(
            {
                "Id": str(role_id),
                "CouId": str(cou_id),
                "PersonId": str(coperson_id),
                "Status": status,
            }
        )
        return {"Id": str(role_id)}

    def coperson_roles_delete(self, coperson_role_id):
        self.roles_delete_calls += 1
        self.roles = [r for r in self.roles if int(r["Id"]) != int(coperson_role_id)]
        return True

    def cous_edit(self, cou_id, name=None, description=None, parent_id=None):
        self.cous_edit_calls += 1
        return True


@pytest.fixture(scope="module")
def app_db():
    _configure_environment()

    from swagger_server.__main__ import app as flask_app
    from swagger_server.database.db import db

    with flask_app.app_context():
        db.Model.metadata.drop_all(bind=db.engine)
        db.Model.metadata.create_all(bind=db.engine)
    yield flask_app, db
    with flask_app.app_context():
        db.session.rollback()
        db.Model.metadata.drop_all(bind=db.engine)


@pytest.fixture()
def world(app_db, monkeypatch):
    """Clean slate + fake registry + a project with -pm/-po/-tk mirror groups,
    a lead (owner), and three candidate people."""
    flask_app, db = app_db
    from swagger_server.database.models.events import DomainEvent, EmailOutbox
    from swagger_server.database.models.job_queue import JobQueue
    from swagger_server.database.models.operations import FabricOperation
    from swagger_server.database.models.people import (
        FabricGroups,
        FabricPeople,
        FabricRoles,
    )
    from swagger_server.database.models.projects import FabricProjects
    from swagger_server.response_code import registry_client

    fake = _FakeRegistry()
    monkeypatch.setattr(registry_client, "_api", fake)
    with flask_app.app_context():
        for model in (
            EmailOutbox,
            DomainEvent,
            JobQueue,
            FabricOperation,
            FabricRoles,
            FabricGroups,
        ):
            db.session.query(model).delete()
        for table in (
            "projects_creators",
            "projects_members",
            "projects_owners",
            "token_holders",
        ):
            db.session.execute(db.Model.metadata.tables[table].delete())
        db.session.query(FabricProjects).delete()
        db.session.query(FabricPeople).delete()

        def _person(name, co_person_id):
            person = FabricPeople(
                uuid=str(uuid4()),
                display_name=name,
                preferred_email="{0}@example.com".format(co_person_id),
                co_person_id=co_person_id,
                active=True,
                updated=datetime.now(_UTC),
                registered_on=datetime.now(_UTC),
            )
            db.session.add(person)
            return person

        requester = _person("Requester", 9100)
        lead = _person("Lead", 9101)
        alice = _person("Alice", 9102)
        bob = _person("Bob", 9103)
        db.session.flush()

        project = FabricProjects(
            uuid=str(uuid4()),
            name="Mutations Project",
            description="d",
            facility="FABRIC",
            created=datetime.now(_UTC),
            active=True,
            review_required=False,
            expires_on=datetime.now(_UTC) + timedelta(days=365),
            co_cou_id_pm=801,
            co_cou_id_po=802,
            co_cou_id_tk=803,
            project_lead=lead,
        )
        db.session.add(project)
        for co_cou_id, suffix in ((801, "pm"), (802, "po"), (803, "tk")):
            db.session.add(
                FabricGroups(
                    co_cou_id=co_cou_id,
                    name="{0}-{1}".format(project.uuid, suffix),
                    description=project.name,
                    created=datetime.now(_UTC),
                )
            )
        project.project_owners.append(lead)
        db.session.commit()
        context = {
            "fake": fake,
            "project_uuid": str(project.uuid),
            "project_name": project.name,
            "requester_uuid": str(requester.uuid),
            "lead_uuid": str(lead.uuid),
            "alice_uuid": str(alice.uuid),
            "bob_uuid": str(bob.uuid),
            "alice_co_person_id": 9102,
        }
    return context


def _payload(world, **extra):
    payload = {
        "project_uuid": world["project_uuid"],
        "project_name": world["project_name"],
        "requested_by_uuid": world["requester_uuid"],
    }
    payload.update(extra)
    return payload


def _run(flask_app, operation_type, world, payload, headers=None):
    from swagger_server.response_code.project_mutations import run_project_mutation

    with flask_app.test_request_context(headers=headers or {}):
        return run_project_mutation(
            operation_type, world["project_uuid"], world["requester_uuid"], payload
        )


def _operation(db, **filters):
    from swagger_server.database.models.operations import FabricOperation

    db.session.expire_all()
    return FabricOperation.query.filter_by(**filters).one()


def _project(db, uuid):
    from swagger_server.database.models.projects import FabricProjects

    db.session.expire_all()
    return FabricProjects.query.filter_by(uuid=uuid).one()


def test_member_add_end_to_end(app_db, world):
    flask_app, db = app_db
    from swagger_server.database.models.events import DomainEvent
    from swagger_server.database.models.people import FabricRoles
    from swagger_server.response_code.project_mutations import OP_MEMBERS

    with flask_app.app_context():
        outcome = _run(
            flask_app,
            OP_MEMBERS,
            world,
            _payload(world, add=[world["alice_uuid"]], remove=[]),
        )
        assert outcome.status_code == 200

        project = _project(db, world["project_uuid"])
        assert world["alice_uuid"] in [p.uuid for p in project.project_members]
        (role,) = FabricRoles.query.filter_by(co_cou_id=801).all()
        assert world["fake"].roles_add_calls == 1
        operation = _operation(db, operation_type=OP_MEMBERS)
        assert operation.status.name == "succeeded"
        assert operation.current_step == "member:add:{0}".format(world["alice_uuid"])
        events = [e.event_type for e in DomainEvent.query.all()]
        assert events == ["project_add_member"]


def test_preexisting_registry_role_is_adopted_not_duplicated(app_db, world):
    """The split-brain regression: the registry already has the role (a
    previous attempt's orphan); ensure_person_role adopts its Id."""
    flask_app, db = app_db
    from swagger_server.database.models.people import FabricRoles
    from swagger_server.response_code.project_mutations import OP_MEMBERS

    orphan_role_id = world["fake"].seed_role(world["alice_co_person_id"], 801)
    with flask_app.app_context():
        outcome = _run(
            flask_app,
            OP_MEMBERS,
            world,
            _payload(world, add=[world["alice_uuid"]], remove=[]),
        )
        assert outcome.status_code == 200
        assert world["fake"].roles_add_calls == 0  # adopted, not re-created
        (role,) = FabricRoles.query.filter_by(co_cou_id=801).all()
        assert role.co_person_role_id == orphan_role_id


def test_batch_add_and_remove(app_db, world):
    flask_app, db = app_db
    from swagger_server.response_code.project_mutations import OP_MEMBERS

    with flask_app.app_context():
        assert (
            _run(
                flask_app,
                OP_MEMBERS,
                world,
                _payload(world, add=[world["alice_uuid"]], remove=[]),
            ).status_code
            == 200
        )
        outcome = _run(
            flask_app,
            OP_MEMBERS,
            world,
            _payload(world, add=[world["bob_uuid"]], remove=[world["alice_uuid"]]),
        )
        assert outcome.status_code == 200
        project = _project(db, world["project_uuid"])
        members = [p.uuid for p in project.project_members]
        assert world["bob_uuid"] in members and world["alice_uuid"] not in members
        assert world["fake"].roles_delete_calls == 1


def test_mid_batch_failure_then_retry_resumes(app_db, world):
    flask_app, db = app_db
    from swagger_server import worker
    from swagger_server.database.models.job_queue import JobQueue
    from swagger_server.response_code.operations_utils import retry_operation
    from swagger_server.database.job_queue_ops import enqueue_job
    from swagger_server.response_code.project_mutations import (
        OP_MEMBERS,
        PROJECT_MUTATION_JOB_TYPE,
        PROJECT_MUTATION_LEASE_SECONDS,
    )

    world["fake"].fail_on_roles_add_call = 2
    with flask_app.app_context():
        outcome = _run(
            flask_app,
            OP_MEMBERS,
            world,
            _payload(world, add=[world["alice_uuid"], world["bob_uuid"]], remove=[]),
        )
        assert outcome.status_code == 500
        operation = _operation(db, operation_type=OP_MEMBERS)
        assert operation.status.name == "failed"
        assert operation.current_step == "member:add:{0}".format(world["alice_uuid"])
        project = _project(db, world["project_uuid"])
        assert world["alice_uuid"] in [p.uuid for p in project.project_members]
        assert world["bob_uuid"] not in [p.uuid for p in project.project_members]

        # admin retry re-admits; the worker resumes AFTER the cursor
        world["fake"].fail_on_roles_add_call = None
        assert retry_operation(operation.id, retried_by="test-admin") is not None
        enqueue_job(
            PROJECT_MUTATION_JOB_TYPE,
            payload_json={
                "operation_uuid": operation.uuid,
                "lease_seconds": PROJECT_MUTATION_LEASE_SECONDS,
            },
            resource_key=operation.uuid,
        )
    assert worker.process_one_job(flask_app, "test-worker:1") is True
    with flask_app.app_context():
        operation = _operation(db, operation_type=OP_MEMBERS)
        assert operation.status.name == "succeeded"
        project = _project(db, world["project_uuid"])
        members = [p.uuid for p in project.project_members]
        assert world["alice_uuid"] in members and world["bob_uuid"] in members
        # alice: 1 (ok) + bob: 1 (fail) + bob retry: 1 = 3; alice NOT re-added
        assert world["fake"].roles_add_calls == 3
        (job,) = JobQueue.query.all()
        assert job.status.name == "succeeded"


def test_active_operation_yields_423(app_db, world):
    flask_app, db = app_db
    from swagger_server.response_code.operations_utils import begin_operation
    from swagger_server.response_code.project_mutations import OP_MEMBERS, OP_OWNERS

    with flask_app.app_context():
        operation, created, conflict = begin_operation(
            operation_type=OP_OWNERS,
            resource_type="projects",
            resource_uuid=world["project_uuid"],
        )
        assert created and not conflict
        outcome = _run(
            flask_app,
            OP_MEMBERS,
            world,
            _payload(world, add=[world["alice_uuid"]], remove=[]),
        )
        assert outcome.status_code == 423


def test_async_202_then_worker_executes(app_db, world):
    flask_app, db = app_db
    from swagger_server import worker
    from swagger_server.response_code.project_mutations import OP_MEMBERS

    with flask_app.app_context():
        outcome = _run(
            flask_app,
            OP_MEMBERS,
            world,
            _payload(world, add=[world["alice_uuid"]], remove=[]),
            headers={"Prefer": "respond-async"},
        )
        assert outcome.status_code == 202
        assert "/admin/operations/" in outcome.headers["Location"]
    assert worker.process_one_job(flask_app, "test-worker:1") is True
    with flask_app.app_context():
        operation = _operation(db, operation_type=OP_MEMBERS)
        assert operation.status.name == "succeeded"
        project = _project(db, world["project_uuid"])
        assert world["alice_uuid"] in [p.uuid for p in project.project_members]


def test_lead_change_flow(app_db, world):
    flask_app, db = app_db
    from swagger_server.database.models.events import DomainEvent
    from swagger_server.response_code.project_mutations import OP_LEAD, OP_OWNERS

    with flask_app.app_context():
        # alice becomes an owner first, then lead
        assert (
            _run(
                flask_app,
                OP_OWNERS,
                world,
                _payload(world, add=[world["alice_uuid"]], remove=[]),
            ).status_code
            == 200
        )
        outcome = _run(
            flask_app,
            OP_LEAD,
            world,
            _payload(world, new_lead_uuid=world["alice_uuid"]),
        )
        assert outcome.status_code == 200
        project = _project(db, world["project_uuid"])
        assert str(project.project_lead.uuid) == world["alice_uuid"]
        events = sorted(e.event_type for e in DomainEvent.query.all())
        assert "project_add_lead" in events and "project_remove_lead" in events


def test_rename_updates_cou_descriptions_and_local_name(app_db, world):
    flask_app, db = app_db
    from swagger_server.database.models.people import FabricGroups
    from swagger_server.response_code.project_mutations import OP_RENAME

    with flask_app.app_context():
        outcome = _run(
            flask_app, OP_RENAME, world, _payload(world, name="Renamed Project")
        )
        assert outcome.status_code == 200
        assert world["fake"].cous_edit_calls == 3
        project = _project(db, world["project_uuid"])
        assert project.name == "Renamed Project"
        for group in FabricGroups.query.all():
            assert group.description == "Renamed Project"


def test_retire_persists_retired_date(app_db, world):
    """The legacy handler wrote non-column attributes; retired_date never
    persisted. The saga writes the real columns."""
    flask_app, db = app_db
    from swagger_server.database.models.events import DomainEvent
    from swagger_server.response_code.project_mutations import OP_RETIRE

    with flask_app.app_context():
        outcome = _run(flask_app, OP_RETIRE, world, _payload(world))
        assert outcome.status_code == 200
        import json

        assert (
            "successfully retired" in json.loads(outcome.data)["results"][0]["details"]
        )
        project = _project(db, world["project_uuid"])
        assert project.retired_date is not None
        assert project.active is False
        assert project.review_required is False
        assert project.modified_by_uuid == world["requester_uuid"]
        (event,) = [
            e for e in DomainEvent.query.all() if e.event_type == "project_retire"
        ]
        operation = _operation(db, operation_type=OP_RETIRE)
        assert operation.status.name == "succeeded"


def test_local_patch_precheck_yields_423_and_commits_nothing(app_db, world, monkeypatch):
    """Step 13a: the four Wave-1 423 declarers precheck the REAL active-op
    index and refuse before their update helper commits anything."""
    flask_app, db = app_db
    from swagger_server.database.models.people import FabricPeople
    from swagger_server.response_code import projects_controller
    from swagger_server.response_code.operations_utils import begin_operation
    from swagger_server.response_code.project_mutations import OP_OWNERS

    with flask_app.app_context():
        operation, created, conflict = begin_operation(
            operation_type=OP_OWNERS,
            resource_type="projects",
            resource_uuid=world["project_uuid"],
        )
        assert created and not conflict
        lead = FabricPeople.query.filter_by(uuid=world["lead_uuid"]).one()
        monkeypatch.setattr(
            projects_controller,
            "get_person_by_login_claims",
            lambda: (lead, "cookie"),
        )
        monkeypatch.setattr(
            projects_controller,
            "project_is_editable_by_api_user",
            lambda **_kwargs: (True, None),
        )
        body = SimpleNamespace(communities=["Other"])
        with flask_app.test_request_context(json={"communities": ["Other"]}):
            response = projects_controller.projects_uuid_communities_patch.__wrapped__(
                uuid=world["project_uuid"], body=body
            )
        assert response.status_code == 423
        project = _project(db, world["project_uuid"])
        assert list(project.communities) == []


def test_mixed_project_patch_refuses_whole_request_while_locked(app_db, world, monkeypatch):
    """Step 13a hoist: a description+name PATCH against a locked project 423s
    BEFORE the description commit (legacy committed description/is_public and
    only then hit the 423 in the rename branch)."""
    flask_app, db = app_db
    from swagger_server.database.models.people import FabricPeople
    from swagger_server.response_code import projects_controller
    from swagger_server.response_code.operations_utils import begin_operation
    from swagger_server.response_code.project_mutations import OP_OWNERS

    with flask_app.app_context():
        operation, created, conflict = begin_operation(
            operation_type=OP_OWNERS,
            resource_type="projects",
            resource_uuid=world["project_uuid"],
        )
        assert created and not conflict
        lead = FabricPeople.query.filter_by(uuid=world["lead_uuid"]).one()
        monkeypatch.setattr(
            projects_controller,
            "get_person_by_login_claims",
            lambda: (lead, "cookie"),
        )
        monkeypatch.setattr(
            projects_controller,
            "project_is_editable_by_api_user",
            lambda **_kwargs: (True, None),
        )
        body = SimpleNamespace(
            description="new description",
            is_public=None,
            name="Renamed Project",
            preferences={},
            project_type="",
        )
        with flask_app.test_request_context(
            json={"name": "Renamed Project", "description": "new description"}
        ):
            response = projects_controller.projects_uuid_patch.__wrapped__(
                uuid=world["project_uuid"], body=body
            )
        assert response.status_code == 423
        project = _project(db, world["project_uuid"])
        assert project.description == "d"
        assert project.name == "Mutations Project"
