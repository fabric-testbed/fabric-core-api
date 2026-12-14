"""DB-free tests for step 8c-1 job_queue primitives."""

import importlib
import pkgutil
from datetime import datetime, timedelta, timezone

from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError

import swagger_server.database.models as _models_pkg
from swagger_server.database.advisory_lock import advisory_key
from swagger_server.database.job_queue_ops import (
    JOB_QUEUE_SINGLETON_NAMESPACE,
    _claim_job_select,
    _claimed_job_select,
    _stale_leases_select,
    claim_job,
    enqueue_job,
    fail_job,
    recover_stale_leases,
    singleton_advisory_key,
    succeed_job,
)
from swagger_server.database.models.job_queue import EnumJobStatus, JobQueue

# Import the full model graph before constructing ORM instances. Production does
# this in __main__.py's Alembic fence; DB-free tests otherwise can trip existing
# string-based relationships if another test imported only part of the graph.
for _m in pkgutil.iter_modules(_models_pkg.__path__):
    importlib.import_module("swagger_server.database.models.{0}".format(_m.name))


def _compile(stmt):
    return str(stmt.compile(dialect=postgresql.dialect()))


class _ScalarRows:
    def __init__(self, rows):
        self._rows = list(rows)

    def first(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return list(self._rows)


class _ExecuteResult:
    def __init__(self, rows=()):
        self._rows = rows

    def scalars(self):
        return _ScalarRows(self._rows)


class _FakeSession:
    def __init__(self, execute_results=(), get_result=None):
        self._execute_results = list(execute_results)
        self._get_result = get_result
        self.executed = []
        self.added = []
        self.commits = 0
        self.flushes = 0
        self.rollbacks = 0
        self.get_calls = []

    def execute(self, clause, params=None):
        self.executed.append((clause, params))
        if self._execute_results:
            return self._execute_results.pop(0)
        return _ExecuteResult()

    def add(self, job):
        self.added.append(job)

    def commit(self):
        self.commits += 1

    def flush(self):
        self.flushes += 1

    def rollback(self):
        self.rollbacks += 1

    def get(self, model, ident):
        self.get_calls.append((model, ident))
        return self._get_result


class _IntegrityOnFirstCommitSession(_FakeSession):
    def __init__(self, execute_results=()):
        super().__init__(execute_results=execute_results)
        self.commit_attempts = 0

    def commit(self):
        self.commit_attempts += 1
        if self.commit_attempts == 1:
            raise IntegrityError("INSERT job_queue", {}, Exception("duplicate"))
        super().commit()


def _job(**kwargs):
    defaults = {
        "id": 1,
        "uuid": "job-uuid",
        "job_type": "refresh",
        "resource_key": "person-1",
        "status": EnumJobStatus.queued,
        "attempts": 0,
        "max_attempts": 5,
        "priority": 0,
        "locked_by": None,
        "locked_until": None,
    }
    defaults.update(kwargs)
    return JobQueue(**defaults)


def test_singleton_advisory_key_uses_shared_helper_and_namespace():
    assert singleton_advisory_key("type-a", "resource-b") == advisory_key(
        JOB_QUEUE_SINGLETON_NAMESPACE,
        "type-a\x1fresource-b",
    )


def test_enqueue_non_singleton_adds_job_without_advisory_or_dedupe():
    session = _FakeSession()

    job, created = enqueue_job(
        "refresh",
        payload_json={"uuid": "person-1"},
        resource_key=None,
        priority=7,
        max_attempts=3,
        session=session,
    )

    assert created is True
    assert job is session.added[0]
    assert job.status is EnumJobStatus.queued
    assert job.job_type == "refresh"
    assert job.payload_json == {"uuid": "person-1"}
    assert job.priority == 7
    assert job.resource_key is None
    assert job.max_attempts == 3
    assert job.uuid
    assert session.executed == []
    assert session.commits == 1


def test_enqueue_singleton_locks_and_returns_existing_active_job():
    existing = _job(id=8, status=EnumJobStatus.claimed)
    session = _FakeSession(execute_results=[_ExecuteResult(), _ExecuteResult([existing])])

    job, created = enqueue_job(
        "refresh",
        resource_key="person-1",
        session=session,
    )

    assert (job, created) == (existing, False)
    assert session.added == []
    assert session.commits == 1
    lock_sql, lock_params = session.executed[0]
    assert "pg_advisory_xact_lock" in str(lock_sql)
    assert lock_params == {
        "key": singleton_advisory_key("refresh", "person-1"),
    }
    dedupe_sql = _compile(session.executed[1][0])
    assert "job_queue.job_type" in dedupe_sql
    assert "job_queue.resource_key" in dedupe_sql
    assert "job_queue.status IN" in dedupe_sql


def test_enqueue_singleton_integrity_fallback_commits_existing_read():
    existing = _job(id=9, status=EnumJobStatus.queued)
    session = _IntegrityOnFirstCommitSession(
        execute_results=[
            _ExecuteResult(),  # advisory lock
            _ExecuteResult([]),  # pre-insert dedupe miss
            _ExecuteResult([existing]),  # post-rollback fallback hit
        ]
    )

    job, created = enqueue_job(
        "refresh",
        resource_key="person-1",
        session=session,
    )

    assert (job, created) == (existing, False)
    assert session.rollbacks == 1
    assert session.commit_attempts == 2
    assert session.commits == 1


def test_claim_select_uses_skip_locked_and_claim_order():
    sql = _compile(_claim_job_select(datetime(2026, 7, 1, tzinfo=timezone.utc)))

    assert "FOR UPDATE SKIP LOCKED" in sql
    assert "job_queue.status" in sql
    assert "job_queue.run_after <=" in sql
    assert (
        "ORDER BY job_queue.priority DESC, job_queue.run_after ASC, "
        "job_queue.id ASC"
    ) in sql


def test_claim_job_marks_row_claimed_and_increments_attempts():
    now = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)
    job = _job(id=9, attempts=2)
    session = _FakeSession(execute_results=[_ExecuteResult([job])])

    claimed = claim_job(
        "worker-a",
        lease_seconds=90,
        now=now,
        session=session,
    )

    assert claimed is job
    assert job.status is EnumJobStatus.claimed
    assert job.locked_by == "worker-a"
    assert job.locked_until == now + timedelta(seconds=90)
    assert job.attempts == 3
    assert session.commits == 1
    assert "FOR UPDATE SKIP LOCKED" in _compile(session.executed[0][0])


def test_claim_job_honors_payload_lease_seconds():
    now = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)
    job = _job(id=10, payload_json={"lease_seconds": 7200})
    session = _FakeSession(execute_results=[_ExecuteResult([job])])

    claimed = claim_job(
        "worker-a",
        lease_seconds=90,
        now=now,
        session=session,
    )

    assert claimed is job
    assert job.locked_until == now + timedelta(seconds=7200)


def test_claim_job_returns_none_when_no_eligible_job():
    session = _FakeSession(execute_results=[_ExecuteResult([])])

    assert claim_job("worker-a", session=session) is None
    assert session.commits == 1


def test_succeed_job_marks_terminal_and_clears_lease():
    now = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)
    job = _job(
        id=10,
        status=EnumJobStatus.claimed,
        locked_by="worker-a",
        locked_until=now + timedelta(minutes=5),
    )
    session = _FakeSession(execute_results=[_ExecuteResult([job])])

    succeeded = succeed_job(10, worker_id="worker-a", now=now, session=session)

    assert succeeded is job
    assert job.status is EnumJobStatus.succeeded
    assert job.finished_at == now
    assert job.locked_by is None
    assert job.locked_until is None
    assert session.commits == 1
    assert "FOR UPDATE" in _compile(session.executed[0][0])


def test_succeed_job_ignores_worker_mismatch():
    job = _job(status=EnumJobStatus.claimed, locked_by="worker-a")
    session = _FakeSession(execute_results=[_ExecuteResult([])])

    assert succeed_job(1, worker_id="worker-b", session=session) is None
    assert job.status is EnumJobStatus.claimed
    assert session.commits == 1


def test_fail_job_requeues_with_backoff_before_max_attempts():
    now = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)
    job = _job(
        status=EnumJobStatus.claimed,
        attempts=2,
        max_attempts=5,
        locked_by="worker-a",
    )
    session = _FakeSession(execute_results=[_ExecuteResult([job])])

    failed = fail_job(
        1,
        error_json={"error": "timeout"},
        worker_id="worker-a",
        now=now,
        backoff_seconds=45,
        session=session,
    )

    assert failed is job
    assert job.status is EnumJobStatus.queued
    assert job.run_after == now + timedelta(seconds=45)
    assert job.finished_at is None
    assert job.locked_by is None
    assert job.locked_until is None
    assert job.last_error_json == {"error": "timeout"}
    assert session.commits == 1


def test_fail_job_dead_letters_at_max_attempts():
    now = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)
    job = _job(status=EnumJobStatus.claimed, attempts=3, max_attempts=3)
    session = _FakeSession(execute_results=[_ExecuteResult([job])])

    dead = fail_job(
        1,
        error_json={"error": "poison"},
        now=now,
        session=session,
    )

    assert dead is job
    assert job.status is EnumJobStatus.dead_letter
    assert job.finished_at == now
    assert job.last_error_json == {"error": "poison"}
    assert session.commits == 1


def test_stale_leases_select_uses_expiry_filter_and_skip_locked():
    now = datetime(2026, 7, 1, tzinfo=timezone.utc)
    sql = _compile(_stale_leases_select(now, limit=25))

    assert "FOR UPDATE SKIP LOCKED" in sql
    assert "job_queue.status" in sql
    assert "job_queue.locked_until IS NOT NULL" in sql
    assert "job_queue.locked_until <=" in sql
    assert "ORDER BY job_queue.locked_until ASC, job_queue.id ASC" in sql


def test_claimed_job_select_locks_and_filters_worker_when_supplied():
    sql = _compile(_claimed_job_select(12, worker_id="worker-a"))

    assert "FOR UPDATE" in sql
    assert "job_queue.id" in sql
    assert "job_queue.status" in sql
    assert "job_queue.locked_by" in sql


def test_recover_stale_leases_requeues_retryable_and_dead_letters_exhausted():
    expired_at = datetime(2026, 7, 1, 11, 55, tzinfo=timezone.utc)
    now = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)
    retryable = _job(
        id=1,
        status=EnumJobStatus.claimed,
        attempts=2,
        max_attempts=5,
        locked_by="worker-a",
        locked_until=expired_at,
    )
    exhausted = _job(
        id=2,
        status=EnumJobStatus.claimed,
        attempts=5,
        max_attempts=5,
        locked_by="worker-b",
        locked_until=expired_at,
    )
    session = _FakeSession(execute_results=[_ExecuteResult([retryable, exhausted])])

    recovered = recover_stale_leases(now=now, session=session)

    assert recovered == [retryable, exhausted]
    assert retryable.status is EnumJobStatus.queued
    assert retryable.run_after == now
    assert retryable.finished_at is None
    assert retryable.locked_by is None
    assert retryable.last_error_json == {
        "error": "lease expired",
        "locked_by": "worker-a",
        "locked_until": expired_at.isoformat(),
    }
    assert exhausted.status is EnumJobStatus.dead_letter
    assert exhausted.finished_at == now
    assert exhausted.locked_by is None
    assert exhausted.last_error_json["locked_by"] == "worker-b"
    assert session.commits == 1
