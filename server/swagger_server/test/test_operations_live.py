"""Live tests for the step 11a fabric_operations control plane against a real
Postgres: admission (replay + active-conflict), guarded transitions, lease
recovery, and retention GC.

Skips cleanly unless a reachable DSN is provided via FABRIC_OPERATIONS_TEST_DSN.
Environment for the app import is seeded from env.template with the DSN's
Postgres coordinates overriding the placeholders. Creates ONLY the
fabric_operations table on the target DB and drops it on teardown::

    export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
    docker run --rm -d --name pg -e POSTGRES_PASSWORD="$PGPW" -p 5433:5432 postgres:17
    FABRIC_OPERATIONS_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
        uv run pytest server/swagger_server/test/test_operations_live.py -q
"""

import os
import shlex
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

_DSN = os.getenv("FABRIC_OPERATIONS_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live operations test requires FABRIC_OPERATIONS_TEST_DSN (a reachable Postgres)",
)

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_THIS_DIR)))


def _load_env_template():
    """Seed os.environ from env.template without overwriting anything set."""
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


@pytest.fixture(scope="module")
def api():
    """(flask_app, db) with the fabric_operations table on the target DB."""
    _configure_environment()

    from swagger_server.__main__ import app as flask_app
    from swagger_server.database.db import db
    from swagger_server.database.models.operations import FabricOperation
    from sqlalchemy import text

    def _drop():
        FabricOperation.__table__.drop(bind=db.engine, checkfirst=True)
        db.session.execute(text("DROP TYPE IF EXISTS enumoperationstatus"))
        db.session.commit()

    with flask_app.app_context():
        _drop()  # clean slate in case a prior run aborted mid-way
        FabricOperation.__table__.create(bind=db.engine)
    yield flask_app, db
    with flask_app.app_context():
        _drop()


def _clear(db):
    from swagger_server.database.models.operations import FabricOperation

    db.session.query(FabricOperation).delete()
    db.session.commit()


def _now():
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# begin_operation: admission, replay, conflict
# ---------------------------------------------------------------------------


def test_begin_creates_pending_row_with_sanitized_request(api):
    from swagger_server.database.models.operations import EnumOperationStatus
    from swagger_server.response_code import operations_utils as ops

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        operation, created, conflict = ops.begin_operation(
            operation_type="quotas_update",
            resource_type="quotas",
            resource_uuid="q-1",
            requested_by_uuid="usr-1",
            idempotency_key="key-1",
            request_json={"quota_limit": 5, "authorization": "Bearer abc"},
        )
        assert created is True and conflict is False
        assert operation.status == EnumOperationStatus.pending
        assert operation.request_json["quota_limit"] == 5
        assert operation.request_json["authorization"] == ops.REDACTED
        assert operation.uuid


def test_replay_returns_original_for_mutations_and_creates(api):
    from swagger_server.response_code import operations_utils as ops

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        first, created, _ = ops.begin_operation(
            operation_type="quotas_update",
            resource_type="quotas",
            resource_uuid="q-1",
            idempotency_key="key-m",
        )
        assert created is True
        replay, created, conflict = ops.begin_operation(
            operation_type="quotas_update",
            resource_type="quotas",
            resource_uuid="q-1",
            idempotency_key="key-m",
        )
        assert created is False and conflict is False
        assert replay.id == first.id

        create_op, created, _ = ops.begin_operation(
            operation_type="quotas_create",
            resource_type="quotas",
            resource_uuid=None,
            idempotency_key="key-c",
        )
        assert created is True
        create_replay, created, conflict = ops.begin_operation(
            operation_type="quotas_create",
            resource_type="quotas",
            resource_uuid=None,
            idempotency_key="key-c",
        )
        assert created is False and conflict is False
        assert create_replay.id == create_op.id


def test_concurrent_same_key_mutation_replays_after_advisory_wait(api):
    """A same-key mutation that waits behind the resource lock must replay the
    original row, not report the original row as an active-resource conflict."""
    from sqlalchemy.orm import sessionmaker

    from swagger_server.response_code import operations_utils as ops

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        Session = sessionmaker(bind=db.engine)
        result = {}
        started = threading.Event()

        def _begin_second():
            session = Session()
            try:
                started.set()
                operation, created, conflict = ops.begin_operation(
                    operation_type="quotas_update",
                    resource_type="quotas",
                    resource_uuid="q-race",
                    idempotency_key="same-key",
                    session=session,
                    commit=True,
                )
                result.update(
                    {
                        "operation_id": operation.id,
                        "created": created,
                        "conflict": conflict,
                    }
                )
            except Exception as exc:
                result["error"] = repr(exc)
            finally:
                session.close()

        session_a = Session()
        try:
            first, created, conflict = ops.begin_operation(
                operation_type="quotas_update",
                resource_type="quotas",
                resource_uuid="q-race",
                idempotency_key="same-key",
                session=session_a,
                commit=False,
            )
            assert created is True and conflict is False

            thread = threading.Thread(target=_begin_second)
            thread.start()
            assert started.wait(timeout=2)
            time.sleep(0.2)  # let the second session reach the advisory wait
            session_a.commit()
            thread.join(timeout=5)

            assert not thread.is_alive()
            assert "error" not in result
            assert result == {
                "operation_id": first.id,
                "created": False,
                "conflict": False,
            }
        finally:
            session_a.close()


def test_same_key_spans_create_and_mutation_indexes_independently(api):
    """The split partial indexes must not collide: one client key used for a
    create (NULL resource_uuid) and a mutation (concrete resource_uuid) are
    distinct operations."""
    from swagger_server.response_code import operations_utils as ops

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        create_op, created_a, _ = ops.begin_operation(
            operation_type="quotas_create",
            resource_type="quotas",
            resource_uuid=None,
            idempotency_key="shared-key",
        )
        mutation_op, created_b, _ = ops.begin_operation(
            operation_type="quotas_create",
            resource_type="quotas",
            resource_uuid="q-9",
            idempotency_key="shared-key",
        )
        assert created_a is True and created_b is True
        assert create_op.id != mutation_op.id


def test_second_operation_on_active_resource_conflicts(api):
    from swagger_server.response_code import operations_utils as ops

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        first, created, _ = ops.begin_operation(
            operation_type="quotas_update",
            resource_type="quotas",
            resource_uuid="q-1",
        )
        assert created is True
        blocking, created, conflict = ops.begin_operation(
            operation_type="quotas_delete",
            resource_type="quotas",
            resource_uuid="q-1",
        )
        assert created is False and conflict is True
        assert blocking.id == first.id  # the BLOCKING operation is returned

        # creates never resource-conflict (NULL resource_uuid)
        _, created, conflict = ops.begin_operation(
            operation_type="quotas_create",
            resource_type="quotas",
            resource_uuid=None,
        )
        assert created is True and conflict is False


def test_conflict_clears_after_terminal_transition(api):
    from swagger_server.response_code import operations_utils as ops

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        first, _, _ = ops.begin_operation(
            operation_type="quotas_update",
            resource_type="quotas",
            resource_uuid="q-1",
        )
        ops.start_operation(first.id, lock_owner="api:test:1")
        ops.complete_operation(first.id, lock_owner="api:test:1", result_json={"ok": 1})
        follow_up, created, conflict = ops.begin_operation(
            operation_type="quotas_update",
            resource_type="quotas",
            resource_uuid="q-1",
        )
        assert created is True and conflict is False
        assert follow_up.id != first.id


# ---------------------------------------------------------------------------
# Guarded transitions
# ---------------------------------------------------------------------------


def test_start_complete_happy_path_records_result_and_clears_lease(api):
    from swagger_server.database.models.operations import EnumOperationStatus
    from swagger_server.response_code import operations_utils as ops

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        operation, _, _ = ops.begin_operation(
            operation_type="quotas_update",
            resource_type="quotas",
            resource_uuid="q-1",
        )
        running = ops.start_operation(
            operation.id, lock_owner="api:test:1", lease_seconds=300
        )
        assert running.status == EnumOperationStatus.running
        assert running.lock_owner == "api:test:1"
        assert running.lock_expires_at is not None

        done = ops.complete_operation(
            operation.id,
            lock_owner="api:test:1",
            result_json={"resource_uuid": "q-1", "api_token": "s3cret"},
        )
        assert done.status == EnumOperationStatus.succeeded
        assert done.lock_owner is None and done.lock_expires_at is None
        assert done.result_json["api_token"] == ops.REDACTED
        assert done.updated_at is not None


def test_wrong_owner_and_wrong_status_transitions_refuse(api):
    from swagger_server.database.models.operations import EnumOperationStatus
    from swagger_server.response_code import operations_utils as ops

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        operation, _, _ = ops.begin_operation(
            operation_type="quotas_update",
            resource_type="quotas",
            resource_uuid="q-1",
        )
        # complete before start: not running -> refused
        assert ops.complete_operation(operation.id, lock_owner="api:test:1") is None
        ops.start_operation(operation.id, lock_owner="api:test:1")
        # wrong owner -> refused, row untouched
        assert ops.complete_operation(operation.id, lock_owner="api:other:9") is None
        assert ops.fail_operation(operation.id, lock_owner="api:other:9") is None
        db.session.expire_all()
        from swagger_server.database.models.operations import FabricOperation

        row = FabricOperation.query.filter_by(id=operation.id).one()
        assert row.status == EnumOperationStatus.running
        # double start -> refused (already running)
        assert ops.start_operation(operation.id, lock_owner="api:other:9") is None


def test_fail_records_sanitized_error(api):
    from swagger_server.database.models.operations import EnumOperationStatus
    from swagger_server.response_code import operations_utils as ops

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        operation, _, _ = ops.begin_operation(
            operation_type="quotas_update",
            resource_type="quotas",
            resource_uuid="q-1",
        )
        ops.start_operation(operation.id, lock_owner="api:test:1")
        failed = ops.fail_operation(
            operation.id,
            lock_owner="api:test:1",
            error_json={"error": "boom", "session_cookie": "c"},
        )
        assert failed.status == EnumOperationStatus.failed
        assert failed.error_json["session_cookie"] == ops.REDACTED


def test_cancel_is_pending_only(api):
    from swagger_server.database.models.operations import EnumOperationStatus
    from swagger_server.response_code import operations_utils as ops

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        operation, _, _ = ops.begin_operation(
            operation_type="quotas_update",
            resource_type="quotas",
            resource_uuid="q-1",
        )
        cancelled = ops.cancel_operation(operation.id, cancelled_by="usr-admin")
        assert cancelled.status == EnumOperationStatus.cancelled
        assert cancelled.error_json["reason"] == "cancelled by administrator"

        running_op, _, _ = ops.begin_operation(
            operation_type="quotas_update",
            resource_type="quotas",
            resource_uuid="q-2",
        )
        ops.start_operation(running_op.id, lock_owner="api:test:1")
        assert ops.cancel_operation(running_op.id) is None  # running: refused


# ---------------------------------------------------------------------------
# Sweep recovery + retention
# ---------------------------------------------------------------------------


def test_recovery_moves_expired_running_to_needs_reconciliation(api):
    from swagger_server.database.models.operations import EnumOperationStatus
    from swagger_server.response_code import operations_utils as ops

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        operation, _, _ = ops.begin_operation(
            operation_type="quotas_update",
            resource_type="quotas",
            resource_uuid="q-1",
        )
        ops.start_operation(operation.id, lock_owner="api:dead:1", lease_seconds=60)
        fresh, _, _ = ops.begin_operation(
            operation_type="quotas_update",
            resource_type="quotas",
            resource_uuid="q-2",
        )
        ops.start_operation(fresh.id, lock_owner="api:live:2", lease_seconds=3600)

        stats = ops.recover_expired_operations(now=_now() + timedelta(seconds=120))
        assert stats["reconciliation"] == 1

        db.session.expire_all()
        from swagger_server.database.models.operations import FabricOperation

        dead = FabricOperation.query.filter_by(id=operation.id).one()
        assert dead.status == EnumOperationStatus.needs_reconciliation
        assert dead.error_json["lock_owner"] == "api:dead:1"
        assert dead.lock_owner is None
        live = FabricOperation.query.filter_by(id=fresh.id).one()
        assert live.status == EnumOperationStatus.running

        # the late executor's outcome must NOT be recorded after recovery
        assert ops.complete_operation(operation.id, lock_owner="api:dead:1") is None


def test_recovery_fails_pending_past_ttl_and_frees_the_resource(api):
    from swagger_server.database.models.operations import EnumOperationStatus
    from swagger_server.response_code import operations_utils as ops

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        operation, _, _ = ops.begin_operation(
            operation_type="quotas_update",
            resource_type="quotas",
            resource_uuid="q-1",
        )
        stats = ops.recover_expired_operations(
            now=_now() + timedelta(seconds=ops.operations_pending_ttl_seconds() + 60)
        )
        assert stats["expired_pending"] == 1

        db.session.expire_all()
        from swagger_server.database.models.operations import FabricOperation

        row = FabricOperation.query.filter_by(id=operation.id).one()
        assert row.status == EnumOperationStatus.failed
        assert "never started" in row.error_json["reason"]

        # the resource's active-operation guard is released
        _, created, conflict = ops.begin_operation(
            operation_type="quotas_update",
            resource_type="quotas",
            resource_uuid="q-1",
        )
        assert created is True and conflict is False


def test_retention_purges_terminal_but_keeps_needs_reconciliation(api):
    from swagger_server.database.models.operations import (
        EnumOperationStatus,
        FabricOperation,
    )
    from swagger_server.database.retention import purge_expired_operations

    flask_app, db = api
    with flask_app.app_context():
        _clear(db)
        old = _now() - timedelta(days=120)
        for idx, status in enumerate(
            [
                EnumOperationStatus.succeeded,
                EnumOperationStatus.failed,
                EnumOperationStatus.cancelled,
                EnumOperationStatus.needs_reconciliation,
                EnumOperationStatus.pending,
            ]
        ):
            db.session.add(
                FabricOperation(
                    uuid="op-{0}".format(idx),
                    operation_type="quotas_update",
                    resource_type="quotas",
                    resource_uuid="q-{0}".format(idx),
                    status=status,
                    updated_at=old,
                )
            )
        db.session.commit()

        purged = purge_expired_operations(retention_days=90)
        assert purged == 3  # succeeded/failed/cancelled only

        remaining = {o.status for o in FabricOperation.query.all()}
        assert remaining == {
            EnumOperationStatus.needs_reconciliation,
            EnumOperationStatus.pending,
        }
