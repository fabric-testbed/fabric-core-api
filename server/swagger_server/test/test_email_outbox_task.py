"""DB-free tests for step 10a: the domain-event + email-outbox engine
(emit helper, dispatch row-shaping, hardened SMTP senders, worker executor).

The engine modules (events_utils / email_outbox_utils / email_utils) live on
lean import paths and are imported directly. End-to-end dispatch/drain against
real Postgres is proven by test_email_outbox_live.py.
"""

from types import SimpleNamespace

import pytest

from swagger_server.response_code import (
    email_outbox_utils,
    email_utils,
    events_utils,
    run_now,
    task_monitor,
)
from swagger_server.database.models.events import EnumEmailOutboxStatus


# ---------------------------------------------------------------------------
# Executor registry + dispatch
# ---------------------------------------------------------------------------


def test_email_outbox_registered_for_run_now_and_periodic_scheduling():
    key = task_monitor.EMAIL_OUTBOX_SINGLETON_KEY
    assert run_now.TASK_EXECUTORS[key] is task_monitor.run_email_outbox_task
    assert task_monitor.PERIODIC_TASK_EXECUTORS[key] is (
        task_monitor.run_email_outbox_task
    )


def test_run_email_outbox_task_dispatches_failures_only_recording(monkeypatch):
    calls = []
    monkeypatch.setattr(
        task_monitor,
        "_run_task_recording_failures",
        lambda app, singleton_key, task_fn, task_label: calls.append(
            (app, singleton_key, task_fn, task_label)
        ),
    )
    sentinel_app = object()
    task_monitor.run_email_outbox_task(sentinel_app)
    assert calls == [
        (
            sentinel_app,
            task_monitor.EMAIL_OUTBOX_SINGLETON_KEY,
            task_monitor.process_email_outbox,
            "EMAIL_OUTBOX",
        )
    ]


# ---------------------------------------------------------------------------
# emit_domain_event: stages in the caller's session, NEVER commits
# ---------------------------------------------------------------------------


def test_emit_domain_event_adds_to_session_without_commit():
    added = []
    session = SimpleNamespace(add=added.append)  # no commit attribute AT ALL

    event = events_utils.emit_domain_event(
        event_type="project_create",
        subject_type=events_utils.SUBJECT_PROJECTS,
        subject_uuid="prj-uuid",
        actor_uuid="usr-uuid",
        payload={"email": {"template_key": "project_create"}},
        idempotency_key="idem-1",
        session=session,
    )

    assert added == [event]
    assert event.event_type == "project_create"
    assert event.subject_type == "projects"
    assert event.subject_uuid == "prj-uuid"
    assert event.actor_uuid == "usr-uuid"
    assert event.idempotency_key == "idem-1"
    assert event.payload_json == {"email": {"template_key": "project_create"}}
    assert event.uuid
    assert event.dispatched_at is None  # undispatched until the worker fans out


# ---------------------------------------------------------------------------
# Hardened SMTP senders
# ---------------------------------------------------------------------------


class _FakeSMTP:
    instances = []

    def __init__(self, host, port, timeout=None):
        self.host, self.port, self.timeout = host, port, timeout
        self.calls = []
        self.exited = False
        self.fail_on_sendmail = None
        _FakeSMTP.instances.append(self)

    def __enter__(self):
        self.calls.append("enter")
        return self

    def __exit__(self, *exc_info):
        self.exited = True
        self.calls.append("exit")
        return False

    def starttls(self):
        self.calls.append("starttls")

    def login(self, user, password):
        self.calls.append(("login", user))

    def sendmail(self, from_email, to_email, message):
        if self.fail_on_sendmail is not None:
            raise self.fail_on_sendmail
        self.calls.append(("sendmail", from_email, to_email))


@pytest.fixture()
def smtp_env(monkeypatch):
    monkeypatch.setenv("SMTP_SERVER", "smtp.test")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("SMTP_USER", "user")
    monkeypatch.setenv("SMTP_PASSWORD", "pw")
    monkeypatch.setenv("SMTP_FROM_EMAIL", "from@test")
    monkeypatch.setenv("SMTP_REPLY_TO_EMAIL", "noreply@test")
    _FakeSMTP.instances = []


def test_send_rendered_email_uses_context_manager_timeout_and_tls(
    smtp_env, monkeypatch
):
    monkeypatch.setattr(email_outbox_utils, "smtplib", SimpleNamespace(SMTP=_FakeSMTP))
    email_outbox_utils.send_rendered_email(to_email="to@test", subject="s", body="b")
    (smtp,) = _FakeSMTP.instances
    assert smtp.timeout == email_outbox_utils.SMTP_SEND_TIMEOUT_SECONDS
    assert smtp.calls == [
        "enter",
        "starttls",
        ("login", "user"),
        ("sendmail", "from@test", "to@test"),
        "exit",
    ]


def test_send_rendered_email_raises_on_failure_so_outbox_records(smtp_env, monkeypatch):
    class _Boom(_FakeSMTP):
        def sendmail(self, *args):
            raise RuntimeError("smtp rejected")

    monkeypatch.setattr(email_outbox_utils, "smtplib", SimpleNamespace(SMTP=_Boom))
    with pytest.raises(RuntimeError, match="smtp rejected"):
        email_outbox_utils.send_rendered_email(
            to_email="to@test", subject="s", body="b"
        )
    (smtp,) = _FakeSMTP.instances
    assert smtp.exited  # the context manager still closed the connection


def test_legacy_request_path_senders_are_retired():
    # step 10c removed the last inline call sites, so the legacy senders (and
    # their swallow-and-log semantics) must stay gone -- the outbox's raising
    # send_rendered_email is the ONLY SMTP path. EMAIL_TEMPLATES survives as
    # the email_templates seed source.
    for retired in ("send_fabric_email", "core_api_send_email", "SMTP_CONFIG"):
        assert not hasattr(email_utils, retired), (
            "retired legacy sender reappeared: email_utils.{0}".format(retired)
        )
    assert not hasattr(email_utils, "smtplib")
    assert isinstance(email_utils.EMAIL_TEMPLATES, dict)
    assert "project_create" in email_utils.EMAIL_TEMPLATES


# ---------------------------------------------------------------------------
# Dispatch row-shaping: rendering, suppression, dedupe
# ---------------------------------------------------------------------------


def _template(enabled=True, key="project_add_member"):
    return SimpleNamespace(
        key=key,
        enabled=enabled,
        subject="[FABRIC] Project Add Member - {0}",
        body_text="{1} has added you as a member of project: {0}",
    )


def _email(promotional=False, dedupe_key=None):
    return {
        "template_key": "project_add_member",
        "context": {
            "project_info": "Proj (prj-uuid)",
            "people_info": "Actor (usr-uuid)",
        },
        "promotional": promotional,
        "dedupe_key": dedupe_key,
    }


_EVENT = SimpleNamespace(id=7)
_RECIPIENT = {"email": "member@test", "people_uuid": "member-uuid"}


def test_dispatch_renders_byte_identical_to_legacy_wrapper():
    values = email_outbox_utils._outbox_row_values(
        _EVENT, _email(), _RECIPIENT, _template()
    )
    # exactly what the legacy send_fabric_email would have produced
    assert values["rendered_subject"] == "[FABRIC] Project Add Member - Proj (prj-uuid)"
    assert values["rendered_body"] == (
        "Actor (usr-uuid) has added you as a member of project: Proj (prj-uuid)"
    )
    assert values["status"] == EnumEmailOutboxStatus.pending
    assert values["domain_event_id"] == 7
    assert values["recipient_email"] == "member@test"
    assert values["dedupe_key"] is None


def test_dispatch_dedupe_key_is_recipient_scoped():
    values = email_outbox_utils._outbox_row_values(
        _EVENT, _email(dedupe_key="evt-base"), _RECIPIENT, _template()
    )
    assert values["dedupe_key"] == "evt-base:member-uuid"


def test_dispatch_suppresses_on_missing_template():
    values = email_outbox_utils._outbox_row_values(
        _EVENT, _email(), _RECIPIENT, template=None
    )
    assert values["status"] == EnumEmailOutboxStatus.suppressed
    assert values["error_json"]["reason"] == "template missing"
    assert values["rendered_subject"] is None


def test_dispatch_suppresses_on_disabled_template():
    values = email_outbox_utils._outbox_row_values(
        _EVENT, _email(), _RECIPIENT, _template(enabled=False)
    )
    assert values["status"] == EnumEmailOutboxStatus.suppressed
    assert values["error_json"]["reason"] == "template disabled"
    # still rendered, for the audit trail
    assert values["rendered_subject"] is not None


def test_dispatch_suppresses_on_unresolved_recipient():
    values = email_outbox_utils._outbox_row_values(
        _EVENT, _email(), {"email": None, "people_uuid": "x"}, _template()
    )
    assert values["status"] == EnumEmailOutboxStatus.suppressed
    assert values["error_json"]["reason"] == "recipient email unresolved"


def test_dispatch_promotional_gate_respects_opt_out(monkeypatch):
    monkeypatch.setattr(
        email_outbox_utils, "_recipient_opted_out", lambda people_uuid: True
    )
    suppressed = email_outbox_utils._outbox_row_values(
        _EVENT, _email(promotional=True), _RECIPIENT, _template()
    )
    assert suppressed["status"] == EnumEmailOutboxStatus.suppressed
    assert "opted out" in suppressed["error_json"]["reason"]

    # non-promotional mail (e.g. SSH-expiry warnings) ignores the flag
    operational = email_outbox_utils._outbox_row_values(
        _EVENT, _email(promotional=False), _RECIPIENT, _template()
    )
    assert operational["status"] == EnumEmailOutboxStatus.pending


def test_dispatch_promotional_gate_sends_when_not_opted_out(monkeypatch):
    monkeypatch.setattr(
        email_outbox_utils, "_recipient_opted_out", lambda people_uuid: False
    )
    values = email_outbox_utils._outbox_row_values(
        _EVENT, _email(promotional=True), _RECIPIENT, _template()
    )
    assert values["status"] == EnumEmailOutboxStatus.pending
