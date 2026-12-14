"""Tests for step 7/8a: retire ``GET /start`` and run SKE in the worker.

Three concerns:

  * Structural / governance — the bare ``@app.route("/start")`` (and the
    commented ``/stop``) are gone, and NO ungated bare Flask route survives in
    ``__main__.py``. ``/start`` slipped past the steps 1-3 auth-governance spine
    precisely because it was a direct Flask route, invisible to the
    Connexion-operation inventory; this keeps that blind spot closed.
  * Worker wiring — shutdown signaling, engine access, and the leader/consumer
    main() path. Pure: no DB, no running app. (The step-7/8a SKE-specific
    schedule builder and tracker anchoring retired in step 10b, when SKE's
    dedupe-keyed outbox events made it idempotent and it joined the generic
    task_definitions scheduling loop.)
  * Deployment wiring — the ``run_worker`` entrypoint branch and the
    leader-elected ``worker`` compose service exist.

All pure-stdlib + filesystem reads, so these run in the default ``uv run
pytest`` invocation alongside the other drift tests.
"""

import ast
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

from swagger_server import worker

_REPO_ROOT = Path(__file__).resolve().parents[3]
_MAIN_PY = _REPO_ROOT / "server" / "swagger_server" / "__main__.py"
_ENTRYPOINT = _REPO_ROOT / "docker-entrypoint.sh"
_COMPOSE_TEMPLATE = _REPO_ROOT / "docker-compose.yml.template"

# Bare (non-Connexion) Flask routes deliberately allowed in __main__.py.
# Intentionally empty: every client-facing operation must be a Connexion
# operation carrying an auth policy. Adding an entry here is a reviewed decision.
_ALLOWED_BARE_ROUTES: set = set()


def _bare_route_paths(source: str):
    """Return the path strings of every @app.route()/add_url_rule() in source."""
    tree = ast.parse(source)
    paths = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in ("route", "add_url_rule"):
            if node.args and isinstance(node.args[0], ast.Constant):
                paths.append(node.args[0].value)
    return paths


# ---------------------------------------------------------------------------
# Structural / governance — /start is gone and no bare route regresses in
# ---------------------------------------------------------------------------


def test_start_and_stop_routes_removed():
    paths = _bare_route_paths(_MAIN_PY.read_text())
    assert "/start" not in paths
    assert "/stop" not in paths


def test_no_ungated_bare_flask_routes():
    paths = set(_bare_route_paths(_MAIN_PY.read_text()))
    unexpected = paths - _ALLOWED_BARE_ROUTES
    assert not unexpected, (
        "bare Flask @app.route(s) in __main__.py bypass the Connexion auth "
        "spine: {0}".format(sorted(unexpected))
    )


def test_start_thread_machinery_text_gone():
    text = _MAIN_PY.read_text()
    for token in ("start_task_monitor", "ske_task_monitor", "thread_event"):
        assert token not in text, "leftover /start machinery: {0}".format(token)


# ---------------------------------------------------------------------------
# Worker wiring — shutdown, engine access, leader main() path
# ---------------------------------------------------------------------------


def test_shutdown_signal_stops_running_scheduler():
    shutdown = worker._ShutdownSignal()

    class _Scheduler:
        running = True

        def __init__(self):
            self.shutdown_wait_args = []

        def shutdown(self, wait):
            self.shutdown_wait_args.append(wait)

    scheduler = _Scheduler()
    shutdown.on_shutdown = scheduler

    shutdown.trigger(worker.signal.SIGTERM)

    assert shutdown.is_set() is True
    assert scheduler.shutdown_wait_args == [False]


def test_engine_for_reads_db_engine_inside_app_context(monkeypatch):
    engine = object()
    entered = []

    class _Context:
        def __enter__(self):
            entered.append(True)

        def __exit__(self, *_args):
            return False

    class _App:
        def app_context(self):
            return _Context()

    monkeypatch.setattr(worker, "db", SimpleNamespace(engine=engine))

    assert worker._engine_for(_App()) is engine
    assert entered == [True]


class _NullContext:
    """Stand-in for app.app_context() in DB-free worker wiring tests."""

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class _FakeApp:
    """A fake Flask app whose app_context() does nothing."""

    def app_context(self):
        return _NullContext()


def test_main_acquires_leadership_runs_scheduler_and_releases(monkeypatch):
    fake_main = ModuleType("swagger_server.__main__")
    fake_main.app = _FakeApp()
    monkeypatch.setitem(sys.modules, "swagger_server.__main__", fake_main)

    registered_signals = []
    monkeypatch.setattr(
        worker.signal,
        "signal",
        lambda signum, handler: registered_signals.append((signum, handler)),
    )
    monkeypatch.setattr(worker, "_engine_for", lambda application: "engine")
    monkeypatch.setattr(worker, "worker_leader_key", lambda: 123)
    monkeypatch.setattr(worker, "standby_poll_seconds", lambda: 0)

    state = {"ran": False}

    class _Lock:
        key = 123

        def __init__(self, engine, key):
            self.engine = engine
            self.key = key
            self.acquire_calls = 0
            self.release_calls = 0

        def try_acquire(self):
            self.acquire_calls += 1
            return True

        def release(self):
            self.release_calls += 1

    locks = []

    def _lock_factory(engine, key):
        lock = _Lock(engine, key)
        locks.append(lock)
        return lock

    def _run_scheduler_as_leader(application, leader_lock, shutdown, liveness=None):
        assert application is fake_main.app
        assert leader_lock is locks[0]
        assert shutdown.is_set() is False
        # W5a: leadership must be reportable, or a beat written while leading
        # cannot distinguish a leader from a standby.
        assert liveness is not None
        # main() reports advisory-lock ownership before scheduler construction;
        # a pre-start stall must not masquerade as a healthy standby.
        assert liveness.snapshot()[0] is True
        state["ran"] = True

    consumer_runs = []
    heartbeat_runs = []
    deleted = []

    monkeypatch.setattr(worker, "AdvisoryLeaderLock", _lock_factory)
    monkeypatch.setattr(worker, "run_scheduler_as_leader", _run_scheduler_as_leader)
    # The consumer runs in a background thread on every replica; stub it so the
    # test does not exercise the real DB-touching loop, and assert main() wired
    # it to the app.
    monkeypatch.setattr(
        worker,
        "run_job_consumer",
        lambda application, shutdown: consumer_runs.append((application, shutdown)),
    )
    # Same for the W5a heartbeat: a background thread on every replica.
    monkeypatch.setattr(
        worker,
        "run_heartbeat",
        lambda application, liveness, shutdown, worker_id: heartbeat_runs.append(
            (application, liveness, worker_id)
        ),
    )
    monkeypatch.setattr(
        worker, "delete_heartbeat", lambda worker_id: deleted.append(worker_id)
    )

    worker.main()

    assert [signum for signum, _handler in registered_signals] == [
        worker.signal.SIGTERM,
        worker.signal.SIGINT,
    ]
    assert state["ran"] is True
    assert locks[0].engine == "engine"
    assert locks[0].key == 123
    assert locks[0].acquire_calls == 1
    assert locks[0].release_calls == 1
    # main() started the job_queue consumer against the same app.
    assert len(consumer_runs) == 1
    assert consumer_runs[0][0] is fake_main.app
    # W5a: the heartbeat runs on EVERY replica, against the same app, and is
    # handed the same liveness object the scheduler reports leadership to --
    # two liveness objects would let a leader beat as a standby forever.
    assert len(heartbeat_runs) == 1
    heartbeat_app, heartbeat_liveness, heartbeat_worker_id = heartbeat_runs[0]
    assert heartbeat_app is fake_main.app
    assert isinstance(heartbeat_liveness, worker.WorkerLiveness)
    assert heartbeat_worker_id == worker._worker_identity()
    # A clean exit leaves no phantom replica behind.
    assert deleted == [heartbeat_worker_id]


# ---------------------------------------------------------------------------
# Deployment wiring — entrypoint command + leader-elected compose service
# ---------------------------------------------------------------------------


def test_entrypoint_has_run_worker_branch():
    text = _ENTRYPOINT.read_text()
    assert "run_worker" in text
    assert "python -m swagger_server.worker" in text


def test_compose_template_defines_worker_service():
    text = _COMPOSE_TEMPLATE.read_text()
    assert "run_worker" in text
    # Step 8 (8a) replaced the old one-worker invariant with advisory-lock leader
    # election: scaling is now safe, and the leadership safety net must be
    # documented next to the service so the double-fire hazard stays visible.
    lowered = text.lower()
    assert "leader" in lowered
    assert "advisory" in lowered
