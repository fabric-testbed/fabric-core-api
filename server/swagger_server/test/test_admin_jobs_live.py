"""Live integration tests for W2: /admin/jobs against a real Connexion app and
a real Postgres.

What needs a real engine:

  * the guarded CAS transitions, including the wrong-status 409 and the
    **attempt-budget reset** — the reason retry is not a no-op;
  * the **423** when a worker's lease is live, and that an EXPIRED lease frees
    the row;
  * the **409 on the singleton collision** — requeueing a dead-lettered job
    when a newer active job already owns its (job_type, resource_key). That one
    is a partial-unique-index behaviour and cannot be faked;
  * the real authz matrix through the app (facility-operator cookie, services
    bearer, readonly 403, anonymous rejected).

Skips cleanly unless a reachable DSN is provided::

    export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
    docker run --rm -d --name pg -e POSTGRES_PASSWORD="$PGPW" -p 5433:5432 postgres:14
    ADMIN_JOBS_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
        uv run pytest server/swagger_server/test/test_admin_jobs_live.py -q
"""

import base64
import gzip
import json
import os
import shlex
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest

_DSN = os.getenv("ADMIN_JOBS_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live admin jobs test requires ADMIN_JOBS_TEST_DSN (a reachable Postgres)",
)

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_THIS_DIR)))

_SERVICES_TOKEN = "test-services-token-w2"
_READONLY_TOKEN = "test-readonly-token-w2"
_VOUCH_SECRET = "test-vouch-secret-w2"
_FACOP_SUB = "http://cilogon.org/serverT/users/w2-facop"
_FACOP_UUID = "w2-facop-uuid-0000"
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
    os.environ["READONLY_AUTHORIZATION_TOKEN"] = _READONLY_TOKEN
    os.environ["ANSIBLE_AUTHORIZATION_TOKEN"] = "test-ansible-token-unused"
    os.environ["VOUCH_JWT_SECRET"] = _VOUCH_SECRET


@pytest.fixture(scope="module")
def api():
    _configure_environment()

    from swagger_server.__main__ import app as flask_app
    from swagger_server.database.db import db
    from swagger_server.database.models.job_queue import JobQueue
    from swagger_server.database.models.people import (
        FabricPeople,
        FabricRoles,
        UserSubjectIdentifiers,
    )

    def _clean_rows():
        db.session.query(JobQueue).delete()
        db.session.query(UserSubjectIdentifiers).delete()
        db.session.query(FabricRoles).delete()
        db.session.query(FabricPeople).delete()
        db.session.commit()

    with flask_app.app_context():
        db.create_all()
        _clean_rows()
        _seed_facility_operator(db)
    yield flask_app, db
    with flask_app.app_context():
        _clean_rows()


def _seed_facility_operator(db):
    from swagger_server.database.models.people import (
        FabricPeople,
        FabricRoles,
        UserSubjectIdentifiers,
    )

    person = FabricPeople()
    person.uuid = _FACOP_UUID
    person.oidc_claim_sub = _FACOP_SUB
    person.display_name = "W2 Facility Operator"
    person.preferred_email = "w2-facop@example.net"
    person.updated = datetime.now(_UTC)
    db.session.add(person)
    db.session.flush()
    db.session.add(UserSubjectIdentifiers(people_id=person.id, sub=_FACOP_SUB))
    db.session.add(
        FabricRoles(
            affiliation="member",
            co_cou_id=100,
            co_person_id=1,
            co_person_role_id=1,
            name=os.getenv("COU_NAME_FACILITY_OPERATORS"),
            people_id=person.id,
            status="Active",
        )
    )
    db.session.commit()


def _vouch_cookie() -> dict:
    import jwt as pyjwt

    claims = {
        "CustomClaims": {
            "aud": "test",
            "email": "w2-facop@example.net",
            "family_name": "Operator",
            "given_name": "W2",
            "iss": "https://cilogon.org",
            "name": "W2 Facility Operator",
            "sub": _FACOP_SUB,
        }
    }
    token = pyjwt.encode(claims, _VOUCH_SECRET, algorithm="HS256")
    if isinstance(token, str):
        token = token.encode("utf-8")
    return {
        os.getenv("VOUCH_COOKIE_NAME"): base64.urlsafe_b64encode(
            gzip.compress(token)
        ).decode("ascii")
    }


def _client(api, cookie=False, bearer=None):
    flask_app, _ = api
    client = flask_app.test_client()
    headers = {}
    if bearer:
        headers["Authorization"] = "Bearer {0}".format(bearer)
    if cookie:
        name, value = next(iter(_vouch_cookie().items()))
        # Flask 2.2 test-client signature: (server_name, key, value)
        client.set_cookie("localhost", name, value)
    return client, headers


def _get(api, path, cookie=False, bearer=None):
    client, headers = _client(api, cookie=cookie, bearer=bearer)
    return client.get(path, headers=headers)


def _post(api, path, cookie=False, bearer=None):
    client, headers = _client(api, cookie=cookie, bearer=bearer)
    return client.post(path, headers=headers)


def _clear(db):
    from swagger_server.database.models.job_queue import JobQueue

    db.session.query(JobQueue).delete()
    db.session.commit()


def _job(
    db,
    status,
    job_type="probe",
    resource_key=None,
    attempts=0,
    max_attempts=3,
    locked_by=None,
    locked_until=None,
):
    from swagger_server.database.models.job_queue import JobQueue

    now = datetime.now(_UTC)
    job = JobQueue(
        uuid=str(uuid4()),
        job_type=job_type,
        resource_key=resource_key,
        status=status,
        attempts=attempts,
        max_attempts=max_attempts,
        priority=0,
        enqueued_at=now,
        run_after=now,
        locked_by=locked_by,
        locked_until=locked_until,
        finished_at=now
        if status.name in ("succeeded", "failed", "dead_letter")
        else None,
    )
    db.session.add(job)
    db.session.commit()
    return job


def _reload(db, uuid):
    from swagger_server.database.models.job_queue import JobQueue

    db.session.expire_all()
    return JobQueue.query.filter_by(uuid=uuid).one()


# ---------------------------------------------------------------------------
# Read surface
# ---------------------------------------------------------------------------


def test_list_returns_jobs_newest_first(api):
    from swagger_server.database.models.job_queue import EnumJobStatus

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        _job(db, EnumJobStatus.queued, job_type="alpha")
        _job(db, EnumJobStatus.dead_letter, job_type="beta")
    response = _get(api, "/admin/jobs", cookie=True)
    assert response.status_code == 200, response.data
    body = json.loads(response.data)
    assert body["type"] == "admin_jobs"
    # Served through the real handler: the list path never assigns status, so
    # this is the model default reaching the wire (it was null on 2.0.0-beta.2).
    assert body["status"] == 200
    assert body["size"] == 2
    assert body["total"] == 2
    assert [r["job_type"] for r in body["results"]] == ["beta", "alpha"]


def test_list_filters_by_status_and_type(api):
    from swagger_server.database.models.job_queue import EnumJobStatus

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        _job(db, EnumJobStatus.queued, job_type="alpha")
        _job(db, EnumJobStatus.dead_letter, job_type="beta")
        _job(db, EnumJobStatus.dead_letter, job_type="alpha")
        _job(db, EnumJobStatus.dead_letter, job_type="alpha")
    by_status = json.loads(
        _get(api, "/admin/jobs?status=dead_letter", cookie=True).data
    )
    assert by_status["total"] == 3
    by_type = json.loads(
        _get(
            api,
            "/admin/jobs?status=dead_letter&job_type=alpha&limit=1",
            cookie=True,
        ).data
    )
    assert by_type["total"] == 2
    next_link = urlsplit(by_type["links"]["next"])
    next_query = parse_qs(next_link.query)
    assert next_query["status"] == ["dead_letter"]
    assert next_query["job_type"] == ["alpha"]
    next_page = json.loads(
        _get(api, "{0}?{1}".format(next_link.path, next_link.query), cookie=True).data
    )
    assert next_page["total"] == 2
    assert {item["status"] for item in next_page["results"]} == {"dead_letter"}
    assert {item["job_type"] for item in next_page["results"]} == {"alpha"}


def test_list_rejects_an_unknown_status(api):
    response = _get(api, "/admin/jobs?status=not-a-status", cookie=True)
    # Connexion's enum validation rejects it before the handler; either way it
    # must not 500 or silently return everything.
    assert response.status_code == 400, response.data


def test_details_include_the_failure_reason(api):
    from swagger_server.database.models.job_queue import EnumJobStatus

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        job = _job(db, EnumJobStatus.dead_letter, attempts=3)
        job.last_error_json = {"error": "boom"}
        db.session.commit()
        uuid = job.uuid
    body = json.loads(_get(api, "/admin/jobs/{0}".format(uuid), cookie=True).data)
    result = body["results"][0]
    assert result["uuid"] == uuid
    assert result["status"] == "dead_letter"
    assert result["attempts"] == 3
    # The whole reason an operator opens this endpoint.
    assert result["last_error_json"] == {"error": "boom"}


def test_details_404_for_unknown_uuid(api):
    assert _get(api, "/admin/jobs/no-such-uuid", cookie=True).status_code == 404


# ---------------------------------------------------------------------------
# Retry
# ---------------------------------------------------------------------------


def test_retry_requeues_with_a_fresh_attempt_budget(api):
    # THE point of the reset: fail_job dead-letters at attempts >= max_attempts,
    # so a retry that preserved attempts would be claimed once and immediately
    # re-dead-lettered -- a silent no-op.
    from swagger_server.database.models.job_queue import EnumJobStatus

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        job = _job(db, EnumJobStatus.dead_letter, attempts=3, max_attempts=3)
        uuid = job.uuid
    assert (
        _post(api, "/admin/jobs/{0}/retry".format(uuid), cookie=True).status_code == 200
    )
    with flask_app.app_context():
        job = _reload(db, uuid)
        assert job.status is EnumJobStatus.queued
        assert job.attempts == 0
        assert job.finished_at is None
        assert job.locked_by is None


def test_retry_accepts_a_failed_job(api):
    from swagger_server.database.models.job_queue import EnumJobStatus

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        uuid = _job(db, EnumJobStatus.failed, attempts=1).uuid
    assert (
        _post(api, "/admin/jobs/{0}/retry".format(uuid), cookie=True).status_code == 200
    )
    with flask_app.app_context():
        assert _reload(db, uuid).status is EnumJobStatus.queued


def test_retry_of_a_succeeded_job_is_a_conflict(api):
    # Re-running success would duplicate the work; for a saga job that is a
    # duplicate external mutation.
    from swagger_server.database.models.job_queue import EnumJobStatus

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        uuid = _job(db, EnumJobStatus.succeeded).uuid
    response = _post(api, "/admin/jobs/{0}/retry".format(uuid), cookie=True)
    assert response.status_code == 409, response.data


def test_retry_collides_with_a_newer_active_job(api):
    # uq_job_queue_singleton (job_type, resource_key) WHERE status IN
    # ('queued','claimed'): requeueing must not produce two active jobs for one
    # resource. A 409, never a 500 from the constraint.
    from swagger_server.database.models.job_queue import EnumJobStatus

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        dead = _job(
            db, EnumJobStatus.dead_letter, job_type="saga", resource_key="project-1"
        )
        _job(db, EnumJobStatus.queued, job_type="saga", resource_key="project-1")
        uuid = dead.uuid
    response = _post(api, "/admin/jobs/{0}/retry".format(uuid), cookie=True)
    assert response.status_code == 409, response.data
    with flask_app.app_context():
        # The dead-lettered row is untouched -- a failed flip must not half-apply.
        assert _reload(db, uuid).status is EnumJobStatus.dead_letter


def test_retry_is_refused_while_a_lease_is_live(api):
    from swagger_server.database.models.job_queue import EnumJobStatus

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        uuid = _job(
            db,
            EnumJobStatus.claimed,
            locked_by="worker-a:1",
            locked_until=datetime.now(_UTC) + timedelta(minutes=5),
        ).uuid
    response = _post(api, "/admin/jobs/{0}/retry".format(uuid), cookie=True)
    assert response.status_code == 423, response.data
    assert b"worker-a:1" in response.data


def test_retry_404_for_unknown_uuid(api):
    assert _post(api, "/admin/jobs/no-such-uuid/retry", cookie=True).status_code == 404


# ---------------------------------------------------------------------------
# Cancel
# ---------------------------------------------------------------------------


def test_cancel_moves_a_queued_job_to_terminal_failed(api):
    from swagger_server.database.models.job_queue import EnumJobStatus

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        uuid = _job(db, EnumJobStatus.queued).uuid
    assert (
        _post(api, "/admin/jobs/{0}/cancel".format(uuid), cookie=True).status_code
        == 200
    )
    with flask_app.app_context():
        job = _reload(db, uuid)
        assert job.status is EnumJobStatus.failed
        assert job.finished_at is not None
        # The row still says WHY it stopped.
        assert "cancelled" in json.dumps(job.last_error_json)


def test_cancel_of_a_dead_lettered_job_is_a_conflict(api):
    from swagger_server.database.models.job_queue import EnumJobStatus

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        uuid = _job(db, EnumJobStatus.dead_letter).uuid
    response = _post(api, "/admin/jobs/{0}/cancel".format(uuid), cookie=True)
    assert response.status_code == 409, response.data


def test_cancel_is_refused_while_a_lease_is_live(api):
    from swagger_server.database.models.job_queue import EnumJobStatus

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        uuid = _job(
            db,
            EnumJobStatus.claimed,
            locked_by="worker-b:2",
            locked_until=datetime.now(_UTC) + timedelta(minutes=5),
        ).uuid
    response = _post(api, "/admin/jobs/{0}/cancel".format(uuid), cookie=True)
    assert response.status_code == 423, response.data


def test_an_expired_lease_does_not_block_an_admin(api):
    # The holder is presumed dead and the stale-lease sweep would recover it
    # anyway; the guard must not strand the row forever.
    from swagger_server.database.models.job_queue import EnumJobStatus

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        uuid = _job(
            db,
            EnumJobStatus.claimed,
            locked_by="worker-c:3",
            locked_until=datetime.now(_UTC) - timedelta(minutes=5),
        ).uuid
    response = _post(api, "/admin/jobs/{0}/cancel".format(uuid), cookie=True)
    # Not 423: the lease is dead. Claimed is not cancellable, so the guarded
    # CAS reports the wrong-status conflict instead.
    assert response.status_code == 409, response.data


@pytest.mark.parametrize(
    ("action", "source_status", "transition_name"),
    (
        ("retry", "dead_letter", "admin_retry_job"),
        ("cancel", "queued", "admin_cancel_job"),
    ),
)
def test_transition_race_reports_the_new_live_lease(
    api, monkeypatch, action, source_status, transition_name
):
    from swagger_server.database.models.job_queue import EnumJobStatus, JobQueue
    from swagger_server.response_code import admin_jobs_controller as controller

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        uuid = _job(db, EnumJobStatus[source_status]).uuid

    def claim_during_transition(job_id, *args, **kwargs):
        job = JobQueue.query.filter_by(id=job_id).one()
        job.status = EnumJobStatus.claimed
        job.locked_by = "worker-race:1"
        job.locked_until = datetime.now(_UTC) + timedelta(minutes=5)
        db.session.commit()
        return None

    monkeypatch.setattr(controller, transition_name, claim_during_transition)
    response = _post(api, "/admin/jobs/{0}/{1}".format(uuid, action), cookie=True)
    assert response.status_code == 423, response.data
    assert b"worker-race:1" in response.data


@pytest.mark.parametrize(
    ("action", "source_status"),
    (("retry", "dead_letter"), ("cancel", "queued")),
)
def test_successful_admin_transition_is_audited(
    api, monkeypatch, action, source_status
):
    from swagger_server.database.models.job_queue import EnumJobStatus
    from swagger_server.response_code import admin_jobs_controller as controller

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        uuid = _job(db, EnumJobStatus[source_status]).uuid

    messages = []
    monkeypatch.setattr(controller.metricsLogger, "info", messages.append)
    response = _post(api, "/admin/jobs/{0}/{1}".format(uuid, action), cookie=True)
    assert response.status_code == 200, response.data
    assert any(
        uuid in message and action in message and _FACOP_UUID in message
        for message in messages
    )


# ---------------------------------------------------------------------------
# Authz
# ---------------------------------------------------------------------------


def test_services_token_is_authorized(api):
    assert _get(api, "/admin/jobs", bearer=_SERVICES_TOKEN).status_code == 200


def test_readonly_token_is_forbidden(api):
    assert _get(api, "/admin/jobs", bearer=_READONLY_TOKEN).status_code == 403


def test_anonymous_is_rejected(api):
    assert _get(api, "/admin/jobs").status_code in (401, 403)


def test_transitions_are_forbidden_to_a_readonly_token(api):
    from swagger_server.database.models.job_queue import EnumJobStatus

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        uuid = _job(db, EnumJobStatus.queued).uuid
    for verb in ("retry", "cancel"):
        response = _post(
            api, "/admin/jobs/{0}/{1}".format(uuid, verb), bearer=_READONLY_TOKEN
        )
        assert response.status_code == 403, (verb, response.data)
    with flask_app.app_context():
        # Refused means unchanged -- a 403 that still mutated would be worse
        # than no guard at all.
        assert _reload(db, uuid).status is EnumJobStatus.queued
