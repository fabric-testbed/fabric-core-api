from swagger_server.database.db import db
from swagger_server.database.models.mixins import BaseMixin


class WorkerHeartbeat(BaseMixin, db.Model):
    """
    WorkerHeartbeat - liveness beacon written by every worker replica (W5a)
    (* denotes required)
    - * consumer_alive - the job_queue consumer thread is alive on this replica
    - * id - primary key (BaseMixin)
    - * is_leader - this replica currently holds the advisory leadership lock
    - leader_since - DB-stamped time this replica most recently acquired leadership
    - * last_seen - DB-stamped time of the most recent beat (freshness clock)
    - * scheduler_alive - the leader-gated APScheduler is running on this replica
    - * started_at - DB-stamped time this replica first beat
    - * uuid - unique universal identifier
    - * worker_id - "host:pid" of the replica; the natural key, one row each

    Why the process is not the unit of health: a worker can be running while
    the work is not. The consumer thread can die and leave jobs piling up, and
    a leader can hold the advisory lock with a dead scheduler -- the exact
    failure mode of the retired GET /start thread. So the row carries the
    THREADS' state, not merely the process's existence.

    scheduler_alive is False on standbys BY DESIGN (they run no scheduler), so
    it is only a health signal when is_leader is true. A reader that treats
    scheduler_alive=False as locally unhealthy will flag every healthy standby;
    the cluster-level probe separately requires one viable leader.

    ``leader_since`` distinguishes a newly elected leader that is still
    constructing APScheduler from one stalled before the scheduler started.
    It is stamped by the DB on the standby -> leader transition and cleared
    when leadership is released.

    Docker restarts reuse the container hostname and PID 1, so the heartbeat
    thread resets ``started_at`` and ``uuid`` on its first successful write.
    Later beats preserve them for the lifetime of that worker process.

    No TimestampMixin: its created/modified defaults are evaluated once at
    import time (frozen per process), which is wrong for a table whose entire
    purpose is a moving clock. last_seen carries a real per-row server_default
    of now() and is re-stamped from the DB clock on every beat -- never from
    the worker's own clock, which would make freshness depend on container
    clock skew.

    Ephemeral by design: rows describe processes that exist right now, and are
    deliberately EXCLUDED from db_export/db_restore and from full pg_dump data
    (see test_backup_wiring). Full restore also truncates the table defensively
    for older archives. Restoring a fresh heartbeat into another environment
    could make a dead replica look alive -- worse than having no row at all.
    """

    query: db.Query
    __tablename__ = "worker_heartbeats"
    __allow_unmapped__ = True
    __table_args__ = (db.Index("ix_worker_heartbeats_last_seen", "last_seen"),)

    consumer_alive = db.Column(db.Boolean, nullable=False, default=False)
    is_leader = db.Column(db.Boolean, nullable=False, default=False)
    leader_since = db.Column(db.DateTime(timezone=True), nullable=True)
    last_seen = db.Column(
        db.DateTime(timezone=True), nullable=False, server_default=db.func.now()
    )
    scheduler_alive = db.Column(db.Boolean, nullable=False, default=False)
    started_at = db.Column(
        db.DateTime(timezone=True), nullable=False, server_default=db.func.now()
    )
    uuid = db.Column(db.String(), primary_key=False, nullable=False)
    worker_id = db.Column(db.String(), nullable=False, unique=True, index=True)
