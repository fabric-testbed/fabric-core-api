"""Live integration tests for step 8c-3 retention GC against a real Postgres.

These prove what the DB-free tests (test_retention.py) cannot: the coalesce
age predicate and the terminal-status filter actually delete/keep the right
rows through a real engine.

Skips cleanly unless a reachable DSN is provided. This creates ONLY the
task_definitions/task_runs/job_queue tables on the target DB and drops them
(and their enum types) on teardown::

    export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
    docker run --rm -d --name pg -e POSTGRES_PASSWORD="$PGPW" -p 5433:5432 postgres:17
    RETENTION_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
        uv run pytest server/swagger_server/test/test_retention_live.py -q
"""

import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text

from swagger_server.database.models.job_queue import EnumJobStatus, JobQueue
from swagger_server.database.models.tasks import EnumTaskRunStatus, TaskRun
from swagger_server.database.retention import (
    purge_expired_jobs,
    purge_expired_task_runs,
)

_DSN = os.getenv("RETENTION_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live retention test requires RETENTION_TEST_DSN (a reachable Postgres)",
)

_UTC = timezone.utc
_NOW = datetime(2026, 7, 8, 12, 0, 0, tzinfo=_UTC)
_OLD = _NOW - timedelta(days=120)
_RECENT = _NOW - timedelta(days=1)


@pytest.fixture(scope="module")
def app_db():
    import importlib
    import pkgutil

    from flask import Flask

    from swagger_server.database.db import db
    import swagger_server.database.models as _models_pkg

    # Import EVERY model module so SQLAlchemy can resolve all string-based
    # relationships when configure_mappers() runs on the first flush.
    for _m in pkgutil.iter_modules(_models_pkg.__path__):
        importlib.import_module("swagger_server.database.models.{0}".format(_m.name))

    from swagger_server.database.models.tasks import TaskDefinition

    app = Flask("retention_live_test")
    app.config["SQLALCHEMY_DATABASE_URI"] = _DSN
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    db.init_app(app)

    # Per-table DDL, NOT metadata.create_all/drop_all with tables=<subset>:
    # drop_all still dispatches metadata-level PG ENUM drops for the WHOLE
    # model graph, so if another live suite materialized the full schema on
    # this database first (test_admin_tasks_api_live imports the real app,
    # whose startup runs db.create_all()), a subset drop_all dies trying to
    # DROP TYPE for tables it never touched.
    tables = [TaskDefinition.__table__, TaskRun.__table__, JobQueue.__table__]

    def _drop():
        for table in reversed(tables):
            table.drop(bind=db.engine, checkfirst=True)
        for enum_type in (
            "enumtaskrunstatus",
            "enumtaskschedulekind",
            "enumjobstatus",
        ):
            db.session.execute(text("DROP TYPE IF EXISTS {0}".format(enum_type)))
        db.session.commit()

    with app.app_context():
        _drop()  # a previous aborted run may have left tables behind
        for table in tables:
            table.create(bind=db.engine)
        yield app, db
        db.session.rollback()
        _drop()


@pytest.fixture()
def clean(app_db):
    app, db = app_db
    with app.app_context():
        db.session.execute(text("DELETE FROM task_runs"))
        db.session.execute(text("DELETE FROM job_queue"))
        db.session.commit()
        yield app, db


def _task_run(status, started_at, finished_at=None):
    return TaskRun(
        uuid=str(uuid4()),
        status=status,
        started_at=started_at,
        finished_at=finished_at,
        worker_id="test:1",
    )


def _job(status, enqueued_at, finished_at=None):
    return JobQueue(
        uuid=str(uuid4()),
        job_type="run_task",
        status=status,
        enqueued_at=enqueued_at,
        run_after=enqueued_at,
        finished_at=finished_at,
    )


def test_purge_task_runs_keeps_recent_and_collects_orphans(clean):
    app, db = clean
    with app.app_context():
        old_finished = _task_run(EnumTaskRunStatus.succeeded, _OLD, finished_at=_OLD)
        old_orphan = _task_run(EnumTaskRunStatus.running, _OLD)  # dead worker
        recent_finished = _task_run(
            EnumTaskRunStatus.failed, _RECENT, finished_at=_RECENT
        )
        recent_running = _task_run(EnumTaskRunStatus.running, _RECENT)
        db.session.add_all([old_finished, old_orphan, recent_finished, recent_running])
        db.session.commit()
        keep = {recent_finished.uuid, recent_running.uuid}

        purged = purge_expired_task_runs(now=_NOW, retention_days=90)
        assert purged == 2
        assert {r.uuid for r in TaskRun.query.all()} == keep


def test_purge_jobs_never_touches_live_work(clean):
    app, db = clean
    with app.app_context():
        old_succeeded = _job(EnumJobStatus.succeeded, _OLD, finished_at=_OLD)
        old_dead_letter = _job(EnumJobStatus.dead_letter, _OLD, finished_at=_OLD)
        old_queued = _job(EnumJobStatus.queued, _OLD)  # live: never GCed
        old_claimed = _job(EnumJobStatus.claimed, _OLD)  # live: never GCed
        recent_succeeded = _job(EnumJobStatus.succeeded, _RECENT, finished_at=_RECENT)
        db.session.add_all(
            [old_succeeded, old_dead_letter, old_queued, old_claimed, recent_succeeded]
        )
        db.session.commit()
        keep = {old_queued.uuid, old_claimed.uuid, recent_succeeded.uuid}

        purged = purge_expired_jobs(now=_NOW, retention_days=30)
        assert purged == 2
        assert {j.uuid for j in JobQueue.query.all()} == keep


def test_purge_disabled_at_zero_days_live(clean):
    app, db = clean
    with app.app_context():
        db.session.add_all(
            [
                _task_run(EnumTaskRunStatus.succeeded, _OLD, finished_at=_OLD),
                _job(EnumJobStatus.succeeded, _OLD, finished_at=_OLD),
            ]
        )
        db.session.commit()

        assert purge_expired_task_runs(now=_NOW, retention_days=0) == 0
        assert purge_expired_jobs(now=_NOW, retention_days=0) == 0
        assert TaskRun.query.count() == 1
        assert JobQueue.query.count() == 1
