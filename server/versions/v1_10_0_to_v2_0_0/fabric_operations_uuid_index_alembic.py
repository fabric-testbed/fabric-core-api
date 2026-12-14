"""v2 step 11b: add unique fabric_operations.uuid lookup index

REFERENCE MIGRATION — each deployment owns its own Alembic chain (the repo's
``migrations/`` directory is gitignored and host-local), so this file is shipped
here to be copied into ``migrations/versions/`` at upgrade time.

Operator procedure (see this directory's README.md):
  1. cp server/versions/v1_10_0_to_v2_0_0/fabric_operations_uuid_index_alembic.py migrations/versions/
  2. edit ``down_revision`` below to your deployment's current head (`flask db current`)
  3. flask db upgrade

Creates one index:
  * uq_fabric_operations_uuid — UNIQUE (uuid); stable API lookup/cancel handle.

Revision ID: 6f8a1_fabric_operations_uuid_idx
Revises: <CHANGE-ME — set to current head>
Create Date: 2026-07-12
"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "6f8a1_fabric_operations_uuid_idx"
down_revision = None  # CHANGE-ME: set to the deployment's current Alembic head
branch_labels = None
depends_on = None


def upgrade():
    op.create_index(
        "uq_fabric_operations_uuid",
        "fabric_operations",
        ["uuid"],
        unique=True,
    )


def downgrade():
    op.drop_index("uq_fabric_operations_uuid", table_name="fabric_operations")
