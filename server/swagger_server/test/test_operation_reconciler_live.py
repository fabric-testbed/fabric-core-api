"""Live tests for the step 12c report-only reconciler against a real
Postgres with a FAKE registry (no COmanage contacted): full drift report,
needs_reconciliation inbox annotation, and the drift report landing in
TaskRun.result_json through the extended _run_recorded_task.

Skips cleanly unless OPERATION_RECONCILER_TEST_DSN is set::

    export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
    docker run --rm -d --name pg -e POSTGRES_PASSWORD="$PGPW" -p 5433:5432 postgres:17
    OPERATION_RECONCILER_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
        uv run pytest server/swagger_server/test/test_operation_reconciler_live.py -q
"""

import os
import shlex
from datetime import datetime, timezone
from uuid import uuid4

import pytest

_DSN = os.getenv("OPERATION_RECONCILER_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live reconciler test requires OPERATION_RECONCILER_TEST_DSN (a reachable Postgres)",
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
    """Wire-shaped fake: COU/role lists the tests mutate directly."""

    def __init__(self):
        self.cous = []
        self.roles_by_cou = {}

    def cous_view_per_co(self):
        return {"Cous": list(self.cous)}

    def coperson_roles_view_per_cou(self, cou_id):
        return {"CoPersonRoles": list(self.roles_by_cou.get(int(cou_id), []))}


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
def scenario(app_db, monkeypatch):
    """A drifted world: one healthy COU, one mirror row whose COU is gone,
    one orphan registry COU, one broken project link, one role mismatch,
    and one needs_reconciliation operation."""
    flask_app, db = app_db
    from swagger_server.database.models.operations import (
        EnumOperationStatus,
        FabricOperation,
    )
    from swagger_server.database.models.people import (
        FabricGroups,
        FabricPeople,
        FabricRoles,
    )
    from swagger_server.database.models.projects import FabricProjects
    from swagger_server.database.models.tasks import TaskRun
    from swagger_server.response_code import registry_client

    fake = _FakeRegistry()
    monkeypatch.setattr(registry_client, "_api", fake)
    project_uuid = str(uuid4())
    with flask_app.app_context():
        for model in (TaskRun, FabricRoles, FabricGroups, FabricOperation):
            db.session.query(model).delete()
        db.session.query(FabricProjects).delete()
        db.session.query(FabricPeople).delete()
        person = FabricPeople(
            uuid=str(uuid4()),
            display_name="Drift Person",
            preferred_email="drift@example.com",
            co_person_id=7,
            active=True,
            updated=datetime.now(_UTC),
            registered_on=datetime.now(_UTC),
        )
        db.session.add(person)
        db.session.flush()

        def _group(co_cou_id, suffix):
            group = FabricGroups(
                co_cou_id=co_cou_id,
                name="{0}-{1}".format(project_uuid, suffix),
                description="d",
                created=datetime.now(_UTC),
            )
            db.session.add(group)
            return group

        _group(1, "pm")  # healthy
        _group(2, "po")  # gone in the registry
        project = FabricProjects(
            uuid=project_uuid,
            name="Drifted Project",
            description="d",
            facility="FABRIC",
            created=datetime.now(_UTC),
            co_cou_id_pm=1,
            co_cou_id_po=2,
        )
        db.session.add(project)
        operation = FabricOperation(
            uuid=str(uuid4()),
            operation_type="project_create",
            resource_type="projects",
            status=EnumOperationStatus.needs_reconciliation,
            current_step="cou:po",
            request_json={"project_uuid": project_uuid},
            error_json={"reason": "execution lease expired (executor died mid-flight)"},
        )
        db.session.add(operation)
        # local role on the healthy COU that the registry no longer has
        db.session.add(
            FabricRoles(
                affiliation="member",
                co_cou_id=1,
                co_person_id=7,
                co_person_role_id=71,
                name="{0}-pm".format(project_uuid),
                description="d",
                people_id=person.id,
                status="Active",
            )
        )
        db.session.commit()
        operation_uuid = operation.uuid

    fake.cous = [
        {"Id": "1", "Name": "{0}-pm".format(project_uuid), "Deleted": "false"},
        # orphan project COU never mirrored locally
        {"Id": "9", "Name": "{0}-tk".format(project_uuid), "Deleted": "false"},
        # unrelated facility COU: must NOT be flagged
        {"Id": "10", "Name": "facility-operators", "Deleted": "false"},
    ]
    # registry has role 72 on COU 1; the mirror has 71 instead. The orphan
    # COU 9 also has a registry role and must be scanned despite no mirror row.
    fake.roles_by_cou = {
        1: [{"Id": "72", "PersonId": "8", "Status": "Active"}],
        9: [{"Id": "91", "PersonId": "9", "Status": "Active"}],
    }
    return {"project_uuid": project_uuid, "operation_uuid": operation_uuid}


def test_reconcile_reports_all_drift_and_annotates_inbox(app_db, scenario):
    flask_app, db = app_db
    from swagger_server.database.models.operations import FabricOperation
    from swagger_server.response_code.operation_reconciler import reconcile_operations

    with flask_app.app_context():
        report = reconcile_operations()

        assert report["summary"] == {
            "needs_reconciliation": 1,
            "cou_registry_missing": 1,
            "cou_mirror_missing": 1,
            "cou_name_mismatch": 0,
            "project_link_broken": 1,
            "role_mirror_missing": 2,
            "role_registry_missing": 1,
        }
        (inbox_item,) = report["needs_reconciliation"]
        assert inbox_item["uuid"] == scenario["operation_uuid"]
        assert inbox_item["current_step"] == "cou:po"
        assert report["cou_drift"]["registry_missing"][0]["co_cou_id"] == 2
        assert report["cou_drift"]["mirror_missing"][0]["co_cou_id"] == 9
        assert report["cou_drift"]["project_link_broken"][0]["attr"] == "co_cou_id_po"
        assert report["role_drift"]["mirror_missing"] == [
            {"co_cou_id": 9, "co_person_role_id": 91},
            {"co_cou_id": 1, "co_person_role_id": 72}
        ]
        assert report["role_drift"]["registry_missing"] == [
            {"co_cou_id": 1, "co_person_role_id": 71}
        ]

        # inbox annotation: report marker merged, original reason preserved
        db.session.expire_all()
        operation = FabricOperation.query.filter_by(
            uuid=scenario["operation_uuid"]
        ).one()
        assert operation.status.name == "needs_reconciliation"  # untouched
        assert "lease expired" in operation.error_json["reason"]
        assert operation.error_json["reconciliation"]["current_step"] == "cou:po"


def test_recorded_task_publishes_report_as_result_json(app_db, scenario):
    flask_app, db = app_db
    from swagger_server.database.models.tasks import TaskRun
    from swagger_server.response_code.task_monitor import run_operation_reconciler_task

    run_operation_reconciler_task(flask_app)

    with flask_app.app_context():
        db.session.expire_all()
        (run,) = TaskRun.query.all()
        assert run.status.name == "succeeded"
        assert run.result_json["summary"]["needs_reconciliation"] == 1
        assert run.result_json["cou_drift"]["mirror_missing"][0]["co_cou_id"] == 9
