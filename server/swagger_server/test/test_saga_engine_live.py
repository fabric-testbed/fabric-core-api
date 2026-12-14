"""Live tests for the step 12a saga engine against a real Postgres: the
registry_client step primitives stage real FabricGroups/FabricRoles mirror
rows (with a FAKE registry client - no COmanage is contacted) and prove
idempotent re-execution, and advance_operation_step drives the current_step
cursor on real fabric_operations rows with the guarded-CAS discipline.

Skips cleanly unless a reachable DSN is provided via SAGA_ENGINE_TEST_DSN::

    export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
    docker run --rm -d --name pg -e POSTGRES_PASSWORD="$PGPW" -p 5433:5432 postgres:17
    SAGA_ENGINE_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
        uv run pytest server/swagger_server/test/test_saga_engine_live.py -q
"""

import os
import shlex
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.orm import sessionmaker

_DSN = os.getenv("SAGA_ENGINE_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live saga-engine test requires SAGA_ENGINE_TEST_DSN (a reachable Postgres)",
)

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_THIS_DIR)))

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


class _FakeRegistry:
    """Stands in for ComanageApi: mutable COU/role lists + call counters."""

    def __init__(self):
        self.cous = []
        self.roles = []
        self.cous_add_calls = 0
        self.roles_add_calls = 0
        self.roles_delete_calls = 0
        self._next_id = 100

    def _mint(self):
        self._next_id += 1
        return self._next_id

    def cous_view_per_co(self):
        return {"Cous": list(self.cous)}

    def cous_add(self, name, description=None, parent_id=None):
        self.cous_add_calls += 1
        cou_id = self._mint()
        self.cous.append({"Id": str(cou_id), "Name": name, "Deleted": "false"})
        return {"Id": str(cou_id)}

    def cous_edit(self, cou_id, name=None, description=None, parent_id=None):
        return True

    def coperson_roles_view_per_coperson(self, coperson_id):
        return {
            "CoPersonRoles": [
                role for role in self.roles if int(role["PersonId"]) == int(coperson_id)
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

    def coperson_roles_delete(self, coperson_role_id):
        self.roles_delete_calls += 1
        self.roles = [
            role for role in self.roles if int(role["Id"]) != int(coperson_role_id)
        ]
        return True


@pytest.fixture(scope="module")
def app_db():
    _configure_environment()

    from swagger_server.__main__ import app as flask_app
    from swagger_server.database.db import db

    with flask_app.app_context():
        db.Model.metadata.drop_all(bind=db.engine)  # a prior aborted run
        db.Model.metadata.create_all(bind=db.engine)
    yield flask_app, db
    with flask_app.app_context():
        db.session.rollback()
        db.Model.metadata.drop_all(bind=db.engine)


@pytest.fixture()
def registry(app_db, monkeypatch):
    """A clean slate plus a fake registry injected at the _api memo seam."""
    flask_app, db = app_db
    from swagger_server.database.models.operations import FabricOperation
    from swagger_server.database.models.people import (
        FabricGroups,
        FabricPeople,
        FabricRoles,
    )
    from swagger_server.response_code import registry_client

    fake = _FakeRegistry()
    monkeypatch.setattr(registry_client, "_api", fake)
    with flask_app.app_context():
        db.session.query(FabricRoles).delete()
        db.session.query(FabricGroups).delete()
        db.session.query(FabricOperation).delete()
        db.session.query(FabricPeople).delete()
        db.session.commit()
    return fake


def _person(db, co_person_id):
    from swagger_server.database.models.people import FabricPeople

    person = FabricPeople(
        uuid=str(uuid4()),
        display_name="Saga Person",
        preferred_email="saga@example.com",
        co_person_id=co_person_id,
        active=True,
        updated=datetime.now(_UTC),
        registered_on=datetime.now(_UTC),
    )
    db.session.add(person)
    db.session.commit()
    return person


def _groups(db):
    from swagger_server.database.models.people import FabricGroups

    db.session.expire_all()
    return FabricGroups.query.order_by(FabricGroups.id.asc()).all()


def _roles(db):
    from swagger_server.database.models.people import FabricRoles

    db.session.expire_all()
    return FabricRoles.query.order_by(FabricRoles.id.asc()).all()


# ---------------------------------------------------------------------------
# ensure_cou / rename_cou
# ---------------------------------------------------------------------------


def test_ensure_cou_creates_then_resumes_idempotently(app_db, registry):
    flask_app, db = app_db
    from swagger_server.response_code import registry_client

    with flask_app.app_context():
        cou_id = registry_client.ensure_cou("proj-1-pm", description="pm cou")
        db.session.commit()
        assert registry.cous_add_calls == 1
        (group,) = _groups(db)
        assert group.co_cou_id == cou_id
        assert group.name == "proj-1-pm"

        # resume: the COU now exists in the registry AND the mirror -
        # re-running the step must not create anything
        again = registry_client.ensure_cou("proj-1-pm", description="pm cou")
        db.session.commit()
        assert again == cou_id
        assert registry.cous_add_calls == 1
        assert len(_groups(db)) == 1


def test_ensure_cou_restages_missing_mirror_row(app_db, registry):
    """Registry has the COU but the local mirror lost it (crash before
    commit): the step re-stages the row instead of duplicating the COU."""
    flask_app, db = app_db
    from swagger_server.response_code import registry_client

    registry.cous.append({"Id": "555", "Name": "proj-2-po", "Deleted": "false"})
    with flask_app.app_context():
        cou_id = registry_client.ensure_cou("proj-2-po")
        db.session.commit()
        assert cou_id == 555
        assert registry.cous_add_calls == 0
        (group,) = _groups(db)
        assert group.co_cou_id == 555


def test_rename_cou_updates_mirror(app_db, registry):
    flask_app, db = app_db
    from swagger_server.response_code import registry_client

    with flask_app.app_context():
        cou_id = registry_client.ensure_cou("proj-3-pm", description="old")
        db.session.commit()
        assert registry_client.rename_cou(cou_id, name="proj-3-renamed-pm") is True
        db.session.commit()
        (group,) = _groups(db)
        assert group.name == "proj-3-renamed-pm"

        with pytest.raises(registry_client.RegistryStepError):
            registry_client.rename_cou(999999, name="nope")


def test_primitives_honor_explicit_session(app_db, registry):
    """Mirror reads must use the caller's session so staged rows can be
    renamed/deleted before the saga's atomic commit."""
    flask_app, db = app_db
    from swagger_server.database.models.people import FabricGroups
    from swagger_server.response_code import registry_client

    with flask_app.app_context():
        Session = sessionmaker(bind=db.engine)
        explicit_session = Session()
        try:
            cou_id = registry_client.ensure_cou(
                "proj-7-pm", description="explicit", session=explicit_session)
            assert explicit_session.query(FabricGroups).filter_by(
                co_cou_id=cou_id).one_or_none() is not None
            assert FabricGroups.query.filter_by(co_cou_id=cou_id).one_or_none() is None

            assert registry_client.rename_cou(
                cou_id, name="proj-7-renamed-pm", session=explicit_session) is True
            explicit_session.commit()

            db.session.expire_all()
            group = FabricGroups.query.filter_by(co_cou_id=cou_id).one()
            assert group.name == "proj-7-renamed-pm"
        finally:
            explicit_session.rollback()
            explicit_session.close()


# ---------------------------------------------------------------------------
# ensure_person_role / remove_person_role
# ---------------------------------------------------------------------------


def test_ensure_person_role_creates_then_resumes_idempotently(app_db, registry):
    flask_app, db = app_db
    from swagger_server.response_code import registry_client

    with flask_app.app_context():
        person = _person(db, co_person_id=9001)
        cou_id = registry_client.ensure_cou("proj-4-pm")
        db.session.commit()
        (group,) = _groups(db)

        role_id = registry_client.ensure_person_role(person, group)
        db.session.commit()
        assert registry.roles_add_calls == 1
        (role,) = _roles(db)
        assert role.co_person_role_id == role_id
        assert role.co_cou_id == cou_id
        assert role.people_id == person.id

        again = registry_client.ensure_person_role(person, group)
        db.session.commit()
        assert again == role_id
        assert registry.roles_add_calls == 1
        assert len(_roles(db)) == 1


def test_remove_person_role_is_idempotent(app_db, registry):
    flask_app, db = app_db
    from swagger_server.response_code import registry_client

    with flask_app.app_context():
        person = _person(db, co_person_id=9002)
        registry_client.ensure_cou("proj-5-pm")
        db.session.commit()
        (group,) = _groups(db)
        role_id = registry_client.ensure_person_role(person, group)
        db.session.commit()

        assert registry_client.remove_person_role(role_id) is True
        db.session.commit()
        assert _roles(db) == []
        assert registry.roles_delete_calls == 1

        # second removal: registry 404s (role gone) - still True, no rows
        from requests.exceptions import HTTPError

        def _raise_404(coperson_role_id):
            raise HTTPError(response=SimpleNamespace(status_code=404))

        registry.coperson_roles_delete = _raise_404
        assert registry_client.remove_person_role(role_id) is True
        db.session.commit()
        assert _roles(db) == []


# ---------------------------------------------------------------------------
# advance_operation_step (guarded current_step CAS)
# ---------------------------------------------------------------------------


def _begin_running_operation(lock_owner):
    from swagger_server.response_code.operations_utils import (
        begin_operation,
        start_operation,
    )

    operation, created, conflict = begin_operation(
        operation_type="project_create",
        resource_type="projects",
        resource_uuid=None,
        request_json={"name": "Saga Project"},
    )
    assert created and not conflict
    assert start_operation(operation.id, lock_owner) is not None
    return operation


def test_advance_operation_step_moves_the_cursor(app_db, registry):
    flask_app, db = app_db
    from swagger_server.database.models.operations import FabricOperation
    from swagger_server.response_code.operations_utils import advance_operation_step

    with flask_app.app_context():
        operation = _begin_running_operation("worker-a:1")

        assert advance_operation_step(operation.id, "worker-a:1", "cou:pm") is not None
        db.session.expire_all()
        row = FabricOperation.query.filter_by(id=operation.id).one()
        assert row.current_step == "cou:pm"

        # wrong owner: guard refuses, cursor unchanged
        assert advance_operation_step(operation.id, "worker-b:2", "cou:po") is None
        db.session.expire_all()
        row = FabricOperation.query.filter_by(id=operation.id).one()
        assert row.current_step == "cou:pm"


def test_advance_refuses_non_running_operations(app_db, registry):
    flask_app, _db = app_db
    from swagger_server.response_code.operations_utils import (
        advance_operation_step,
        fail_operation,
    )

    with flask_app.app_context():
        operation = _begin_running_operation("worker-a:1")
        assert (
            fail_operation(operation.id, "worker-a:1", error_json={"e": 1}) is not None
        )
        assert advance_operation_step(operation.id, "worker-a:1", "cou:pm") is None


def test_advance_guard_loss_discipline_rolls_back_staged_state(app_db, registry):
    """The 11c rule applied to the cursor: commit=False while the session
    carries staged mirror rows; a lost guard -> rollback discards them; a won
    guard -> one commit lands cursor + staged rows together."""
    flask_app, db = app_db
    from swagger_server.database.models.operations import FabricOperation
    from swagger_server.response_code import registry_client
    from swagger_server.response_code.operations_utils import advance_operation_step

    with flask_app.app_context():
        operation = _begin_running_operation("worker-a:1")

        # guard LOSS: staged COU mirror row must not survive the rollback
        registry_client.ensure_cou("proj-6-pm")
        assert (
            advance_operation_step(operation.id, "worker-b:2", "cou:pm", commit=False)
            is None
        )
        db.session.rollback()
        assert _groups(db) == []

        # guard WIN: staged row + cursor land in ONE commit
        registry_client.ensure_cou("proj-6-pm")
        assert (
            advance_operation_step(operation.id, "worker-a:1", "cou:pm", commit=False)
            is not None
        )
        db.session.commit()
        assert len(_groups(db)) == 1
        db.session.expire_all()
        row = FabricOperation.query.filter_by(id=operation.id).one()
        assert row.current_step == "cou:pm"
