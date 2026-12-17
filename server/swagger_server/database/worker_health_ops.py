"""Aggregate worker/queue health — the numbers behind the admin read (W5b).

A **lean** module by contract (``swagger_server.database.*`` only), because
both consumers need it and one of them is the worker: the leader logs these as
gauge lines each sweep, and ``response_code/admin_worker_controller.py`` serves
the same dict over ``GET /admin/worker/health``. Putting the collector in
``response_code`` would drag ``decorators``/``people_utils`` into the worker,
which the lean-import fence forbids.

W5a made a *stalled worker* visible. This closes the other two failure modes
from the W5 plan:

  * **work claimed but not progressing** — depth alone is a weak signal,
    because a wedged queue with one poison job in front sits at depth 1
    forever. ``oldest_queued_age_seconds`` is the signal that actually moves;
  * **poison messages accumulating** — ``dead_letter`` on the queue, ``dead``
    and ``failed`` on the outbox, and undispatched ``domain_events``.

All ages are computed **DB-side** (``now() - min(...)``) for the same reason
heartbeat freshness is: a caller's clock is not evidence about the database.

Aggregates only. Per-row listing is W2's ``/admin/jobs`` — this must not grow
into it.

Step 18-1 adds one more thing that fails silently: a managed service token
running out its ``expires_on``. Nothing else reports it before the consumer's
first 401, so the counts ride along here (W1d §5 item 5).
"""

from datetime import timedelta

from sqlalchemy import func, select

from swagger_server.database.db import db
from swagger_server.database.models.events import (
    DomainEvent,
    EmailOutbox,
    EnumEmailOutboxStatus,
)
from swagger_server.database.models.job_queue import EnumJobStatus, JobQueue
from swagger_server.database.models.service_tokens import ServiceToken
from swagger_server.database.worker_heartbeat_ops import live_heartbeats

# Statuses that mean "not finished with this yet". A backlog of these is the
# thing worth watching; terminal counts are retention artifacts, not signals.
JOB_QUEUE_BACKLOG_STATUSES = (EnumJobStatus.queued, EnumJobStatus.claimed)
EMAIL_OUTBOX_BACKLOG_STATUSES = (
    EnumEmailOutboxStatus.pending,
    EnumEmailOutboxStatus.sending,
    # failed rows remain live work: the drainer retries them after backoff.
    EnumEmailOutboxStatus.failed,
)


# The two warning horizons for a managed token's ``expires_on``. The same
# numbers are the FINDING / note thresholds in scripts/tier-sweep.sh; the
# sweep's SQL is in a shell string and cannot import these, so change both.
SERVICE_TOKEN_EXPIRY_FINDING_DAYS = 30
SERVICE_TOKEN_EXPIRY_NOTE_DAYS = 60


def _session_or_default(session):
    return db.session if session is None else session


def _counts_by_status(model, enum_cls, session):
    """Return {status_name: count} with every enum member present.

    Zero-filled from the enum rather than from the rows: a status that
    vanishes from the output the moment its count reaches zero is a gauge that
    disappears exactly when it becomes good news, which breaks any consumer
    that graphs or diffs it.
    """
    counts = {member.name: 0 for member in enum_cls}
    rows = session.execute(
        select(model.status, func.count(model.id)).group_by(model.status)
    ).all()
    for status, count in rows:
        name = getattr(status, "name", str(status))
        counts[name] = int(count)
    return counts


def _oldest_age_seconds(model, age_column, statuses, session):
    """Seconds since the oldest row in ``statuses``, or None when there are none."""
    stmt = select(func.extract("epoch", func.now() - func.min(age_column))).where(
        model.status.in_(statuses)
    )
    value = session.execute(stmt).scalar()
    return None if value is None else float(value)


def job_queue_health(session=None) -> dict:
    """Depth by status, plus the age of the oldest un-finished job."""
    active = _session_or_default(session)
    health = _counts_by_status(JobQueue, EnumJobStatus, active)
    health["oldest_queued_age_seconds"] = _oldest_age_seconds(
        JobQueue, JobQueue.enqueued_at, JOB_QUEUE_BACKLOG_STATUSES, active
    )
    return health


def email_outbox_health(session=None) -> dict:
    """Depth by status, plus the age of the oldest undelivered message."""
    active = _session_or_default(session)
    health = _counts_by_status(EmailOutbox, EnumEmailOutboxStatus, active)
    health["oldest_pending_age_seconds"] = _oldest_age_seconds(
        EmailOutbox, EmailOutbox.created_at, EMAIL_OUTBOX_BACKLOG_STATUSES, active
    )
    return health


def domain_events_health(session=None) -> dict:
    """Undispatched events — the stage upstream of the outbox.

    A stalled dispatcher shows up here and NOWHERE else: the outbox stays
    empty and healthy-looking precisely because nothing is being fanned out
    into it.
    """
    active = _session_or_default(session)
    undispatched = active.execute(
        select(func.count(DomainEvent.id)).where(DomainEvent.dispatched_at.is_(None))
    ).scalar()
    oldest = active.execute(
        select(
            func.extract("epoch", func.now() - func.min(DomainEvent.occurred_at))
        ).where(DomainEvent.dispatched_at.is_(None))
    ).scalar()
    return {
        "undispatched": int(undispatched or 0),
        "oldest_undispatched_age_seconds": None if oldest is None else float(oldest),
    }


def service_token_expiry_stmt():
    """Counts of live managed tokens inside each expiry horizon, and of
    tokens that have expired without being revoked.

    Live means not revoked and not already expired. The verifier applies the
    same rule (``expires_on <= now`` is rejected), but on the app host's
    clock (``static_tokens.py``); these counts use the database clock. The
    two can differ by the skew between those clocks, so right at
    ``expires_on`` a token can be counted live here and already be refused
    there, or the reverse. A null ``expires_on`` never expires, so it is live
    and inside neither horizon.

    An expired, unrevoked token is the outage the two horizons warn about:
    whatever still presents it is getting 401. It is counted on its own, at
    any age, and is in neither horizon; revoking the token clears it. (The
    sweep splits the same rows at 30 days into FINDING and note.)

    Every comparison is against ``now()`` on the database, never a Python
    datetime, so the counts agree with the sweep, which runs the same
    comparisons in psql. The horizons are bound as intervals, which carry no
    clock.
    """
    now = func.now()
    live = ServiceToken.expires_on > now
    return select(
        func.count(ServiceToken.id).filter(
            live,
            ServiceToken.expires_on
            < now + timedelta(days=SERVICE_TOKEN_EXPIRY_FINDING_DAYS),
        ),
        func.count(ServiceToken.id).filter(
            live,
            ServiceToken.expires_on
            < now + timedelta(days=SERVICE_TOKEN_EXPIRY_NOTE_DAYS),
        ),
        func.count(ServiceToken.id).filter(ServiceToken.expires_on <= now),
    ).where(ServiceToken.revoked_at.is_(None))


def service_tokens_health(session=None) -> dict:
    """Live managed tokens close to expiry, and expired ones never revoked.

    The 60-day count is cumulative: it includes the tokens inside 30 days.
    ``expired_unrevoked`` is in neither.
    """
    active = _session_or_default(session)
    within_30, within_60, expired = active.execute(service_token_expiry_stmt()).one()
    return {
        "expiring_within_30_days": int(within_30 or 0),
        "expiring_within_60_days": int(within_60 or 0),
        "expired_unrevoked": int(expired or 0),
    }


def replica_health(stale_seconds=None, session=None) -> dict:
    """Fresh replicas and which one (if any) is leading with a live scheduler."""
    heartbeats = live_heartbeats(stale_seconds=stale_seconds, session=session)
    replicas = [
        {
            "worker_id": row.worker_id,
            "is_leader": bool(row.is_leader),
            "consumer_alive": bool(row.consumer_alive),
            "scheduler_alive": bool(row.scheduler_alive),
            "last_seen": row.last_seen,
            "started_at": row.started_at,
            "leader_since": row.leader_since,
        }
        for row in heartbeats
    ]
    leaders = [r for r in replicas if r["is_leader"] and r["scheduler_alive"]]
    return {
        "replicas": replicas,
        "leader": leaders[0]["worker_id"] if leaders else None,
        "replica_count": len(replicas),
    }


def collect_worker_health(stale_seconds=None, session=None) -> dict:
    """One call for everything the admin read and the gauge lines report."""
    active = _session_or_default(session)
    health = replica_health(stale_seconds=stale_seconds, session=active)
    health["job_queue"] = job_queue_health(session=active)
    health["email_outbox"] = email_outbox_health(session=active)
    health["domain_events"] = domain_events_health(session=active)
    health["service_tokens"] = service_tokens_health(session=active)
    return health


def gauge_line(health: dict) -> str:
    """Render the collected health as one log line.

    Deliberately flat and greppable: this is the log-based half of the W5
    decision (expose and log; no alerting), so it has to survive being read by
    an alerting rule that knows nothing about JSON.
    """
    jobs = health["job_queue"]
    outbox = health["email_outbox"]
    events = health["domain_events"]

    def _age(value):
        return "none" if value is None else "{0:.0f}".format(value)

    return (
        "replicas={0} leader={1} "
        "job_queue.queued={2} job_queue.claimed={3} job_queue.dead_letter={4} "
        "job_queue.oldest_queued_age_s={5} "
        "outbox.pending={6} outbox.failed={7} outbox.dead={8} "
        "outbox.oldest_pending_age_s={9} "
        "domain_events.undispatched={10} domain_events.oldest_age_s={11}"
    ).format(
        health["replica_count"],
        health["leader"] or "none",
        jobs["queued"],
        jobs["claimed"],
        jobs["dead_letter"],
        _age(jobs["oldest_queued_age_seconds"]),
        outbox["pending"],
        outbox["failed"],
        outbox["dead"],
        _age(outbox["oldest_pending_age_seconds"]),
        events["undispatched"],
        _age(events["oldest_undispatched_age_seconds"]),
    )
