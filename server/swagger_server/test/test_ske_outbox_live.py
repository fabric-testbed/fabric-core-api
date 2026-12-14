"""Live integration tests for step 10b against a real Postgres: the SSH-key
expiry check as an idempotent, dedupe-keyed domain-event producer feeding the
step-10a email outbox. SMTP is faked at the ``email_outbox_utils.smtplib``
seam.

These prove what the DB-free tests (test_ske_outbox_task.py) cannot:

  * run_ske_task emits ONE domain event per key per warning window and records
    a succeeded TaskRun (full recording, daily cadence);
  * a re-fire (restart / run-now overlap) emits NOTHING new -- the idempotency
    key makes the check safe at any cadence, which is what let SKE join the
    generic scheduler and retire the tracker-anchored special case;
  * the outbox renders and delivers the warning BYTE-IDENTICAL to the legacy
    inline send_fabric_email path;
  * add_periodic_definition_jobs schedules SKE from its REAL catalog row.

Run recipe::

    export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
    docker run --rm -d --name pg -e POSTGRES_PASSWORD="$PGPW" -p 5433:5432 postgres:17
    SKE_OUTBOX_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
        uv run pytest server/swagger_server/test/test_ske_outbox_live.py -q
"""

import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from apscheduler.schedulers.blocking import BlockingScheduler

from swagger_server import worker
from swagger_server.database.models.events import (
    DomainEvent,
    EmailOutbox,
    EmailTemplate,
    EnumEmailOutboxStatus,
)
from swagger_server.database.models.people import FabricPeople
from swagger_server.database.models.sshkeys import EnumSshKeyTypes, FabricSshKeys
from swagger_server.database.models.tasks import (
    EnumTaskRunStatus,
    TaskDefinition,
    TaskRun,
)
from swagger_server.response_code import email_outbox_utils
from swagger_server.response_code.email_utils import EMAIL_TEMPLATES
from swagger_server.response_code.task_monitor import (
    SKE_SINGLETON_KEY,
    run_ske_task,
)

_DSN = os.getenv("SKE_OUTBOX_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live SKE-outbox test requires SKE_OUTBOX_TEST_DSN (a reachable Postgres)",
)

_UTC = timezone.utc
_SERVICE_UUID = "svc-0000-0000-0001"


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

    app = Flask("ske_outbox_live_test")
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
        ("SERVICE_ACCOUNT_UUID", _SERVICE_UUID),
        ("SMTP_SERVER", "smtp.live.test"),
        ("SMTP_PORT", "587"),
        ("SMTP_USER", "user"),
        ("SMTP_PASSWORD", "pw"),
        ("SMTP_FROM_EMAIL", "from@live.test"),
        ("SMTP_REPLY_TO_EMAIL", "noreply@live.test"),
    ):
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(email_outbox_utils, "smtplib", SimpleNamespace(SMTP=_FakeSMTP))
    _FakeSMTP.sends = []
    app, db = app_db
    with app.app_context():
        for model in (
            TaskRun,
            TaskDefinition,
            EmailOutbox,
            DomainEvent,
            EmailTemplate,
            FabricSshKeys,
            FabricPeople,
        ):
            model.query.delete()
        db.session.commit()
        yield app, db


def _seed(db, expires_in_days=30.5):
    person = FabricPeople(
            uuid=str(uuid4()),
            display_name="Key Owner",
            preferred_email="owner@live.test",
            active=True,
            updated=datetime.now(_UTC),
            registered_on=datetime.now(_UTC),
    )
    db.session.add(person)
    db.session.flush()
    key = FabricSshKeys(
        uuid=str(uuid4()),
        comment="ske live key",
        active=True,
        expires_on=datetime.now(_UTC) + timedelta(days=expires_in_days),
        fabric_key_type=EnumSshKeyTypes.sliver,
        public_key="AAAA-{0}".format(uuid4()),
        ssh_key_type="ecdsa-sha2-nistp256",
        people_id=person.id,
    )
    db.session.add(key)
    for template_key in (
        "people_sshkey_expiry_30_day",
        "people_sshkey_expiry_7_day",
        "people_sshkey_expiry_1_day",
    ):
        db.session.add(
            EmailTemplate(
                uuid=str(uuid4()),
                key=template_key,
                subject=EMAIL_TEMPLATES[template_key]["subject"],
                body_text=EMAIL_TEMPLATES[template_key]["body"],
                enabled=True,
            )
        )
    db.session.add(
        TaskDefinition(
            uuid=str(uuid4()),
            name="ssh_key_expiry",
            description="SSH Key Expiry",
            enabled=True,
            schedule_kind="interval",
            schedule_expr="86400",
            singleton_key=SKE_SINGLETON_KEY,
        )
    )
    db.session.commit()
    return key, person


def test_run_ske_task_emits_once_and_records(clean):
    app, db = clean
    with app.app_context():
        key, _person = _seed(db)
        key_uuid, expires_on = key.uuid, key.expires_on

    run_ske_task(app)
    run_ske_task(app)  # re-fire (restart / run-now overlap): must emit nothing

    with app.app_context():
        event = DomainEvent.query.one()  # exactly ONE despite two fires
        assert event.event_type == "people_sshkey_expiry_30_day"
        assert event.subject_uuid == key_uuid
        assert event.actor_uuid == _SERVICE_UUID
        assert event.idempotency_key == (
            "people_sshkey_expiry_30_day:{0}:{1}".format(
                key_uuid, expires_on.isoformat()
            )
        )
        # full recording: both fires succeeded (idempotence is the point)
        runs = TaskRun.query.all()
        assert len(runs) == 2
        assert all(r.status == EnumTaskRunStatus.succeeded for r in runs)


def test_outbox_delivers_byte_identical_legacy_mail(clean):
    app, db = clean
    with app.app_context():
        key, _person = _seed(db)
        key_uuid = key.uuid

    run_ske_task(app)

    with app.app_context():
        email_outbox_utils.process_email_outbox()

        row = EmailOutbox.query.one()
        assert row.status == EnumEmailOutboxStatus.sent
        assert row.recipient_email == "owner@live.test"

        # exactly what the legacy send_fabric_email would have rendered
        people_info = "FABRIC Service Account ({0})".format(_SERVICE_UUID)
        sshkey_info = "sliver key - ske live key ({0})".format(key_uuid)
        legacy = EMAIL_TEMPLATES["people_sshkey_expiry_30_day"]
        assert row.rendered_subject == legacy["subject"].format(
            None, people_info, sshkey_info
        )
        assert row.rendered_body == legacy["body"].format(
            None, people_info, sshkey_info
        )

        (send,) = _FakeSMTP.sends
        assert send[0] == "owner@live.test"


def test_key_outside_windows_emits_nothing(clean):
    app, db = clean
    with app.app_context():
        _seed(db, expires_in_days=15)  # between the 7- and 30-day windows

    run_ske_task(app)

    with app.app_context():
        assert DomainEvent.query.count() == 0


def test_ske_scheduled_generically_from_real_catalog_row(clean):
    app, db = clean
    with app.app_context():
        _seed(db)

    scheduler = BlockingScheduler(timezone="UTC")
    worker.add_periodic_definition_jobs(scheduler, app)
    jobs = {job.id: job for job in scheduler.get_jobs()}
    ske_job = jobs["task_definition:{0}".format(SKE_SINGLETON_KEY)]
    assert ske_job.trigger.interval.total_seconds() == 86400
    assert ske_job.next_run_time is not None  # fire-at-boot safe now
