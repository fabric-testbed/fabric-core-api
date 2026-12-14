"""DB-free tests for step 9b: the worker-owned SSH-key maintenance task
(deactivate expired keys, then garbage-collect long-deactivated ones) that
replaced the inline cleanup inside the bastion's ``GET /bastionkeys``.

The sshkeys CONTROLLER module cannot be imported without full deployment env
(its import chain pulls in people_utils -> comanage_utils, which instantiates
the COmanage client), so the pure-read pin on the GET handler is an AST check,
mirroring test_metrics_worker_task.py. The executor itself lives on a lean
import path (sshkeys_utils/task_monitor) and is imported directly. The
end-to-end maintenance run is proven against real Postgres by
test_sshkey_maintenance_live.py.
"""

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from swagger_server.database.advisory_lock import advisory_key
from swagger_server.response_code import run_now, task_monitor
from swagger_server.response_code.sshkeys_utils import garbage_collect_expired_keys

_CONTROLLER = (
    Path(__file__).resolve().parents[1] / "response_code" / "sshkeys_controller.py"
)


# ---------------------------------------------------------------------------
# Executor registries + lock key
# ---------------------------------------------------------------------------


def test_skm_registered_for_run_now_and_periodic_scheduling():
    assert run_now.TASK_EXECUTORS[task_monitor.SKM_SINGLETON_KEY] is (
        task_monitor.run_skm_task
    )
    assert task_monitor.PERIODIC_TASK_EXECUTORS[task_monitor.SKM_SINGLETON_KEY] is (
        task_monitor.run_skm_task
    )


def test_skm_lock_key_derivation_is_pinned():
    # Regression pin (same idea as worker_leader_key): every path serializing
    # SSH-key maintenance must derive this exact bigint or mutual exclusion
    # silently evaporates across the psycopg2 -> asyncpg transition.
    assert task_monitor.SKM_MAINTENANCE_LOCK_KEY == advisory_key(
        "fabric-core-api/ssh-key-maintenance", "deactivate-gc"
    )
    assert task_monitor.SKM_MAINTENANCE_LOCK_KEY == 5930308731788145240


def test_run_skm_task_dispatches_recorded_maintenance(monkeypatch):
    calls = []
    monkeypatch.setattr(
        task_monitor,
        "_run_recorded_task",
        lambda app, singleton_key, task_fn, task_label: calls.append(
            (app, singleton_key, task_fn, task_label)
        ),
    )
    sentinel_app = object()
    task_monitor.run_skm_task(sentinel_app)
    assert calls == [
        (
            sentinel_app,
            task_monitor.SKM_SINGLETON_KEY,
            task_monitor._ssh_key_maintenance,
            "SKM",
        )
    ]


# ---------------------------------------------------------------------------
# _ssh_key_maintenance: lock lifecycle + step ordering
# ---------------------------------------------------------------------------


class _FakeConnection:
    def __init__(self, events):
        self._events = events
        self.closed = False

    def execution_options(self, **kwargs):
        assert kwargs == {"isolation_level": "AUTOCOMMIT"}
        return self

    def execute(self, statement, params):
        self._events.append((str(statement), params))

    def close(self):
        self.closed = True
        self._events.append("close")


def _wire_maintenance(monkeypatch, events, gc=None):
    connection = _FakeConnection(events)
    monkeypatch.setattr(
        task_monitor,
        "db",
        SimpleNamespace(engine=SimpleNamespace(connect=lambda: connection)),
    )
    monkeypatch.setattr(
        task_monitor, "deactivate_expired_keys", lambda: events.append("deactivate")
    )
    monkeypatch.setattr(
        task_monitor,
        "garbage_collect_expired_keys",
        gc or (lambda: events.append("gc")),
    )
    return connection


def test_maintenance_locks_then_deactivates_then_gcs_then_unlocks(monkeypatch):
    events = []
    connection = _wire_maintenance(monkeypatch, events)

    task_monitor._ssh_key_maintenance()

    key = {"key": task_monitor.SKM_MAINTENANCE_LOCK_KEY}
    assert events == [
        ("SELECT pg_advisory_lock(:key)", key),
        "deactivate",
        "gc",
        ("SELECT pg_advisory_unlock(:key)", key),
        "close",
    ]
    assert connection.closed


def test_maintenance_failure_still_unlocks_and_propagates(monkeypatch):
    # An unset SSH_GARBAGE_COLLECT_AFTER_DAYS (or any GC error) must surface as
    # a failed TaskRun via _run_recorded_task -- so the exception PROPAGATES --
    # while the advisory lock and its dedicated connection are still released,
    # and the security-relevant deactivation half has already run.
    events = []

    def _boom():
        raise TypeError("SSH_GARBAGE_COLLECT_AFTER_DAYS unset")

    connection = _wire_maintenance(monkeypatch, events, gc=_boom)

    with pytest.raises(TypeError, match="SSH_GARBAGE_COLLECT_AFTER_DAYS"):
        task_monitor._ssh_key_maintenance()

    key = {"key": task_monitor.SKM_MAINTENANCE_LOCK_KEY}
    assert events == [
        ("SELECT pg_advisory_lock(:key)", key),
        "deactivate",
        ("SELECT pg_advisory_unlock(:key)", key),
        "close",
    ]
    assert connection.closed


def test_gc_env_read_raises_when_unset(monkeypatch):
    # The legacy env read is unguarded by design: float(None) raises BEFORE any
    # query runs, so a mis-deployed worker records a failed TaskRun instead of
    # silently skipping garbage collection forever.
    monkeypatch.delenv("SSH_GARBAGE_COLLECT_AFTER_DAYS", raising=False)
    with pytest.raises(TypeError):
        garbage_collect_expired_keys()


# ---------------------------------------------------------------------------
# Pure-read pin on the bastionkeys GET handler (AST: module is not importable
# without full deployment env)
# ---------------------------------------------------------------------------


def _module_tree():
    return ast.parse(_CONTROLLER.read_text())


def test_bastionkeys_get_no_longer_runs_maintenance():
    tree = _module_tree()
    handler = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "bastionkeys_get"
    )
    names = {n.id for n in ast.walk(handler) if isinstance(n, ast.Name)}
    # the inline cleanup must not come back: it made every bastion poll a
    # side-effecting GET and left cleanup cadence unbounded between polls
    assert "deactivate_expired_keys" not in names
    assert "garbage_collect_expired_keys" not in names


def test_controller_no_longer_imports_maintenance_functions():
    imported = {
        alias.name
        for node in ast.walk(_module_tree())
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }
    assert "deactivate_expired_keys" not in imported
    assert "garbage_collect_expired_keys" not in imported
