"""Live integration tests for step 10c against a real Postgres: project
mutations' emit_project_email_event -> dispatch -> rendered outbox rows, with
real FabricPeople/FabricProjects rows. Proves the helper's payload renders
byte-identically to the legacy inline send_fabric_email, the promotional
opt-out gate (confirmed decision 3), and the first-ever creator notification
against the init_email_templates seed text (confirmed decision 4). SMTP is
faked at the ``email_outbox_utils.smtplib`` seam.

Run recipe::

    export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
    docker run --rm -d --name pg -e POSTGRES_PASSWORD="$PGPW" -p 5433:5432 postgres:17
    PROJECT_EVENTS_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
        uv run pytest server/swagger_server/test/test_project_events_live.py -q
"""

import ast
import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from swagger_server.database.models.events import (
    DomainEvent,
    EmailOutbox,
    EmailTemplate,
    EnumEmailOutboxStatus,
)
from swagger_server.database.models.people import FabricPeople
from swagger_server.database.models import projects
from swagger_server.database.models.projects import FabricProjects
from swagger_server.response_code import email_outbox_utils
from swagger_server.response_code.email_utils import EMAIL_TEMPLATES
from swagger_server.response_code.events_utils import emit_project_email_event

_DSN = os.getenv("PROJECT_EVENTS_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live project-events test requires PROJECT_EVENTS_TEST_DSN (a reachable Postgres)",
)

_UTC = timezone.utc


def _creator_seed_templates():
    """AST-extract MISSING_LEGACY_TEMPLATES from init_email_templates.py.

    The seed script imports the live app and cannot be imported here; reading
    its literal keeps this suite pinned to the ACTUAL deployed creator
    template text rather than a hand-maintained copy.
    """
    source = (
        Path(__file__).resolve().parents[1]
        / "database"
        / "utils"
        / "init_email_templates.py"
    ).read_text()
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "MISSING_LEGACY_TEMPLATES"
        ):
            return ast.literal_eval(node.value)
    raise AssertionError("MISSING_LEGACY_TEMPLATES not found in seed script")


class _FakeSMTP:
    sends = []

    def __init__(self, host, port, timeout=None):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def starttls(self):
        pass

    def login(self, user, password):
        pass

    def sendmail(self, from_email, to_email, message):
        _FakeSMTP.sends.append((to_email, message))


@pytest.fixture(scope="module")
def app_db():
    import importlib
    import pkgutil

    from flask import Flask

    from swagger_server.database.db import db
    import swagger_server.database.models as _models_pkg

    for _m in pkgutil.iter_modules(_models_pkg.__path__):
        importlib.import_module("swagger_server.database.models.{0}".format(_m.name))

    app = Flask("project_events_live_test")
    app.config["SQLALCHEMY_DATABASE_URI"] = _DSN
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    db.init_app(app)

    with app.app_context():
        db.Model.metadata.drop_all(bind=db.engine)  # a prior aborted run
        db.Model.metadata.create_all(bind=db.engine)
        yield app, db
        db.session.rollback()
        db.Model.metadata.drop_all(bind=db.engine)


@pytest.fixture()
def clean(app_db, monkeypatch):
    for key, value in (
        ("SMTP_SERVER", "smtp.live.test"),
        ("SMTP_PORT", "587"),
        ("SMTP_USER", "user"),
        ("SMTP_PASSWORD", "pw"),
        ("SMTP_FROM_EMAIL", "from@live.test"),
        ("SMTP_REPLY_TO_EMAIL", "noreply@live.test"),
        ("SERVICE_ACCOUNT_UUID", "svc-uuid"),
    ):
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(email_outbox_utils, "smtplib", SimpleNamespace(SMTP=_FakeSMTP))
    _FakeSMTP.sends = []
    app, db = app_db
    with app.app_context():
        # people<->project association rows first (raw query.delete() does
        # not cascade through the junction tables)
        for table in (
            projects.projects_creators,
            projects.projects_members,
            projects.projects_owners,
            projects.token_holders,
        ):
            db.session.execute(table.delete())
        for model in (
            EmailOutbox,
            DomainEvent,
            EmailTemplate,
            FabricProjects,
            FabricPeople,
        ):
            model.query.delete()
        db.session.commit()
        yield app, db


def _person(db, display_name, email, opted_out=False):
    person = FabricPeople(
        uuid=str(uuid4()),
        display_name=display_name,
        preferred_email=email,
        receive_promotional_email=not opted_out,
        active=True,
        updated=datetime.now(_UTC),
        registered_on=datetime.now(_UTC),
    )
    db.session.add(person)
    return person


def _project(db, name="Live Project"):
    project = FabricProjects(
        uuid=str(uuid4()),
        name=name,
        description="live 10c project",
        facility="FABRIC",
        created=datetime.now(_UTC),
    )
    db.session.add(project)
    return project


def _seed_template(db, key, template):
    db.session.add(
        EmailTemplate(
            uuid=str(uuid4()),
            key=key,
            subject=template["subject"],
            body_text=template["body"],
            enabled=True,
        )
    )


def test_member_add_renders_and_delivers_byte_identical_legacy_mail(clean):
    app, db = clean
    with app.app_context():
        _seed_template(db, "project_add_member", EMAIL_TEMPLATES["project_add_member"])
        project = _project(db)
        actor = _person(db, "Actor Person", "actor@live.test")
        member = _person(db, "Member Person", "member@live.test")
        db.session.flush()  # uuids assigned; emit inside the mutation txn
        project.project_members.append(member)
        emit_project_email_event(
            event_type="project_add_member",
            fab_project=project,
            recipient=member,
            actor=actor,
        )
        db.session.commit()  # membership + event atomic

        email_outbox_utils.process_email_outbox()

        # exactly what the legacy wrapper's queries + .format() produced
        project_info = "{0} ({1})".format(project.name, project.uuid)
        people_info = "{0} ({1})".format(actor.display_name, actor.uuid)
        legacy = EMAIL_TEMPLATES["project_add_member"]
        row = EmailOutbox.query.one()
        assert row.status == EnumEmailOutboxStatus.sent
        assert row.recipient_email == "member@live.test"
        assert row.rendered_subject == legacy["subject"].format(
            project_info, people_info, None
        )
        assert row.rendered_body == legacy["body"].format(
            project_info, people_info, None
        )
        (send,) = _FakeSMTP.sends
        assert send[0] == "member@live.test"

        event = DomainEvent.query.one()
        assert event.subject_type == "projects"
        assert event.subject_uuid == project.uuid
        assert event.actor_uuid == actor.uuid
        assert event.dispatched_at is not None
        assert event.idempotency_key is None


def test_opted_out_recipient_suppresses_project_mail(clean):
    app, db = clean
    with app.app_context():
        _seed_template(db, "project_add_member", EMAIL_TEMPLATES["project_add_member"])
        project = _project(db)
        actor = _person(db, "Actor Person", "actor@live.test")
        member = _person(db, "Opted Out", "optout@live.test", opted_out=True)
        db.session.flush()
        emit_project_email_event(
            event_type="project_add_member",
            fab_project=project,
            recipient=member,
            actor=actor,
        )
        db.session.commit()

        email_outbox_utils.process_email_outbox()

        row = EmailOutbox.query.one()
        assert row.status == EnumEmailOutboxStatus.suppressed
        assert "opted out" in row.error_json["reason"]
        assert row.rendered_subject is not None  # audit keeps the render
        assert _FakeSMTP.sends == []


def test_first_ever_creator_notification_delivers_from_seed_text(clean):
    app, db = clean
    creator_templates = _creator_seed_templates()
    with app.app_context():
        _seed_template(
            db, "project_add_creator", creator_templates["project_add_creator"]
        )
        project = _project(db)
        actor = _person(db, "Actor Person", "actor@live.test")
        creator = _person(db, "Creator Person", "creator@live.test")
        db.session.flush()
        emit_project_email_event(
            event_type="project_add_creator",
            fab_project=project,
            recipient=creator,
            actor=actor,
        )
        db.session.commit()

        email_outbox_utils.process_email_outbox()

        row = EmailOutbox.query.one()
        assert row.status == EnumEmailOutboxStatus.sent
        assert (
            row.rendered_subject
            == "[FABRIC] Project Add Creator - {0} ({1})".format(
                project.name, project.uuid
            )
        )
        assert row.rendered_body == (
            "{0} ({1}) has added you as a creator of project: {2} ({3})".format(
                actor.display_name, actor.uuid, project.name, project.uuid
            )
        )
        assert len(_FakeSMTP.sends) == 1


def test_service_account_actor_renders_legacy_string_end_to_end(clean):
    app, db = clean
    with app.app_context():
        _seed_template(db, "project_create", EMAIL_TEMPLATES["project_create"])
        project = _project(db)
        creator = _person(db, "Creator Person", "creator@live.test")
        db.session.flush()
        emit_project_email_event(
            event_type="project_create",
            fab_project=project,
            recipient=creator,
        )
        db.session.commit()

        email_outbox_utils.process_email_outbox()

        row = EmailOutbox.query.one()
        assert row.status == EnumEmailOutboxStatus.sent
        assert row.rendered_body == (
            "FABRIC Service Account (svc-uuid) has created project: {0} ({1})".format(
                project.name, project.uuid
            )
        )
        event = DomainEvent.query.one()
        assert event.actor_uuid == "svc-uuid"
