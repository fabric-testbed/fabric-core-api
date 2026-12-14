"""DB-free tests for step 8c-1 worker wiring: the job_queue consumer, its
dispatch/finalize logic, and the leader-gated stale-lease sweep.

These fake the app context and monkeypatch the job_queue_ops primitives, so they
run in the default ``uv run pytest`` invocation with no DB. The primitives
themselves are covered against real Postgres by test_job_queue_models_live.py.
"""

from datetime import datetime, timezone
from types import SimpleNamespace

from apscheduler.schedulers.blocking import BlockingScheduler

from swagger_server import worker
from swagger_server.response_code import run_now


class _Ctx:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _App:
    def app_context(self):
        return _Ctx()


# ---------------------------------------------------------------------------
# Handler registry
# ---------------------------------------------------------------------------


def test_register_job_handler_populates_registry(monkeypatch):
    monkeypatch.setattr(worker, "JOB_HANDLERS", {})

    def _handler(application, job):
        return None

    worker.register_job_handler("refresh", _handler)
    assert worker.JOB_HANDLERS == {"refresh": _handler}


def test_run_now_handler_registered_by_default():
    # 8c-2 registers the /admin/tasks run-now dispatcher at import time; 11c
    # adds the quotas operation executor; 12b adds the project-create saga;
    # 12d the project mutations; 13c the login-path person refresh.
    from swagger_server.response_code import (
        person_refresh,
        project_create_saga,
        project_mutations,
        quotas_operations,
    )

    assert worker.JOB_HANDLERS == {
        run_now.RUN_NOW_JOB_TYPE: run_now.run_now_handler,
        quotas_operations.QUOTAS_JOB_TYPE: quotas_operations.quotas_job_handler,
        project_create_saga.PROJECT_CREATE_JOB_TYPE: project_create_saga.project_create_job_handler,
        project_mutations.PROJECT_MUTATION_JOB_TYPE: project_mutations.project_mutation_job_handler,
        person_refresh.PERSON_REFRESH_JOB_TYPE: person_refresh.person_refresh_job_handler,
    }


# ---------------------------------------------------------------------------
# process_one_job -- claim, dispatch, finalize
# ---------------------------------------------------------------------------


def test_process_one_job_returns_false_when_queue_empty(monkeypatch):
    monkeypatch.setattr(worker, "claim_job", lambda worker_id: None)
    assert worker.process_one_job(_App(), "host:1") is False


def test_process_one_job_dispatches_and_succeeds(monkeypatch):
    job = SimpleNamespace(id=7, job_type="refresh")
    handler_calls = []
    succeeded = []
    failed = []
    monkeypatch.setattr(worker, "claim_job", lambda worker_id: job)
    monkeypatch.setattr(
        worker,
        "JOB_HANDLERS",
        {"refresh": lambda application, j: handler_calls.append((application, j))},
    )
    monkeypatch.setattr(
        worker,
        "succeed_job",
        lambda job_id, worker_id=None: succeeded.append((job_id, worker_id)),
    )
    monkeypatch.setattr(worker, "fail_job", lambda *a, **k: failed.append((a, k)))

    app = _App()
    assert worker.process_one_job(app, "host:1") is True
    assert handler_calls == [(app, job)]
    assert succeeded == [(7, "host:1")]
    assert failed == []


def test_process_one_job_fails_when_handler_raises(monkeypatch):
    job = SimpleNamespace(id=8, job_type="refresh")
    rolled = []
    failed = []
    succeeded = []

    def _boom(application, j):
        raise RuntimeError("handler exploded")

    monkeypatch.setattr(worker, "claim_job", lambda worker_id: job)
    monkeypatch.setattr(worker, "JOB_HANDLERS", {"refresh": _boom})
    monkeypatch.setattr(
        worker,
        "db",
        SimpleNamespace(session=SimpleNamespace(rollback=lambda: rolled.append(True))),
    )
    monkeypatch.setattr(
        worker,
        "fail_job",
        lambda job_id, error_json=None, worker_id=None: failed.append(
            (job_id, error_json, worker_id)
        ),
    )
    monkeypatch.setattr(worker, "succeed_job", lambda *a, **k: succeeded.append((a, k)))

    assert worker.process_one_job(_App(), "host:1") is True
    assert rolled == [True]  # the handler's failed txn is rolled back first
    assert succeeded == []
    assert len(failed) == 1
    job_id, error_json, worker_id = failed[0]
    assert job_id == 8
    assert "handler exploded" in error_json["error"]
    assert worker_id == "host:1"


def test_process_one_job_fails_when_no_handler(monkeypatch):
    job = SimpleNamespace(id=9, job_type="unknown")
    failed = []
    succeeded = []
    monkeypatch.setattr(worker, "claim_job", lambda worker_id: job)
    monkeypatch.setattr(worker, "JOB_HANDLERS", {})
    monkeypatch.setattr(
        worker,
        "fail_job",
        lambda job_id, error_json=None, worker_id=None: failed.append(
            (job_id, error_json, worker_id)
        ),
    )
    monkeypatch.setattr(worker, "succeed_job", lambda *a, **k: succeeded.append((a, k)))

    assert worker.process_one_job(_App(), "host:2") is True
    assert succeeded == []
    assert len(failed) == 1
    job_id, error_json, _worker_id = failed[0]
    assert job_id == 9
    assert "no handler" in error_json["error"]
    assert "unknown" in error_json["error"]


# ---------------------------------------------------------------------------
# run_job_consumer -- loop until shutdown, survive per-iteration errors
# ---------------------------------------------------------------------------


def test_run_job_consumer_stops_on_shutdown(monkeypatch):
    shutdown = worker._ShutdownSignal()
    calls = []

    def _fake_process(application, worker_id):
        calls.append(worker_id)
        if len(calls) >= 3:
            shutdown.set()
        return True

    monkeypatch.setattr(worker, "process_one_job", _fake_process)
    worker.run_job_consumer(_App(), shutdown, poll=0)
    assert len(calls) == 3


def test_run_job_consumer_survives_iteration_error(monkeypatch):
    shutdown = worker._ShutdownSignal()
    calls = []

    def _fake_process(application, worker_id):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("claim blew up")
        shutdown.set()
        return False

    monkeypatch.setattr(worker, "process_one_job", _fake_process)
    worker.run_job_consumer(_App(), shutdown, poll=0)
    # Survived the first error and ran a second iteration before shutdown.
    assert len(calls) == 2


# ---------------------------------------------------------------------------
# Stale-lease sweep (leader-gated)
# ---------------------------------------------------------------------------


def test_run_stale_lease_sweep_calls_recover(monkeypatch):
    calls = []

    def _recover():
        calls.append(True)
        return [object(), object()]

    monkeypatch.setattr(worker, "recover_stale_leases", _recover)
    monkeypatch.setattr(
        worker,
        "recover_expired_operations",
        lambda: calls.append("operations")
        or {"reconciliation": 0, "expired_pending": 0},
    )
    worker.run_stale_lease_sweep(_App())
    assert calls == [True, "operations"]


def test_add_stale_lease_job_registers_sweep(monkeypatch):
    monkeypatch.setenv("WORKER_STALE_LEASE_SWEEP_SECONDS", "120")
    scheduler = BlockingScheduler(timezone="UTC")
    worker.add_stale_lease_job(scheduler, application=object())

    jobs = scheduler.get_jobs()
    assert len(jobs) == 1
    job = jobs[0]
    assert job.id == worker.STALE_LEASE_JOB_ID
    assert job.trigger.interval.total_seconds() == 120
    assert job.max_instances == 1
    assert job.coalesce is True
    assert job.misfire_grace_time is None


# ---------------------------------------------------------------------------
# run_scheduler_as_leader -- one generic scheduler; maintenance always added
# ---------------------------------------------------------------------------


def test_run_scheduler_as_leader_schedules_maintenance_and_periodic_jobs(
    monkeypatch,
):
    # Step 10b: no SKE special case remains -- the leader builds one plain
    # scheduler and adds the stale-lease sweep, the retention GC, and the
    # generic task_definitions jobs (which now include SKE).
    added = []
    retention_added = []
    periodic_added = []
    gauge_added = []
    fake_sched = SimpleNamespace()
    monkeypatch.setattr(worker, "BlockingScheduler", lambda timezone=None: fake_sched)
    monkeypatch.setattr(
        worker,
        "add_stale_lease_job",
        lambda scheduler, application: added.append(scheduler),
    )
    monkeypatch.setattr(
        worker,
        "add_retention_job",
        lambda scheduler, application: retention_added.append(scheduler),
    )
    monkeypatch.setattr(
        worker,
        "add_periodic_definition_jobs",
        lambda scheduler, application: periodic_added.append(scheduler),
    )
    # W5b: the health gauge is leader-gated maintenance like its siblings.
    monkeypatch.setattr(
        worker,
        "add_health_gauge_job",
        lambda scheduler, application: gauge_added.append(scheduler),
    )

    shutdown = worker._ShutdownSignal()
    shutdown.set()  # pre-set so the blocking scheduler.start() is skipped
    worker.run_scheduler_as_leader(_App(), leader_lock=object(), shutdown=shutdown)

    assert added == [fake_sched]
    assert retention_added == [fake_sched]
    assert periodic_added == [fake_sched]
    assert gauge_added == [fake_sched]
