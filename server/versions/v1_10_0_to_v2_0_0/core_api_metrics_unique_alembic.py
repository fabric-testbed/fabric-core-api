"""v2 step 13a: UNIQUE(metrics_type) on core_api_metrics + dedupe

REFERENCE MIGRATION — each deployment owns its own Alembic chain (the repo's
``migrations/`` directory is gitignored and host-local), so this file is shipped
here to be copied into ``migrations/versions/`` at upgrade time.

WHY: the metrics refresh (worker task since step 9a) used delete-all-then-insert
under an advisory lock; the retired read-path refresh race could leave duplicate
overview rows behind, which the reader tolerates by ORDER BY id DESC. Step 13a
converts the writer to INSERT ... ON CONFLICT (metrics_type) DO UPDATE, which
requires the unique constraint. Duplicate rows left by the legacy race are
deduplicated IN this migration (keep max(id) — the newest refresh).

Operator procedure (see this directory's README.md):
  1. cp server/versions/v1_10_0_to_v2_0_0/core_api_metrics_unique_alembic.py migrations/versions/
  2. edit ``down_revision`` below to the immediately previous revision:
     ``8d2e2_sshkeys_fingerprint_uq`` when staging all Step 13a migrations
     together, or the current deployment head after applying the sshkeys
     migration
  3. flask db upgrade

Creates one constraint (after in-migration dedupe):
  * uq_core_api_metrics_type — UNIQUE (metrics_type).

Revision ID: 8d2e3_core_api_metrics_uq
Revises: 8d2e2_sshkeys_fingerprint_uq when staged as the Step 13a chain
Create Date: 2026-07-13
"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "8d2e3_core_api_metrics_uq"
down_revision = None  # CHANGE-ME: set per README.md Step 13a chain instructions
branch_labels = None
depends_on = None


def upgrade():
    # dedupe: keep the newest row (max id) per metrics_type
    op.execute(
        """
        DELETE FROM core_api_metrics a
        USING core_api_metrics b
        WHERE a.metrics_type = b.metrics_type
          AND a.id < b.id
        """
    )
    op.create_unique_constraint(
        "uq_core_api_metrics_type", "core_api_metrics", ["metrics_type"]
    )


def downgrade():
    op.drop_constraint("uq_core_api_metrics_type", "core_api_metrics", type_="unique")
