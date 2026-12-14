"""v2 step 13a: UNIQUE(people_id, fingerprint) on sshkeys

REFERENCE MIGRATION — each deployment owns its own Alembic chain (the repo's
``migrations/`` directory is gitignored and host-local), so this file is shipped
here to be copied into ``migrations/versions/`` at upgrade time.

WHY: the sshkeys PUT precheck has always enforced per-person fingerprint
uniqueness, but only in memory — two concurrent PUTs of the same key both pass
the precheck and both insert (the table's only unique constraint is
(public_key, people_id), and the same key material with a different comment
produces a different public_key string). A unique (people_id, fingerprint)
index closes that hole; the API surfaces the race as 409.

PRE-FLIGHT (low risk — duplicates require the concurrent-PUT race): confirm no
rows collide before upgrading; reconcile by deleting the newer duplicate row:

    SELECT people_id, fingerprint, COUNT(*), ARRAY_AGG(id ORDER BY id)
    FROM sshkeys GROUP BY people_id, fingerprint HAVING COUNT(*) > 1;

NOTE: the legacy module-level ``Index('idx_owner_fingerprint', ...)`` in the
ORM model was DETACHED (a bare Index with string column names never attaches to
the table), so no deployment actually has this index — autogenerate never saw
it and create_all never emitted it. The DROP INDEX IF EXISTS below is purely
defensive for a hand-created copy.

Operator procedure (see this directory's README.md):
  1. cp server/versions/v1_10_0_to_v2_0_0/sshkeys_fingerprint_unique_alembic.py migrations/versions/
  2. edit ``down_revision`` below to the immediately previous revision:
     ``8d2e1_user_sub_unique`` when staging all Step 13a migrations together,
     or the current deployment head after applying the user-sub migration
  3. flask db upgrade

Creates one index:
  * idx_owner_fingerprint — UNIQUE (people_id, fingerprint).

Revision ID: 8d2e2_sshkeys_fingerprint_uq
Revises: 8d2e1_user_sub_unique when staged as the Step 13a chain
Create Date: 2026-07-13
"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "8d2e2_sshkeys_fingerprint_uq"
down_revision = None  # CHANGE-ME: set per README.md Step 13a chain instructions
branch_labels = None
depends_on = None


def upgrade():
    op.execute("DROP INDEX IF EXISTS idx_owner_fingerprint")
    op.create_index(
        "idx_owner_fingerprint",
        "sshkeys",
        ["people_id", "fingerprint"],
        unique=True,
    )


def downgrade():
    # the legacy declaration was detached, so pre-13a schemas have NO copy of
    # this index - downgrade returns to that state
    op.drop_index("idx_owner_fingerprint", table_name="sshkeys")
