"""DB-free tests for step 8c-3 retention GC: the purge primitives in
database/retention.py and their leader-gated worker wiring.

These fake the session / app context, so they run in the default
``uv run pytest`` invocation with no DB. The deletes are proven against real
Postgres by test_retention_live.py.
"""

import importlib
import pkgutil
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.blocking import BlockingScheduler
from sqlalchemy.dialects import postgresql

import swagger_server.database.models as _models_pkg
from swagger_server import worker
from swagger_server.database.models.job_queue import EnumJobStatus
from swagger_server.database.retention import (
    DEFAULT_JOB_QUEUE_RETENTION_DAYS,
    DEFAULT_TASK_RUNS_RETENTION_DAYS,
    TERMINAL_JOB_STATUSES,
    _job_queue_delete,
    _task_runs_delete,
    job_queue_retention_days,
    purge_expired_jobs,
    purge_expired_task_runs,
    task_runs_retention_days,
)

# Import the full model graph before compiling ORM statements (production does
# this in __main__.py's Alembic fence).
for _m in pkgutil.iter_modules(_models_pkg.__path__):
    importlib.import_module("swagger_server.database.models.{0}".format(_m.name))

_UTC = timezone.utc


def _compile(stmt):
    return str(stmt.compile(dialect=postgresql.dialect()))


class _Result:
    def __init__(self, rowcount):
        self.rowcount = rowcount


class _FakeSession:
    def __init__(self, rowcount=0):
        self._rowcount = rowcount
        self.executed = []
        self.commits = 0
        self.flushes = 0

    def execute(self, stmt):
        self.executed.append(stmt)
        return _Result(self._rowcount)

    def commit(self):
        self.commits += 1

    def flush(self):
        self.flushes += 1


class _Ctx:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _App:
    def app_context(self):
        return _Ctx()


# ---------------------------------------------------------------------------
# Retention knobs
# ---------------------------------------------------------------------------


def test_retention_days_defaults(monkeypatch):
    monkeypatch.delenv("TASK_RUNS_RETENTION_DAYS", raising=False)
    monkeypatch.delenv("JOB_QUEUE_RETENTION_DAYS", raising=False)
    assert task_runs_retention_days() == DEFAULT_TASK_RUNS_RETENTION_DAYS == 90
    assert job_queue_retention_days() == DEFAULT_JOB_QUEUE_RETENTION_DAYS == 30


def test_retention_days_env_overrides(monkeypatch):
    monkeypatch.setenv("TASK_RUNS_RETENTION_DAYS", "7")
    monkeypatch.setenv("JOB_QUEUE_RETENTION_DAYS", "14")
    assert task_runs_retention_days() == 7
    assert job_queue_retention_days() == 14


def test_purge_disabled_at_zero_days(monkeypatch):
    session = _FakeSession(rowcount=99)
    assert purge_expired_task_runs(retention_days=0, session=session) == 0
    assert purge_expired_jobs(retention_days=0, session=session) == 0
    monkeypatch.setenv("TASK_RUNS_RETENTION_DAYS", "0")
    monkeypatch.setenv("JOB_QUEUE_RETENTION_DAYS", "-1")
    assert purge_expired_task_runs(session=session) == 0
    assert purge_expired_jobs(session=session) == 0
    assert session.executed == []  # disabled -> no statement issued
    assert session.commits == 0


# ---------------------------------------------------------------------------
# Statement shape
# ---------------------------------------------------------------------------


def test_task_runs_delete_ages_on_finished_then_started():
    sql = _compile(_task_runs_delete(datetime(2026, 1, 1, tzinfo=_UTC)))
    assert "DELETE FROM task_runs" in sql
    assert "coalesce(task_runs.finished_at, task_runs.started_at)" in sql


def test_job_queue_delete_targets_terminal_statuses_only():
    sql = _compile(_job_queue_delete(datetime(2026, 1, 1, tzinfo=_UTC)))
    assert "DELETE FROM job_queue" in sql
    assert "job_queue.status IN" in sql
    assert "coalesce(job_queue.finished_at, job_queue.enqueued_at)" in sql
    # Live work must never be collected.
    assert EnumJobStatus.queued not in TERMINAL_JOB_STATUSES
    assert EnumJobStatus.claimed not in TERMINAL_JOB_STATUSES
    assert set(TERMINAL_JOB_STATUSES) == {
        EnumJobStatus.succeeded,
        EnumJobStatus.failed,
        EnumJobStatus.dead_letter,
    }


# ---------------------------------------------------------------------------
# Purge helpers -- session handling and rowcount
# ---------------------------------------------------------------------------


def test_purge_task_runs_executes_and_commits():
    session = _FakeSession(rowcount=3)
    now = datetime(2026, 7, 8, tzinfo=_UTC)
    assert purge_expired_task_runs(now=now, retention_days=10, session=session) == 3
    assert len(session.executed) == 1
    assert session.commits == 1
    sql = _compile(session.executed[0])
    assert "DELETE FROM task_runs" in sql
    # cutoff = now - retention
    assert session.executed[0].compile().params["coalesce_1"] == now - timedelta(
        days=10
    )


def test_purge_jobs_flushes_without_commit():
    session = _FakeSession(rowcount=2)
    purged = purge_expired_jobs(retention_days=30, session=session, commit=False)
    assert purged == 2
    assert session.commits == 0
    assert session.flushes == 1


# ---------------------------------------------------------------------------
# Worker wiring -- leader-gated retention sweep
# ---------------------------------------------------------------------------


def test_add_retention_job_registers_gc(monkeypatch):
    monkeypatch.setenv("WORKER_RETENTION_SWEEP_SECONDS", "3600")
    scheduler = BlockingScheduler(timezone="UTC")
    before = datetime.now(_UTC)
    worker.add_retention_job(scheduler, application=object())

    jobs = scheduler.get_jobs()
    assert len(jobs) == 1
    job = jobs[0]
    assert job.id == worker.RETENTION_SWEEP_JOB_ID
    assert job.trigger.interval.total_seconds() == 3600
    assert job.max_instances == 1
    assert job.coalesce is True
    assert job.misfire_grace_time is None
    # First fire lands shortly after leadership, not one full interval later.
    delay = (job.next_run_time - before).total_seconds()
    assert 0 <= delay <= worker._OVERDUE_START_DELAY_SECONDS + 60


def test_run_retention_sweep_calls_all_purges_in_order(monkeypatch):
    calls = []
    monkeypatch.setattr(
        worker, "purge_expired_task_runs", lambda: calls.append("task_runs") or 1
    )
    monkeypatch.setattr(
        worker, "purge_expired_jobs", lambda: calls.append("job_queue") or 2
    )
    monkeypatch.setattr(
        worker,
        "purge_expired_outbox_rows",
        lambda: calls.append("email_outbox") or 3,
    )
    monkeypatch.setattr(
        worker,
        "purge_expired_domain_events",
        lambda: calls.append("domain_events") or 4,
    )
    monkeypatch.setattr(
        worker,
        "purge_expired_operations",
        lambda: calls.append("fabric_operations") or 5,
    )
    # W5a: heartbeats of replicas that stopped beating. Order-independent of
    # the outbox/events pair below -- no FK ties it to anything -- so it rides
    # last rather than claiming a constraint it does not have.
    monkeypatch.setattr(
        worker,
        "purge_stale_heartbeats",
        lambda: calls.append("worker_heartbeats") or 6,
    )
    worker.run_retention_sweep(_App())
    # outbox rows MUST purge before domain_events: the outbox FK is NOT NULL,
    # so events only become collectable once their last row is gone
    assert calls == [
        "task_runs",
        "job_queue",
        "email_outbox",
        "domain_events",
        "fabric_operations",
        "worker_heartbeats",
    ]
