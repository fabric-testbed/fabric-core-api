"""Live integration tests for W5b: the health collector against real Postgres
and GET /admin/worker/health through the real Connexion app.

Two halves that need a real engine:

  * **Collector** — status counts must be zero-filled from the enum, and the
    three ages must be computed on the DB clock over the right subset of rows
    (backlog only, never terminal rows). A wedged queue sitting at depth 1 with
    a growing age is the case that motivates the endpoint, so it is pinned
    explicitly.
  * **Endpoint** — real authz (facility-operator vouch cookie, services bearer,
    403 for everyone else) and the real response envelope, driven through the
    Connexion app rather than by calling the handler.

Skips cleanly unless a reachable DSN is provided::

    export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
    docker run --rm -d --name pg -e POSTGRES_PASSWORD="$PGPW" -p 5433:5432 postgres:14
    WORKER_HEALTH_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
        uv run pytest server/swagger_server/test/test_worker_health_live.py -q
"""

import base64
import gzip
import json
import os
import shlex
from datetime import datetime, timedelta, timezone

import pytest

_DSN = os.getenv("WORKER_HEALTH_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason=(
        "live worker health test requires WORKER_HEALTH_TEST_DSN (a reachable Postgres)"
    ),
)

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_THIS_DIR)))

_SERVICES_TOKEN = "test-services-token-w5b"
_READONLY_TOKEN = "test-readonly-token-w5b"
_VOUCH_SECRET = "test-vouch-secret-w5b"
_FACOP_SUB = "http://cilogon.org/serverT/users/w5b-facop"
_FACOP_UUID = "w5b-facop-uuid-0000"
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
    """(flask_app, db) against the target DB with the full schema present."""
    _configure_environment()

    from swagger_server.__main__ import app as flask_app
    from swagger_server.database.db import db
    from swagger_server.database.models.events import DomainEvent, EmailOutbox
    from swagger_server.database.models.job_queue import JobQueue
    from swagger_server.database.models.people import (
        FabricPeople,
        FabricRoles,
        UserSubjectIdentifiers,
    )
    from swagger_server.database.models.service_tokens import ServiceToken
    from swagger_server.database.models.worker_heartbeats import WorkerHeartbeat

    def _clean_rows():
        db.session.query(ServiceToken).delete()
        db.session.query(EmailOutbox).delete()
        db.session.query(DomainEvent).delete()
        db.session.query(JobQueue).delete()
        db.session.query(WorkerHeartbeat).delete()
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
    person.display_name = "W5b Facility Operator"
    person.preferred_email = "w5b-facop@example.net"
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
            "email": "w5b-facop@example.net",
            "family_name": "Operator",
            "given_name": "W5b",
            "iss": "https://cilogon.org",
            "name": "W5b Facility Operator",
            "sub": _FACOP_SUB,
        }
    }
    token = pyjwt.encode(claims, _VOUCH_SECRET, algorithm="HS256")
    if isinstance(token, str):
        token = token.encode("utf-8")
    cookie = base64.urlsafe_b64encode(gzip.compress(token)).decode("ascii")
    return {os.getenv("VOUCH_COOKIE_NAME"): cookie}


def _get(api, path, cookie=False, bearer=None):
    flask_app, _ = api
    client = flask_app.test_client()
    headers = {}
    if bearer:
        headers["Authorization"] = "Bearer {0}".format(bearer)
    if cookie:
        name, value = next(iter(_vouch_cookie().items()))
        # Flask 2.2 test-client signature: (server_name, key, value)
        client.set_cookie("localhost", name, value)
    return client.get(path, headers=headers)


def _clear(db):
    from swagger_server.database.models.events import DomainEvent, EmailOutbox
    from swagger_server.database.models.job_queue import JobQueue
    from swagger_server.database.models.service_tokens import ServiceToken
    from swagger_server.database.models.worker_heartbeats import WorkerHeartbeat

    db.session.query(ServiceToken).delete()
    db.session.query(EmailOutbox).delete()
    db.session.query(DomainEvent).delete()
    db.session.query(JobQueue).delete()
    db.session.query(WorkerHeartbeat).delete()
    db.session.commit()


def _job(db, status, enqueued_minutes_ago=0, job_type="probe"):
    from swagger_server.database.models.job_queue import JobQueue
    from uuid import uuid4

    now = datetime.now(_UTC)
    job = JobQueue(
        uuid=str(uuid4()),
        job_type=job_type,
        status=status,
        attempts=0,
        max_attempts=3,
        priority=0,
        enqueued_at=now - timedelta(minutes=enqueued_minutes_ago),
        run_after=now,
    )
    db.session.add(job)
    db.session.commit()
    return job


def _outbox(db, status, created_minutes_ago=0):
    from swagger_server.database.models.events import DomainEvent, EmailOutbox
    from uuid import uuid4

    now = datetime.now(_UTC)
    event = DomainEvent(
        uuid=str(uuid4()),
        event_type="probe.event",
        subject_type="probe",
        occurred_at=now,
        dispatched_at=now,
    )
    db.session.add(event)
    db.session.flush()
    row = EmailOutbox(
        uuid=str(uuid4()),
        domain_event_id=event.id,
        status=status,
        attempts=0,
        created_at=now - timedelta(minutes=created_minutes_ago),
    )
    db.session.add(row)
    db.session.commit()
    return row


def _event(db, dispatched, occurred_minutes_ago=0):
    from swagger_server.database.models.events import DomainEvent
    from uuid import uuid4

    now = datetime.now(_UTC)
    event = DomainEvent(
        uuid=str(uuid4()),
        event_type="probe.event",
        subject_type="probe",
        occurred_at=now - timedelta(minutes=occurred_minutes_ago),
        dispatched_at=now if dispatched else None,
    )
    db.session.add(event)
    db.session.commit()
    return event


def _token(db, name, expires_in=None, revoked=False):
    """A managed token whose expires_on is set on the DATABASE clock.

    ``expires_in`` is a timedelta from the server's now() (negative = already
    expired, None = no expiry), so these cases hold whatever the host clock
    says.
    """
    from sqlalchemy import func
    from uuid import uuid4

    from swagger_server.database.models.service_tokens import (
        EnumServiceTokenClass,
        ServiceToken,
    )

    token = ServiceToken(
        name=name,
        token_class=EnumServiceTokenClass.services,
        token_hash=uuid4().hex,
        token_id=uuid4().hex[:12],
        uuid=str(uuid4()),
    )
    if expires_in is not None:
        token.expires_on = func.now() + expires_in
    if revoked:
        token.revoked_at = func.now()
    db.session.add(token)
    db.session.commit()
    return token


# ---------------------------------------------------------------------------
# Collector
# ---------------------------------------------------------------------------


def test_status_counts_are_zero_filled_from_the_enum(api):
    # An empty deployment must still report every status. A key that appears
    # only once its count is non-zero disappears exactly when it turns good.
    from swagger_server.database.models.events import EnumEmailOutboxStatus
    from swagger_server.database.models.job_queue import EnumJobStatus
    from swagger_server.database.worker_health_ops import (
        email_outbox_health,
        job_queue_health,
    )

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        jobs = job_queue_health()
        outbox = email_outbox_health()
    for member in EnumJobStatus:
        assert jobs[member.name] == 0, member.name
    for member in EnumEmailOutboxStatus:
        assert outbox[member.name] == 0, member.name


def test_job_queue_counts_by_status(api):
    from swagger_server.database.models.job_queue import EnumJobStatus
    from swagger_server.database.worker_health_ops import job_queue_health

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        _job(db, EnumJobStatus.queued)
        _job(db, EnumJobStatus.queued)
        _job(db, EnumJobStatus.claimed)
        _job(db, EnumJobStatus.dead_letter)
        health = job_queue_health()
    assert health["queued"] == 2
    assert health["claimed"] == 1
    assert health["dead_letter"] == 1
    assert health["succeeded"] == 0


def test_oldest_queued_age_tracks_the_backlog_not_terminal_rows(api):
    # The wedged-queue case: depth stays tiny while the age climbs. A
    # long-finished job must not contribute, or the age never comes back down.
    from swagger_server.database.models.job_queue import EnumJobStatus
    from swagger_server.database.worker_health_ops import job_queue_health

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        _job(db, EnumJobStatus.succeeded, enqueued_minutes_ago=600)
        _job(db, EnumJobStatus.dead_letter, enqueued_minutes_ago=600)
        _job(db, EnumJobStatus.queued, enqueued_minutes_ago=10)
        health = job_queue_health()
    assert health["queued"] == 1
    age = health["oldest_queued_age_seconds"]
    assert 500 < age < 1200, age


def test_oldest_queued_age_is_none_with_no_backlog(api):
    from swagger_server.database.models.job_queue import EnumJobStatus
    from swagger_server.database.worker_health_ops import job_queue_health

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        _job(db, EnumJobStatus.succeeded, enqueued_minutes_ago=600)
        health = job_queue_health()
    assert health["oldest_queued_age_seconds"] is None


def test_outbox_backlog_age_includes_retryable_failures_and_ignores_terminal(api):
    from swagger_server.database.models.events import EnumEmailOutboxStatus
    from swagger_server.database.worker_health_ops import email_outbox_health

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        _outbox(db, EnumEmailOutboxStatus.sent, created_minutes_ago=600)
        _outbox(db, EnumEmailOutboxStatus.dead, created_minutes_ago=600)
        _outbox(db, EnumEmailOutboxStatus.failed, created_minutes_ago=30)
        _outbox(db, EnumEmailOutboxStatus.pending, created_minutes_ago=5)
        health = email_outbox_health()
    assert health["pending"] == 1
    assert health["failed"] == 1
    assert health["dead"] == 1
    age = health["oldest_pending_age_seconds"]
    assert 1500 < age < 2100, age


def test_undispatched_events_are_the_upstream_stall_signal(api):
    # A stalled dispatcher shows up ONLY here: the outbox stays empty and
    # healthy-looking precisely because nothing is being fanned out into it.
    from swagger_server.database.worker_health_ops import domain_events_health

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        _event(db, dispatched=True, occurred_minutes_ago=600)
        _event(db, dispatched=False, occurred_minutes_ago=30)
        health = domain_events_health()
    assert health["undispatched"] == 1
    age = health["oldest_undispatched_age_seconds"]
    assert 1500 < age < 2100, age


def test_replica_health_reports_only_a_viable_leader(api):
    from swagger_server.database.worker_heartbeat_ops import record_heartbeat
    from swagger_server.database.worker_health_ops import replica_health

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        record_heartbeat(
            "host-a:1", is_leader=True, consumer_alive=True, scheduler_alive=False
        )
        record_heartbeat(
            "host-b:1", is_leader=False, consumer_alive=True, scheduler_alive=False
        )
        health = replica_health()
    assert health["replica_count"] == 2
    # A lock holder with a dead scheduler is NOT a leader for reporting
    # purposes -- nothing is being scheduled, which is the fact worth knowing.
    assert health["leader"] is None

    with flask_app.app_context():
        record_heartbeat(
            "host-a:1", is_leader=True, consumer_alive=True, scheduler_alive=True
        )
        health = replica_health()
    assert health["leader"] == "host-a:1"


# ---------------------------------------------------------------------------
# GET /admin/worker/health
# ---------------------------------------------------------------------------


def test_facility_operator_cookie_is_authorized(api):
    from swagger_server.database.models.job_queue import EnumJobStatus

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        _job(db, EnumJobStatus.queued, enqueued_minutes_ago=3)
    response = _get(api, "/admin/worker/health", cookie=True)
    assert response.status_code == 200, response.data
    body = json.loads(response.data)
    assert body["type"] == "admin_worker_health"
    assert body["size"] == 1
    result = body["results"][0]
    assert result["job_queue"]["queued"] == 1
    assert result["job_queue"]["oldest_queued_age_seconds"] > 0


def test_services_token_is_authorized(api):
    response = _get(api, "/admin/worker/health", bearer=_SERVICES_TOKEN)
    assert response.status_code == 200, response.data


def test_readonly_token_is_forbidden(api):
    # token_classes is services-only; a readonly token authenticates but must
    # not read operational internals.
    response = _get(api, "/admin/worker/health", bearer=_READONLY_TOKEN)
    assert response.status_code == 403, response.data


def test_anonymous_is_rejected(api):
    response = _get(api, "/admin/worker/health")
    assert response.status_code in (401, 403), response.data


def test_response_reports_replicas_and_leader(api):
    from swagger_server.database.worker_heartbeat_ops import record_heartbeat

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        record_heartbeat(
            "host-a:1", is_leader=True, consumer_alive=True, scheduler_alive=True
        )
    response = _get(api, "/admin/worker/health", cookie=True)
    assert response.status_code == 200, response.data
    result = json.loads(response.data)["results"][0]
    assert result["leader"] == "host-a:1"
    assert result["replica_count"] == 1
    replica = result["replicas"][0]
    assert replica["worker_id"] == "host-a:1"
    assert replica["is_leader"] is True
    assert replica["consumer_alive"] is True
    # RFC3339, not str(datetime) -- the 11b contract rule for every timestamp
    # that reaches the wire.
    assert "T" in replica["last_seen"]


def test_leaderless_cluster_is_visible_in_the_response(api):
    from swagger_server.database.worker_heartbeat_ops import record_heartbeat

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        record_heartbeat(
            "host-a:1", is_leader=False, consumer_alive=True, scheduler_alive=False
        )
    response = _get(api, "/admin/worker/health", cookie=True)
    result = json.loads(response.data)["results"][0]
    assert "leader" in result
    assert result["leader"] is None
    assert result["replica_count"] == 1
    assert result["replicas"][0]["leader_since"] is None
    assert result["job_queue"]["oldest_queued_age_seconds"] is None
    assert result["email_outbox"]["oldest_pending_age_seconds"] is None
    assert result["domain_events"]["oldest_undispatched_age_seconds"] is None


# ---------------------------------------------------------------------------
# Managed service-token expiry (step 18-1, W1d section 5 item 5)
# ---------------------------------------------------------------------------


def _token_counts(api, *tokens):
    """Seed ``tokens`` (name, expires_in, revoked) and collect."""
    from swagger_server.database.worker_health_ops import service_tokens_health

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        for name, expires_in, revoked in tokens:
            _token(db, name, expires_in=expires_in, revoked=revoked)
        return service_tokens_health()


def test_no_token_near_expiry_counts_zero(api):
    assert _token_counts(api) == {
        "expiring_within_30_days": 0,
        "expiring_within_60_days": 0,
        "expired_unrevoked": 0,
    }
    # A year out is the W1d-6 shape at minting; 61 days is just outside.
    assert _token_counts(
        api,
        ("year", timedelta(days=365), False),
        ("just-outside", timedelta(days=61), False),
    ) == {
        "expiring_within_30_days": 0,
        "expiring_within_60_days": 0,
        "expired_unrevoked": 0,
    }


def test_token_inside_30_days_is_in_both_counts(api):
    # The 60-day count is cumulative.
    assert _token_counts(api, ("soon", timedelta(days=10), False)) == {
        "expiring_within_30_days": 1,
        "expiring_within_60_days": 1,
        "expired_unrevoked": 0,
    }


def test_token_between_30_and_60_days_is_only_in_the_60_day_count(api):
    assert _token_counts(api, ("later", timedelta(days=45), False)) == {
        "expiring_within_30_days": 0,
        "expiring_within_60_days": 1,
        "expired_unrevoked": 0,
    }


def test_one_token_in_each_band(api):
    assert _token_counts(
        api,
        ("soon", timedelta(days=10), False),
        ("later", timedelta(days=45), False),
        ("year", timedelta(days=365), False),
    ) == {
        "expiring_within_30_days": 1,
        "expiring_within_60_days": 2,
        "expired_unrevoked": 0,
    }


def test_the_30_day_horizon_is_exclusive_at_the_edge(api):
    assert _token_counts(
        api,
        ("inside", timedelta(days=30) - timedelta(hours=1), False),
        ("outside", timedelta(days=30) + timedelta(hours=1), False),
    ) == {
        "expiring_within_30_days": 1,
        "expiring_within_60_days": 2,
        "expired_unrevoked": 0,
    }


def test_revoked_token_is_not_counted(api):
    assert _token_counts(
        api,
        ("revoked-soon", timedelta(days=10), True),
        ("revoked-later", timedelta(days=45), True),
    ) == {
        "expiring_within_30_days": 0,
        "expiring_within_60_days": 0,
        "expired_unrevoked": 0,
    }


def test_expired_unrevoked_token_has_its_own_count_and_is_in_neither_horizon(api):
    # It is not "about to expire": it stopped verifying already, so whatever
    # still presents it is getting 401. That is counted on its own.
    assert _token_counts(
        api,
        ("expired-yesterday", timedelta(days=-1), False),
        ("expired-a-second-ago", timedelta(seconds=-1), False),
        ("expired-long-ago", timedelta(days=-400), False),
    ) == {
        "expiring_within_30_days": 0,
        "expiring_within_60_days": 0,
        "expired_unrevoked": 3,
    }


def test_revoked_expired_token_is_not_counted(api):
    assert _token_counts(
        api,
        ("revoked-then-expired", timedelta(days=-1), True),
        ("expired", timedelta(days=-1), False),
    ) == {
        "expiring_within_30_days": 0,
        "expiring_within_60_days": 0,
        "expired_unrevoked": 1,
    }


def test_token_without_expiry_is_not_counted(api):
    assert _token_counts(api, ("forever", None, False)) == {
        "expiring_within_30_days": 0,
        "expiring_within_60_days": 0,
        "expired_unrevoked": 0,
    }


def test_endpoint_reports_the_token_expiry_counts(api):
    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        _token(db, "soon", expires_in=timedelta(days=10))
        _token(db, "later", expires_in=timedelta(days=45))
        _token(db, "forever")
        _token(db, "revoked", expires_in=timedelta(days=5), revoked=True)
        _token(db, "expired", expires_in=timedelta(days=-2))
    response = _get(api, "/admin/worker/health", cookie=True)
    assert response.status_code == 200, response.data
    result = json.loads(response.data)["results"][0]
    assert result["service_tokens"] == {
        "expiring_within_30_days": 1,
        "expiring_within_60_days": 2,
        "expired_unrevoked": 1,
    }


def test_endpoint_reports_zero_counts_not_a_missing_block(api):
    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
    response = _get(api, "/admin/worker/health", cookie=True)
    result = json.loads(response.data)["results"][0]
    assert result["service_tokens"] == {
        "expiring_within_30_days": 0,
        "expiring_within_60_days": 0,
        "expired_unrevoked": 0,
    }
