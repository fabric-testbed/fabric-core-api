"""Live end-to-end test for step 8c-2 run-now against a real Postgres: the
producer contract used by POST /admin/tasks/{name}/runs (singleton enqueue onto
job_queue) through the worker consumer (process_one_job -> run_now_handler ->
run_ske_task) to a persisted TaskRun, exactly as it flows in production.

The SKE check itself (ssh_key_expiry_check) is stubbed -- it emails key owners
and is proven elsewhere; everything DB-ward of it is real: job_queue claim and
finalize, the TaskRun running -> succeeded/failed record, and the definition's
last_run_at advance.

Skips cleanly unless a reachable DSN is provided; reuses the JOB_QUEUE_TEST_DSN
gate because it spans the job_queue AND task tables. Creates only those three
tables on the target DB and drops them (and their enum types) on teardown::

    export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
    docker run --rm -d --name pg -e POSTGRES_PASSWORD="$PGPW" -p 5433:5432 postgres:17
    JOB_QUEUE_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
        uv run pytest server/swagger_server/test/test_run_now_live.py -q
"""

import os

import pytest
from sqlalchemy import text

_DSN = os.getenv("JOB_QUEUE_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live run-now test requires JOB_QUEUE_TEST_DSN (a reachable Postgres)",
)


@pytest.fixture(scope="module")
def app_db():
    import importlib
    import pkgutil

    from flask import Flask

    from swagger_server.database.db import db
    import swagger_server.database.models as _models_pkg
    from swagger_server.database.models.job_queue import JobQueue
    from swagger_server.database.models.tasks import TaskDefinition, TaskRun

    # Import EVERY model module so SQLAlchemy can resolve all string-based
    # relationships when configure_mappers() runs on the first flush (production
    # imports the full graph via __main__.py's Alembic fence).
    for _m in pkgutil.iter_modules(_models_pkg.__path__):
        importlib.import_module("swagger_server.database.models.{0}".format(_m.name))

    app = Flask("run_now_live_test")
    app.config["SQLALCHEMY_DATABASE_URI"] = _DSN
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    db.init_app(app)

    def _drop():
        JobQueue.__table__.drop(bind=db.engine, checkfirst=True)
        TaskRun.__table__.drop(bind=db.engine, checkfirst=True)
        TaskDefinition.__table__.drop(bind=db.engine, checkfirst=True)
        db.session.execute(text("DROP TYPE IF EXISTS enumjobstatus"))
        db.session.execute(text("DROP TYPE IF EXISTS enumtaskrunstatus"))
        db.session.execute(text("DROP TYPE IF EXISTS enumtaskschedulekind"))
        db.session.commit()

    with app.app_context():
        _drop()  # clean slate in case a prior run aborted mid-way
        TaskDefinition.__table__.create(bind=db.engine)
        TaskRun.__table__.create(bind=db.engine)
        JobQueue.__table__.create(bind=db.engine)
    yield app, db
    with app.app_context():
        _drop()


def _clear(db):
    from swagger_server.database.models.job_queue import JobQueue
    from swagger_server.database.models.tasks import TaskDefinition, TaskRun

    db.session.query(JobQueue).delete()
    db.session.query(TaskRun).delete()
    db.session.query(TaskDefinition).delete()
    db.session.commit()


def _seed_ske_definition(db):
    from swagger_server.database.models.tasks import (
        EnumTaskScheduleKind,
        TaskDefinition,
    )
    from swagger_server.response_code.task_monitor import SKE_SINGLETON_KEY

    definition = TaskDefinition(
        uuid="def-uuid-ske",
        name="ssh_key_expiry",
        singleton_key=SKE_SINGLETON_KEY,
        schedule_kind=EnumTaskScheduleKind.interval,
        schedule_expr="86400",
        enabled=True,
    )
    db.session.add(definition)
    db.session.commit()
    return definition


def _enqueue_run_now(singleton_key):
    """Enqueue exactly as response_code.admin_tasks_controller does."""
    from swagger_server.database.job_queue_ops import enqueue_job
    from swagger_server.response_code.run_now import RUN_NOW_JOB_TYPE

    return enqueue_job(
        job_type=RUN_NOW_JOB_TYPE,
        resource_key=singleton_key,
        payload_json={
            "singleton_key": singleton_key,
            "task_name": "ssh_key_expiry",
            "requested_by": "test-operator",
            "lease_seconds": 3600,
        },
    )


def test_run_now_end_to_end_success(app_db, monkeypatch):
    from swagger_server import worker
    from swagger_server.database.models.job_queue import EnumJobStatus, JobQueue
    from swagger_server.database.models.tasks import EnumTaskRunStatus, TaskRun
    from swagger_server.response_code import task_monitor
    from swagger_server.response_code.task_monitor import SKE_SINGLETON_KEY

    app, db = app_db
    checks = []
    monkeypatch.setattr(
        task_monitor, "ssh_key_expiry_check", lambda: checks.append(True)
    )

    with app.app_context():
        _clear(db)
        definition = _seed_ske_definition(db)
        definition_id = definition.id
        assert definition.last_run_at is None

        # producer: run-now enqueues a singleton job ...
        job, created = _enqueue_run_now(SKE_SINGLETON_KEY)
        assert created is True
        # ... and a second run-now while it is pending dedupes to the same job
        dup, dup_created = _enqueue_run_now(SKE_SINGLETON_KEY)
        assert dup_created is False
        assert dup.id == job.id
        job_id = job.id

    # consumer: claim -> run_now_handler -> run_ske_task -> finalize
    assert worker.process_one_job(app, "test-host:1") is True
    assert checks == [True]

    with app.app_context():
        done = db.session.get(JobQueue, job_id)
        assert done.status == EnumJobStatus.succeeded
        assert done.finished_at is not None
        runs = db.session.query(TaskRun).all()
        assert len(runs) == 1
        run = runs[0]
        assert run.status == EnumTaskRunStatus.succeeded
        assert run.finished_at is not None
        assert run.worker_id  # host:pid of this process
        from swagger_server.database.models.tasks import TaskDefinition

        refreshed = db.session.get(TaskDefinition, definition_id)
        assert refreshed.last_run_at is not None
        assert refreshed.runs[0].id == run.id


def test_run_now_end_to_end_failure_records_failed_run(app_db, monkeypatch):
    from swagger_server import worker
    from swagger_server.database.models.job_queue import EnumJobStatus, JobQueue
    from swagger_server.database.models.tasks import EnumTaskRunStatus, TaskRun
    from swagger_server.response_code import task_monitor
    from swagger_server.response_code.task_monitor import SKE_SINGLETON_KEY

    app, db = app_db

    def _boom():
        raise RuntimeError("ske check exploded")

    monkeypatch.setattr(task_monitor, "ssh_key_expiry_check", _boom)

    with app.app_context():
        _clear(db)
        _seed_ske_definition(db)
        job, created = _enqueue_run_now(SKE_SINGLETON_KEY)
        assert created is True
        job_id = job.id

    assert worker.process_one_job(app, "test-host:2") is True

    with app.app_context():
        failed = db.session.get(JobQueue, job_id)
        # first failure of max_attempts -> retried with backoff, not dead-letter
        assert failed.status == EnumJobStatus.queued
        assert failed.attempts == 1
        assert "ske check exploded" in failed.last_error_json["error"]
        runs = db.session.query(TaskRun).all()
        assert len(runs) == 1
        assert runs[0].status == EnumTaskRunStatus.failed
        assert "ske check exploded" in runs[0].error_json["error"]


def test_run_now_unknown_singleton_key_fails_job(app_db):
    from swagger_server import worker
    from swagger_server.database.models.job_queue import EnumJobStatus, JobQueue
    from swagger_server.database.job_queue_ops import enqueue_job
    from swagger_server.response_code.run_now import RUN_NOW_JOB_TYPE

    app, db = app_db
    with app.app_context():
        _clear(db)
        job, created = enqueue_job(
            job_type=RUN_NOW_JOB_TYPE,
            resource_key="not-registered",
            payload_json={"singleton_key": "not-registered"},
        )
        assert created is True
        job_id = job.id

    assert worker.process_one_job(app, "test-host:3") is True

    with app.app_context():
        failed = db.session.get(JobQueue, job_id)
        assert failed.status == EnumJobStatus.queued  # retry/backoff path
        assert "not-registered" in failed.last_error_json["error"]
