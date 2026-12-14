"""Live integration tests for step 9a against a real Postgres: the worker-owned
Core API metrics overview recompute, its TaskRun recording, and the generic
task_definitions scheduling query.

These prove what the DB-free tests (test_metrics_worker_task.py) cannot:

  * run_cam_task upserts the single overview row in place (step 13a:
    ON CONFLICT (metrics_type) DO UPDATE against uq_core_api_metrics_type);
  * the recomputed json_data counts reflect the people/projects tables;
  * a TaskRun is recorded (running -> succeeded/failed) and last_run_at
    advances on success;
  * worker._periodic_definition_rows / add_periodic_definition_jobs schedule
    from a REAL seeded task_definitions row and honor the enabled kill-switch.

The metrics recompute queries people/projects (FK graph), so the fixture
creates the FULL model schema on the target DB and drops it on teardown::

    export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
    docker run --rm -d --name pg -e POSTGRES_PASSWORD="$PGPW" -p 5433:5432 postgres:17
    METRICS_TASK_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
        uv run pytest server/swagger_server/test/test_metrics_task_live.py -q
"""

import os
import threading
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from apscheduler.schedulers.blocking import BlockingScheduler

from swagger_server import worker
from swagger_server.database.models.core_api_metrics import (
    CoreApiMetrics,
    EnumCoreApiMetricsTypes,
)
from swagger_server.database.models.people import FabricPeople
from swagger_server.database.models.projects import FabricProjects
from swagger_server.database.models.tasks import (
    EnumTaskRunStatus,
    TaskDefinition,
    TaskRun,
)
from swagger_server.response_code import task_monitor
from swagger_server.response_code.metrics_utils import get_core_api_metrics_overview
from swagger_server.response_code.task_monitor import CAM_SINGLETON_KEY, run_cam_task

_DSN = os.getenv("METRICS_TASK_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live metrics-task test requires METRICS_TASK_TEST_DSN (a reachable Postgres)",
)

_UTC = timezone.utc
_NOW = datetime(2026, 7, 9, 12, 0, 0, tzinfo=_UTC)


@pytest.fixture(scope="module")
def app_db():
    import importlib
    import pkgutil

    from flask import Flask

    from swagger_server.database.db import db
    import swagger_server.database.models as _models_pkg

    for _m in pkgutil.iter_modules(_models_pkg.__path__):
        importlib.import_module("swagger_server.database.models.{0}".format(_m.name))

    app = Flask("metrics_task_live_test")
    app.config["SQLALCHEMY_DATABASE_URI"] = _DSN
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    db.init_app(app)

    with app.app_context():
        db.Model.metadata.drop_all(bind=db.engine)  # a prior aborted run
        db.Model.metadata.create_all(bind=db.engine)
        yield app, db
        db.session.rollback()
        db.Model.metadata.drop_all(bind=db.engine)


@pytest.fixture()
def clean(app_db):
    app, db = app_db
    with app.app_context():
        for model in (
            TaskRun,
            TaskDefinition,
            CoreApiMetrics,
            FabricProjects,
            FabricPeople,
        ):
            model.query.delete()
        db.session.commit()
        yield app, db


def _person(active=True, updated=None):
    return FabricPeople(
        uuid=str(uuid4()),
        display_name="Test Person",
        preferred_email="person@example.com",
        active=active,
        updated=updated or _NOW,
        registered_on=_NOW,
    )


def _project(active=True):
    return FabricProjects(
        uuid=str(uuid4()),
        name="Test Project",
        description="metrics live test",
        facility="FABRIC",
        active=active,
    )


def _cam_definition(enabled=True, schedule_expr="3600"):
    return TaskDefinition(
        uuid=str(uuid4()),
        name="core_api_metrics",
        description="Core API Metrics",
        enabled=enabled,
        schedule_kind="interval",
        schedule_expr=schedule_expr,
        singleton_key=CAM_SINGLETON_KEY,
    )


def test_run_cam_task_recomputes_and_records(clean):
    app, db = clean
    with app.app_context():
        db.session.add(_cam_definition())
        # a stale row proves the upsert refreshes IN PLACE (duplicates are now
        # impossible: uq_core_api_metrics_type, with in-migration dedupe for
        # rows the retired read-path refresh race left behind)
        db.session.add(
            CoreApiMetrics(
                json_data={"marker": "stale"},
                last_updated=str(_NOW - timedelta(days=1)),
                metrics_type=EnumCoreApiMetricsTypes.overview.name,
            )
        )
        db.session.add_all(
            [
                _person(active=True, updated=_NOW - timedelta(hours=1)),
                _person(active=True, updated=_NOW - timedelta(days=60)),
                _person(active=False, updated=_NOW - timedelta(days=400)),
                _project(active=True),
                _project(active=False),
            ]
        )
        db.session.commit()

    run_cam_task(app)

    with app.app_context():
        rows = CoreApiMetrics.query.all()
        assert len(rows) == 1  # the stale row was upserted in place
        data = rows[0].json_data
        assert data["projects"] == {
            "active_cumulative": 1,
            "non_active_cumulative": 1,
        }
        assert data["users"]["active_cumulative"] == 2
        assert data["users"]["non_active_cumulative"] == 1
        assert "last_updated" in data

        run = TaskRun.query.one()
        assert run.status == EnumTaskRunStatus.succeeded
        assert run.finished_at is not None
        definition = TaskDefinition.query.filter_by(
            singleton_key=CAM_SINGLETON_KEY
        ).one()
        assert run.task_definition_id == definition.id
        assert definition.last_run_at is not None


def test_run_cam_task_failure_records_failed_run(clean, monkeypatch):
    app, db = clean
    with app.app_context():
        db.session.add(_cam_definition())
        db.session.commit()

    def _boom():
        raise RuntimeError("recompute exploded")

    monkeypatch.setattr(task_monitor, "get_core_api_metrics_overview", _boom)
    with pytest.raises(RuntimeError, match="recompute exploded"):
        run_cam_task(app)

    with app.app_context():
        run = TaskRun.query.one()
        assert run.status == EnumTaskRunStatus.failed
        assert "recompute exploded" in run.error_json["error"]


def test_periodic_jobs_scheduled_from_real_catalog_row(clean):
    app, db = clean
    with app.app_context():
        db.session.add(_cam_definition(enabled=True, schedule_expr="1800"))
        db.session.commit()

    scheduler = BlockingScheduler(timezone="UTC")
    worker.add_periodic_definition_jobs(scheduler, app)
    jobs = scheduler.get_jobs()
    assert len(jobs) == 1
    assert jobs[0].id == "task_definition:{0}".format(CAM_SINGLETON_KEY)
    assert jobs[0].trigger.interval.total_seconds() == 1800

    # the enabled kill-switch is honored
    with app.app_context():
        definition = TaskDefinition.query.filter_by(
            singleton_key=CAM_SINGLETON_KEY
        ).one()
        definition.enabled = False
        db.session.commit()

    scheduler = BlockingScheduler(timezone="UTC")
    worker.add_periodic_definition_jobs(scheduler, app)
    assert scheduler.get_jobs() == []


def test_concurrent_recomputes_serialize_to_one_row(clean):
    """Regression for the 9a review finding: a run-now job (any replica's
    consumer thread) can overlap the leader's scheduled CAM fire. The
    pg_advisory_xact_lock in get_core_api_metrics_overview serializes the
    recompute (the 13a upsert makes duplicates impossible either way), so
    concurrent recomputes leave exactly one row.
    Each thread pushes its own app context -> its own scoped session -> its
    own DB connection, so this exercises real cross-connection lock contention.
    """
    app, db = clean
    with app.app_context():
        db.session.add(_cam_definition())
        db.session.commit()

    barrier = threading.Barrier(2, timeout=10)
    errors = []

    def _recompute():
        try:
            barrier.wait()
            with app.app_context():
                get_core_api_metrics_overview()
        except Exception as exc:  # pragma: no cover - failure detail for assert
            errors.append(exc)

    threads = [threading.Thread(target=_recompute) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert errors == []
    with app.app_context():
        rows = CoreApiMetrics.query.all()
        assert len(rows) == 1  # serialized: no duplicate overview rows
        assert "users" in rows[0].json_data
