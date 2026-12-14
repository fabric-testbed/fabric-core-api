"""Live tests for the step 13c person_refresh job against a real Postgres with
a FAKE COmanage api (nothing external contacted): the singleton enqueue
collapses, the worker refresh advances the stamp and recomputes active from
registry roles, a refresh that does not complete gets retry/backoff, the
org-affiliation FK backfill runs in the job (folded from people_uuid_get), and
the whoami/check-cookie loop works end to end - local fast path + stale
enqueue, sub-drift healing, and the first-login bootstrap create.

Skips cleanly unless PERSON_REFRESH_TEST_DSN is set::

    export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
    docker run --rm -d --name pg -e POSTGRES_PASSWORD="$PGPW" -p 5433:5432 postgres:17
    PERSON_REFRESH_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
        uv run pytest server/swagger_server/test/test_person_refresh_live.py -q
"""

import os
import shlex
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

_DSN = os.getenv("PERSON_REFRESH_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live person-refresh test requires PERSON_REFRESH_TEST_DSN (a reachable Postgres)",
)

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_THIS_DIR)))
_UTC = timezone.utc

_SUB_A = "http://cilogon.org/serverA/users/1001"
_SUB_B = "http://cilogon.org/serverA/users/2002"
_SUB_NEW = "http://cilogon.org/serverB/users/1001"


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


class _FakeComanage:
    """Wire-shaped fake of the ComanageApi surface the refresh chain reads.

    Keyed by co_person_id; identifiers carry the oidcsub list, roles carry
    (Id, CouId, Status), org links point at org identities.
    """

    def __init__(self):
        self.people = {}  # co_person_id -> dict(subs=[], emails=[], roles=[], orgs=[])

    def seed_person(self, co_person_id, subs, roles=None, emails=None, orgs=None):
        self.people[co_person_id] = {
            "subs": list(subs),
            "roles": list(roles or []),
            "emails": list(emails or []),
            "orgs": list(orgs or []),
        }

    def _by_sub(self, identifier):
        for co_person_id, entry in self.people.items():
            if identifier in entry["subs"]:
                return co_person_id
        return None

    # --- reads used by the refresh chain -----------------------------------
    def copeople_view_per_identifier(self, identifier, distinct_by_id=True):
        co_person_id = self._by_sub(identifier)
        if co_person_id is None:
            return {"CoPeople": []}
        return {"CoPeople": [{"Id": co_person_id}]}

    def copeople_view_one(self, coperson_id):
        return {"CoPeople": [{"Created": "2024-01-01 00:00:00"}]}

    def names_view_per_person(self, person_type, person_id):
        return {
            "Names": [{"PrimaryName": True, "Given": "User", "Family": str(person_id)}]
        }

    def email_addresses_view_per_person(self, person_type, person_id):
        emails = self.people.get(person_id, {}).get("emails", [])
        return {
            "EmailAddresses": [
                {"Id": 9000 + i, "Mail": mail, "Type": "official"}
                for i, mail in enumerate(emails)
            ]
        }

    def identifiers_view_per_entity(self, entity_type, entity_id):
        subs = self.people.get(entity_id, {}).get("subs", [])
        return {"Identifiers": [{"Type": "oidcsub", "Identifier": sub} for sub in subs]}

    def coperson_roles_view_per_coperson(self, coperson_id):
        roles = self.people.get(coperson_id, {}).get("roles", [])
        return {
            "CoPersonRoles": [
                {
                    # ints, like the real COmanage JSON - update_people_roles
                    # compares the raw Id against an int list
                    "Id": role_id,
                    "CouId": cou_id,
                    "Status": "Active",
                    "Affiliation": "member",
                }
                for role_id, cou_id in roles
            ]
        }

    def coorg_identity_links_view_by_identity(self, identity_type, identity_id):
        orgs = self.people.get(identity_id, {}).get("orgs", [])
        return {"CoOrgIdentityLinks": [{"OrgIdentityId": oid} for oid, _org in orgs]}

    def org_identities_view_one(self, org_identity_id):
        for entry in self.people.values():
            for oid, org in entry["orgs"]:
                if oid == org_identity_id:
                    return {
                        "OrgIdentities": [
                            {
                                "Id": oid,
                                "O": org,
                                "Affiliation": "faculty",
                                "Deleted": False,
                            }
                        ]
                    }
        return {"OrgIdentities": []}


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
    """Clean slate + fake registry + one stale person known to COmanage."""
    flask_app, db = app_db
    from swagger_server.database.models.job_queue import JobQueue
    from swagger_server.database.models.people import (
        EmailAddresses,
        FabricGroups,
        FabricPeople,
        FabricRoles,
        Organizations,
        UserOrgAffiliations,
        UserSubjectIdentifiers,
    )
    from swagger_server.database.models.preferences import FabricPreferences
    from swagger_server.database.models.profiles import FabricProfilesPeople
    from swagger_server.response_code import comanage_utils, people_utils

    fake = _FakeComanage()
    monkeypatch.setattr(comanage_utils, "api", fake)
    monkeypatch.setattr(people_utils, "api", fake)

    active_cou_id = int(os.environ["COU_ID_ACTIVE_USERS"])
    with flask_app.app_context():
        for model in (
            JobQueue,
            EmailAddresses,
            FabricRoles,
            UserOrgAffiliations,
            UserSubjectIdentifiers,
            FabricPreferences,
            FabricProfilesPeople,
            FabricGroups,
            FabricPeople,
            Organizations,
        ):
            db.session.query(model).delete()

        db.session.add(
            FabricGroups(
                co_cou_id=active_cou_id,
                name=os.environ["COU_NAME_ACTIVE_USERS"],
                description="active users",
                created=datetime.now(_UTC),
            )
        )
        person = FabricPeople(
            uuid=str(uuid4()),
            display_name="User 42",
            preferred_email="user42@example.com",
            co_person_id=42,
            active=False,  # stale local mirror: the fake registry says active
            updated=datetime.now(_UTC) - timedelta(hours=6),
            registered_on=datetime.now(_UTC),
        )
        db.session.add(person)
        db.session.flush()
        db.session.add(UserSubjectIdentifiers(people_id=person.id, sub=_SUB_A))
        db.session.commit()

        fake.seed_person(
            42,
            subs=[_SUB_A],
            roles=[(7001, active_cou_id)],
            emails=["user42@example.com"],
            orgs=[(55, "Example University")],
        )
        return {"fake": fake, "person_uuid": str(person.uuid), "person_id": person.id}


def _person(db, uuid):
    from swagger_server.database.models.people import FabricPeople

    db.session.expire_all()
    return FabricPeople.query.filter_by(uuid=uuid).one()


def _jobs(db):
    from swagger_server.database.models.job_queue import JobQueue

    db.session.expire_all()
    return JobQueue.query.order_by(JobQueue.id).all()


def test_enqueue_collapses_to_one_active_job(app_db, world):
    flask_app, db = app_db
    from swagger_server.response_code.person_refresh import enqueue_person_refresh

    with flask_app.app_context():
        _job1, created1 = enqueue_person_refresh(world["person_uuid"], reason="whoami")
        _job2, created2 = enqueue_person_refresh(
            world["person_uuid"], reason="check_cookie"
        )
        assert created1 is True
        assert created2 is False  # collapsed on (job_type, resource_key)
        (job,) = _jobs(db)
        assert job.job_type == "person_refresh"
        assert job.resource_key == world["person_uuid"]


def test_worker_refreshes_stale_person(app_db, world):
    flask_app, db = app_db
    from swagger_server import worker
    from swagger_server.response_code.person_refresh import enqueue_person_refresh

    with flask_app.app_context():
        enqueue_person_refresh(world["person_uuid"], reason="whoami")
        before = _person(db, world["person_uuid"]).updated

    assert worker.process_one_job(flask_app, "test-worker:1") is True

    with flask_app.app_context():
        person = _person(db, world["person_uuid"])
        assert person.updated > before  # the stamp advanced
        assert person.active is True  # recomputed from the fake registry role
        assert [r.name for r in person.roles] == [os.environ["COU_NAME_ACTIVE_USERS"]]
        assert person.org_affiliation is not None  # FK backfill ran in the job
        (job,) = _jobs(db)
        assert job.status.name == "succeeded"


def test_incomplete_refresh_gets_retry_backoff(app_db, world, monkeypatch):
    flask_app, db = app_db
    from swagger_server import worker
    from swagger_server.response_code import people_utils
    from swagger_server.response_code.person_refresh import enqueue_person_refresh

    # update_fabric_person swallows its own failures - simulate one by leaving
    # the stamp unmoved; the handler must surface it as a job failure
    monkeypatch.setattr(people_utils, "update_fabric_person", lambda fab_person, **_kwargs: None)
    with flask_app.app_context():
        enqueue_person_refresh(world["person_uuid"], reason="whoami")

    assert worker.process_one_job(flask_app, "test-worker:1") is True

    with flask_app.app_context():
        (job,) = _jobs(db)
        assert job.status.name == "queued"  # re-queued with backoff, not dead
        assert job.attempts == 1
        assert "did not complete" in job.last_error_json["error"]
        assert job.run_after > datetime.now(_UTC)


def test_whoami_end_to_end_stale_enqueue_then_worker_refresh(
    app_db, world, monkeypatch
):
    flask_app, db = app_db
    from swagger_server import worker
    from swagger_server.response_code import people_utils, whoami_controller

    monkeypatch.setattr(
        people_utils,
        "vouch_get_custom_claims",
        lambda: {"sub": _SUB_A, "email": "user42@example.com"},
    )
    monkeypatch.setattr(whoami_controller, "get_vouch_session_expiry", lambda: 0)

    with flask_app.app_context():
        with flask_app.test_request_context():
            response = whoami_controller.whoami_get.__wrapped__()
        assert response.status_code == 200
        (job,) = _jobs(db)  # the REAL local fast path found the person stale
        assert job.job_type == "person_refresh"

    assert worker.process_one_job(flask_app, "test-worker:2") is True
    with flask_app.app_context():
        assert _person(db, world["person_uuid"]).active is True


def test_whoami_bootstrap_heals_new_sub(app_db, world, monkeypatch):
    """A returning user logs in through a NEW IdP identity: the sub is unknown
    locally, the stripped helper returns an empty person, and the whoami
    bootstrap adopts the new sub synchronously (no lockout window)."""
    flask_app, db = app_db
    from swagger_server.database.models.people import UserSubjectIdentifiers
    from swagger_server.response_code import people_utils, whoami_controller

    world["fake"].people[42]["subs"].append(_SUB_NEW)
    monkeypatch.setattr(
        people_utils,
        "vouch_get_custom_claims",
        lambda: {"sub": _SUB_NEW, "email": "user42@example.com"},
    )
    monkeypatch.setattr(whoami_controller, "get_vouch_session_expiry", lambda: 0)

    with flask_app.app_context():
        with flask_app.test_request_context():
            response = whoami_controller.whoami_get.__wrapped__()
        assert response.status_code == 200
        subs = [
            s.sub
            for s in UserSubjectIdentifiers.query.filter_by(
                people_id=world["person_id"]
            ).all()
        ]
        assert sorted(subs) == sorted([_SUB_A, _SUB_NEW])  # healed, same person


def test_whoami_bootstrap_creates_first_login(app_db, world, monkeypatch):
    """The addendum High, live: an enrolled COmanage user with NO local row
    gets created by whoami's bootstrap (the stripped helper alone would have
    401ed them forever)."""
    flask_app, db = app_db
    from swagger_server.database.models.people import FabricPeople
    from swagger_server.response_code import people_utils, whoami_controller

    active_cou_id = int(os.environ["COU_ID_ACTIVE_USERS"])
    world["fake"].seed_person(
        77,
        subs=[_SUB_B],
        roles=[(7077, active_cou_id)],
        emails=["newuser@example.com"],
    )
    monkeypatch.setattr(
        people_utils,
        "vouch_get_custom_claims",
        lambda: {
            "sub": _SUB_B,
            "email": "newuser@example.com",
            "name": "New User",
            "family_name": "User",
            "given_name": "New",
        },
    )
    monkeypatch.setattr(whoami_controller, "get_vouch_session_expiry", lambda: 0)

    with flask_app.app_context():
        with flask_app.test_request_context():
            response = whoami_controller.whoami_get.__wrapped__()
        assert response.status_code == 200
        person = FabricPeople.query.filter_by(co_person_id=77).one()
        assert person.active is True
        assert person.preferred_email == "newuser@example.com"


def test_whoami_401_when_not_enrolled(app_db, world, monkeypatch):
    flask_app, db = app_db
    from swagger_server.response_code import people_utils, whoami_controller

    monkeypatch.setattr(
        people_utils,
        "vouch_get_custom_claims",
        lambda: {"sub": "http://cilogon.org/serverZ/users/9999"},
    )
    monkeypatch.setattr(whoami_controller, "get_vouch_session_expiry", lambda: 0)

    with flask_app.app_context():
        with flask_app.test_request_context():
            response = whoami_controller.whoami_get.__wrapped__()
        assert response.status_code == 401
        assert _jobs(db) == []  # no refresh enqueued for a non-user


def test_check_cookie_local_inspect_and_enqueue(app_db, world, monkeypatch):
    flask_app, db = app_db
    from swagger_server.response_code import check_cookie_controller as ccc

    monkeypatch.setattr(
        ccc,
        "vouch_get_custom_claims",
        lambda: {
            "sub": _SUB_A,
            "email": "user42@example.com",
            "name": "User 42",
            "family_name": "42",
            "given_name": "User",
        },
    )
    with flask_app.app_context():
        with flask_app.test_request_context():
            response = ccc.check_cookie_get()
        assert response.status_code == 200
        import json

        results = json.loads(response.get_data(as_text=True))["results"][0]
        assert results["fabric_attributes"]["uuid"] == world["person_uuid"]
        (job,) = _jobs(db)  # stale -> enqueued (legacy refreshed synchronously)
        assert job.job_type == "person_refresh"
