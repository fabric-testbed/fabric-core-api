"""Live tests for the step 12b project-create saga against a real Postgres
with a FAKE registry (no COmanage contacted): the full sync saga, mid-saga
failure -> admin retry resuming from the cursor without duplicate COUs, the
async 202 path through the worker consumer, Idempotency-Key replay, and the
HTTP retry endpoint contract.

The saga producer is driven at function level (projects_post's in-body authz
needs a real vouch person); the /admin/operations/{uuid}/retry endpoint is
driven through the real Connexion app with the step-6 static tokens.

Skips cleanly unless PROJECT_CREATE_SAGA_TEST_DSN is set::

    export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
    docker run --rm -d --name pg -e POSTGRES_PASSWORD="$PGPW" -p 5433:5432 postgres:17
    PROJECT_CREATE_SAGA_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
        uv run pytest server/swagger_server/test/test_project_create_saga_live.py -q
"""

import os
import shlex
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from requests.exceptions import HTTPError

_DSN = os.getenv("PROJECT_CREATE_SAGA_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live project-create saga test requires PROJECT_CREATE_SAGA_TEST_DSN (a reachable Postgres)",
)

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_THIS_DIR)))

_SERVICES_TOKEN = "test-services-token-12b"
_UTC = timezone.utc


def _load_env_template():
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


def _configure_environment():
    from sqlalchemy.engine import make_url

    url = make_url(_DSN)
    _load_env_template()
    os.environ["POSTGRES_USER"] = url.username or "postgres"
    os.environ["POSTGRES_PASSWORD"] = url.password or ""
    os.environ["POSTGRES_SERVER"] = url.host or "127.0.0.1"
    os.environ["POSTGRES_PORT"] = str(url.port or 5432)
    os.environ["POSTGRES_DB"] = url.database or "postgres"
    os.environ["SERVICES_AUTHORIZATION_TOKEN"] = _SERVICES_TOKEN
    os.environ["READONLY_AUTHORIZATION_TOKEN"] = "test-readonly-token-12b"
    os.environ["ANSIBLE_AUTHORIZATION_TOKEN"] = "test-ansible-token-unused"


class _FakeRegistry:
    """Wire-shaped fake (string ids/flags); can fail the Nth cous_add."""

    def __init__(self, fail_on_cous_add_call=None):
        self.cous = []
        self.roles = []
        self.cous_add_calls = 0
        self.roles_add_calls = 0
        self.fail_on_cous_add_call = fail_on_cous_add_call
        self._next_id = 500

    def _mint(self):
        self._next_id += 1
        return self._next_id

    def cous_view_per_co(self):
        return {"Cous": list(self.cous)}

    def cous_add(self, name, description=None, parent_id=None):
        self.cous_add_calls += 1
        if self.fail_on_cous_add_call == self.cous_add_calls:
            raise HTTPError(response=SimpleNamespace(status_code=502))
        cou_id = self._mint()
        self.cous.append({"Id": str(cou_id), "Name": name, "Deleted": "false"})
        return {"Id": str(cou_id)}

    def coperson_roles_view_per_coperson(self, coperson_id):
        return {
            "CoPersonRoles": [
                r for r in self.roles if int(r["PersonId"]) == int(coperson_id)
            ]
        }

    def coperson_roles_add(self, coperson_id, cou_id, status, affiliation):
        self.roles_add_calls += 1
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
def clean(app_db, monkeypatch):
    """Clean slate + fake registry + seeded creator/lead people; returns a
    context dict."""
    flask_app, db = app_db
    from swagger_server.database.models.job_queue import JobQueue
    from swagger_server.database.models.events import DomainEvent, EmailOutbox
    from swagger_server.database.models.operations import FabricOperation
    from swagger_server.database.models.people import (
        FabricGroups,
        FabricPeople,
        FabricRoles,
    )
    from swagger_server.database.models.preferences import FabricPreferences
    from swagger_server.database.models.profiles import FabricProfilesProjects
    from swagger_server.database.models.projects import FabricProjects, ProjectsTags
    from swagger_server.database.models.quotas import FabricQuotas
    from swagger_server.response_code import registry_client

    fake = _FakeRegistry()
    monkeypatch.setattr(registry_client, "_api", fake)
    with flask_app.app_context():
        for model in (
            EmailOutbox,
            DomainEvent,
            JobQueue,
            FabricOperation,
            FabricQuotas,
            FabricPreferences,
            ProjectsTags,
            FabricProfilesProjects,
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
        db.session.commit()

        def _person(name, email, co_person_id):
            person = FabricPeople(
                uuid=str(uuid4()),
                display_name=name,
                preferred_email=email,
                co_person_id=co_person_id,
                active=True,
                updated=datetime.now(_UTC),
                registered_on=datetime.now(_UTC),
            )
            db.session.add(person)
            return person

        creator = _person("Saga Creator", "creator@example.com", 8001)
        lead = _person("Saga Lead", "lead@example.com", 8002)
        db.session.commit()
        context = {
            "fake": fake,
            "creator_uuid": str(creator.uuid),
            "lead_uuid": str(lead.uuid),
        }
    return context


def _payload(context):
    return {
        "created_by_uuid": context["creator_uuid"],
        "description": "saga live project",
        "is_public": True,
        "name": "Saga Live Project",
        "project_lead": context["lead_uuid"],
        "project_uuid": str(uuid4()),
    }


def _run_create(flask_app, context, headers=None):
    from swagger_server.response_code.project_create_saga import (
        run_project_create_operation,
    )

    payload = _payload(context)
    with flask_app.test_request_context(headers=headers or {}):
        outcome = run_project_create_operation(
            requested_by_uuid=context["creator_uuid"], payload=payload
        )
    return payload, outcome


def _operation(db, **filters):
    from swagger_server.database.models.operations import FabricOperation

    db.session.expire_all()
    return FabricOperation.query.filter_by(**filters).one()


def test_sync_create_saga_end_to_end(app_db, clean):
    flask_app, db = app_db
    from swagger_server.database.models.events import DomainEvent
    from swagger_server.database.models.people import FabricGroups, FabricRoles
    from swagger_server.database.models.projects import FabricProjects
    from swagger_server.database.models.quotas import FabricQuotas
    from swagger_server.response_code.project_create_saga import RENDER_PROJECT

    with flask_app.app_context():
        payload, outcome = _run_create(flask_app, clean)
        assert outcome == (RENDER_PROJECT, payload["project_uuid"])

        project = FabricProjects.query.filter_by(uuid=payload["project_uuid"]).one()
        assert project.active is False and project.review_required is True
        assert project.co_cou_id_pm and project.co_cou_id_po and project.co_cou_id_tk
        assert FabricGroups.query.count() == 3
        assert FabricRoles.query.count() == 1  # lead in -po
        assert len(project.preferences) == 4
        assert project.profile is not None and len(project.profile.preferences) == 7
        assert [t.tag for t in project.tags] == ["Slice.Multisite"]
        assert FabricQuotas.query.filter_by(project_uuid=project.uuid).count() == 17
        assert clean["creator_uuid"] in [p.uuid for p in project.project_creators]
        assert clean["lead_uuid"] in [p.uuid for p in project.project_owners]

        operation = _operation(db, operation_type="project_create")
        assert operation.status.name == "succeeded"
        assert operation.current_step == "role:owner-lead"
        assert operation.result_json["project_uuid"] == payload["project_uuid"]

        events = sorted(e.event_type for e in DomainEvent.query.all())
        assert events == [
            "project_add_creator",
            "project_add_lead",
            "project_add_owner",
            "project_create",
        ]


def test_mid_saga_failure_then_retry_resumes_without_duplicates(app_db, clean):
    flask_app, db = app_db
    from swagger_server import worker
    from swagger_server.database.models.people import FabricGroups
    from swagger_server.database.models.projects import FabricProjects

    clean["fake"].fail_on_cous_add_call = 2  # -po COU creation fails
    with flask_app.app_context():
        payload, outcome = _run_create(flask_app, clean)
        assert outcome.status_code == 500

        operation = _operation(db, operation_type="project_create")
        assert operation.status.name == "failed"
        assert operation.error_json["failed_step"] == "cou:po"
        assert operation.current_step == "cou:pm"  # cursor = last completed step
        project = FabricProjects.query.filter_by(uuid=payload["project_uuid"]).one()
        assert project.co_cou_id_pm and not project.co_cou_id_po
        assert FabricGroups.query.count() == 1

    # admin retry through the REAL endpoint, then the worker resumes
    clean["fake"].fail_on_cous_add_call = None
    client = flask_app.test_client()
    response = client.post(
        "/admin/operations/{0}/retry".format(operation.uuid),
        headers={"Authorization": "Bearer {0}".format(_SERVICES_TOKEN)},
    )
    assert response.status_code == 200
    assert worker.process_one_job(flask_app, "test-worker:1") is True

    with flask_app.app_context():
        operation = _operation(db, operation_type="project_create")
        assert operation.status.name == "succeeded"
        # resume created ONLY the missing COUs: -pm was not re-created
        assert (
            clean["fake"].cous_add_calls == 4
        )  # 2 first run (1 ok + 1 fail) + 2 resume
        assert FabricGroups.query.count() == 3
        project = FabricProjects.query.filter_by(uuid=payload["project_uuid"]).one()
        assert project.co_cou_id_pm and project.co_cou_id_po and project.co_cou_id_tk


def test_async_create_202_then_worker_executes(app_db, clean):
    flask_app, db = app_db
    from swagger_server import worker
    from swagger_server.database.models.job_queue import JobQueue
    from swagger_server.database.models.projects import FabricProjects

    with flask_app.app_context():
        payload, outcome = _run_create(
            flask_app, clean, headers={"Prefer": "respond-async"}
        )
        assert outcome.status_code == 202
        assert "/admin/operations/" in outcome.headers["Location"]
        (job,) = JobQueue.query.all()
        assert job.job_type == "project_create"
        assert job.payload_json["lease_seconds"] == 900

    assert worker.process_one_job(flask_app, "test-worker:1") is True
    with flask_app.app_context():
        operation = _operation(db, operation_type="project_create")
        assert operation.status.name == "succeeded"
        assert FabricProjects.query.filter_by(uuid=payload["project_uuid"]).count() == 1


def test_idempotency_key_replay_returns_same_project(app_db, clean):
    flask_app, _db = app_db
    from swagger_server.database.models.projects import FabricProjects
    from swagger_server.response_code.project_create_saga import (
        RENDER_PROJECT,
        run_project_create_operation,
    )

    headers = {"Idempotency-Key": "create-once"}
    with flask_app.app_context():
        payload, outcome = _run_create(flask_app, clean, headers=headers)
        assert outcome == (RENDER_PROJECT, payload["project_uuid"])

        # replayed request: NEW payload uuid, same key -> the ORIGINAL project
        with flask_app.test_request_context(headers=headers):
            replay = run_project_create_operation(
                requested_by_uuid=clean["creator_uuid"], payload=_payload(clean)
            )
        assert replay == (RENDER_PROJECT, payload["project_uuid"])
        assert FabricProjects.query.count() == 1


def test_retry_endpoint_refuses_non_failed(app_db, clean):
    flask_app, db = app_db

    with flask_app.app_context():
        payload, _outcome = _run_create(flask_app, clean)
        operation = _operation(db, operation_type="project_create")
        assert operation.status.name == "succeeded"
        operation_uuid = operation.uuid

    client = flask_app.test_client()
    headers = {"Authorization": "Bearer {0}".format(_SERVICES_TOKEN)}
    response = client.post(
        "/admin/operations/{0}/retry".format(operation_uuid), headers=headers
    )
    assert response.status_code == 400
    assert (
        client.post("/admin/operations/nope/retry", headers=headers).status_code == 404
    )
    assert (
        client.post("/admin/operations/{0}/retry".format(operation_uuid)).status_code
        == 401
    )
