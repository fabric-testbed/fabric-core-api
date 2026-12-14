"""Live integration tests for step 9c against a real Postgres: the worker-owned
PSK/TRL cache refresh tasks, their TaskRun recording contracts, and the
single-flighted request-path fallback. The Credential Manager is faked at the
``auth_cache_utils.requests`` seam (recording every call), so these prove the
DB half end-to-end without a live CM:

  * run_psk_task stores a fetched-and-validated JWK, records a succeeded
    TaskRun, and the stored key round-trips through
    get_cached_public_signing_key() to verify a really-signed RS256 token;
  * a failed CM fetch records a failed TaskRun and NEVER overwrites the
    stored value (PSK), including the legacy TRL poisoned-cache shape
    (``data: null``);
  * run_trl_task records NO TaskRun on success (failures-only contract) while
    still advancing last_run_at;
  * the fallback refresh really single-flights across DB connections: while
    another connection holds the advisory lock, a stale read serves the
    stored value without calling the CM;
  * add_periodic_definition_jobs schedules PSK/TRL from REAL seeded rows.

Run recipe::

    export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
    docker run --rm -d --name pg -e POSTGRES_PASSWORD="$PGPW" -p 5433:5432 postgres:17
    AUTH_CACHE_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
        uv run pytest server/swagger_server/test/test_auth_cache_live.py -q
"""

import json
import os
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import jwt
import pytest
from apscheduler.schedulers.blocking import BlockingScheduler
from sqlalchemy import text

from swagger_server import worker
from swagger_server.database.models.tasks import (
    EnumTaskRunStatus,
    TaskDefinition,
    TaskRun,
)
from swagger_server.database.models.tasktracker import TaskTimeoutTracker
from swagger_server.response_code import auth_cache_utils
from swagger_server.response_code.task_monitor import (
    PSK_SINGLETON_KEY,
    TRL_SINGLETON_KEY,
    run_psk_task,
    run_trl_task,
)

_DSN = os.getenv("AUTH_CACHE_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live auth-cache test requires AUTH_CACHE_TEST_DSN (a reachable Postgres)",
)

_UTC = timezone.utc
_PSK_INTERVAL = 86400
_TRL_INTERVAL = 300


def _rsa_jwk_and_private_key():
    from cryptography.hazmat.primitives.asymmetric import rsa

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk.update(alg="RS256", use="sig", kid="live-test")
    return jwk, private_key


_JWK, _PRIVATE_KEY = _rsa_jwk_and_private_key()
_REVOCATION_LIST = ["aa" * 32, "bb" * 32]


class _FakeCM:
    """Recording stand-in for the CM HTTP endpoints (requests.get seam)."""

    def __init__(self):
        self.calls = []
        self.certs_payload = {"keys": [_JWK]}
        self.revoke_payload = {"data": list(_REVOCATION_LIST)}
        self.raises = None

    def get(self, url, timeout):
        self.calls.append(url)
        if self.raises is not None:
            raise self.raises
        payload = self.certs_payload if url.endswith("/certs") else self.revoke_payload
        return SimpleNamespace(json=lambda: payload)


@pytest.fixture(scope="module")
def app_db():
    import importlib
    import pkgutil

    from flask import Flask

    from swagger_server.database.db import db
    import swagger_server.database.models as _models_pkg

    for _m in pkgutil.iter_modules(_models_pkg.__path__):
        importlib.import_module("swagger_server.database.models.{0}".format(_m.name))

    app = Flask("auth_cache_live_test")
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
    monkeypatch.setenv("PSK_NAME", "public_signing_key")
    monkeypatch.setenv("TRL_NAME", "token_revocation_list")
    monkeypatch.setenv("FABRIC_CREDENTIAL_MANAGER", "https://cm.live.test")
    cm = _FakeCM()
    monkeypatch.setattr(auth_cache_utils, "requests", cm)
    app, db = app_db
    with app.app_context():
        for model in (TaskRun, TaskDefinition, TaskTimeoutTracker):
            model.query.delete()
        db.session.commit()
        yield app, db, cm


def _tracker_row(name, interval, value=None, age_seconds=0):
    return TaskTimeoutTracker(
        uuid=str(uuid4()),
        name=name,
        description=name,
        timeout_in_seconds=interval,
        last_updated=datetime.now(_UTC) - timedelta(seconds=age_seconds),
        value=value,
    )


def _definition(name, singleton_key, schedule_expr):
    return TaskDefinition(
        uuid=str(uuid4()),
        name=name,
        description=name,
        enabled=True,
        schedule_kind="interval",
        schedule_expr=schedule_expr,
        singleton_key=singleton_key,
    )


def _seed(db, psk_value=None, psk_age=0, trl_value=None, trl_age=0):
    db.session.add_all(
        [
            _tracker_row(
                "public_signing_key",
                _PSK_INTERVAL,
                value=psk_value,
                age_seconds=psk_age,
            ),
            _tracker_row(
                "token_revocation_list",
                _TRL_INTERVAL,
                value=trl_value,
                age_seconds=trl_age,
            ),
            _definition("public_signing_key", PSK_SINGLETON_KEY, str(_PSK_INTERVAL)),
            _definition("token_revocation_list", TRL_SINGLETON_KEY, str(_TRL_INTERVAL)),
        ]
    )
    db.session.commit()


def test_run_psk_task_stores_key_records_run_and_verifies_tokens(clean):
    app, db, cm = clean
    with app.app_context():
        _seed(db)

    run_psk_task(app)

    with app.app_context():
        tracker = TaskTimeoutTracker.query.filter_by(name="public_signing_key").one()
        assert json.loads(tracker.value)["kid"] == "live-test"

        run = TaskRun.query.one()  # PSK records every run
        assert run.status == EnumTaskRunStatus.succeeded
        definition = TaskDefinition.query.filter_by(
            singleton_key=PSK_SINGLETON_KEY
        ).one()
        assert run.task_definition_id == definition.id
        assert definition.last_run_at is not None

        # the stored key verifies a really-signed RS256 token end-to-end
        token = jwt.encode({"sub": "live-test"}, _PRIVATE_KEY, algorithm="RS256")
        key = auth_cache_utils.get_cached_public_signing_key()
        assert jwt.decode(token, key=key, algorithms=["RS256"])["sub"] == "live-test"
        assert cm.calls == ["https://cm.live.test/credmgr/certs"]  # no fallback fetch


def test_run_psk_task_failure_records_failed_run_and_keeps_stored_key(clean):
    app, db, cm = clean
    good_value = json.dumps(_JWK)
    with app.app_context():
        _seed(db, psk_value=good_value)

    cm.raises = RuntimeError("CM unreachable")
    with pytest.raises(RuntimeError, match="CM unreachable"):
        run_psk_task(app)

    with app.app_context():
        run = TaskRun.query.one()
        assert run.status == EnumTaskRunStatus.failed
        assert "CM unreachable" in run.error_json["error"]
        tracker = TaskTimeoutTracker.query.filter_by(name="public_signing_key").one()
        assert tracker.value == good_value  # never overwritten on failure


def test_run_trl_task_success_records_no_run(clean):
    app, db, cm = clean
    with app.app_context():
        _seed(db)

    run_trl_task(app)

    with app.app_context():
        tracker = TaskTimeoutTracker.query.filter_by(name="token_revocation_list").one()
        assert json.loads(tracker.value) == _REVOCATION_LIST
        assert TaskRun.query.count() == 0  # failures-only contract
        definition = TaskDefinition.query.filter_by(
            singleton_key=TRL_SINGLETON_KEY
        ).one()
        assert definition.last_run_at is not None
        assert auth_cache_utils.get_cached_token_revocation_list() == _REVOCATION_LIST


def test_run_trl_task_poisonous_payload_records_failure_keeps_stored_list(clean):
    app, db, cm = clean
    good_value = json.dumps(_REVOCATION_LIST)
    with app.app_context():
        _seed(db, trl_value=good_value)

    cm.revoke_payload = {"data": None}  # the legacy poisoned-cache shape
    with pytest.raises(ValueError, match="not a list"):
        run_trl_task(app)

    with app.app_context():
        run = TaskRun.query.one()  # failures ARE recorded
        assert run.status == EnumTaskRunStatus.failed
        tracker = TaskTimeoutTracker.query.filter_by(name="token_revocation_list").one()
        assert tracker.value == good_value  # "null" never committed
        assert auth_cache_utils.get_cached_token_revocation_list() == (_REVOCATION_LIST)


def test_fallback_single_flights_across_connections(clean):
    app, db, cm = clean
    stale_age = 4 * _PSK_INTERVAL  # past the 3x fallback bound
    with app.app_context():
        _seed(db, psk_value=json.dumps(_JWK), psk_age=stale_age)
        engine = db.engine

    holder = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    holder.execute(
        text("SELECT pg_advisory_lock(:key)"),
        {"key": auth_cache_utils.PSK_REFRESH_LOCK_KEY},
    )
    try:
        with app.app_context():
            # lock held elsewhere: stale stored key served, CM never called
            key = auth_cache_utils.get_cached_public_signing_key()
            assert key is not None
            assert cm.calls == []
    finally:
        holder.execute(
            text("SELECT pg_advisory_unlock(:key)"),
            {"key": auth_cache_utils.PSK_REFRESH_LOCK_KEY},
        )
        holder.close()

    with app.app_context():
        # lock free: the fallback refresh runs and freshens last_updated
        auth_cache_utils.get_cached_public_signing_key()
        assert cm.calls == ["https://cm.live.test/credmgr/certs"]
        tracker = TaskTimeoutTracker.query.filter_by(name="public_signing_key").one()
        age = (datetime.now(_UTC) - tracker.last_updated).total_seconds()
        assert age < 60


def test_worker_refresh_blocks_on_concurrent_holder(clean):
    app, db, cm = clean
    with app.app_context():
        _seed(db)
        engine = db.engine

    holder = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    holder.execute(
        text("SELECT pg_advisory_lock(:key)"),
        {"key": auth_cache_utils.PSK_REFRESH_LOCK_KEY},
    )

    done = threading.Event()
    errors = []

    def _run():
        try:
            run_psk_task(app)
        except Exception as exc:  # pragma: no cover - failure detail for assert
            errors.append(exc)
        finally:
            done.set()

    thread = threading.Thread(target=_run)
    thread.start()
    try:
        assert not done.wait(timeout=2)
        assert cm.calls == []  # blocked on the lock before any CM I/O
    finally:
        holder.execute(
            text("SELECT pg_advisory_unlock(:key)"),
            {"key": auth_cache_utils.PSK_REFRESH_LOCK_KEY},
        )
        holder.close()

    assert done.wait(timeout=30)
    thread.join(timeout=5)
    assert errors == []
    with app.app_context():
        assert cm.calls == ["https://cm.live.test/credmgr/certs"]
        run = TaskRun.query.one()
        assert run.status == EnumTaskRunStatus.succeeded


def test_periodic_jobs_scheduled_from_real_psk_trl_rows(clean):
    app, db, cm = clean
    with app.app_context():
        _seed(db)

    scheduler = BlockingScheduler(timezone="UTC")
    worker.add_periodic_definition_jobs(scheduler, app)
    jobs = {job.id: job for job in scheduler.get_jobs()}
    assert "task_definition:{0}".format(PSK_SINGLETON_KEY) in jobs
    assert "task_definition:{0}".format(TRL_SINGLETON_KEY) in jobs
    assert (
        jobs[
            "task_definition:{0}".format(PSK_SINGLETON_KEY)
        ].trigger.interval.total_seconds()
        == _PSK_INTERVAL
    )
    assert (
        jobs[
            "task_definition:{0}".format(TRL_SINGLETON_KEY)
        ].trigger.interval.total_seconds()
        == _TRL_INTERVAL
    )
