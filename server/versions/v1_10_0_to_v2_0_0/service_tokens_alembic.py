"""v2 W1a: add service_tokens (managed service-token records)

REFERENCE MIGRATION — each deployment owns its own Alembic chain (the repo's
``migrations/`` directory is gitignored and host-local), so this file is shipped
here to be copied into ``migrations/versions/`` at upgrade time.

Operator procedure (see this directory's README.md):
  1. cp server/versions/v1_10_0_to_v2_0_0/service_tokens_alembic.py migrations/versions/
  2. edit ``down_revision`` below to your deployment's current head (`flask db current`)
  3. flask db upgrade

Creates one table (additive; no existing table is touched):
  * service_tokens — hashed managed service-token records (Phase 3 / W1a).
    Env static tokens remain accepted as a bootstrap fallback for one release.

Revision ID: 9e5f2_service_tokens_v2_0_0
Revises: <CHANGE-ME — set to current head>
Create Date: 2026-08-07
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision = "9e5f2_service_tokens_v2_0_0"
down_revision = None  # CHANGE-ME: set to the deployment's current Alembic head
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "service_tokens",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("created", sa.DateTime(timezone=True), nullable=False),
        sa.Column("modified", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by_uuid", sa.String(), nullable=True),
        sa.Column("modified_by_uuid", sa.String(), nullable=True),
        sa.Column(
            "allowed_operations", postgresql.JSONB(astext_type=sa.Text()), nullable=True
        ),
        sa.Column("expires_on", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_by_uuid", sa.String(), nullable=True),
        sa.Column(
            "token_class",
            sa.Enum(
                "storage_operator",
                "readonly",
                "services",
                "bastion",
                name="enumservicetokenclass",
            ),
            nullable=False,
        ),
        sa.Column("token_hash", sa.String(), nullable=False),
        sa.Column("token_id", sa.String(), nullable=False),
        sa.Column("uuid", sa.String(), nullable=False),
        sa.CheckConstraint(
            "allowed_operations IS NULL OR CASE "
            "WHEN jsonb_typeof(allowed_operations) = 'array' "
            "THEN jsonb_array_length(allowed_operations) > 0 ELSE false END",
            name="check_service_tokens_allowed_operations",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("uuid", name="constraint_service_tokens_uuid"),
        sa.UniqueConstraint("token_id", name="constraint_service_tokens_token_id"),
    )


def downgrade():
    op.drop_table("service_tokens")
    # The enum type is created implicitly by create_table; drop it explicitly.
    op.execute("DROP TYPE IF EXISTS enumservicetokenclass")
