"""v2 step 13a: global UNIQUE(sub) on user_subject_identifiers

REFERENCE MIGRATION — each deployment owns its own Alembic chain (the repo's
``migrations/`` directory is gitignored and host-local), so this file is shipped
here to be copied into ``migrations/versions/`` at upgrade time.

WHY: people_controller (services-auth lookup) and check_cookie resolve a person
FROM a bare ``sub`` — that is only sound when a sub has exactly one owner. The
existing constraint is only (people_id, sub), so a COmanage duplicate-CoPeople
enrollment can attach the same sub to two people rows and the resolver silently
picks one.

PRE-FLIGHT (REQUIRED): duplicate subs make CREATE UNIQUE INDEX fail. Run the
duplicate report FIRST and reconcile every listed sub (merge/retire the
duplicate person via the operator runbook) before upgrading:

    docker cp server/versions/v1_10_0_to_v2_0_0/pre_flight_subject_identifier_report.py \
        api-flask-server:/tmp/
    docker exec api-flask-server bash -lc \
        'source /code/.env && python /tmp/pre_flight_subject_identifier_report.py' \
        > subject_identifier_duplicates.md

CONCURRENTLY: the login path writes this table on every enrollment/sub change,
so the index is built without blocking writers. CREATE INDEX CONCURRENTLY
cannot run inside a transaction — the migration uses an autocommit block. If
the concurrent build fails partway (e.g. a duplicate appeared between the
pre-flight and the build), PostgreSQL leaves an INVALID index behind; drop it
(``DROP INDEX CONCURRENTLY uq_user_subject_identifiers_sub``), re-run the
pre-flight reconciliation, and upgrade again.

Operator procedure (see this directory's README.md):
  1. run the pre-flight report; reconcile any duplicates it lists
  2. cp server/versions/v1_10_0_to_v2_0_0/user_subject_identifiers_sub_unique_alembic.py migrations/versions/
  3. edit ``down_revision`` below to your deployment's current head (`flask db current`)
  4. if staging all Step 13a migrations together, chain the remaining three
     migrations after this revision exactly as shown in README.md
  5. flask db upgrade

Creates one index:
  * uq_user_subject_identifiers_sub — UNIQUE (sub); global, whole table.

Revision ID: 8d2e1_user_sub_unique
Revises: <CHANGE-ME - set to current deployment head>
Create Date: 2026-07-13
"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "8d2e1_user_sub_unique"
down_revision = None  # CHANGE-ME: set to the deployment's current Alembic head
branch_labels = None
depends_on = None


def upgrade():
    with op.get_context().autocommit_block():
        op.create_index(
            "uq_user_subject_identifiers_sub",
            "user_subject_identifiers",
            ["sub"],
            unique=True,
            postgresql_concurrently=True,
        )


def downgrade():
    with op.get_context().autocommit_block():
        op.drop_index(
            "uq_user_subject_identifiers_sub",
            table_name="user_subject_identifiers",
            postgresql_concurrently=True,
        )
