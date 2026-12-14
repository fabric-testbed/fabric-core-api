"""v2: add the partial job_queue dead-letter lookup index

REFERENCE MIGRATION — each deployment owns its own Alembic chain (the repo's
``migrations/`` directory is gitignored and host-local), so this file is shipped
here to be copied into ``migrations/versions/`` at upgrade time.

Operator procedure (see this directory's README.md):
  1. cp server/versions/v1_10_0_to_v2_0_0/job_queue_dead_letter_index_alembic.py migrations/versions/
  2. edit ``down_revision`` below to your deployment's current head (`flask db current`)
  3. flask db upgrade

Creates one index:
  * ix_job_queue_dead_letter_resource — (job_type, resource_key, finished_at)
    WHERE status = 'dead_letter'. Serves the producer-side circuit breaker
    (``job_queue_ops.recent_dead_letter``): a request path that re-enqueues
    whenever its resource looks stale must ask "did this resource just
    dead-letter?" on every call, and uq_job_queue_singleton is partial on
    ('queued', 'claimed') so it cannot answer. Partial on dead_letter alone so
    it stays a small fraction of a table that keeps terminal rows for 30 days
    (database/retention.py).

Additive and online-safe in the sense that matters here: it creates no
constraint and rewrites no rows. It does take a brief ACCESS EXCLUSIVE lock —
swap in CREATE INDEX CONCURRENTLY (outside a transaction) if a tier's
job_queue is large enough for that to matter.

Revision ID: 7a9b2_job_queue_dead_letter_idx
Revises: <CHANGE-ME — set to current head>
Create Date: 2026-09-03
"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "7a9b2_job_queue_dead_letter_idx"
down_revision = None  # CHANGE-ME: set to the deployment's current Alembic head
branch_labels = None
depends_on = None


def upgrade():
    op.create_index(
        "ix_job_queue_dead_letter_resource",
        "job_queue",
        ["job_type", "resource_key", "finished_at"],
        unique=False,
        postgresql_where=sa.text("status = 'dead_letter'"),
    )


def downgrade():
    op.drop_index("ix_job_queue_dead_letter_resource", table_name="job_queue")
