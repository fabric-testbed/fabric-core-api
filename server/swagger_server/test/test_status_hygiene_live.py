"""Live tests for step 13a status hygiene against a real Postgres: the new
uniqueness DDL actually arbitrates (partial unique on testbed_info.is_active,
unique sshkeys (people_id, fingerprint), global unique subject-identifier sub),
the upsert/flush conversions survive the happy path they used to break, and
the duplicate races surface as deterministic 409s through the real handlers.

These prove what the DB-free tests (test_status_hygiene.py) cannot:

  * testbed-info POST over an existing active row still succeeds — the
    explicit flush orders the deactivate UPDATE before the new INSERT, so the
    partial unique index does not reject the happy path itself;
  * a second active testbed_info row is impossible at the schema level;
  * sshkeys PUT of an already-held fingerprint is a 409 (was silently a
    duplicate row: the only DB constraint was (public_key, people_id));
  * the sshkeys concurrent-PUT race path (put_sshkey past the controller
    precheck) raises IntegrityError for the controller's 409 arm;
  * storage POST/PATCH volume-name duplicates are 409s through the handlers;
  * ON CONFLICT DO NOTHING semantics on the subject-identifier global unique.

Skips cleanly unless STATUS_HYGIENE_TEST_DSN is set::

    export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
    docker run --rm -d --name pg -e POSTGRES_PASSWORD="$PGPW" -p 5433:5432 postgres:17
    STATUS_HYGIENE_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
        uv run pytest server/swagger_server/test/test_status_hygiene_live.py -q
"""

import os
import shlex
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

_DSN = os.getenv("STATUS_HYGIENE_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live status-hygiene test requires STATUS_HYGIENE_TEST_DSN (a reachable Postgres)",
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
def world(app_db):
    """Clean slate: one facility-operator person and one project."""
    flask_app, db = app_db
    from swagger_server.database.models.people import (
        FabricPeople,
        FabricRoles,
        UserSubjectIdentifiers,
    )
    from swagger_server.database.models.projects import FabricProjects
    from swagger_server.database.models.sshkeys import FabricSshKeys
    from swagger_server.database.models.storage import FabricStorage, StorageSites
    from swagger_server.database.models.testbed_info import FabricTestbedInfo

    with flask_app.app_context():
        db.session.execute(db.Model.metadata.tables["projects_storage"].delete())
        for model in (
            StorageSites,
            FabricStorage,
            FabricSshKeys,
            UserSubjectIdentifiers,
            FabricTestbedInfo,
            FabricRoles,
        ):
            db.session.query(model).delete()
        db.session.query(FabricProjects).delete()
        db.session.query(FabricPeople).delete()

        operator = FabricPeople(
            uuid=str(uuid4()),
            display_name="Operator",
            preferred_email="operator@example.com",
            co_person_id=9200,
            active=True,
            updated=datetime.now(_UTC),
            registered_on=datetime.now(_UTC),
        )
        db.session.add(operator)
        db.session.flush()
        db.session.add(
            FabricRoles(
                affiliation="member",
                co_cou_id=700,
                co_person_id=9200,
                co_person_role_id=7000,
                name=os.environ["COU_NAME_FACILITY_OPERATORS"],
                description="fac-ops",
                people_id=operator.id,
                status="Active",
            )
        )
        project = FabricProjects(
            uuid=str(uuid4()),
            name="Hygiene Project",
            description="d",
            facility="FABRIC",
            created=datetime.now(_UTC),
            active=True,
            review_required=False,
            expires_on=datetime.now(_UTC) + timedelta(days=365),
        )
        db.session.add(project)
        db.session.commit()
        return {
            "operator_id": operator.id,
            "operator_uuid": str(operator.uuid),
            "project_uuid": str(project.uuid),
        }


def _operator(world):
    from swagger_server.database.models.people import FabricPeople

    return FabricPeople.query.filter_by(uuid=world["operator_uuid"]).one()


# ---------------------------------------------------------------------------
# testbed_info: flush-order fix + single-active invariant + 409 race arm
# ---------------------------------------------------------------------------


def test_testbed_info_post_replaces_active_row(app_db, world, monkeypatch):
    flask_app, db = app_db
    from swagger_server.database.models.testbed_info import FabricTestbedInfo
    from swagger_server.response_code import testbed_info_controller
    from swagger_server.response_code.vouch_utils import IdSourceEnum

    with flask_app.app_context():
        operator = _operator(world)
        monkeypatch.setattr(
            testbed_info_controller,
            "get_person_by_login_claims",
            lambda: (operator, IdSourceEnum.SERVICES.value),
        )
        for marker in ("v1", "v2"):
            body = SimpleNamespace(testbed_info={"marker": marker})
            with flask_app.test_request_context(
                json={"testbed_info": {"marker": marker}}
            ):
                response = testbed_info_controller.testbed_info_post.__wrapped__(
                    body=body
                )
            # without the 13a flush, the SECOND post IntegrityErrors on the
            # happy path (INSERT flushed before the deactivate UPDATE)
            assert response.status_code == 200, marker

        active = FabricTestbedInfo.query.filter_by(is_active=True).one()
        assert active.json_data == {"marker": "v2"}
        assert FabricTestbedInfo.query.count() == 2


def test_testbed_info_second_active_row_impossible(app_db, world):
    flask_app, db = app_db
    from sqlalchemy.exc import IntegrityError

    from swagger_server.database.models.testbed_info import FabricTestbedInfo

    with flask_app.app_context():
        for _ in range(2):
            db.session.add(
                FabricTestbedInfo(
                    is_active=True,
                    json_data={"marker": "dup"},
                    uuid=str(uuid4()),
                    created=datetime.now(_UTC),
                    created_by_uuid=world["operator_uuid"],
                )
            )
        with pytest.raises(IntegrityError):
            db.session.commit()
        db.session.rollback()


# ---------------------------------------------------------------------------
# sshkeys: PUT duplicate -> 409; the race path raises for the 409 arm
# ---------------------------------------------------------------------------


def _generated_key():
    from fss_utils.sshkey import FABRICSSHKey

    key = FABRICSSHKey.generate("hygiene@example.com", "rsa")
    return "{0} {1} {2}".format(key.name, key.public_key, key.comment)


def test_sshkeys_put_duplicate_yields_409(app_db, world, monkeypatch):
    flask_app, db = app_db
    from swagger_server.response_code import sshkeys_controller

    public_openssh = _generated_key()
    with flask_app.app_context():
        operator = _operator(world)
        monkeypatch.setattr(
            sshkeys_controller,
            "get_person_by_login_claims",
            lambda: (operator, "cookie"),
        )
        body = SimpleNamespace(
            keytype="sliver", public_openssh=public_openssh, description="k"
        )
        with flask_app.test_request_context(json={}):
            first = sshkeys_controller.sshkeys_put.__wrapped__(body=body)
        assert first.status_code == 200

        db.session.expire_all()
        with flask_app.test_request_context(json={}):
            duplicate = sshkeys_controller.sshkeys_put.__wrapped__(body=body)
        assert duplicate.status_code == 409
        assert "not unique" in duplicate.headers["X-Error"]


def test_put_sshkey_race_path_raises_integrity_error(app_db, world):
    flask_app, db = app_db
    from sqlalchemy.exc import IntegrityError

    from swagger_server.response_code.sshkeys_utils import put_sshkey

    public_openssh = _generated_key()
    with flask_app.app_context():
        operator = _operator(world)
        body = SimpleNamespace(
            keytype="sliver", public_openssh=public_openssh, description="k"
        )
        put_sshkey(body=body, fab_person=operator)
        # a concurrent PUT that passed the controller precheck hits the new
        # unique (people_id, fingerprint) index and must RAISE (the legacy
        # bare except swallowed it into a returned cors_500 object)
        with pytest.raises(IntegrityError):
            put_sshkey(body=body, fab_person=operator)
        db.session.rollback()


# ---------------------------------------------------------------------------
# storage: POST duplicate precheck + PATCH volume_name duplicate -> 409
# ---------------------------------------------------------------------------


def _storage_body(world, volume_name):
    return SimpleNamespace(
        expires_on=str(datetime.now(_UTC) + timedelta(days=30)),
        project_uuid=world["project_uuid"],
        requested_by_uuid=world["operator_uuid"],
        site_list=["SITE1"],
        volume_name=volume_name,
        volume_size_gb=10,
    )


def test_storage_post_duplicate_yields_409(app_db, world, monkeypatch):
    flask_app, db = app_db
    from swagger_server.response_code import storage_controller

    with flask_app.app_context():
        operator = _operator(world)
        monkeypatch.setattr(
            storage_controller,
            "get_person_by_login_claims",
            lambda: (operator, "cookie"),
        )
        monkeypatch.setattr(
            storage_controller,
            "storage_uuid_get",
            lambda uuid: SimpleNamespace(status_code=200),
        )
        with flask_app.test_request_context(json={}):
            first = storage_controller.storage_post.__wrapped__(
                body=_storage_body(world, "volume-a")
            )
        assert first.status_code == 200

        with flask_app.test_request_context(json={}):
            duplicate = storage_controller.storage_post.__wrapped__(
                body=_storage_body(world, "volume-a")
            )
        assert duplicate.status_code == 409
        assert "Duplicate" in duplicate.headers["X-Error"]


def test_storage_patch_volume_name_duplicate_yields_409(app_db, world, monkeypatch):
    flask_app, db = app_db
    from swagger_server.database.models.storage import FabricStorage
    from swagger_server.response_code import storage_controller
    from swagger_server.response_code.storage_utils import (
        create_storage_allocation_from_api,
    )

    with flask_app.app_context():
        operator = _operator(world)
        monkeypatch.setattr(
            storage_controller,
            "get_person_by_login_claims",
            lambda: (operator, "cookie"),
        )
        first = create_storage_allocation_from_api(
            body=_storage_body(world, "volume-b"), storage_creator=operator
        )
        second = create_storage_allocation_from_api(
            body=_storage_body(world, "volume-c"), storage_creator=operator
        )
        db.session.commit()
        second_uuid = str(second.uuid)

        body = SimpleNamespace(
            expires_on=None, site_list=None, volume_name="volume-b", volume_size_gb=None
        )
        with flask_app.test_request_context(json={}):
            response = storage_controller.storage_uuid_patch.__wrapped__(
                uuid=second_uuid, body=body
            )
        assert response.status_code == 409
        assert "not unique" in response.headers["X-Error"]
        db.session.expire_all()
        renamed = FabricStorage.query.filter_by(uuid=second_uuid).one()
        assert renamed.volume_name == "volume-c"  # the rename did not apply


def test_storage_sites_add_is_idempotent(app_db, world):
    flask_app, db = app_db
    from swagger_server.response_code.storage_utils import (
        create_storage_allocation_from_api,
        update_storage_site_list,
    )

    with flask_app.app_context():
        operator = _operator(world)
        storage = create_storage_allocation_from_api(
            body=_storage_body(world, "volume-sites"), storage_creator=operator
        )
        db.session.commit()
        update_storage_site_list(
            fab_storage=storage, site_list=["SITE1", "SITE2", "SITE3"]
        )
        update_storage_site_list(
            fab_storage=storage, site_list=["SITE1", "SITE2", "SITE3"]
        )
        db.session.expire_all()
        assert sorted(s.site for s in storage.sites) == ["SITE1", "SITE2", "SITE3"]


# ---------------------------------------------------------------------------
# subject identifiers: global unique + ON CONFLICT DO NOTHING semantics
# ---------------------------------------------------------------------------


def test_subject_identifier_global_unique_do_nothing(app_db, world):
    flask_app, db = app_db
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from swagger_server.database.models.people import (
        FabricPeople,
        UserSubjectIdentifiers,
    )

    with flask_app.app_context():
        other = FabricPeople(
            uuid=str(uuid4()),
            display_name="Other",
            preferred_email="other@example.com",
            co_person_id=9201,
            active=True,
            updated=datetime.now(_UTC),
            registered_on=datetime.now(_UTC),
        )
        db.session.add(other)
        db.session.flush()

        def _insert(people_id, sub):
            result = db.session.execute(
                pg_insert(UserSubjectIdentifiers)
                .values(people_id=people_id, sub=sub)
                .on_conflict_do_nothing()
            )
            db.session.commit()
            return result.rowcount

        assert _insert(world["operator_id"], "http://cilogon.org/serverA/users/1") == 1
        # same person, same sub: no-op (was the check-then-insert race window)
        assert _insert(world["operator_id"], "http://cilogon.org/serverA/users/1") == 0
        # DIFFERENT person, same sub: refused by the GLOBAL unique - the
        # COmanage duplicate-CoPeople hazard cannot mint a second owner
        assert _insert(other.id, "http://cilogon.org/serverA/users/1") == 0
        assert (
            UserSubjectIdentifiers.query.filter_by(
                sub="http://cilogon.org/serverA/users/1"
            )
            .one()
            .people_id
            == world["operator_id"]
        )
        assert _insert(other.id, "http://cilogon.org/serverA/users/2") == 1
