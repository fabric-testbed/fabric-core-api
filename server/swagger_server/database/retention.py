"""Retention GC for the v2 job-model tables (step 8c-3) and the domain-event /
email-outbox tables (step 10a).

``task_runs``, ``job_queue``, ``email_outbox``, and ``domain_events`` are
append-mostly, high-churn tables whose JSONB detail columns
(``result_json``/``error_json``/``payload_json``/``last_error_json``) would
otherwise grow without bound. The leader-elected worker runs a periodic sweep
(see ``worker.add_retention_job``) that deletes:

* ``task_runs`` rows older than ``TASK_RUNS_RETENTION_DAYS`` (default 90) --
  age is ``finished_at`` when set, else ``started_at``, so orphaned ``running``
  rows left behind by a worker that died mid-run are eventually collected too;
* ``job_queue`` rows in a TERMINAL status (succeeded/failed/dead_letter) older
  than ``JOB_QUEUE_RETENTION_DAYS`` (default 30) -- age is ``finished_at`` when
  set, else ``enqueued_at``. ``queued``/``claimed`` rows are never touched:
  they are live work, and stale claims are the stale-lease sweep's job.
* ``email_outbox`` rows in a TERMINAL status (sent/dead/suppressed) older than
  ``EMAIL_OUTBOX_RETENTION_DAYS`` (default 90) -- age is ``sent_at`` when set,
  else ``created_at``. ``pending``/``sending``/``failed`` rows are live work
  (failed rows are retryable) and are never touched.
* ``domain_events`` rows dispatched longer ago than
  ``DOMAIN_EVENTS_RETENTION_DAYS`` (default 365) AND with no surviving
  email_outbox rows (the FK is NOT NULL, and a purged event would orphan its
  rows' audit trail). Undispatched events are pending work, never touched.
* ``fabric_operations`` rows in a TERMINAL status (succeeded/failed/cancelled)
  older than ``FABRIC_OPERATIONS_RETENTION_DAYS`` (default 90) -- age is
  ``updated_at`` when set, else ``created_at``. ``pending``/``running`` rows
  are live work, and ``needs_reconciliation`` rows are deliberately kept until
  an operator (or a step-12 reconciler) resolves them.

A retention of 0 (or negative) days disables that table's GC entirely.
"""

import os
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select

from swagger_server.database.db import db
from swagger_server.database.models.events import (
    DomainEvent,
    EmailOutbox,
    EnumEmailOutboxStatus,
)
from swagger_server.database.models.job_queue import EnumJobStatus, JobQueue
from swagger_server.database.models.operations import (
    EnumOperationStatus,
    FabricOperation,
)
from swagger_server.database.models.tasks import TaskRun

DEFAULT_TASK_RUNS_RETENTION_DAYS = 90
DEFAULT_JOB_QUEUE_RETENTION_DAYS = 30
DEFAULT_EMAIL_OUTBOX_RETENTION_DAYS = 90
DEFAULT_DOMAIN_EVENTS_RETENTION_DAYS = 365
DEFAULT_FABRIC_OPERATIONS_RETENTION_DAYS = 90

# Statuses that mark a job_queue row as finished work, safe to collect.
TERMINAL_JOB_STATUSES = (
    EnumJobStatus.succeeded,
    EnumJobStatus.failed,
    EnumJobStatus.dead_letter,
)

# Statuses that mark an email_outbox row as finished work, safe to collect.
# 'failed' is deliberately absent: failed rows are retryable live work.
TERMINAL_OUTBOX_STATUSES = (
    EnumEmailOutboxStatus.sent,
    EnumEmailOutboxStatus.dead,
    EnumEmailOutboxStatus.suppressed,
)

# Statuses that mark a fabric_operations row as finished work, safe to
# collect. 'needs_reconciliation' is deliberately absent: those rows are
# unresolved operator work and must survive until someone resolves them.
TERMINAL_OPERATION_STATUSES = (
    EnumOperationStatus.succeeded,
    EnumOperationStatus.failed,
    EnumOperationStatus.cancelled,
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _session_or_default(session):
    return db.session if session is None else session


def task_runs_retention_days() -> int:
    """Days of task_runs history to keep (0 or negative disables GC)."""
    return int(os.getenv("TASK_RUNS_RETENTION_DAYS", DEFAULT_TASK_RUNS_RETENTION_DAYS))


def job_queue_retention_days() -> int:
    """Days terminal job_queue rows are kept (0 or negative disables GC)."""
    return int(os.getenv("JOB_QUEUE_RETENTION_DAYS", DEFAULT_JOB_QUEUE_RETENTION_DAYS))


def email_outbox_retention_days() -> int:
    """Days terminal email_outbox rows are kept (0 or negative disables GC)."""
    return int(
        os.getenv("EMAIL_OUTBOX_RETENTION_DAYS", DEFAULT_EMAIL_OUTBOX_RETENTION_DAYS)
    )


def domain_events_retention_days() -> int:
    """Days dispatched domain_events are kept (0 or negative disables GC)."""
    return int(
        os.getenv("DOMAIN_EVENTS_RETENTION_DAYS", DEFAULT_DOMAIN_EVENTS_RETENTION_DAYS)
    )


def fabric_operations_retention_days() -> int:
    """Days terminal fabric_operations rows are kept (0 or negative disables GC)."""
    return int(
        os.getenv(
            "FABRIC_OPERATIONS_RETENTION_DAYS",
            DEFAULT_FABRIC_OPERATIONS_RETENTION_DAYS,
        )
    )


def _task_runs_delete(cutoff: datetime):
    return delete(TaskRun).where(
        func.coalesce(TaskRun.finished_at, TaskRun.started_at) < cutoff
    )


def _job_queue_delete(cutoff: datetime):
    return delete(JobQueue).where(
        JobQueue.status.in_(TERMINAL_JOB_STATUSES),
        func.coalesce(JobQueue.finished_at, JobQueue.enqueued_at) < cutoff,
    )


def _email_outbox_delete(cutoff: datetime):
    return delete(EmailOutbox).where(
        EmailOutbox.status.in_(TERMINAL_OUTBOX_STATUSES),
        func.coalesce(EmailOutbox.sent_at, EmailOutbox.created_at) < cutoff,
    )


def _domain_events_delete(cutoff: datetime):
    # only dispatched events with no surviving outbox rows: the outbox FK is
    # NOT NULL, and rows must outlive their event for the delivery audit trail
    has_outbox = (
        select(EmailOutbox.id)
        .where(EmailOutbox.domain_event_id == DomainEvent.id)
        .exists()
    )
    return delete(DomainEvent).where(
        DomainEvent.dispatched_at.isnot(None),
        DomainEvent.dispatched_at < cutoff,
        ~has_outbox,
    )


def _fabric_operations_delete(cutoff: datetime):
    return delete(FabricOperation).where(
        FabricOperation.status.in_(TERMINAL_OPERATION_STATUSES),
        func.coalesce(FabricOperation.updated_at, FabricOperation.created_at) < cutoff,
    )


def _purge(stmt_for_cutoff, retention_days, now, session, commit) -> int:
    if retention_days <= 0:
        return 0
    session = _session_or_default(session)
    now = _utcnow() if now is None else now
    cutoff = now - timedelta(days=retention_days)
    result = session.execute(
        stmt_for_cutoff(cutoff).execution_options(synchronize_session=False)
    )
    if commit:
        session.commit()
    else:
        session.flush()
    return int(result.rowcount or 0)


def purge_expired_task_runs(
    now: datetime | None = None,
    retention_days: int | None = None,
    session=None,
    commit: bool = True,
) -> int:
    """Delete expired task_runs rows; return the number deleted."""
    days = task_runs_retention_days() if retention_days is None else int(retention_days)
    return _purge(_task_runs_delete, days, now, session, commit)


def purge_expired_jobs(
    now: datetime | None = None,
    retention_days: int | None = None,
    session=None,
    commit: bool = True,
) -> int:
    """Delete expired TERMINAL job_queue rows; return the number deleted."""
    days = job_queue_retention_days() if retention_days is None else int(retention_days)
    return _purge(_job_queue_delete, days, now, session, commit)


def purge_expired_outbox_rows(
    now: datetime | None = None,
    retention_days: int | None = None,
    session=None,
    commit: bool = True,
) -> int:
    """Delete expired TERMINAL email_outbox rows; return the number deleted."""
    days = (
        email_outbox_retention_days() if retention_days is None else int(retention_days)
    )
    return _purge(_email_outbox_delete, days, now, session, commit)


def purge_expired_domain_events(
    now: datetime | None = None,
    retention_days: int | None = None,
    session=None,
    commit: bool = True,
) -> int:
    """Delete old dispatched domain_events with no surviving outbox rows.

    Run AFTER purge_expired_outbox_rows in the same sweep so events whose last
    outbox row was just collected become eligible.
    """
    days = (
        domain_events_retention_days()
        if retention_days is None
        else int(retention_days)
    )
    return _purge(_domain_events_delete, days, now, session, commit)


def purge_expired_operations(
    now: datetime | None = None,
    retention_days: int | None = None,
    session=None,
    commit: bool = True,
) -> int:
    """Delete expired TERMINAL fabric_operations rows; return the number deleted."""
    days = (
        fabric_operations_retention_days()
        if retention_days is None
        else int(retention_days)
    )
    return _purge(_fabric_operations_delete, days, now, session, commit)
