"""DB-free tests for the step 8c-2 run-now contract (response_code/run_now.py):
the executor registry, the job_queue dispatch handler, and its wiring into the
worker's handler registry. The full enqueue -> claim -> dispatch -> TaskRun
cycle is covered against real Postgres by test_run_now_live.py.
"""

from types import SimpleNamespace

import pytest

from swagger_server import worker
from swagger_server.response_code import run_now
from swagger_server.response_code.task_monitor import SKE_SINGLETON_KEY, run_ske_task


# ---------------------------------------------------------------------------
# Registry wiring
# ---------------------------------------------------------------------------


def test_ske_executor_registered():
    assert run_now.TASK_EXECUTORS[SKE_SINGLETON_KEY] is run_ske_task


def test_worker_registers_run_now_handler_at_import():
    assert worker.JOB_HANDLERS[run_now.RUN_NOW_JOB_TYPE] is run_now.run_now_handler


# ---------------------------------------------------------------------------
# run_now_handler -- dispatch by payload singleton_key
# ---------------------------------------------------------------------------


def test_run_now_handler_dispatches_registered_executor(monkeypatch):
    calls = []
    monkeypatch.setitem(
        run_now.TASK_EXECUTORS,
        "fake_task",
        lambda application: calls.append(application),
    )
    app = object()
    job = SimpleNamespace(payload_json={"singleton_key": "fake_task"})
    run_now.run_now_handler(app, job)
    assert calls == [app]


def test_run_now_handler_raises_for_unknown_singleton_key():
    job = SimpleNamespace(payload_json={"singleton_key": "not-registered"})
    with pytest.raises(ValueError, match="not-registered"):
        run_now.run_now_handler(object(), job)


def test_run_now_handler_raises_for_missing_payload():
    # A job enqueued without a payload must fail loudly (fail_job records it),
    # not dispatch to an arbitrary executor.
    job = SimpleNamespace(payload_json=None)
    with pytest.raises(ValueError):
        run_now.run_now_handler(object(), job)


def test_run_now_handler_propagates_executor_failure(monkeypatch):
    # The consumer relies on the handler raising so fail_job can apply
    # retry/backoff/dead-letter -- run_now_handler must not swallow it.
    def _boom(application):
        raise RuntimeError("executor exploded")

    monkeypatch.setitem(run_now.TASK_EXECUTORS, "fake_task", _boom)
    job = SimpleNamespace(payload_json={"singleton_key": "fake_task"})
    with pytest.raises(RuntimeError, match="executor exploded"):
        run_now.run_now_handler(object(), job)
