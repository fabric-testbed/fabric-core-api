"""v2 step 10a: add domain_events + email_templates + email_outbox

REFERENCE MIGRATION — each deployment owns its own Alembic chain (the repo's
``migrations/`` directory is gitignored and host-local), so this file is shipped
here to be copied into ``migrations/versions/`` at upgrade time.

Operator procedure (see this directory's README.md and the v1_9_0_to_v1_10_0
runbook for the full reconciliation steps):
  1. cp server/versions/v1_10_0_to_v2_0_0/email_outbox_alembic.py migrations/versions/
  2. edit ``down_revision`` below to your deployment's current head (`flask db current`)
  3. flask db upgrade

Creates three tables (additive; no existing table is touched):
  * domain_events — transactional record of domain mutations (the outbox source)
  * email_templates — versioned notification templates with an enabled kill-switch
  * email_outbox — rendered, deliverable email rows drained by the worker

Three indexes are created explicitly (autogenerate cannot express the partial
predicates):
  * uq_domain_events_idempotency_key — UNIQUE (idempotency_key) WHERE NOT NULL
  * ix_domain_events_dispatch — (occurred_at) WHERE dispatched_at IS NULL;
    serves the dispatcher's undispatched scan
  * uq_email_outbox_dedupe_key — UNIQUE (dedupe_key) WHERE NOT NULL; the
    at-least-once delivery replay guard
plus the plain claim index ix_email_outbox_claim (status, next_attempt_at).

Revision ID: 4d3c2_email_outbox_v2_0_0
Revises: <CHANGE-ME — set to current head>
Create Date: 2026-07-10
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision = "4d3c2_email_outbox_v2_0_0"
down_revision = None  # CHANGE-ME: set to the deployment's current Alembic head
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "domain_events",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("actor_uuid", sa.String(), nullable=True),
        sa.Column("dispatched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("event_type", sa.String(), nullable=False),
        sa.Column("idempotency_key", sa.String(), nullable=True),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "payload_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True
        ),
        sa.Column("subject_type", sa.String(), nullable=False),
        sa.Column("subject_uuid", sa.String(), nullable=True),
        sa.Column("uuid", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_domain_events_idempotency_key",
        "domain_events",
        ["idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.create_index(
        "ix_domain_events_dispatch",
        "domain_events",
        ["occurred_at"],
        unique=False,
        postgresql_where=sa.text("dispatched_at IS NULL"),
    )

    op.create_table(
        "email_templates",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("body_text", sa.String(), nullable=False),
        sa.Column("created", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by_uuid", sa.String(), nullable=True),
        sa.Column(
            "enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False
        ),
        sa.Column("key", sa.String(), nullable=False),
        sa.Column(
            "metadata_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True
        ),
        sa.Column("modified", sa.DateTime(timezone=True), nullable=True),
        sa.Column("modified_by_uuid", sa.String(), nullable=True),
        sa.Column("subject", sa.String(), nullable=False),
        sa.Column("uuid", sa.String(), nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("key", name="constraint_email_templates_key"),
    )

    op.create_table(
        "email_outbox",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column(
            "attempts", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("dedupe_key", sa.String(), nullable=True),
        sa.Column("domain_event_id", sa.Integer(), nullable=False),
        sa.Column("error_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("provider_msg_id", sa.String(), nullable=True),
        sa.Column("recipient_email", sa.String(), nullable=True),
        sa.Column("recipient_people_uuid", sa.String(), nullable=True),
        sa.Column("rendered_body", sa.String(), nullable=True),
        sa.Column("rendered_subject", sa.String(), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "status",
            sa.Enum(
                "pending",
                "sending",
                "sent",
                "failed",
                "dead",
                "suppressed",
                name="enumemailoutboxstatus",
            ),
            nullable=False,
        ),
        sa.Column("uuid", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(["domain_event_id"], ["domain_events.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_email_outbox_domain_event_id",
        "email_outbox",
        ["domain_event_id"],
        unique=False,
    )
    op.create_index(
        "ix_email_outbox_claim",
        "email_outbox",
        ["status", "next_attempt_at"],
        unique=False,
    )
    op.create_index(
        "uq_email_outbox_dedupe_key",
        "email_outbox",
        ["dedupe_key"],
        unique=True,
        postgresql_where=sa.text("dedupe_key IS NOT NULL"),
    )


def downgrade():
    op.drop_index("uq_email_outbox_dedupe_key", table_name="email_outbox")
    op.drop_index("ix_email_outbox_claim", table_name="email_outbox")
    op.drop_index("ix_email_outbox_domain_event_id", table_name="email_outbox")
    op.drop_table("email_outbox")
    op.drop_table("email_templates")
    op.drop_index("ix_domain_events_dispatch", table_name="domain_events")
    op.drop_index("uq_domain_events_idempotency_key", table_name="domain_events")
    op.drop_table("domain_events")
    # The enum type is created implicitly by create_table; drop it explicitly.
    op.execute("DROP TYPE IF EXISTS enumemailoutboxstatus")
