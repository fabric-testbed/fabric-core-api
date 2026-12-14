"""v2 step 8b: add task_definitions + task_runs (persisted worker job model)

REFERENCE MIGRATION — each deployment owns its own Alembic chain (the repo's
``migrations/`` directory is gitignored and host-local), so this file is shipped
here to be copied into ``migrations/versions/`` at upgrade time.

Operator procedure (see this directory's README.md and the v1_9_0_to_v1_10_0
runbook for the full reconciliation steps):
  1. cp server/versions/v1_10_0_to_v2_0_0/task_models_alembic.py migrations/versions/
  2. edit ``down_revision`` below to your deployment's current head (`flask db current`)
  3. flask db upgrade
  4. python -m server.swagger_server.database.utils.init_task_tracker   # seeds the SKE task_definition
  5. python -m server.swagger_server.backup.utils.db_version_updates    # backfills SKE last_run_at

Creates two tables (additive; no existing table is touched):
  * task_definitions — catalog of periodic worker tasks
  * task_runs        — one execution record per fire (run history)

Revision ID: 2b1a0_task_models_v2_0_0
Revises: <CHANGE-ME — set to current head>
Create Date: 2026-06-29
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision = "2b1a0_task_models_v2_0_0"
down_revision = None  # CHANGE-ME: set to the deployment's current Alembic head
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "task_definitions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("created", sa.DateTime(timezone=True), nullable=False),
        sa.Column("modified", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by_uuid", sa.String(), nullable=True),
        sa.Column("modified_by_uuid", sa.String(), nullable=True),
        sa.Column("description", sa.String(), nullable=True),
        sa.Column(
            "enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False
        ),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("max_runtime", sa.Integer(), nullable=True),
        sa.Column(
            "metadata_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True
        ),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("schedule_expr", sa.String(), nullable=False),
        sa.Column(
            "schedule_kind",
            sa.Enum("interval", "cron", name="enumtaskschedulekind"),
            nullable=False,
        ),
        sa.Column("singleton_key", sa.String(), nullable=False),
        sa.Column("uuid", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name", name="constraint_task_definitions_name"),
        sa.UniqueConstraint(
            "singleton_key", name="constraint_task_definitions_singleton_key"
        ),
    )
    op.create_table(
        "task_runs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("error_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "result_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True
        ),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.Enum(
                "running", "succeeded", "failed", "skipped", name="enumtaskrunstatus"
            ),
            nullable=False,
        ),
        sa.Column("task_definition_id", sa.Integer(), nullable=True),
        sa.Column("uuid", sa.String(), nullable=False),
        sa.Column("worker_id", sa.String(), nullable=True),
        sa.ForeignKeyConstraint(
            ["task_definition_id"],
            ["task_definitions.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_task_runs_task_definition_id",
        "task_runs",
        ["task_definition_id"],
        unique=False,
    )


def downgrade():
    op.drop_index("ix_task_runs_task_definition_id", table_name="task_runs")
    op.drop_table("task_runs")
    op.drop_table("task_definitions")
    # Enum types are created implicitly by create_table; drop them explicitly.
    op.execute("DROP TYPE IF EXISTS enumtaskrunstatus")
    op.execute("DROP TYPE IF EXISTS enumtaskschedulekind")
