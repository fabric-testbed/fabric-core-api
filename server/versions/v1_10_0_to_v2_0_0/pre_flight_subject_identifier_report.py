"""Pre-flight: report subject identifiers (sub) attached to more than one person.

Companion to user_subject_identifiers_sub_unique_alembic.py — that migration's
CREATE UNIQUE INDEX on user_subject_identifiers(sub) FAILS while any sub has
two owners. The known production source is a COmanage duplicate-CoPeople
enrollment attaching one OIDC sub to two people rows; operators reconcile by
merging/retiring the duplicate person, then re-run this report until it is
empty before upgrading.

Uses raw psycopg2 (no SQLAlchemy / Flask app) so it can be run against a live
deployment before the upgrade window. Read-only: queries
user_subject_identifiers and people. Writes markdown to stdout (caller
redirects).

Note: the existing (people_id, sub) unique constraint means any global
duplicate is necessarily CROSS-people — the same person cannot hold a sub
twice.

Required env vars (all already in .env on every deployment):
    POSTGRES_USER, POSTGRES_PASSWORD, POSTGRES_DB
    POSTGRES_SERVER (default 'database'), POSTGRES_PORT (default '5432')

Recommended invocation — run inside the live flask-server container so the
'database' hostname resolves on the internal Docker network and psycopg2 is
already installed:

    docker cp server/versions/v1_10_0_to_v2_0_0/pre_flight_subject_identifier_report.py \
        api-flask-server:/tmp/
    docker exec api-flask-server bash -lc \
        'source /code/.env && python /tmp/pre_flight_subject_identifier_report.py' \
        > subject_identifier_duplicates.md
"""

import os
import sys
from datetime import datetime, timezone

import psycopg2
import psycopg2.extras


def connect():
    return psycopg2.connect(
        host=os.getenv("POSTGRES_SERVER", "database"),
        port=os.getenv("POSTGRES_PORT", "5432"),
        dbname=os.environ["POSTGRES_DB"],
        user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
    )


def main():
    with (
        connect() as conn,
        conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur,
    ):
        cur.execute("""
            SELECT usi.sub, usi.people_id, p.uuid, p.display_name, p.preferred_email,
                   p.registered_on, p.active
            FROM user_subject_identifiers usi
            JOIN people p ON p.id = usi.people_id
            WHERE usi.sub IN (
                SELECT sub FROM user_subject_identifiers
                GROUP BY sub HAVING COUNT(*) > 1
            )
            ORDER BY usi.sub, usi.people_id
        """)
        rows = cur.fetchall()

    owners_by_sub = {}
    for row in rows:
        owners_by_sub.setdefault(row["sub"], []).append(row)

    out = [
        "# Duplicate Subject Identifier Report",
        "",
        "Generated: {0} (pre-flight for uq_user_subject_identifiers_sub)".format(
            datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        ),
        "",
        "| Sub | People ID | Person UUID | Display Name | Email | Registered | Active |",
        "|---|---|---|---|---|---|---|",
    ]
    for sub, owners in owners_by_sub.items():
        for owner in owners:
            out.append(
                "| {0} | {1} | {2} | {3} | {4} | {5} | {6} |".format(
                    sub,
                    owner["people_id"],
                    owner["uuid"],
                    owner["display_name"],
                    owner["preferred_email"],
                    owner["registered_on"],
                    owner["active"],
                )
            )

    out.append("")
    out.append(
        "**{0}** sub(s) attached to more than one person.".format(len(owners_by_sub))
    )
    if owners_by_sub:
        out.append("")
        out.append(
            "Reconcile every sub above (merge/retire the duplicate person) and "
            "re-run this report until it is empty BEFORE applying "
            "user_subject_identifiers_sub_unique_alembic.py."
        )
    out.append("")

    sys.stdout.write("\n".join(out))


if __name__ == "__main__":
    main()
