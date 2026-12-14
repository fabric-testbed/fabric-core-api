"""Live integration tests for step 8b: task_definitions / task_runs against a
real Postgres (proves JSONB, the enum types, the FK, and the started_at
server_default actually work, and that run_ske_task records runs correctly).

Skips cleanly unless a reachable DSN is provided. Advisory note: this creates
ONLY the two task tables on the target DB and drops them on teardown::

    export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
    docker run --rm -d --name pg -e POSTGRES_PASSWORD="$PGPW" -p 5433:5432 postgres:17
    TASK_MODELS_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
        uv run pytest server/swagger_server/test/test_task_models_live.py -q
"""

import os

import pytest
from sqlalchemy import text

_DSN = os.getenv("TASK_MODELS_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live task-model test requires TASK_MODELS_TEST_DSN (a reachable Postgres)",
)


@pytest.fixture(scope="module")
def app_db():
    import importlib
    import pkgutil

    from flask import Flask

    from swagger_server.database.db import db
    import swagger_server.database.models as _models_pkg
    from swagger_server.database.models.tasks import TaskDefinition, TaskRun

    # Import EVERY model module so SQLAlchemy can resolve all string-based
    # relationships when configure_mappers() runs on the first flush. run_ske_task
    # pulls in models (via sshkeys_utils) whose relationships reference classes in
    # other modules; production imports the full graph, so the test must too.
    for _m in pkgutil.iter_modules(_models_pkg.__path__):
        importlib.import_module("swagger_server.database.models.{0}".format(_m.name))

    app = Flask("task_models_live_test")
    app.config["SQLALCHEMY_DATABASE_URI"] = _DSN
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    db.init_app(app)

    def _drop():
        TaskRun.__table__.drop(bind=db.engine, checkfirst=True)
        TaskDefinition.__table__.drop(bind=db.engine, checkfirst=True)
        db.session.execute(text("DROP TYPE IF EXISTS enumtaskrunstatus"))
        db.session.execute(text("DROP TYPE IF EXISTS enumtaskschedulekind"))
        db.session.commit()

    with app.app_context():
        _drop()  # clean slate in case a prior run aborted mid-way
        TaskDefinition.__table__.create(bind=db.engine)
        TaskRun.__table__.create(bind=db.engine)
    yield app, db
    with app.app_context():
        _drop()


def _clear(db):
    from swagger_server.database.models.tasks import TaskDefinition, TaskRun

    db.session.query(TaskRun).delete()
    db.session.query(TaskDefinition).delete()
    db.session.commit()


def test_schema_round_trips_jsonb_enum_and_fk(app_db):
    from swagger_server.database.models.tasks import (
        EnumTaskRunStatus,
        EnumTaskScheduleKind,
        TaskDefinition,
        TaskRun,
    )

    app, db = app_db
    with app.app_context():
        _clear(db)
        definition = TaskDefinition(
            uuid="def-uuid-1",
            name="ssh_key_expiry",
            singleton_key="ssh_key_expiry",
            schedule_kind=EnumTaskScheduleKind.interval,
            schedule_expr="86400",
            enabled=True,
            metadata_json={"owner": "worker"},
        )
        db.session.add(definition)
        db.session.commit()

        run = TaskRun(
            uuid="run-uuid-1",
            task_definition_id=definition.id,
            status=EnumTaskRunStatus.running,
            worker_id="host:123",
            result_json={"emails_sent": 3, "windows": ["7d", "1d"]},
        )
        db.session.add(run)
        db.session.commit()

        fetched = db.session.get(TaskRun, run.id)
        # started_at came from the DB server_default now(), not the app.
        assert fetched.started_at is not None
        assert fetched.status is EnumTaskRunStatus.running
        # JSONB round-trips a real dict/list, not a string.
        assert fetched.result_json == {"emails_sent": 3, "windows": ["7d", "1d"]}
        # FK + relationship wiring.
        assert fetched.task_definition_id == definition.id
        assert [r.id for r in definition.runs] == [run.id]
        assert definition.schedule_kind is EnumTaskScheduleKind.interval


def test_run_ske_task_records_success(app_db, monkeypatch):
    from swagger_server.database.models.tasks import (
        EnumTaskRunStatus,
        TaskDefinition,
        TaskRun,
    )
    from swagger_server.response_code import task_monitor

    app, db = app_db
    with app.app_context():
        _clear(db)
        db.session.add(
            TaskDefinition(
                uuid="def-uuid-2",
                name="ssh_key_expiry",
                singleton_key="ssh_key_expiry",
                schedule_kind="interval",
                schedule_expr="86400",
                enabled=True,
            )
        )
        db.session.commit()

    monkeypatch.setattr(task_monitor, "ssh_key_expiry_check", lambda: None)
    task_monitor.run_ske_task(app)

    with app.app_context():
        runs = TaskRun.query.all()
        assert len(runs) == 1
        assert runs[0].status is EnumTaskRunStatus.succeeded
        assert runs[0].finished_at is not None
        assert runs[0].worker_id  # host:pid recorded
        definition = TaskDefinition.query.filter_by(
            singleton_key="ssh_key_expiry"
        ).one()
        assert definition.last_run_at is not None


def test_run_ske_task_records_failure_and_reraises(app_db, monkeypatch):
    from swagger_server.database.models.tasks import (
        EnumTaskRunStatus,
        TaskDefinition,
        TaskRun,
    )
    from swagger_server.response_code import task_monitor

    app, db = app_db
    with app.app_context():
        _clear(db)
        db.session.add(
            TaskDefinition(
                uuid="def-uuid-3",
                name="ssh_key_expiry",
                singleton_key="ssh_key_expiry",
                schedule_kind="interval",
                schedule_expr="86400",
                enabled=True,
            )
        )
        db.session.commit()

    def _boom():
        raise RuntimeError("smtp exploded")

    monkeypatch.setattr(task_monitor, "ssh_key_expiry_check", _boom)
    with pytest.raises(RuntimeError, match="smtp exploded"):
        task_monitor.run_ske_task(app)

    with app.app_context():
        runs = TaskRun.query.all()
        assert len(runs) == 1
        assert runs[0].status is EnumTaskRunStatus.failed
        assert runs[0].finished_at is not None
        assert "smtp exploded" in runs[0].error_json["error"]
        # last_run_at is NOT advanced on failure.
        definition = TaskDefinition.query.filter_by(
            singleton_key="ssh_key_expiry"
        ).one()
        assert definition.last_run_at is None
