"""Durable job_queue primitives for worker consumers and producers.

The helpers here intentionally stay close to the table semantics:

* singleton enqueue is serialized with a transaction-scoped advisory lock keyed
  by ``advisory_key`` and backed by the partial-unique index;
* claim uses ``FOR UPDATE SKIP LOCKED`` so worker replicas can compete without
  double-claiming;
* retryable failures go back to ``queued`` with a future ``run_after`` so the
  partial-unique singleton guard continues blocking duplicate active work;
* a handler that raises ``TransientJobError`` is saying the failure is not this
  job's: ``defer_job`` requeues it without spending an attempt, so an upstream
  outage does not turn every job it touches into a dead letter.
"""

from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from swagger_server.database.advisory_lock import advisory_key
from swagger_server.database.db import db
from swagger_server.database.models.job_queue import EnumJobStatus, JobQueue

JOB_QUEUE_SINGLETON_NAMESPACE = "fabric-core-api/job-queue-singleton"
_KEY_SEPARATOR = "\x1f"

DEFAULT_LEASE_SECONDS = 300
DEFAULT_BACKOFF_SECONDS = 60
DEFAULT_MAX_BACKOFF_SECONDS = 3600
# How long a job may keep deferring before it falls back to its attempt budget.
# Generous enough to ride out a long upstream outage, bounded so a failure that
# only looks transient (an expired upstream cert nobody renews) still surfaces
# as a dead letter.
DEFAULT_TRANSIENT_MAX_AGE_SECONDS = 86400
DEFAULT_STALE_LEASE_LIMIT = 100


class TransientJobError(RuntimeError):
    """The job failed because of something outside it, and retrying will work.

    Raise only when the failure says nothing about this job's data. Anything
    else must stay a plain exception: the attempt budget is what stops a job
    that can never succeed.
    """


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _session_or_default(session):
    return db.session if session is None else session


def _finish(session, commit: bool) -> None:
    if commit:
        session.commit()
    else:
        session.flush()


def singleton_advisory_key(job_type: str, resource_key: str) -> int:
    """Return the advisory-lock key for one singleton queue resource."""
    return advisory_key(
        JOB_QUEUE_SINGLETON_NAMESPACE,
        "{0}{1}{2}".format(job_type, _KEY_SEPARATOR, resource_key),
    )


def _active_singleton_select(job_type: str, resource_key: str):
    return (
        select(JobQueue)
        .where(
            JobQueue.job_type == job_type,
            JobQueue.resource_key == resource_key,
            JobQueue.status.in_(
                [EnumJobStatus.queued, EnumJobStatus.claimed],
            ),
        )
        .order_by(JobQueue.id.asc())
        .limit(1)
    )


def _recent_dead_letter_select(job_type: str, resource_key: str, since: datetime):
    return (
        select(JobQueue)
        .where(
            JobQueue.job_type == job_type,
            JobQueue.resource_key == resource_key,
            JobQueue.status == EnumJobStatus.dead_letter,
            JobQueue.finished_at.is_not(None),
            JobQueue.finished_at >= since,
        )
        .order_by(JobQueue.finished_at.desc())
        .limit(1)
    )


def _claim_job_select(now: datetime, job_type: str | None = None):
    stmt = select(JobQueue).where(
        JobQueue.status == EnumJobStatus.queued,
        JobQueue.run_after <= now,
    )
    if job_type is not None:
        stmt = stmt.where(JobQueue.job_type == job_type)
    return (
        stmt.order_by(
            JobQueue.priority.desc(),
            JobQueue.run_after.asc(),
            JobQueue.id.asc(),
        )
        .limit(1)
        .with_for_update(skip_locked=True)
    )


def _stale_leases_select(now: datetime, limit: int):
    return (
        select(JobQueue)
        .where(
            JobQueue.status == EnumJobStatus.claimed,
            JobQueue.locked_until.is_not(None),
            JobQueue.locked_until <= now,
        )
        .order_by(JobQueue.locked_until.asc(), JobQueue.id.asc())
        .limit(limit)
        .with_for_update(skip_locked=True)
    )


def _claimed_job_select(job_id: int, worker_id: str | None = None):
    stmt = select(JobQueue).where(
        JobQueue.id == int(job_id),
        JobQueue.status == EnumJobStatus.claimed,
    )
    if worker_id is not None:
        stmt = stmt.where(JobQueue.locked_by == worker_id)
    return stmt.limit(1).with_for_update()


def _first_scalar(session, stmt):
    return session.execute(stmt).scalars().first()


def _all_scalars(session, stmt):
    return session.execute(stmt).scalars().all()


def _lease_seconds_for_job(job: JobQueue, default_seconds: int) -> int:
    """Resolve the lease duration for one claimed job."""
    default_seconds = int(default_seconds)
    payload = job.payload_json if isinstance(job.payload_json, dict) else {}
    candidate = payload.get("lease_seconds")
    if candidate is None:
        return default_seconds
    try:
        lease_seconds = int(candidate)
    except (TypeError, ValueError):
        return default_seconds
    if lease_seconds <= 0:
        return default_seconds
    return lease_seconds


def recent_dead_letter(
    job_type: str,
    resource_key: str,
    within_seconds: int,
    now: datetime | None = None,
    session=None,
) -> JobQueue | None:
    """Return the newest dead-lettered job for (job_type, resource_key) if it
    dead-lettered within ``within_seconds``, else None.

    The producer-side circuit breaker. ``enqueue_job``'s singleton guard is
    partial on ('queued', 'claimed'), so a dead_letter row stops collapsing
    duplicates the moment it lands: a request path that enqueues whenever its
    resource looks stale will then enqueue a FRESH job on every call, and each
    one marches through its whole attempt budget to dead_letter again. That is
    a treadmill, not a retry, and it scales with login volume rather than with
    the number of broken resources.

    Callers consult this BEFORE enqueueing and skip while it returns a row, so
    a resource that cannot succeed costs one job per cooldown instead of one
    per request. The dead_letter row stays as the operator signal either way --
    this suppresses the duplicate work, never the evidence.

    ``within_seconds <= 0`` disables the check (returns None), which is the
    escape hatch for an operator who wants the old every-call behavior back.
    """
    if int(within_seconds) <= 0:
        return None
    session = _session_or_default(session)
    now = _utcnow() if now is None else now
    since = now - timedelta(seconds=int(within_seconds))
    return _first_scalar(
        session, _recent_dead_letter_select(job_type, resource_key, since)
    )


def enqueue_job(
    job_type: str,
    payload_json: dict[str, Any] | None = None,
    resource_key: str | None = None,
    priority: int = 0,
    run_after: datetime | None = None,
    max_attempts: int = 5,
    session=None,
    commit: bool = True,
) -> tuple[JobQueue, bool]:
    """Enqueue a job and return ``(job, created)``.

    ``resource_key=None`` means a normal non-singleton job; no dedupe query is
    issued because Postgres treats NULL values as distinct in the partial unique
    index. When ``resource_key`` is set, an active queued/claimed job is returned
    instead of inserting a duplicate.
    """
    session = _session_or_default(session)
    if resource_key is not None:
        session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": singleton_advisory_key(job_type, resource_key)},
        )
        existing = _first_scalar(
            session, _active_singleton_select(job_type, resource_key)
        )
        if existing is not None:
            if commit:
                session.commit()
            return existing, False

    kwargs = {
        "uuid": str(uuid4()),
        "job_type": job_type,
        "payload_json": payload_json,
        "priority": priority,
        "resource_key": resource_key,
        "max_attempts": max_attempts,
        "status": EnumJobStatus.queued,
        # Stamp run_after from the app clock rather than the column's
        # server_default now(): claim eligibility compares run_after against a
        # caller/app-supplied now, so both sides of that comparison must come
        # from one clock source (the DB clock may differ from the app's).
        "run_after": _utcnow() if run_after is None else run_after,
    }
    job = JobQueue(**kwargs)
    session.add(job)
    try:
        _finish(session, commit)
    except IntegrityError:
        session.rollback()
        if resource_key is None:
            raise
        existing = _first_scalar(
            session, _active_singleton_select(job_type, resource_key)
        )
        if existing is None:
            raise
        if commit:
            session.commit()
        return existing, False
    return job, True


def claim_job(
    worker_id: str,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    job_type: str | None = None,
    now: datetime | None = None,
    session=None,
    commit: bool = True,
) -> JobQueue | None:
    """Claim the next eligible queued job for ``worker_id``.

    Higher priority wins, then the oldest eligible ``run_after``, then lowest id.
    The selected row is locked with ``FOR UPDATE SKIP LOCKED`` until this helper
    commits or flushes.
    """
    session = _session_or_default(session)
    now = _utcnow() if now is None else now
    job = _first_scalar(session, _claim_job_select(now, job_type=job_type))
    if job is None:
        if commit:
            session.commit()
        return None

    job.status = EnumJobStatus.claimed
    job.locked_by = worker_id
    job.locked_until = now + timedelta(
        seconds=_lease_seconds_for_job(job, lease_seconds)
    )
    job.attempts = int(job.attempts or 0) + 1
    _finish(session, commit)
    return job


def succeed_job(
    job_id: int,
    worker_id: str | None = None,
    now: datetime | None = None,
    session=None,
    commit: bool = True,
) -> JobQueue | None:
    """Mark a claimed job succeeded, optionally guarding by ``worker_id``."""
    session = _session_or_default(session)
    job = _first_scalar(session, _claimed_job_select(job_id, worker_id=worker_id))
    if job is None:
        if commit:
            session.commit()
        return None

    job.status = EnumJobStatus.succeeded
    job.finished_at = _utcnow() if now is None else now
    job.locked_by = None
    job.locked_until = None
    _finish(session, commit)
    return job


def _backoff_seconds(
    attempts: int,
    base_seconds: int = DEFAULT_BACKOFF_SECONDS,
    max_seconds: int = DEFAULT_MAX_BACKOFF_SECONDS,
) -> int:
    exponent = max(int(attempts), 1) - 1
    return min(int(max_seconds), int(base_seconds) * (2**exponent))


def fail_job(
    job_id: int,
    error_json: dict[str, Any] | None = None,
    worker_id: str | None = None,
    now: datetime | None = None,
    backoff_seconds: int | None = None,
    backoff_base_seconds: int = DEFAULT_BACKOFF_SECONDS,
    backoff_max_seconds: int = DEFAULT_MAX_BACKOFF_SECONDS,
    session=None,
    commit: bool = True,
) -> JobQueue | None:
    """Record a claimed-job failure, retrying with backoff or dead-lettering."""
    session = _session_or_default(session)
    job = _first_scalar(session, _claimed_job_select(job_id, worker_id=worker_id))
    if job is None:
        if commit:
            session.commit()
        return None

    now = _utcnow() if now is None else now
    attempts = int(job.attempts or 0)
    job.last_error_json = error_json
    job.locked_by = None
    job.locked_until = None
    if attempts >= int(job.max_attempts):
        job.status = EnumJobStatus.dead_letter
        job.finished_at = now
    else:
        seconds = (
            _backoff_seconds(attempts, backoff_base_seconds, backoff_max_seconds)
            if backoff_seconds is None
            else int(backoff_seconds)
        )
        job.status = EnumJobStatus.queued
        job.run_after = now + timedelta(seconds=seconds)
    _finish(session, commit)
    return job


def defer_job(
    job_id: int,
    error_json: dict[str, Any] | None = None,
    worker_id: str | None = None,
    now: datetime | None = None,
    max_age_seconds: int = DEFAULT_TRANSIENT_MAX_AGE_SECONDS,
    backoff_base_seconds: int = DEFAULT_BACKOFF_SECONDS,
    backoff_max_seconds: int = DEFAULT_MAX_BACKOFF_SECONDS,
    session=None,
    commit: bool = True,
) -> JobQueue | None:
    """Requeue a claimed job without spending the attempt its claim took.

    The wait is the job's age, clamped to the backoff bounds. That needs no
    retry counter and gives the same doubling shape as ``_backoff_seconds``, up
    to one try per ``backoff_max_seconds``. Past ``max_age_seconds`` the job
    takes the normal ``fail_job`` path, so a deferral cannot run forever.

    Age compares the server-stamped ``enqueued_at`` against the DB clock;
    ``run_after`` stays on the app clock because ``claim_job`` compares it there.
    """
    session = _session_or_default(session)
    job = _first_scalar(session, _claimed_job_select(job_id, worker_id=worker_id))
    if job is None:
        if commit:
            session.commit()
        return None

    age = session.scalar(
        select(func.now() - JobQueue.enqueued_at).where(JobQueue.id == job.id)
    )
    age_seconds = int(age.total_seconds())
    if age_seconds >= int(max_age_seconds):
        return fail_job(
            job_id,
            error_json=error_json,
            worker_id=worker_id,
            now=now,
            backoff_base_seconds=backoff_base_seconds,
            backoff_max_seconds=backoff_max_seconds,
            session=session,
            commit=commit,
        )

    now = _utcnow() if now is None else now
    seconds = min(int(backoff_max_seconds), max(int(backoff_base_seconds), age_seconds))
    job.attempts = max(int(job.attempts or 0) - 1, 0)
    job.last_error_json = error_json
    job.locked_by = None
    job.locked_until = None
    job.status = EnumJobStatus.queued
    job.run_after = now + timedelta(seconds=seconds)
    _finish(session, commit)
    return job


def _lease_error_json(job: JobQueue) -> dict[str, Any]:
    locked_until = job.locked_until
    return {
        "error": "lease expired",
        "locked_by": job.locked_by,
        "locked_until": locked_until.isoformat() if locked_until else None,
    }


# Statuses an operator may retry back into the queue. Terminal-but-recoverable:
# the work did not succeed and nothing is running it now.
ADMIN_RETRYABLE_STATUSES = (EnumJobStatus.dead_letter, EnumJobStatus.failed)
# Statuses an operator may cancel. A succeeded/failed/dead_letter job is already
# finished, and a CLAIMED job belongs to the worker holding its lease.
ADMIN_CANCELLABLE_STATUSES = (EnumJobStatus.queued,)


def lease_is_live(job: JobQueue, now: datetime | None = None) -> bool:
    """Is this job claimed by a worker whose lease has not expired?

    The lease -- not a row lock -- is the mutex on a claimed job: ``claim_job``
    commits before the handler runs, so the row is unlocked in the DB while the
    work is in flight. An admin write against a live lease races a running
    handler with no coordination, so callers refuse (423) rather than corrupt a
    run. An EXPIRED lease is fair game: its holder is presumed dead and the
    stale-lease sweep would recover it anyway.
    """
    if job.status is not EnumJobStatus.claimed:
        return False
    if job.locked_until is None:
        return True
    now = _utcnow() if now is None else now
    locked_until = job.locked_until
    if locked_until.tzinfo is None:
        locked_until = locked_until.replace(tzinfo=timezone.utc)
    return locked_until > now


def admin_retry_job(
    job_id: int,
    now: datetime | None = None,
    session=None,
    commit: bool = True,
) -> JobQueue | None:
    """Requeue a dead-lettered/failed job with a FRESH attempt budget (W2).

    Guarded CAS on the source status (the 10d rule -- reversals gate on WHY):
    returns None if the row is not in a retryable status, so the caller can
    re-read and tell 404 from a wrong-status 409.

    ``attempts`` RESETS to 0, and that is the whole point. ``fail_job``
    dead-letters once ``attempts >= max_attempts``, so requeueing a job that is
    already at its cap would be a no-op: claimed once, failed, dead-lettered
    again. The operator asked for a retry; silently doing nothing is worse than
    refusing.

    The caller must be ready for an IntegrityError: the partial unique index
    uq_job_queue_singleton (job_type, resource_key) WHERE status IN
    ('queued','claimed') rejects the flip when a NEWER active job already owns
    that (type, key) -- a 409, not a 500.
    """
    session = _session_or_default(session)
    stmt = (
        select(JobQueue)
        .where(
            JobQueue.id == int(job_id),
            JobQueue.status.in_(ADMIN_RETRYABLE_STATUSES),
        )
        .limit(1)
        .with_for_update()
    )
    job = _first_scalar(session, stmt)
    if job is None:
        if commit:
            session.commit()
        return None

    job.status = EnumJobStatus.queued
    job.attempts = 0
    job.run_after = _utcnow() if now is None else now
    job.finished_at = None
    job.locked_by = None
    job.locked_until = None
    _finish(session, commit)
    return job


def admin_cancel_job(
    job_id: int,
    error_json: dict[str, Any] | None = None,
    now: datetime | None = None,
    session=None,
    commit: bool = True,
) -> JobQueue | None:
    """Cancel a QUEUED job, moving it to a terminal failed state (W2).

    Guarded CAS like the retry. Cancellation lands on ``failed`` rather than a
    new ``cancelled`` member so the status vocabulary (and every consumer of
    it, including the W5b health counts) stays unchanged; the reason is
    recorded in ``last_error_json`` so the row still says WHY it stopped.
    """
    session = _session_or_default(session)
    stmt = (
        select(JobQueue)
        .where(
            JobQueue.id == int(job_id),
            JobQueue.status.in_(ADMIN_CANCELLABLE_STATUSES),
        )
        .limit(1)
        .with_for_update()
    )
    job = _first_scalar(session, stmt)
    if job is None:
        if commit:
            session.commit()
        return None

    job.status = EnumJobStatus.failed
    job.finished_at = _utcnow() if now is None else now
    job.locked_by = None
    job.locked_until = None
    if error_json is not None:
        job.last_error_json = error_json
    _finish(session, commit)
    return job


def recover_stale_leases(
    now: datetime | None = None,
    limit: int = DEFAULT_STALE_LEASE_LIMIT,
    session=None,
    commit: bool = True,
) -> list[JobQueue]:
    """Recover expired claimed jobs, returning the rows that were touched."""
    session = _session_or_default(session)
    now = _utcnow() if now is None else now
    jobs = _all_scalars(session, _stale_leases_select(now, int(limit)))
    for job in jobs:
        job.last_error_json = _lease_error_json(job)
        job.locked_by = None
        job.locked_until = None
        if int(job.attempts or 0) >= int(job.max_attempts):
            job.status = EnumJobStatus.dead_letter
            job.finished_at = now
        else:
            job.status = EnumJobStatus.queued
            job.run_after = now
    if jobs:
        _finish(session, commit)
    elif commit:
        session.commit()
    return jobs
