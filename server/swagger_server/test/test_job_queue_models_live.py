"""Live integration tests for step 8c-1: the job_queue table and its primitives
against a real Postgres.

These prove the properties the DB-free tests (test_job_queue_models.py,
test_job_queue_ops.py) cannot, because they need a real engine:

  * JSONB / enum / server_default (enqueued_at, run_after) actually round-trip;
  * the PARTIAL unique index rejects a second active job for one
    (job_type, resource_key) but allows a terminal-status duplicate and treats
    NULL resource_key rows as distinct;
  * enqueue_job dedupes a singleton and re-enqueues once the prior job is
    terminal;
  * FOR UPDATE SKIP LOCKED gives two independent workers mutual exclusion on one
    row and lets them claim distinct rows concurrently (no double-claim, no
    blocking);
  * fail_job's retry/backoff -> dead_letter cycle and recover_stale_leases
    persist correctly through the DB.

Skips cleanly unless a reachable DSN is provided. This creates ONLY the
job_queue table on the target DB and drops it (and its enum type) on teardown::

    export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
    docker run --rm -d --name pg -e POSTGRES_PASSWORD="$PGPW" -p 5433:5432 postgres:17
    JOB_QUEUE_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
        uv run pytest server/swagger_server/test/test_job_queue_models_live.py -q
"""

import os
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from swagger_server.database.job_queue_ops import (
    claim_job,
    enqueue_job,
    fail_job,
    recover_stale_leases,
    succeed_job,
)
from swagger_server.database.models.job_queue import EnumJobStatus, JobQueue

_DSN = os.getenv("JOB_QUEUE_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live job_queue test requires JOB_QUEUE_TEST_DSN (a reachable Postgres)",
)

_UTC = timezone.utc


@pytest.fixture(scope="module")
def app_db():
    import importlib
    import pkgutil

    from flask import Flask

    from swagger_server.database.db import db
    import swagger_server.database.models as _models_pkg

    # Import EVERY model module so SQLAlchemy can resolve all string-based
    # relationships when configure_mappers() runs on the first flush (production
    # imports the full graph via __main__.py's Alembic fence).
    for _m in pkgutil.iter_modules(_models_pkg.__path__):
        importlib.import_module("swagger_server.database.models.{0}".format(_m.name))

    app = Flask("job_queue_live_test")
    app.config["SQLALCHEMY_DATABASE_URI"] = _DSN
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    db.init_app(app)

    def _drop():
        JobQueue.__table__.drop(bind=db.engine, checkfirst=True)
        db.session.execute(text("DROP TYPE IF EXISTS enumjobstatus"))
        db.session.commit()

    with app.app_context():
        _drop()  # clean slate in case a prior run aborted mid-way
        # Table.create() also emits CREATE INDEX for the partial-unique singleton
        # guard and the claim index declared in __table_args__.
        JobQueue.__table__.create(bind=db.engine)
    yield app, db
    with app.app_context():
        _drop()


def _clear(db):
    db.session.query(JobQueue).delete()
    db.session.commit()


# ---------------------------------------------------------------------------
# Schema round-trip
# ---------------------------------------------------------------------------


def test_schema_round_trips_jsonb_enum_and_server_defaults(app_db):
    app, db = app_db
    with app.app_context():
        _clear(db)
        job = JobQueue(
            uuid="job-uuid-1",
            job_type="refresh",
            resource_key="person-1",
            payload_json={"uuid": "person-1", "tags": ["a", "b"]},
            status=EnumJobStatus.queued,
        )
        db.session.add(job)
        db.session.commit()

        fetched = db.session.get(JobQueue, job.id)
        # enqueued_at / run_after have NO python-side default, only server_default
        # now() -- a non-null value here proves the DB supplied it.
        assert fetched.enqueued_at is not None
        assert fetched.run_after is not None
        assert fetched.attempts == 0
        assert fetched.max_attempts == 5
        assert fetched.priority == 0
        assert fetched.status is EnumJobStatus.queued
        # JSONB round-trips a real dict/list, not a string.
        assert fetched.payload_json == {"uuid": "person-1", "tags": ["a", "b"]}
        assert fetched.locked_by is None
        assert fetched.finished_at is None


# ---------------------------------------------------------------------------
# Partial-unique singleton index
# ---------------------------------------------------------------------------


def test_two_active_singletons_violate_partial_unique_index(app_db):
    app, db = app_db
    with app.app_context():
        _clear(db)
        db.session.add(
            JobQueue(
                uuid="a1",
                job_type="refresh",
                resource_key="person-1",
                status=EnumJobStatus.queued,
            )
        )
        db.session.commit()
        db.session.add(
            JobQueue(
                uuid="a2",
                job_type="refresh",
                resource_key="person-1",
                status=EnumJobStatus.claimed,
            )
        )
        with pytest.raises(IntegrityError):
            db.session.commit()
        db.session.rollback()


def test_terminal_status_does_not_block_a_new_singleton(app_db):
    app, db = app_db
    with app.app_context():
        _clear(db)
        db.session.add(
            JobQueue(
                uuid="t1",
                job_type="refresh",
                resource_key="person-1",
                status=EnumJobStatus.succeeded,
            )
        )
        db.session.commit()
        # A fresh active job for the same (type, resource) is allowed because the
        # partial predicate only indexes queued/claimed rows.
        db.session.add(
            JobQueue(
                uuid="t2",
                job_type="refresh",
                resource_key="person-1",
                status=EnumJobStatus.queued,
            )
        )
        db.session.commit()
        assert db.session.query(JobQueue).count() == 2


def test_null_resource_key_rows_never_collide(app_db):
    app, db = app_db
    with app.app_context():
        _clear(db)
        db.session.add_all(
            [
                JobQueue(uuid="n1", job_type="refresh", status=EnumJobStatus.queued),
                JobQueue(uuid="n2", job_type="refresh", status=EnumJobStatus.queued),
            ]
        )
        db.session.commit()  # NULLs are distinct in the partial unique index
        assert db.session.query(JobQueue).count() == 2


# ---------------------------------------------------------------------------
# enqueue_job singleton dedup
# ---------------------------------------------------------------------------


def test_enqueue_job_dedupes_singleton_then_reenqueues_after_terminal(app_db):
    app, db = app_db
    with app.app_context():
        _clear(db)
        job1, created1 = enqueue_job(
            "refresh", resource_key="person-1", payload_json={"n": 1}
        )
        job2, created2 = enqueue_job(
            "refresh", resource_key="person-1", payload_json={"n": 2}
        )
        assert created1 is True
        assert created2 is False
        assert job2.id == job1.id
        assert db.session.query(JobQueue).count() == 1

        # Drive the job to a terminal status, then a new enqueue creates a fresh row.
        claim_job("worker-a", session=db.session)
        succeed_job(job1.id, worker_id="worker-a", session=db.session)
        job3, created3 = enqueue_job("refresh", resource_key="person-1")
        assert created3 is True
        assert job3.id != job1.id
        assert db.session.query(JobQueue).count() == 2


# ---------------------------------------------------------------------------
# FOR UPDATE SKIP LOCKED (two independent connections)
# ---------------------------------------------------------------------------


def test_skip_locked_gives_two_workers_distinct_rows(app_db):
    app, db = app_db
    with app.app_context():
        _clear(db)
        enqueue_job(
            "refresh", resource_key="person-1", session=db.session, commit=False
        )
        enqueue_job(
            "refresh", resource_key="person-2", session=db.session, commit=False
        )
        db.session.commit()

    e1, e2 = create_engine(_DSN), create_engine(_DSN)
    session_a, session_b = Session(e1), Session(e2)
    try:
        # A claims one row and holds its transaction open (commit=False).
        job_a = claim_job("worker-a", session=session_a, commit=False)
        # B must skip A's locked row and take the OTHER eligible one -- not block,
        # not double-claim.
        job_b = claim_job("worker-b", session=session_b, commit=False)
        assert job_a is not None and job_b is not None
        assert job_a.id != job_b.id
        session_a.commit()
        session_b.commit()
        # Both rows are now claimed; a third worker finds nothing eligible.
        assert claim_job("worker-c", session=session_a, commit=True) is None
    finally:
        session_a.close()
        session_b.close()
        e1.dispose()
        e2.dispose()


def test_skip_locked_second_claimer_gets_none_while_row_is_locked(app_db):
    app, db = app_db
    with app.app_context():
        _clear(db)
        enqueue_job("refresh", resource_key="person-1", session=db.session)

    e1, e2 = create_engine(_DSN), create_engine(_DSN)
    session_a, session_b = Session(e1), Session(e2)
    try:
        job_a = claim_job("worker-a", session=session_a, commit=False)
        assert job_a is not None
        # The only eligible row is locked by A; B skips it and gets nothing.
        assert claim_job("worker-b", session=session_b, commit=False) is None
        # A abandons its claim; the row frees and B can take it.
        session_a.rollback()
        job_b = claim_job("worker-b", session=session_b, commit=True)
        assert job_b is not None
        assert job_b.id == job_a.id
    finally:
        session_a.close()
        session_b.close()
        e1.dispose()
        e2.dispose()


# ---------------------------------------------------------------------------
# Retry/backoff -> dead_letter and stale-lease recovery
# ---------------------------------------------------------------------------


def test_fail_job_backoff_then_dead_letter_persists(app_db):
    app, db = app_db
    with app.app_context():
        _clear(db)
        t0 = datetime(2026, 7, 1, 12, 0, tzinfo=_UTC)
        # Pin run_after to t0 so the job is eligible when we claim with now=t0.
        job, _ = enqueue_job(
            "poison", resource_key="person-1", max_attempts=2, run_after=t0
        )

        claimed1 = claim_job("worker-a", now=t0, session=db.session)
        assert claimed1.id == job.id
        failed1 = fail_job(
            job.id,
            error_json={"error": "boom-1"},
            worker_id="worker-a",
            now=t0,
            backoff_seconds=0,
            session=db.session,
        )
        assert failed1.status is EnumJobStatus.queued
        assert failed1.run_after == t0

        claimed2 = claim_job("worker-a", now=t0, session=db.session)
        assert claimed2.id == job.id
        failed2 = fail_job(
            job.id,
            error_json={"error": "boom-2"},
            worker_id="worker-a",
            now=t0,
            session=db.session,
        )
        assert failed2.status is EnumJobStatus.dead_letter
        assert failed2.finished_at == t0

        fetched = db.session.get(JobQueue, job.id)
        assert fetched.status is EnumJobStatus.dead_letter
        assert fetched.last_error_json == {"error": "boom-2"}
        assert fetched.locked_by is None


def test_recover_stale_leases_requeues_and_dead_letters(app_db):
    app, db = app_db
    with app.app_context():
        _clear(db)
        past = datetime(2026, 7, 1, 11, 0, tzinfo=_UTC)
        now = datetime(2026, 7, 1, 12, 0, tzinfo=_UTC)
        retryable = JobQueue(
            uuid="s1",
            job_type="refresh",
            resource_key="person-1",
            status=EnumJobStatus.claimed,
            attempts=1,
            max_attempts=3,
            locked_by="dead-worker",
            locked_until=past,
        )
        exhausted = JobQueue(
            uuid="s2",
            job_type="refresh",
            resource_key="person-2",
            status=EnumJobStatus.claimed,
            attempts=3,
            max_attempts=3,
            locked_by="dead-worker",
            locked_until=past,
        )
        db.session.add_all([retryable, exhausted])
        db.session.commit()

        recovered = recover_stale_leases(now=now, session=db.session)
        assert {j.id for j in recovered} == {retryable.id, exhausted.id}

        db.session.refresh(retryable)
        db.session.refresh(exhausted)
        assert retryable.status is EnumJobStatus.queued
        assert retryable.run_after == now
        assert retryable.locked_by is None
        assert retryable.last_error_json["error"] == "lease expired"
        assert exhausted.status is EnumJobStatus.dead_letter
        assert exhausted.finished_at == now
        assert exhausted.locked_by is None


# ---------------------------------------------------------------------------
# Worker consumer end-to-end (real claim -> dispatch -> succeed)
# ---------------------------------------------------------------------------


def test_worker_process_one_job_runs_handler_and_succeeds(app_db, monkeypatch):
    from swagger_server import worker

    app, db = app_db
    ran = []
    monkeypatch.setattr(
        worker,
        "JOB_HANDLERS",
        {"demo": lambda application, job: ran.append(job.id)},
    )
    with app.app_context():
        _clear(db)
        job, _ = enqueue_job("demo", resource_key="r1", payload_json={"k": "v"})
        job_id = job.id

    # process_one_job opens its own app context, claims the row, dispatches to the
    # registered handler, and finalizes -- the real consumer path against Postgres.
    assert worker.process_one_job(app, "host:1") is True
    assert ran == [job_id]

    with app.app_context():
        fetched = db.session.get(JobQueue, job_id)
        assert fetched.status is EnumJobStatus.succeeded
        assert fetched.finished_at is not None
        assert fetched.locked_by is None
        assert fetched.attempts == 1

    # Queue now empty -> the consumer reports nothing processed.
    assert worker.process_one_job(app, "host:1") is False
