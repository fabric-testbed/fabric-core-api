"""Worker heartbeat primitives — liveness the container probe can read (W5a).

A **lean** module by contract: it may import only ``swagger_server.database.*``
so the worker (and the probe) can use it without dragging in ``decorators`` /
``people_utils`` / ``vouch_utils``, which build a COmanage client at import
time.

Every helper takes an optional ``session``. The worker passes none and gets
``db.session`` inside its app context; the probe passes a plain SQLAlchemy
session bound to its own short-lived engine, so it can answer the healthcheck
without constructing the Connexion app.

**Freshness is measured on the DB clock, never the caller's.** Beats are
stamped with ``func.now()`` and compared against ``now() - interval``, so a
container whose clock has drifted cannot declare itself fresh (or stale) by
being wrong about the time.
"""

import os
from uuid import uuid4

from sqlalchemy import and_, case, delete, exists, func, or_, select
from sqlalchemy.dialects.postgresql import insert

from swagger_server.database.db import db
from swagger_server.database.models.worker_heartbeats import WorkerHeartbeat

# How often each replica beats.
DEFAULT_HEARTBEAT_SECONDS = 30
# How long a row stays trustworthy. Three missed beats: one slow sweep or a
# transient DB blip must not flap the container's health status.
DEFAULT_HEARTBEAT_STALE_SECONDS = 90
# A leader may need a short interval to build its APScheduler job catalog after
# acquiring the advisory lock. During this grace it is "starting", not a
# healthy standby and not yet a failed leader. A lock holder that remains
# scheduler-less beyond this window is unhealthy.
DEFAULT_SCHEDULER_START_GRACE_SECONDS = 60


def _session_or_default(session):
    return db.session if session is None else session


def heartbeat_seconds() -> int:
    """Seconds between heartbeat writes on every replica."""
    return int(os.getenv("WORKER_HEARTBEAT_SECONDS", DEFAULT_HEARTBEAT_SECONDS))


def heartbeat_stale_seconds() -> int:
    """Age at which a heartbeat row stops counting as evidence of life."""
    return int(
        os.getenv("WORKER_HEARTBEAT_STALE_SECONDS", DEFAULT_HEARTBEAT_STALE_SECONDS)
    )


def scheduler_start_grace_seconds() -> int:
    """Seconds a lock-holding leader may take to start APScheduler."""
    return int(
        os.getenv(
            "WORKER_SCHEDULER_START_GRACE_SECONDS",
            DEFAULT_SCHEDULER_START_GRACE_SECONDS,
        )
    )


def _fresh_cutoff(stale_seconds=None):
    """DB-side expression for the oldest ``last_seen`` still considered fresh."""
    seconds = heartbeat_stale_seconds() if stale_seconds is None else stale_seconds
    return func.now() - func.make_interval(0, 0, 0, 0, 0, 0, seconds)


def _scheduler_start_cutoff(grace_seconds=None):
    seconds = (
        scheduler_start_grace_seconds() if grace_seconds is None else grace_seconds
    )
    return func.now() - func.make_interval(0, 0, 0, 0, 0, 0, seconds)


def _scheduler_ready(grace_seconds=None):
    """A running scheduler, or a newly acquired leader still within grace."""
    return or_(
        WorkerHeartbeat.scheduler_alive.is_(True),
        WorkerHeartbeat.leader_since >= _scheduler_start_cutoff(grace_seconds),
    )


def record_heartbeat(
    worker_id: str,
    is_leader: bool,
    consumer_alive: bool,
    scheduler_alive: bool,
    reset_started_at: bool = False,
    session=None,
    commit: bool = True,
) -> None:
    """Upsert this replica's beat, re-stamping ``last_seen`` from the DB clock.

    Keyed on ``worker_id`` so a replica owns exactly one row. The heartbeat
    thread passes ``reset_started_at=True`` until its first successful write,
    which re-stamps ``started_at`` and ``uuid`` for a new process even when a
    Docker restart reuses the same hostname and PID 1. Later beats preserve
    both values.
    """
    active = _session_or_default(session)
    if is_leader:
        # Stamp a transition from standby -> leader on the DB clock, then
        # preserve it across subsequent leader beats. coalesce repairs rows
        # created by an older W5a build without leader_since populated.
        leader_since = case(
            (WorkerHeartbeat.is_leader.is_(False), func.now()),
            else_=func.coalesce(WorkerHeartbeat.leader_since, func.now()),
        )
        inserted_leader_since = func.now()
    else:
        leader_since = None
        inserted_leader_since = None
    heartbeat_uuid = str(uuid4())
    updates = {
        "is_leader": is_leader,
        "leader_since": leader_since,
        "consumer_alive": consumer_alive,
        "scheduler_alive": scheduler_alive,
        "last_seen": func.now(),
    }
    if reset_started_at:
        updates.update(uuid=heartbeat_uuid, started_at=func.now())
    stmt = (
        insert(WorkerHeartbeat)
        .values(
            uuid=heartbeat_uuid,
            worker_id=worker_id,
            is_leader=is_leader,
            leader_since=inserted_leader_since,
            consumer_alive=consumer_alive,
            scheduler_alive=scheduler_alive,
            last_seen=func.now(),
            started_at=func.now(),
        )
        .on_conflict_do_update(
            index_elements=[WorkerHeartbeat.worker_id],
            set_=updates,
        )
    )
    active.execute(stmt)
    if commit:
        active.commit()


def delete_heartbeat(worker_id: str, session=None, commit: bool = True) -> int:
    """Drop this replica's row on clean shutdown so it leaves no phantom.

    Best-effort: a crashed replica cannot run this, which is precisely why
    readers must gate on freshness rather than on row existence.
    """
    active = _session_or_default(session)
    result = active.execute(
        delete(WorkerHeartbeat).where(WorkerHeartbeat.worker_id == worker_id)
    )
    if commit:
        active.commit()
    return int(result.rowcount or 0)


def live_heartbeats(stale_seconds=None, session=None):
    """Every replica whose beat is still fresh, newest first."""
    active = _session_or_default(session)
    stmt = (
        select(WorkerHeartbeat)
        .where(WorkerHeartbeat.last_seen >= _fresh_cutoff(stale_seconds))
        .order_by(WorkerHeartbeat.last_seen.desc())
    )
    return list(active.execute(stmt).scalars().all())


def container_is_healthy(
    hostname: str, stale_seconds=None, scheduler_grace_seconds=None, session=None
) -> bool:
    """Is this replica healthy AND does the cluster have a viable leader?

    Matches on the ``host`` half rather than the full ``host:pid`` because the
    probe runs as a separate process (``docker exec``) and therefore has a
    different pid than the worker it is probing — one worker process per
    container makes the hostname the container-scoped identity.

    Compared with ``split_part``, not ``LIKE 'host:%'``: an underscore or a
    percent in a container name is a LIKE wildcard, and a probe answered by a
    DIFFERENT container's heartbeat is exactly the false healthy this table
    exists to prevent.

    A restarted worker leaves its previous row behind under the same prefix.
    That is harmless here: the check is "EXISTS a FRESH row", so the dead row
    fails freshness while the new pid's row passes, and retention collects it.

    Local health means all three, which is the whole point of the table:
      * a fresh beat            — the process is alive AND beating;
      * ``consumer_alive``      — job_queue work is still being drained;
      * ``scheduler_alive`` IF leading — a leader with a dead scheduler holds
        the lock while nothing gets scheduled, so no standby takes over.
    Standbys are healthy with ``scheduler_alive`` false: they run no scheduler.

    Cluster health additionally requires at least one fresh leader whose
    scheduler is running or is still within its bounded startup grace. Without
    this second predicate, an all-standby cluster reports every container
    healthy while no periodic work is being scheduled.
    """
    active = _session_or_default(session)
    fresh_cutoff = _fresh_cutoff(stale_seconds)
    scheduler_ready = _scheduler_ready(scheduler_grace_seconds)
    local_worker = exists(
        select(WorkerHeartbeat.id)
        .where(
            func.split_part(WorkerHeartbeat.worker_id, ":", 1) == hostname,
            WorkerHeartbeat.last_seen >= fresh_cutoff,
            WorkerHeartbeat.consumer_alive.is_(True),
            or_(
                WorkerHeartbeat.is_leader.is_(False),
                scheduler_ready,
            ),
        )
    )
    healthy_leader = exists(
        select(WorkerHeartbeat.id).where(
            WorkerHeartbeat.last_seen >= fresh_cutoff,
            WorkerHeartbeat.is_leader.is_(True),
            scheduler_ready,
        )
    )
    stmt = select(and_(local_worker, healthy_leader))
    return bool(active.execute(stmt).scalar_one())


def purge_stale_heartbeats(
    stale_seconds=None, session=None, commit: bool = True
) -> int:
    """Delete rows for replicas that stopped beating (crashed, or scaled down).

    Folded into the leader's retention sweep. The window is the same staleness
    window readers use, so a row is never deleted while anything would still
    have trusted it.
    """
    active = _session_or_default(session)
    result = active.execute(
        delete(WorkerHeartbeat).where(
            WorkerHeartbeat.last_seen < _fresh_cutoff(stale_seconds)
        )
    )
    if commit:
        active.commit()
    return int(result.rowcount or 0)
