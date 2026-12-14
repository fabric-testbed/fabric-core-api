"""v2 step 11a: add fabric_operations (persisted operation control plane)

REFERENCE MIGRATION — each deployment owns its own Alembic chain (the repo's
``migrations/`` directory is gitignored and host-local), so this file is shipped
here to be copied into ``migrations/versions/`` at upgrade time.

Operator procedure (see this directory's README.md):
  1. cp server/versions/v1_10_0_to_v2_0_0/fabric_operations_alembic.py migrations/versions/
  2. edit ``down_revision`` below to your deployment's current head (`flask db current`)
  3. flask db upgrade

Creates one table (additive; no existing table is touched):
  * fabric_operations — persisted operation records with Idempotency-Key
    replay, execution leases, and guarded status transitions

Five indexes are created explicitly (autogenerate cannot express the partial
predicates):
  * uq_fabric_operations_uuid — UNIQUE (uuid); stable API lookup/cancel handle.
  * uq_fabric_operations_idem_mutation — UNIQUE (operation_type, resource_uuid,
    idempotency_key) WHERE idempotency_key IS NOT NULL AND resource_uuid IS NOT
    NULL; mutation replay guard.
  * uq_fabric_operations_idem_create — UNIQUE (operation_type, idempotency_key)
    WHERE idempotency_key IS NOT NULL AND resource_uuid IS NULL; create replay
    guard (creates have no resource_uuid yet).
  * uq_fabric_operations_active — UNIQUE (resource_type, resource_uuid) WHERE
    status IN ('pending', 'running'); at most one active operation per
    resource (423 on conflict). NULL resource_uuid rows never collide.
  * ix_fabric_operations_recover — (status, lock_expires_at); serves the
    expired-lease recovery sweep.

Revision ID: 5e4d3_fabric_operations_v2_0_0
Revises: <CHANGE-ME — set to current head>
Create Date: 2026-07-11
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision = "5e4d3_fabric_operations_v2_0_0"
down_revision = None  # CHANGE-ME: set to the deployment's current Alembic head
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "fabric_operations",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("current_step", sa.String(), nullable=True),
        sa.Column("error_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("idempotency_key", sa.String(), nullable=True),
        sa.Column("lock_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lock_owner", sa.String(), nullable=True),
        sa.Column("operation_type", sa.String(), nullable=False),
        sa.Column(
            "request_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True
        ),
        sa.Column("requested_by_uuid", sa.String(), nullable=True),
        sa.Column("resource_type", sa.String(), nullable=False),
        sa.Column("resource_uuid", sa.String(), nullable=True),
        sa.Column(
            "result_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True
        ),
        sa.Column(
            "status",
            sa.Enum(
                "pending",
                "running",
                "succeeded",
                "failed",
                "needs_reconciliation",
                "cancelled",
                name="enumoperationstatus",
            ),
            nullable=False,
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("uuid", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_fabric_operations_uuid",
        "fabric_operations",
        ["uuid"],
        unique=True,
    )
    op.create_index(
        "uq_fabric_operations_idem_mutation",
        "fabric_operations",
        ["operation_type", "resource_uuid", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text(
            "idempotency_key IS NOT NULL AND resource_uuid IS NOT NULL"
        ),
    )
    op.create_index(
        "uq_fabric_operations_idem_create",
        "fabric_operations",
        ["operation_type", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text(
            "idempotency_key IS NOT NULL AND resource_uuid IS NULL"
        ),
    )
    op.create_index(
        "uq_fabric_operations_active",
        "fabric_operations",
        ["resource_type", "resource_uuid"],
        unique=True,
        postgresql_where=sa.text("status IN ('pending', 'running')"),
    )
    op.create_index(
        "ix_fabric_operations_recover",
        "fabric_operations",
        ["status", "lock_expires_at"],
        unique=False,
    )


def downgrade():
    op.drop_index("ix_fabric_operations_recover", table_name="fabric_operations")
    op.drop_index("uq_fabric_operations_active", table_name="fabric_operations")
    op.drop_index("uq_fabric_operations_idem_create", table_name="fabric_operations")
    op.drop_index("uq_fabric_operations_idem_mutation", table_name="fabric_operations")
    op.drop_index("uq_fabric_operations_uuid", table_name="fabric_operations")
    op.drop_table("fabric_operations")
    # The enum type is created implicitly by create_table; drop it explicitly.
    op.execute("DROP TYPE IF EXISTS enumoperationstatus")
