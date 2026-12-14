"""Live integration tests for step 9b against a real Postgres: the worker-owned
SSH-key maintenance task (deactivate expired keys, then garbage-collect
long-deactivated ones) and its TaskRun recording.

These prove what the DB-free tests (test_sshkey_maintenance_task.py) cannot:

  * run_skm_task deactivates expired-but-active keys (the ``status`` field the
    bastion trusts), deletes keys deactivated longer ago than
    SSH_GARBAGE_COLLECT_AFTER_DAYS, and leaves healthy keys untouched;
  * a TaskRun is recorded (running -> succeeded/failed) and last_run_at
    advances on success;
  * a GC failure (unset SSH_GARBAGE_COLLECT_AFTER_DAYS) records a FAILED run
    while the already-committed deactivation half survives;
  * the session-level advisory lock really blocks a concurrent maintenance run
    on another DB connection (run-now on any replica vs the leader's fire).

The maintenance queries touch people/sshkeys (FK graph), so the fixture
creates the FULL model schema on the target DB and drops it on teardown::

    export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
    docker run --rm -d --name pg -e POSTGRES_PASSWORD="$PGPW" -p 5433:5432 postgres:17
    SSHKEY_MAINTENANCE_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
        uv run pytest server/swagger_server/test/test_sshkey_maintenance_live.py -q
"""

import os
import threading
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text

from swagger_server.database.models.people import FabricPeople
from swagger_server.database.models.sshkeys import (
    EnumSshKeyStatus,
    EnumSshKeyTypes,
    FabricSshKeys,
)
from swagger_server.database.models.tasks import (
    EnumTaskRunStatus,
    TaskDefinition,
    TaskRun,
)
from swagger_server.response_code.task_monitor import (
    SKM_MAINTENANCE_LOCK_KEY,
    SKM_SINGLETON_KEY,
    run_skm_task,
)

_DSN = os.getenv("SSHKEY_MAINTENANCE_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason=(
        "live sshkey-maintenance test requires SSHKEY_MAINTENANCE_TEST_DSN "
        "(a reachable Postgres)"
    ),
)

_UTC = timezone.utc


@pytest.fixture(scope="module")
def app_db():
    import importlib
    import pkgutil

    from flask import Flask

    from swagger_server.database.db import db
    import swagger_server.database.models as _models_pkg

    for _m in pkgutil.iter_modules(_models_pkg.__path__):
        importlib.import_module("swagger_server.database.models.{0}".format(_m.name))

    app = Flask("sshkey_maintenance_live_test")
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
def clean(app_db, monkeypatch):
    monkeypatch.setenv("SSH_GARBAGE_COLLECT_AFTER_DAYS", "10")
    app, db = app_db
    with app.app_context():
        for model in (TaskRun, TaskDefinition, FabricSshKeys, FabricPeople):
            model.query.delete()
        db.session.commit()
        yield app, db


def _person():
    return FabricPeople(
        uuid=str(uuid4()),
        display_name="Test Person",
        preferred_email="person@example.com",
        bastion_login="test_person_0000",
        gecos="Test Person,,,,person@example.com",
        active=True,
        updated=datetime.now(_UTC),
        registered_on=datetime.now(_UTC),
    )


def _key(person, active, expires_in_days, deactivated_days_ago=None):
    now = datetime.now(_UTC)
    key = FabricSshKeys(
        uuid=str(uuid4()),
        comment="maintenance live test",
        active=active,
        expires_on=now + timedelta(days=expires_in_days),
        fabric_key_type=EnumSshKeyTypes.sliver,
        public_key="AAAA-{0}".format(uuid4()),
        ssh_key_type="ecdsa-sha2-nistp256",
        status=EnumSshKeyStatus.active if active else EnumSshKeyStatus.deactivated,
    )
    if deactivated_days_ago is not None:
        key.deactivated_on = now - timedelta(days=deactivated_days_ago)
        key.deactivated_reason = "deactivated by test seed"
    person.sshkeys.append(key)
    return key


def _skm_definition(enabled=True, schedule_expr="3600"):
    return TaskDefinition(
        uuid=str(uuid4()),
        name="ssh_key_maintenance",
        description="SSH Key Maintenance",
        enabled=enabled,
        schedule_kind="interval",
        schedule_expr=schedule_expr,
        singleton_key=SKM_SINGLETON_KEY,
    )


def _seed(db):
    """One person, three keys: expired-active, GC-eligible, healthy."""
    person = _person()
    expired = _key(person, active=True, expires_in_days=-1)
    garbage = _key(person, active=False, expires_in_days=-30, deactivated_days_ago=20)
    healthy = _key(person, active=True, expires_in_days=7)
    db.session.add(person)
    db.session.add(_skm_definition())
    db.session.commit()
    return expired.uuid, garbage.uuid, healthy.uuid


def test_run_skm_task_deactivates_gcs_and_records(clean):
    app, db = clean
    with app.app_context():
        expired_uuid, garbage_uuid, healthy_uuid = _seed(db)

    run_skm_task(app)

    with app.app_context():
        expired = FabricSshKeys.query.filter_by(uuid=expired_uuid).one()
        assert expired.active is False
        assert expired.status == EnumSshKeyStatus.expired
        assert expired.deactivated_on is not None
        assert "expired" in expired.deactivated_reason

        # deactivated 20 days ago > 10-day window -> deleted
        assert FabricSshKeys.query.filter_by(uuid=garbage_uuid).one_or_none() is None

        healthy = FabricSshKeys.query.filter_by(uuid=healthy_uuid).one()
        assert healthy.active is True
        assert healthy.status == EnumSshKeyStatus.active

        run = TaskRun.query.one()
        assert run.status == EnumTaskRunStatus.succeeded
        assert run.finished_at is not None
        definition = TaskDefinition.query.filter_by(
            singleton_key=SKM_SINGLETON_KEY
        ).one()
        assert run.task_definition_id == definition.id
        assert definition.last_run_at is not None


def test_freshly_deactivated_key_survives_gc_window(clean):
    app, db = clean
    with app.app_context():
        expired_uuid, _, _ = _seed(db)

    run_skm_task(app)
    run_skm_task(app)  # idempotent: a re-fire must not GC the fresh deactivation

    with app.app_context():
        # deactivated_on is "now" -> inside the 10-day window -> kept
        expired = FabricSshKeys.query.filter_by(uuid=expired_uuid).one()
        assert expired.active is False
        assert TaskRun.query.count() == 2
        assert all(r.status == EnumTaskRunStatus.succeeded for r in TaskRun.query.all())


def test_gc_env_failure_records_failed_run_but_deactivation_survives(
    clean, monkeypatch
):
    app, db = clean
    with app.app_context():
        expired_uuid, garbage_uuid, _ = _seed(db)

    monkeypatch.delenv("SSH_GARBAGE_COLLECT_AFTER_DAYS")
    with pytest.raises(TypeError):
        run_skm_task(app)

    with app.app_context():
        run = TaskRun.query.one()
        assert run.status == EnumTaskRunStatus.failed
        assert "SSH_GARBAGE_COLLECT_AFTER_DAYS" in run.error_json["error"] or (
            "NoneType" in run.error_json["error"]
        )
        # deactivation committed per key BEFORE GC raised -> the security-
        # relevant half of the task still happened
        expired = FabricSshKeys.query.filter_by(uuid=expired_uuid).one()
        assert expired.active is False
        # GC never ran -> the garbage key is still present
        assert FabricSshKeys.query.filter_by(uuid=garbage_uuid).one() is not None


def test_maintenance_blocks_on_concurrent_holder(clean):
    """The session-level advisory lock must serialize maintenance across DB
    connections (a run-now job on any replica's consumer thread vs the leader's
    scheduled fire). Hold the lock on a separate connection, start a run, and
    prove it makes no progress until the lock is released.
    """
    app, db = clean
    with app.app_context():
        _, garbage_uuid, _ = _seed(db)
        engine = db.engine

    holder = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    holder.execute(
        text("SELECT pg_advisory_lock(:key)"), {"key": SKM_MAINTENANCE_LOCK_KEY}
    )

    done = threading.Event()
    errors = []

    def _run():
        try:
            run_skm_task(app)
        except Exception as exc:  # pragma: no cover - failure detail for assert
            errors.append(exc)
        finally:
            done.set()

    thread = threading.Thread(target=_run)
    thread.start()
    try:
        # blocked on the advisory lock: no GC progress while we hold it
        assert not done.wait(timeout=2)
        with app.app_context():
            assert (
                FabricSshKeys.query.filter_by(uuid=garbage_uuid).one_or_none()
                is not None
            )
    finally:
        holder.execute(
            text("SELECT pg_advisory_unlock(:key)"),
            {"key": SKM_MAINTENANCE_LOCK_KEY},
        )
        holder.close()

    assert done.wait(timeout=30)
    thread.join(timeout=5)
    assert errors == []
    with app.app_context():
        assert FabricSshKeys.query.filter_by(uuid=garbage_uuid).one_or_none() is None
        run = TaskRun.query.one()
        assert run.status == EnumTaskRunStatus.succeeded
