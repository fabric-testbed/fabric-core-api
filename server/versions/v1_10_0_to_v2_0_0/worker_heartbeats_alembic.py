"""v2 W5a: add worker_heartbeats (worker liveness beacons)

REFERENCE MIGRATION — each deployment owns its own Alembic chain (the repo's
``migrations/`` directory is gitignored and host-local), so this file is shipped
here to be copied into ``migrations/versions/`` at upgrade time.

Operator procedure (see this directory's README.md):
  1. cp server/versions/v1_10_0_to_v2_0_0/worker_heartbeats_alembic.py migrations/versions/
  2. edit ``down_revision`` below to your deployment's current head (`flask db current`)
  3. flask db upgrade

Creates one table (additive; no existing table is touched):
  * worker_heartbeats — one row per worker replica, re-stamped on every beat
    (W5a). Ephemeral runtime state: no seed, no backfill, and deliberately
    excluded from db_export/db_restore — a restored heartbeat would make a dead
    replica look alive.

Revision ID: 3c7ad_worker_heartbeats_v2_0_0
Revises: <CHANGE-ME — set to current head>
Create Date: 2026-08-10
"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "3c7ad_worker_heartbeats_v2_0_0"
down_revision = None  # CHANGE-ME: set to the deployment's current Alembic head
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "worker_heartbeats",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("consumer_alive", sa.Boolean(), nullable=False),
        sa.Column("is_leader", sa.Boolean(), nullable=False),
        sa.Column("leader_since", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "last_seen",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("scheduler_alive", sa.Boolean(), nullable=False),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("uuid", sa.String(), nullable=False),
        sa.Column("worker_id", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    # Freshness scans (probe, admin read, retention sweep) all filter on
    # last_seen; the unique index on worker_id is what the per-beat upsert
    # conflicts against, so it is required, not merely an optimization.
    op.create_index(
        "ix_worker_heartbeats_last_seen", "worker_heartbeats", ["last_seen"]
    )
    op.create_index(
        "ix_worker_heartbeats_worker_id",
        "worker_heartbeats",
        ["worker_id"],
        unique=True,
    )


def downgrade():
    op.drop_index("ix_worker_heartbeats_worker_id", table_name="worker_heartbeats")
    op.drop_index("ix_worker_heartbeats_last_seen", table_name="worker_heartbeats")
    op.drop_table("worker_heartbeats")
