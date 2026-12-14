"""Live test for #328: a deferred job against real Postgres.

The age read compares the server-stamped ``enqueued_at`` with the DB clock, and
the claim/defer cycle depends on the partial-unique singleton index, so the
fakes in ``test_person_refresh_transient.py`` cannot prove either. The race that
matters is the outage itself: logins keep arriving while the job waits out its
backoff, and every one of them must collapse onto it.

    JOB_QUEUE_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5434/postgres" \
        uv run pytest server/swagger_server/test/test_job_queue_defer_live.py
"""

import importlib
import os
import pkgutil
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from swagger_server.database.job_queue_ops import (
    claim_job,
    defer_job,
    enqueue_job,
    fail_job,
)
from swagger_server.database.models.job_queue import EnumJobStatus, JobQueue

_DSN = os.getenv("JOB_QUEUE_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live job_queue test requires JOB_QUEUE_TEST_DSN (a reachable Postgres)",
)


@pytest.fixture(scope="module")
def app_db():
    from flask import Flask

    import swagger_server.database.models as _models_pkg
    from swagger_server.database.db import db

    for _m in pkgutil.iter_modules(_models_pkg.__path__):
        importlib.import_module("swagger_server.database.models.{0}".format(_m.name))

    app = Flask("job_queue_defer_live_test")
    app.config["SQLALCHEMY_DATABASE_URI"] = _DSN
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    db.init_app(app)

    def _drop():
        JobQueue.__table__.drop(bind=db.engine, checkfirst=True)
        db.session.execute(text("DROP TYPE IF EXISTS enumjobstatus"))
        db.session.commit()

    with app.app_context():
        _drop()
        JobQueue.__table__.create(bind=db.engine)
    yield app, db
    with app.app_context():
        _drop()


@pytest.fixture
def ctx(app_db):
    app, db = app_db
    with app.app_context():
        db.session.query(JobQueue).delete()
        db.session.commit()
        yield db


def _enqueue_and_claim(db, enqueued_ago=None):
    job, _ = enqueue_job("person_refresh", resource_key="p1", payload_json={})
    if enqueued_ago is not None:
        db.session.execute(
            text(
                "update job_queue set enqueued_at = now() - make_interval(secs => :s)"
            ),
            {"s": enqueued_ago},
        )
        db.session.commit()
    claimed = claim_job("worker-a")
    assert claimed.id == job.id
    return job.id


def test_a_fresh_job_defers_for_the_base_backoff_and_keeps_its_attempts(ctx):
    job_id = _enqueue_and_claim(ctx)
    before = datetime.now(timezone.utc)

    job = defer_job(job_id, {"error": "down"}, "worker-a")

    assert job.status is EnumJobStatus.queued
    assert job.attempts == 0
    assert job.run_after >= before + timedelta(seconds=59)
    assert job.run_after <= before + timedelta(seconds=65)


def test_the_wait_grows_with_the_jobs_age(ctx):
    job_id = _enqueue_and_claim(ctx, enqueued_ago=1800)
    before = datetime.now(timezone.utc)

    job = defer_job(job_id, {"error": "down"}, "worker-a")

    assert job.run_after >= before + timedelta(seconds=1795)
    assert job.run_after <= before + timedelta(seconds=1810)


def test_logins_during_the_backoff_collapse_onto_the_deferred_job(ctx):
    job_id = _enqueue_and_claim(ctx)
    defer_job(job_id, {"error": "down"}, "worker-a")

    again, created = enqueue_job("person_refresh", resource_key="p1", payload_json={})

    assert created is False
    assert again.id == job_id
    assert ctx.session.query(JobQueue).count() == 1


def test_a_deferred_job_is_not_claimable_until_its_backoff_ends(ctx):
    job_id = _enqueue_and_claim(ctx)
    defer_job(job_id, {"error": "down"}, "worker-a")

    assert claim_job("worker-b") is None
    later = datetime.now(timezone.utc) + timedelta(seconds=120)
    assert claim_job("worker-b", now=later).id == job_id


def test_an_outage_longer_than_the_attempt_budget_never_dead_letters(ctx):
    # The #328 incident: well past five attempts, still queued.
    job_id = _enqueue_and_claim(ctx)
    for tick in range(12):
        job = defer_job(job_id, {"error": "down"}, "worker-a")
        assert job.status is EnumJobStatus.queued
        later = datetime.now(timezone.utc) + timedelta(hours=tick + 1)
        assert claim_job("worker-a", now=later).id == job_id
    assert ctx.session.get(JobQueue, job_id).attempts == 1


def test_real_failures_still_count_after_a_deferral(ctx):
    job_id = _enqueue_and_claim(ctx)
    defer_job(job_id, {"error": "down"}, "worker-a")
    later = datetime.now(timezone.utc) + timedelta(seconds=120)
    claim_job("worker-a", now=later)

    job = fail_job(job_id, {"error": "data"}, "worker-a")

    assert job.status is EnumJobStatus.queued
    assert job.attempts == 1


def test_past_a_day_the_job_starts_spending_its_budget(ctx):
    # The real shape: a claim that was never refunded, then the normal retries.
    job_id = _enqueue_and_claim(ctx, enqueued_ago=90000)

    job = defer_job(job_id, {"error": "down"}, "worker-a")

    assert job.status is EnumJobStatus.queued
    assert job.attempts == 1


def test_past_a_day_the_job_reaches_dead_letter(ctx):
    job_id = _enqueue_and_claim(ctx, enqueued_ago=90000)
    ctx.session.execute(text("update job_queue set attempts = max_attempts"))
    ctx.session.commit()

    job = defer_job(job_id, {"error": "down"}, "worker-a")

    assert job.status is EnumJobStatus.dead_letter
    assert job.last_error_json == {"error": "down"}
