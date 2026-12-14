"""DB-free tests for W5a: the worker_heartbeats model, its reference migration,
and the liveness snapshot the heartbeat thread writes.

Four concerns, all no-DB:
  * Model shape — the column set and the not-null contract for a table whose
    whole purpose is a moving clock.
  * Migration ↔ model parity — the hand-authored reference migration must match
    the ORM, including the unique index the per-beat upsert conflicts against.
  * WorkerLiveness — the snapshot must report the THREADS, not the process. A
    dead consumer or a leader whose scheduler stopped are the failure modes
    that motivated the table; both must be visible in a beat.
  * Wiring — the heartbeat must run on every replica and be purged by the
    retention sweep, pinned structurally so a refactor cannot silently drop it.

Pure-stdlib + import, so these run in the default ``uv run pytest`` invocation.
"""

import ast
import threading
from pathlib import Path

from swagger_server.database.models.worker_heartbeats import WorkerHeartbeat
from swagger_server.database.worker_heartbeat_ops import (
    DEFAULT_HEARTBEAT_SECONDS,
    DEFAULT_HEARTBEAT_STALE_SECONDS,
    DEFAULT_SCHEDULER_START_GRACE_SECONDS,
    heartbeat_seconds,
    heartbeat_stale_seconds,
    scheduler_start_grace_seconds,
)
from swagger_server import worker as worker_module
from swagger_server.worker import WorkerLiveness

_REPO_ROOT = Path(__file__).resolve().parents[3]
_MIGRATION = (
    _REPO_ROOT
    / "server"
    / "versions"
    / "v1_10_0_to_v2_0_0"
    / "worker_heartbeats_alembic.py"
)
_WORKER = _REPO_ROOT / "server" / "swagger_server" / "worker.py"

_EXPECTED_COLUMNS = {
    "id",
    "consumer_alive",
    "is_leader",
    "leader_since",
    "last_seen",
    "scheduler_alive",
    "started_at",
    "uuid",
    "worker_id",
}


# ---------------------------------------------------------------------------
# Model shape
# ---------------------------------------------------------------------------


def test_tablename():
    assert WorkerHeartbeat.__tablename__ == "worker_heartbeats"


def test_columns():
    assert set(WorkerHeartbeat.__table__.columns.keys()) == _EXPECTED_COLUMNS


def test_every_column_is_not_null():
    # There is no such thing as a heartbeat with an unknown liveness flag: an
    # absent value would have to be interpreted, and every interpretation is a
    # guess about whether work is happening.
    for name in _EXPECTED_COLUMNS - {"leader_since"}:
        assert WorkerHeartbeat.__table__.columns[name].nullable is False, name
    # A standby has not acquired leadership in its current state.
    assert WorkerHeartbeat.__table__.columns["leader_since"].nullable is True


def test_worker_id_is_unique():
    # The per-beat upsert conflicts on this; without it every beat would insert
    # a new row and the table would become a log, not a liveness view.
    assert WorkerHeartbeat.__table__.columns["worker_id"].unique is True


def test_clock_columns_are_server_defaulted():
    # Freshness must be measured on the DB clock. A Python-side default would
    # make a container with a skewed clock able to declare itself fresh.
    for name in ("last_seen", "started_at"):
        default = WorkerHeartbeat.__table__.columns[name].server_default
        assert default is not None, name


def test_no_timestamp_mixin_columns():
    # TimestampMixin's created/modified defaults are evaluated once at import
    # time (frozen per process) -- wrong for a table that is a moving clock.
    assert "created" not in WorkerHeartbeat.__table__.columns
    assert "modified" not in WorkerHeartbeat.__table__.columns


# ---------------------------------------------------------------------------
# Migration ↔ model parity
# ---------------------------------------------------------------------------


def _create_table_call():
    source = _MIGRATION.read_text()
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Call)
            and getattr(node.func, "attr", None) == "create_table"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == "worker_heartbeats"
        ):
            return node
    raise AssertionError("op.create_table('worker_heartbeats') not found in migration")


def _migration_columns(call):
    columns = {}
    for arg in call.args[1:]:
        if not (
            isinstance(arg, ast.Call) and getattr(arg.func, "attr", None) == "Column"
        ):
            continue
        if not (arg.args and isinstance(arg.args[0], ast.Constant)):
            continue
        nullable = None
        for keyword in arg.keywords:
            if keyword.arg == "nullable" and isinstance(keyword.value, ast.Constant):
                nullable = keyword.value.value
        columns[arg.args[0].value] = nullable
    return columns


def _migration_indexes():
    """Return {index_name: (columns, unique)} from the migration's create_index."""
    source = _MIGRATION.read_text()
    indexes = {}
    for node in ast.walk(ast.parse(source)):
        if not (
            isinstance(node, ast.Call)
            and getattr(node.func, "attr", None) == "create_index"
        ):
            continue
        name = node.args[0].value
        columns = [c.value for c in node.args[2].elts]
        unique = False
        for keyword in node.keywords:
            if keyword.arg == "unique" and isinstance(keyword.value, ast.Constant):
                unique = keyword.value.value
        indexes[name] = (columns, unique)
    return indexes


def test_migration_columns_match_model():
    assert set(_migration_columns(_create_table_call())) == _EXPECTED_COLUMNS


def test_migration_nullability_matches_model():
    for column, nullable in _migration_columns(_create_table_call()).items():
        assert WorkerHeartbeat.__table__.columns[column].nullable is nullable, column


def test_migration_creates_the_upsert_conflict_target():
    # A non-unique worker_id index would make on_conflict_do_update fail at
    # runtime on the very first beat -- the migration must ship it unique.
    indexes = _migration_indexes()
    assert indexes["ix_worker_heartbeats_worker_id"] == (["worker_id"], True)


def test_migration_indexes_the_freshness_column():
    indexes = _migration_indexes()
    assert indexes["ix_worker_heartbeats_last_seen"] == (["last_seen"], False)


def test_migration_downgrade_drops_the_table():
    source = _MIGRATION.read_text()
    assert 'op.drop_table("worker_heartbeats")' in source


# ---------------------------------------------------------------------------
# Env knobs
# ---------------------------------------------------------------------------


def test_stale_window_is_three_missed_beats():
    # One slow sweep or a transient DB blip must not flap container health.
    assert DEFAULT_HEARTBEAT_STALE_SECONDS == 3 * DEFAULT_HEARTBEAT_SECONDS


def test_scheduler_start_grace_is_bounded():
    assert 0 < DEFAULT_SCHEDULER_START_GRACE_SECONDS < DEFAULT_HEARTBEAT_STALE_SECONDS


def test_env_overrides(monkeypatch):
    monkeypatch.setenv("WORKER_HEARTBEAT_SECONDS", "7")
    monkeypatch.setenv("WORKER_HEARTBEAT_STALE_SECONDS", "21")
    monkeypatch.setenv("WORKER_SCHEDULER_START_GRACE_SECONDS", "11")
    assert heartbeat_seconds() == 7
    assert heartbeat_stale_seconds() == 21
    assert scheduler_start_grace_seconds() == 11


def test_env_defaults_when_unset(monkeypatch):
    monkeypatch.delenv("WORKER_HEARTBEAT_SECONDS", raising=False)
    monkeypatch.delenv("WORKER_HEARTBEAT_STALE_SECONDS", raising=False)
    monkeypatch.delenv("WORKER_SCHEDULER_START_GRACE_SECONDS", raising=False)
    assert heartbeat_seconds() == DEFAULT_HEARTBEAT_SECONDS
    assert heartbeat_stale_seconds() == DEFAULT_HEARTBEAT_STALE_SECONDS
    assert scheduler_start_grace_seconds() == DEFAULT_SCHEDULER_START_GRACE_SECONDS


# ---------------------------------------------------------------------------
# WorkerLiveness — the snapshot reports threads, not the process
# ---------------------------------------------------------------------------


class _FakeScheduler:
    def __init__(self, running):
        self.running = running


def _live_thread():
    """A thread that is genuinely alive until released."""
    release = threading.Event()
    thread = threading.Thread(target=release.wait, daemon=True)
    thread.start()
    return thread, release


def test_standby_reports_no_leadership_and_no_scheduler():
    consumer, release = _live_thread()
    try:
        liveness = WorkerLiveness(consumer=consumer)
        assert liveness.snapshot() == (False, True, False)
    finally:
        release.set()


def test_leader_reports_a_running_scheduler():
    consumer, release = _live_thread()
    try:
        liveness = WorkerLiveness(consumer=consumer)
        liveness.set_scheduler_running(_FakeScheduler(running=True))
        assert liveness.snapshot() == (True, True, True)
    finally:
        release.set()


def test_lock_holder_reports_leadership_while_scheduler_is_starting():
    consumer, release = _live_thread()
    try:
        liveness = WorkerLiveness(consumer=consumer)
        liveness.set_leader_starting()
        assert liveness.snapshot() == (True, True, False)
    finally:
        release.set()


def test_leader_with_a_stopped_scheduler_is_visible():
    # Holding the advisory lock while nothing is scheduled is the /start-thread
    # failure mode: no standby takes over because leadership looks held.
    consumer, release = _live_thread()
    try:
        liveness = WorkerLiveness(consumer=consumer)
        liveness.set_scheduler_running(_FakeScheduler(running=False))
        assert liveness.snapshot() == (True, True, False)
    finally:
        release.set()


def test_dead_consumer_is_visible():
    # The consumer runs on every replica; if its thread dies, jobs pile up with
    # nothing else complaining.
    consumer, release = _live_thread()
    release.set()
    consumer.join(timeout=5)
    liveness = WorkerLiveness(consumer=consumer)
    assert liveness.snapshot() == (False, False, False)


def test_missing_consumer_is_not_alive():
    assert WorkerLiveness().snapshot() == (False, False, False)


def test_clear_leader_restores_standby_state():
    consumer, release = _live_thread()
    try:
        liveness = WorkerLiveness(consumer=consumer)
        liveness.set_scheduler_running(_FakeScheduler(running=True))
        liveness.clear_leader()
        assert liveness.snapshot() == (False, True, False)
    finally:
        release.set()


# ---------------------------------------------------------------------------
# run_heartbeat loop
# ---------------------------------------------------------------------------


class _NullContext:
    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class _FakeApp:
    def app_context(self):
        return _NullContext()


class _StopAfter:
    """A shutdown flag that flips once ``wait`` has been called ``n`` times."""

    def __init__(self, n):
        self._n = n
        self.waits = []

    def is_set(self):
        return self._n <= 0

    def wait(self, timeout):
        self.waits.append(timeout)
        self._n -= 1
        return False


def test_heartbeat_writes_the_current_snapshot(monkeypatch):
    written = []
    monkeypatch.setattr(
        worker_module,
        "record_heartbeat",
        lambda worker_id, **kwargs: written.append((worker_id, kwargs)),
    )
    consumer, release = _live_thread()
    try:
        liveness = WorkerLiveness(consumer=consumer)
        liveness.set_scheduler_running(_FakeScheduler(running=True))
        worker_module.run_heartbeat(
            _FakeApp(), liveness, _StopAfter(2), "host-a:1", poll=0
        )
    finally:
        release.set()

    assert [w[0] for w in written] == ["host-a:1", "host-a:1"]
    assert written[0][1] == {
        "is_leader": True,
        "consumer_alive": True,
        "scheduler_alive": True,
        "reset_started_at": True,
    }
    assert written[1][1]["reset_started_at"] is False


def test_heartbeat_survives_a_failing_write(monkeypatch):
    # The failure to report must not become the failure it was meant to
    # report: a DB blip that killed this thread would leave the container
    # looking dead forever after, with no beat to say otherwise.
    calls = []

    def _boom(worker_id, **kwargs):
        calls.append(worker_id)
        raise RuntimeError("database gone")

    monkeypatch.setattr(worker_module, "record_heartbeat", _boom)
    worker_module.run_heartbeat(
        _FakeApp(), WorkerLiveness(), _StopAfter(3), "host-a:1", poll=0
    )
    assert len(calls) == 3
    assert all(call == "host-a:1" for call in calls)


def test_first_successful_beat_resets_process_identity(monkeypatch):
    resets = []

    def _write(_worker_id, **kwargs):
        resets.append(kwargs["reset_started_at"])
        if len(resets) == 1:
            raise RuntimeError("first write failed")

    monkeypatch.setattr(worker_module, "record_heartbeat", _write)
    worker_module.run_heartbeat(
        _FakeApp(), WorkerLiveness(), _StopAfter(3), "host-a:1", poll=0
    )
    assert resets == [True, True, False]


def test_heartbeat_stops_when_shutdown_is_already_set(monkeypatch):
    written = []
    monkeypatch.setattr(
        worker_module,
        "record_heartbeat",
        lambda worker_id, **kwargs: written.append(worker_id),
    )
    worker_module.run_heartbeat(
        _FakeApp(), WorkerLiveness(), _StopAfter(0), "host-a:1", poll=0
    )
    assert written == []


# ---------------------------------------------------------------------------
# Worker wiring (structural)
# ---------------------------------------------------------------------------


def _worker_tree():
    return ast.parse(_WORKER.read_text())


def _function(name):
    for node in _worker_tree().body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError("function {0} not found in worker.py".format(name))


def _calls_in(node):
    return {
        getattr(call.func, "id", getattr(call.func, "attr", None))
        for call in ast.walk(node)
        if isinstance(call, ast.Call)
    }


def test_main_starts_the_heartbeat_on_every_replica():
    # Not leader-gated: a standby that stopped beating will never take over,
    # which is worth seeing before the leader dies rather than after.
    source = ast.get_source_segment(_WORKER.read_text(), _function("main"))
    assert "run_heartbeat" in source
    assert "heartbeat.start()" in source


def test_main_removes_its_row_on_clean_exit():
    assert "delete_heartbeat" in _calls_in(_function("main"))


def test_retention_sweep_purges_stale_heartbeats():
    assert "purge_stale_heartbeats" in _calls_in(_function("run_retention_sweep"))


def test_scheduler_liveness_is_reported_from_the_scheduler_started_event():
    # Lock ownership and scheduler liveness are separate facts. The latter must
    # come from APScheduler after it has actually entered RUNNING state.
    source = ast.get_source_segment(
        _WORKER.read_text(), _function("run_scheduler_as_leader")
    )
    assert "EVENT_SCHEDULER_STARTED" in source
    assert "add_listener" in source


def test_main_reports_lock_ownership_before_scheduler_construction():
    source = ast.get_source_segment(_WORKER.read_text(), _function("main"))
    assert source.index("liveness.set_leader_starting()") < source.index(
        "run_scheduler_as_leader("
    )
