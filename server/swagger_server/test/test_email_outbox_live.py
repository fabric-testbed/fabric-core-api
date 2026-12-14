"""Live integration tests for step 10a against a real Postgres: the domain-
event -> email-outbox pipeline (same-transaction emit, worker dispatch/render,
SMTP drain with retry/backoff/dead-letter, dedupe, suppression, lease
recovery, retention FK ordering). SMTP is faked at the
``email_outbox_utils.smtplib`` seam (recording every send), so these prove the
DB half end-to-end without a mail server.

Run recipe::

    export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
    docker run --rm -d --name pg -e POSTGRES_PASSWORD="$PGPW" -p 5433:5432 postgres:17
    EMAIL_OUTBOX_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
        uv run pytest server/swagger_server/test/test_email_outbox_live.py -q
"""

import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from swagger_server.database.models.events import (
    DomainEvent,
    EmailOutbox,
    EmailTemplate,
    EnumEmailOutboxStatus,
)
from swagger_server.database.models.people import FabricPeople
from swagger_server.database.models.tasks import TaskDefinition, TaskRun
from swagger_server.database.retention import (
    purge_expired_domain_events,
    purge_expired_outbox_rows,
)
from swagger_server.response_code import email_outbox_utils
from swagger_server.response_code.events_utils import emit_domain_event
from swagger_server.response_code.task_monitor import (
    EMAIL_OUTBOX_SINGLETON_KEY,
    run_email_outbox_task,
)

_DSN = os.getenv("EMAIL_OUTBOX_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live email-outbox test requires EMAIL_OUTBOX_TEST_DSN (a reachable Postgres)",
)

_UTC = timezone.utc


class _FakeSMTP:
    sends = []
    raises = None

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
        if _FakeSMTP.raises is not None:
            raise _FakeSMTP.raises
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

    app = Flask("email_outbox_live_test")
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
        ("EMAIL_OUTBOX_BATCH_SIZE", "25"),
        ("EMAIL_OUTBOX_MAX_ATTEMPTS", "3"),
        ("EMAIL_OUTBOX_BACKOFF_BASE_SECONDS", "300"),
        ("EMAIL_OUTBOX_SEND_LEASE_SECONDS", "300"),
    ):
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(email_outbox_utils, "smtplib", SimpleNamespace(SMTP=_FakeSMTP))
    _FakeSMTP.sends = []
    _FakeSMTP.raises = None
    app, db = app_db
    with app.app_context():
        for model in (
            TaskRun,
            TaskDefinition,
            EmailOutbox,
            DomainEvent,
            EmailTemplate,
            FabricPeople,
        ):
            model.query.delete()
        db.session.commit()
        yield app, db


def _person(db, opted_out=False):
    person = FabricPeople(
        uuid=str(uuid4()),
        display_name="Recipient Person",
        preferred_email="recipient@live.test",
        receive_promotional_email=not opted_out,
        active=True,
        updated=datetime.now(_UTC),
        registered_on=datetime.now(_UTC),
    )
    db.session.add(person)
    return person


def _template(db, key="project_add_member", enabled=True):
    db.session.add(
        EmailTemplate(
            uuid=str(uuid4()),
            key=key,
            subject="[FABRIC] Project Add Member - {0}",
            body_text="{1} has added you as a member of project: {0}",
            enabled=enabled,
        )
    )


def _definition(db):
    db.session.add(
        TaskDefinition(
            uuid=str(uuid4()),
            name="email_outbox",
            description="Email Outbox",
            enabled=True,
            schedule_kind="interval",
            schedule_expr="60",
            singleton_key=EMAIL_OUTBOX_SINGLETON_KEY,
        )
    )


def _emit(person, promotional=False, dedupe_key=None, idempotency_key=None):
    return emit_domain_event(
        event_type="project_add_member",
        subject_type="projects",
        subject_uuid="prj-uuid",
        actor_uuid="actor-uuid",
        payload={
            "email": {
                "template_key": "project_add_member",
                "recipients": [
                    {"email": person.preferred_email, "people_uuid": person.uuid}
                ],
                "context": {
                    "project_info": "Proj (prj-uuid)",
                    "people_info": "Actor (actor-uuid)",
                },
                "promotional": promotional,
                "dedupe_key": dedupe_key,
            }
        },
        idempotency_key=idempotency_key,
    )


def test_emit_dispatch_drain_end_to_end(clean):
    app, db = clean
    with app.app_context():
        _template(db)
        _definition(db)
        person = _person(db)
        _emit(person)
        db.session.commit()  # the producer's commit makes event + state atomic

    run_email_outbox_task(app)

    with app.app_context():
        event = DomainEvent.query.one()
        assert event.dispatched_at is not None

        row = EmailOutbox.query.one()
        assert row.status == EnumEmailOutboxStatus.sent
        assert row.sent_at is not None
        assert row.attempts == 1
        assert row.rendered_subject == "[FABRIC] Project Add Member - Proj (prj-uuid)"
        assert row.recipient_email == "recipient@live.test"

        (send,) = _FakeSMTP.sends
        assert send[0] == "recipient@live.test"
        assert "Proj (prj-uuid)" in send[1]

        # failures-only recording: a clean fire leaves NO TaskRun churn
        assert TaskRun.query.count() == 0
        definition = TaskDefinition.query.filter_by(
            singleton_key=EMAIL_OUTBOX_SINGLETON_KEY
        ).one()
        assert definition.last_run_at is not None


def test_failed_send_retries_with_backoff_then_dead_letters(clean):
    app, db = clean
    with app.app_context():
        _template(db)
        person = _person(db)
        _emit(person)
        db.session.commit()

    _FakeSMTP.raises = RuntimeError("smtp rejected")
    email_outbox_utils_process = email_outbox_utils.process_email_outbox

    with app.app_context():
        email_outbox_utils_process()
        row = EmailOutbox.query.one()
        assert row.status == EnumEmailOutboxStatus.failed
        assert row.attempts == 1
        assert "smtp rejected" in row.error_json["error"]
        backoff = (row.next_attempt_at - datetime.now(_UTC)).total_seconds()
        assert 200 < backoff <= 300  # base * 2^(1-1) = 300s

        # force due and fail through the remaining attempts (max = 3)
        for expected_attempts in (2, 3):
            row.next_attempt_at = datetime.now(_UTC) - timedelta(seconds=1)
            db.session.commit()
            email_outbox_utils_process()
            row = EmailOutbox.query.one()
            assert row.attempts == expected_attempts
        assert row.status == EnumEmailOutboxStatus.dead
        assert _FakeSMTP.sends == []  # nothing ever delivered

        # a later fire ignores dead rows
        email_outbox_utils_process()
        assert EmailOutbox.query.one().status == EnumEmailOutboxStatus.dead


def test_dedupe_key_survives_crash_and_redispatch(clean):
    app, db = clean
    with app.app_context():
        _template(db)
        person = _person(db)
        _emit(person, dedupe_key="evt-1")
        db.session.commit()

        email_outbox_utils.dispatch_domain_events()
        assert EmailOutbox.query.count() == 1

        # simulate a crash after the rows were inserted but before the
        # dispatched_at stamp committed: re-dispatching must not duplicate
        event = DomainEvent.query.one()
        event.dispatched_at = None
        db.session.commit()
        email_outbox_utils.dispatch_domain_events()
        assert EmailOutbox.query.count() == 1
        assert DomainEvent.query.one().dispatched_at is not None


def test_event_idempotency_key_rejects_replay(clean):
    app, db = clean
    with app.app_context():
        _template(db)
        person = _person(db)
        _emit(person, idempotency_key="op-123")
        db.session.commit()
        _emit(person, idempotency_key="op-123")
        with pytest.raises(IntegrityError):
            db.session.commit()
        db.session.rollback()
        assert DomainEvent.query.count() == 1


def test_promotional_suppression_end_to_end(clean):
    app, db = clean
    with app.app_context():
        _template(db)
        person = _person(db, opted_out=True)
        _emit(person, promotional=True)
        db.session.commit()

        email_outbox_utils.process_email_outbox()

        row = EmailOutbox.query.one()
        assert row.status == EnumEmailOutboxStatus.suppressed
        assert "opted out" in row.error_json["reason"]
        assert row.rendered_subject is not None  # audit trail keeps the render
        assert _FakeSMTP.sends == []


def test_disabled_template_suppresses(clean):
    app, db = clean
    with app.app_context():
        _template(db, enabled=False)
        person = _person(db)
        _emit(person)
        db.session.commit()

        email_outbox_utils.process_email_outbox()

        row = EmailOutbox.query.one()
        assert row.status == EnumEmailOutboxStatus.suppressed
        assert row.error_json["reason"] == "template disabled"
        assert _FakeSMTP.sends == []


def test_expired_send_lease_recovers_then_delivers(clean):
    app, db = clean
    with app.app_context():
        _template(db)
        person = _person(db)
        _emit(person)
        db.session.commit()

        email_outbox_utils.dispatch_domain_events()
        # simulate a worker that died mid-send: claimed, lease expired
        row = EmailOutbox.query.one()
        row.status = EnumEmailOutboxStatus.sending
        row.attempts = 1
        row.next_attempt_at = datetime.now(_UTC) - timedelta(seconds=1)
        db.session.commit()

        email_outbox_utils.process_email_outbox()

        row = EmailOutbox.query.one()
        assert row.status == EnumEmailOutboxStatus.sent  # recovered AND delivered
        assert row.attempts == 2
        assert len(_FakeSMTP.sends) == 1


def test_expired_lease_past_max_attempts_dead_letters(clean):
    app, db = clean
    with app.app_context():
        _template(db)
        person = _person(db)
        _emit(person)
        db.session.commit()

        email_outbox_utils.dispatch_domain_events()
        row = EmailOutbox.query.one()
        row.status = EnumEmailOutboxStatus.sending
        row.attempts = 3  # == EMAIL_OUTBOX_MAX_ATTEMPTS in this fixture
        row.next_attempt_at = datetime.now(_UTC) - timedelta(seconds=1)
        db.session.commit()

        email_outbox_utils.process_email_outbox()

        row = EmailOutbox.query.one()
        assert row.status == EnumEmailOutboxStatus.dead
        assert _FakeSMTP.sends == []


def test_retention_respects_outbox_before_events_fk_order(clean):
    app, db = clean
    long_ago = datetime.now(_UTC) - timedelta(days=400)
    with app.app_context():
        _template(db)
        person = _person(db)
        _emit(person)
        db.session.commit()
        email_outbox_utils.process_email_outbox()

        event = DomainEvent.query.one()
        row = EmailOutbox.query.one()
        event.dispatched_at = long_ago
        row.sent_at = long_ago
        db.session.commit()

        # events with surviving outbox rows are never purged (FK + audit)
        assert purge_expired_domain_events(retention_days=365) == 0
        assert purge_expired_outbox_rows(retention_days=90) == 1
        assert purge_expired_domain_events(retention_days=365) == 1
        assert EmailOutbox.query.count() == 0
        assert DomainEvent.query.count() == 0
