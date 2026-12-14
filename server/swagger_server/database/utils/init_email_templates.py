"""Seed the email_templates table (step 10a). Idempotent: INSERT-if-missing
by template key only -- an operator-edited subject/body/enabled is NEVER
overwritten by a re-run (unlike the task seeds, templates are operator-owned
content, not configuration derived from env).

Seeds every legacy ``email_utils.EMAIL_TEMPLATES`` entry verbatim (so
outbox-rendered mail stays byte-identical to what the legacy inline sends
produced; SKE converted in 10b, project/personnel producers in 10c) plus the
two creator templates the legacy dict never had -- ``project_add_creator`` /
``project_remove_creator`` call sites existed since v1.10.0 but silently
never sent because the wrapper dropped unknown template keys. They are seeded
ENABLED (confirmed decision): since 10c these creator notifications actually
deliver, a user-visible change.

Run AFTER ``flask db upgrade`` (the email_templates table must exist):

    python -m server.swagger_server.database.utils.init_email_templates
"""

from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy.dialects.postgresql import insert

from swagger_server.__main__ import app, db
from swagger_server.api_logger import consoleLogger
from swagger_server.database.models.events import EmailTemplate
from swagger_server.response_code.email_utils import EMAIL_TEMPLATES

# Templates whose call sites exist but the legacy dict never defined (the
# never-sent creator notifications); same phrasing family as member/owner.
MISSING_LEGACY_TEMPLATES = {
    "project_add_creator": {
        "subject": "[FABRIC] Project Add Creator - {0}",
        "body": "{1} has added you as a creator of project: {0}",
    },
    "project_remove_creator": {
        "subject": "[FABRIC] Project Remove Creator - {0}",
        "body": "{1} has removed you as a creator of project: {0}",
    },
}


def seed_email_templates() -> None:
    """Insert any missing email_templates rows (never updates existing)."""
    templates = {**EMAIL_TEMPLATES, **MISSING_LEGACY_TEMPLATES}
    for key in sorted(templates):
        template = templates[key]
        stmt = (
            insert(EmailTemplate.__table__)
            .values(
                created=datetime.now(timezone.utc),
                body_text=template["body"],
                enabled=True,
                key=key,
                subject=template["subject"],
                uuid=str(uuid4()),
                version=1,
            )
            .on_conflict_do_nothing(index_elements=["key"])
        )
        result = db.session.execute(stmt)
        if result.rowcount:
            consoleLogger.info(
                "CREATE: entry in 'email_templates' table for key: {0}".format(key)
            )
    db.session.commit()


if __name__ == "__main__":
    app.app_context().push()

    consoleLogger.info("seed email_templates table")
    seed_email_templates()
