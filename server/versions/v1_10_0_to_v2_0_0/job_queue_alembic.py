"""v2 step 8c: add job_queue (durable worker work queue)

REFERENCE MIGRATION — each deployment owns its own Alembic chain (the repo's
``migrations/`` directory is gitignored and host-local), so this file is shipped
here to be copied into ``migrations/versions/`` at upgrade time.

Operator procedure (see this directory's README.md and the v1_9_0_to_v1_10_0
runbook for the full reconciliation steps):
  1. cp server/versions/v1_10_0_to_v2_0_0/job_queue_alembic.py migrations/versions/
  2. edit ``down_revision`` below to your deployment's current head (`flask db current`)
  3. flask db upgrade

Creates one table (additive; no existing table is touched):
  * job_queue — durable jobs claimed by workers via FOR UPDATE SKIP LOCKED

Two indexes are created explicitly (autogenerate cannot express the partial
predicate):
  * uq_job_queue_singleton — UNIQUE (job_type, resource_key) WHERE status IN
    ('queued', 'claimed'); at most one active job per (type, resource). Rows with
    a NULL resource_key are distinct and never collide.
  * ix_job_queue_claim — (status, priority, run_after); serves the claim query.

Revision ID: 3c2b1_job_queue_v2_0_0
Revises: <CHANGE-ME — set to current head>
Create Date: 2026-07-01
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision = "3c2b1_job_queue_v2_0_0"
down_revision = None  # CHANGE-ME: set to the deployment's current Alembic head
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "job_queue",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column(
            "attempts", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "enqueued_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("job_type", sa.String(), nullable=False),
        sa.Column(
            "last_error_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True
        ),
        sa.Column("locked_by", sa.String(), nullable=True),
        sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "max_attempts", sa.Integer(), server_default=sa.text("5"), nullable=False
        ),
        sa.Column(
            "payload_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True
        ),
        sa.Column(
            "priority", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("resource_key", sa.String(), nullable=True),
        sa.Column(
            "run_after",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.Enum(
                "queued",
                "claimed",
                "succeeded",
                "failed",
                "dead_letter",
                name="enumjobstatus",
            ),
            nullable=False,
        ),
        sa.Column("uuid", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_job_queue_claim",
        "job_queue",
        ["status", "priority", "run_after"],
        unique=False,
    )
    op.create_index(
        "uq_job_queue_singleton",
        "job_queue",
        ["job_type", "resource_key"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'claimed')"),
    )
    op.create_index(
        "ix_job_queue_dead_letter_resource",
        "job_queue",
        ["job_type", "resource_key", "finished_at"],
        unique=False,
        postgresql_where=sa.text("status = 'dead_letter'"),
    )


def downgrade():
    op.drop_index("ix_job_queue_dead_letter_resource", table_name="job_queue")
    op.drop_index("uq_job_queue_singleton", table_name="job_queue")
    op.drop_index("ix_job_queue_claim", table_name="job_queue")
    op.drop_table("job_queue")
    # The enum type is created implicitly by create_table; drop it explicitly.
    op.execute("DROP TYPE IF EXISTS enumjobstatus")
