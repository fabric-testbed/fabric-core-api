import enum

from sqlalchemy.dialects.postgresql import JSONB

from swagger_server.database.db import db
from swagger_server.database.models.mixins import BaseMixin


# Enum for JobQueue status
class EnumJobStatus(enum.Enum):
    queued = 0
    claimed = 1
    succeeded = 2
    failed = 3
    dead_letter = 4


class JobQueue(BaseMixin, db.Model):
    """
    JobQueue - durable work queue claimed by workers via FOR UPDATE SKIP LOCKED
    (* denotes required)
    - * attempts - claims charged to this job's budget (a deferral refunds its claim) (starts at 0)
    - * enqueued_at - timestamp the job was enqueued (DB server_default now())
    - finished_at - timestamp the job reached a terminal status (null until then)
    - * id - primary key (BaseMixin)
    - * job_type - discriminator selecting the worker handler
    - last_error_json - JSONB detail of the most recent failure
    - locked_by - worker_id (host:pid) currently holding the lease
    - locked_until - lease expiry; a claimed row past this is stale-lease recoverable
    - * max_attempts - attempts allowed before the job is dead-lettered
    - payload_json - JSONB inputs handed to the job handler
    - * priority - higher runs sooner (default 0)
    - resource_key - dedup/singleton target; null jobs are never deduplicated
    - * run_after - earliest time the job is eligible to be claimed (backoff pushes it forward)
    - * status - [queued, claimed, succeeded, failed, dead_letter]
    - * uuid - unique universal identifier

    No TimestampMixin: its created/modified defaults are evaluated once at import
    time (frozen per process), which is wrong for a high-churn queue table.
    enqueued_at carries a real per-row server_default of now() instead.

    Singleton enqueue is guarded by the partial unique index
    uq_job_queue_singleton (job_type, resource_key) WHERE status IN
    ('queued', 'claimed') so at most one active job exists per (type, resource);
    rows with a NULL resource_key are distinct and never collide. Claiming is
    served by ix_job_queue_claim (status, priority, run_after).

    ix_job_queue_dead_letter_resource (job_type, resource_key, finished_at)
    WHERE status = 'dead_letter' serves the producer-side circuit breaker
    (job_queue_ops.recent_dead_letter): a request path that re-enqueues on
    every call needs to ask "did this resource just dead-letter?" cheaply, and
    the singleton index is partial on ('queued', 'claimed') so it cannot
    answer. Partial on dead_letter alone, so it stays a small fraction of a
    table whose terminal rows live 30 days (database/retention.py).
    """

    query: db.Query
    __tablename__ = "job_queue"
    __allow_unmapped__ = True
    __table_args__ = (
        db.Index(
            "uq_job_queue_singleton",
            "job_type",
            "resource_key",
            unique=True,
            postgresql_where=db.text("status IN ('queued', 'claimed')"),
        ),
        db.Index("ix_job_queue_claim", "status", "priority", "run_after"),
        db.Index(
            "ix_job_queue_dead_letter_resource",
            "job_type",
            "resource_key",
            "finished_at",
            postgresql_where=db.text("status = 'dead_letter'"),
        ),
    )

    attempts = db.Column(
        db.Integer(), default=0, server_default=db.text("0"), nullable=False
    )
    enqueued_at = db.Column(
        db.DateTime(timezone=True), server_default=db.func.now(), nullable=False
    )
    finished_at = db.Column(db.DateTime(timezone=True), nullable=True)
    job_type = db.Column(db.String(), nullable=False)
    last_error_json = db.Column(JSONB, nullable=True)
    locked_by = db.Column(db.String(), nullable=True)
    locked_until = db.Column(db.DateTime(timezone=True), nullable=True)
    max_attempts = db.Column(
        db.Integer(), default=5, server_default=db.text("5"), nullable=False
    )
    payload_json = db.Column(JSONB, nullable=True)
    priority = db.Column(
        db.Integer(), default=0, server_default=db.text("0"), nullable=False
    )
    resource_key = db.Column(db.String(), nullable=True)
    run_after = db.Column(
        db.DateTime(timezone=True), server_default=db.func.now(), nullable=False
    )
    status = db.Column(
        db.Enum(EnumJobStatus), default=EnumJobStatus.queued, nullable=False
    )
    uuid = db.Column(db.String(), primary_key=False, nullable=False)
