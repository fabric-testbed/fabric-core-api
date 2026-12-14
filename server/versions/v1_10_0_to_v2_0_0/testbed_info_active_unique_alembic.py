"""v2 step 13a: at most one active testbed_info row (partial unique) + dedupe

REFERENCE MIGRATION — each deployment owns its own Alembic chain (the repo's
``migrations/`` directory is gitignored and host-local), so this file is shipped
here to be copied into ``migrations/versions/`` at upgrade time. Alembic
autogenerate cannot express the partial predicate — apply this file as-is.

WHY: every testbed_info reader uses .one_or_none() on is_active=True, which
raises MultipleResultsFound (a 500) if two active rows ever exist. The POST
helper deactivates the prior row and inserts the new one in one commit, but two
concurrent POSTs both read the same "prior" row and both insert an active row.
The partial unique index makes the second POST a deterministic 409. Extra
active rows left by the legacy race are deactivated IN this migration (keep
max(id) — the newest version).

Operator procedure (see this directory's README.md):
  1. cp server/versions/v1_10_0_to_v2_0_0/testbed_info_active_unique_alembic.py migrations/versions/
  2. edit ``down_revision`` below to the immediately previous revision:
     ``8d2e3_core_api_metrics_uq`` when staging all Step 13a migrations
     together, or the current deployment head after applying the metrics
     migration
  3. flask db upgrade

Creates one index (after in-migration dedupe):
  * uq_testbed_info_single_active — UNIQUE (is_active) WHERE is_active.

Revision ID: 8d2e4_testbed_info_active_uq
Revises: 8d2e3_core_api_metrics_uq when staged as the Step 13a chain
Create Date: 2026-07-13
"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "8d2e4_testbed_info_active_uq"
down_revision = None  # CHANGE-ME: set per README.md Step 13a chain instructions
branch_labels = None
depends_on = None


def upgrade():
    # dedupe: keep the newest active row (max id); no-op when 0 or 1 active
    op.execute(
        """
        UPDATE testbed_info
        SET is_active = FALSE
        WHERE is_active
          AND id <> (SELECT MAX(id) FROM testbed_info WHERE is_active)
        """
    )
    op.create_index(
        "uq_testbed_info_single_active",
        "testbed_info",
        ["is_active"],
        unique=True,
        postgresql_where=sa.text("is_active"),
    )


def downgrade():
    op.drop_index("uq_testbed_info_single_active", table_name="testbed_info")
