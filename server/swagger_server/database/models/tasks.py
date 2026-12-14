import enum

from sqlalchemy.dialects.postgresql import JSONB

from swagger_server.database.db import db
from swagger_server.database.models.mixins import (
    BaseMixin,
    TimestampMixin,
    TrackingMixin,
)


# Enum for TaskDefinition schedule kind
class EnumTaskScheduleKind(enum.Enum):
    interval = 0
    cron = 1


# Enum for TaskRun status
class EnumTaskRunStatus(enum.Enum):
    running = 0
    succeeded = 1
    failed = 2
    skipped = 3


class TaskDefinition(BaseMixin, TimestampMixin, TrackingMixin, db.Model):
    """
    TaskDefinition - catalog of periodic worker tasks (* denotes required)
    - * created - timestamp created (TimestampMixin)
    - created_by_uuid - string (TrackingMixin)
    - description - string
    - * enabled - boolean kill-switch (default true)
    - * id - primary key (BaseMixin)
    - last_run_at - timestamp of the most recent successful run
    - max_runtime - integer seconds a run may take before it is considered stuck
    - metadata_json - JSONB free-form metadata ('metadata' is reserved on db.Model)
    - modified - timestamp modified (TimestampMixin)
    - modified_by_uuid - string (TrackingMixin)
    - * name - unique task name
    - next_run_at - timestamp of the next anticipated run
    - * schedule_expr - schedule expression (interval seconds, or a cron string)
    - * schedule_kind - [interval, cron]
    - * singleton_key - stable key identifying the task across renames
    - * uuid - unique universal identifier
    """

    query: db.Query
    __tablename__ = "task_definitions"
    __allow_unmapped__ = True
    __table_args__ = (
        db.UniqueConstraint("name", name="constraint_task_definitions_name"),
        db.UniqueConstraint(
            "singleton_key", name="constraint_task_definitions_singleton_key"
        ),
    )

    description = db.Column(db.String(), nullable=True)
    enabled = db.Column(
        db.Boolean, default=True, server_default=db.text("true"), nullable=False
    )
    last_run_at = db.Column(db.DateTime(timezone=True), nullable=True)
    max_runtime = db.Column(db.Integer(), nullable=True)
    metadata_json = db.Column(JSONB, nullable=True)
    name = db.Column(db.String(), nullable=False)
    next_run_at = db.Column(db.DateTime(timezone=True), nullable=True)
    schedule_expr = db.Column(db.String(), nullable=False)
    schedule_kind = db.Column(
        db.Enum(EnumTaskScheduleKind),
        default=EnumTaskScheduleKind.interval,
        nullable=False,
    )
    singleton_key = db.Column(db.String(), nullable=False)
    uuid = db.Column(db.String(), primary_key=False, nullable=False)

    runs = db.relationship("TaskRun", backref="task_definition", lazy=True)


class TaskRun(BaseMixin, db.Model):
    """
    TaskRun - one execution record of a TaskDefinition (* denotes required)
    - error_json - JSONB error detail when status == failed
    - finished_at - timestamp the run finished (null while running)
    - * id - primary key (BaseMixin)
    - result_json - JSONB result detail
    - * started_at - timestamp the run started (DB server_default now())
    - * status - [running, succeeded, failed, skipped]
    - task_definition_id - FK -> task_definitions.id (nullable: orphan/ad-hoc runs)
    - * uuid - unique universal identifier
    - worker_id - identifier of the worker process that ran it (host:pid)

    No TimestampMixin: its created/modified defaults are evaluated once at import
    time (frozen per process), which is wrong for a high-churn run-history table.
    started_at carries a real per-row server_default of now() instead.
    """

    query: db.Query
    __tablename__ = "task_runs"
    __allow_unmapped__ = True

    error_json = db.Column(JSONB, nullable=True)
    finished_at = db.Column(db.DateTime(timezone=True), nullable=True)
    result_json = db.Column(JSONB, nullable=True)
    started_at = db.Column(
        db.DateTime(timezone=True), server_default=db.func.now(), nullable=False
    )
    status = db.Column(
        db.Enum(EnumTaskRunStatus), default=EnumTaskRunStatus.running, nullable=False
    )
    task_definition_id = db.Column(
        db.Integer, db.ForeignKey("task_definitions.id"), index=True, nullable=True
    )
    uuid = db.Column(db.String(), primary_key=False, nullable=False)
    worker_id = db.Column(db.String(), nullable=True)
