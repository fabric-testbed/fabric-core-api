"""API-level tests for the step 10d /admin/email/templates + /admin/email/outbox
operations, driven through the REAL Connexion app (spec routing, parameter
validation, the login_or_token_required gate, and the response_code handlers)
against a real Postgres.

Auth is exercised with the step-6 static service tokens, which need no COmanage
and no people tables:

  * no credentials      -> 401 from login_or_token_required
  * READONLY bearer     -> 403 from the in-body facility-operator/services gate
  * SERVICES bearer     -> authorized (operator-equivalent)

Skips cleanly unless a reachable DSN is provided via ADMIN_EMAIL_TEST_DSN.
Environment for the app import is seeded from env.template with the DSN's
Postgres coordinates and throwaway static tokens overriding the placeholders.
Creates ONLY the domain_events / email_templates / email_outbox tables on the
target DB and drops them on teardown::

    export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
    docker run --rm -d --name pg -e POSTGRES_PASSWORD="$PGPW" -p 5433:5432 postgres:17
    ADMIN_EMAIL_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
        uv run pytest server/swagger_server/test/test_admin_email_api_live.py -q
"""

import json
import os
import shlex
from datetime import datetime, timedelta, timezone

import pytest

_DSN = os.getenv("ADMIN_EMAIL_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live admin-email API test requires ADMIN_EMAIL_TEST_DSN (a reachable Postgres)",
)

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_THIS_DIR)))

_SERVICES_TOKEN = "test-services-token-10d"
_READONLY_TOKEN = "test-readonly-token-10d"

_BASE_TIME = datetime(2026, 7, 10, 12, 0, 0, tzinfo=timezone.utc)


def _load_env_template():
    """Seed os.environ from env.template without overwriting anything set."""
    path = os.path.join(_REPO_ROOT, "env.template")
    with open(path) as fh:
        for raw in fh:
            try:
                parts = shlex.split(raw, comments=True)
            except ValueError:
                continue
            if len(parts) != 2 or parts[0] != "export" or "=" not in parts[1]:
                continue
            key, _, value = parts[1].partition("=")
            os.environ.setdefault(key, value)


def _configure_environment():
    from sqlalchemy.engine import make_url

    url = make_url(_DSN)
    _load_env_template()
    os.environ["POSTGRES_USER"] = url.username or "postgres"
    os.environ["POSTGRES_PASSWORD"] = url.password or ""
    os.environ["POSTGRES_SERVER"] = url.host or "127.0.0.1"
    os.environ["POSTGRES_PORT"] = str(url.port or 5432)
    os.environ["POSTGRES_DB"] = url.database or "postgres"
    os.environ["SERVICES_AUTHORIZATION_TOKEN"] = _SERVICES_TOKEN
    os.environ["READONLY_AUTHORIZATION_TOKEN"] = _READONLY_TOKEN
    # never let the remaining static token collide with the test tokens
    os.environ["ANSIBLE_AUTHORIZATION_TOKEN"] = "test-ansible-token-unused"


@pytest.fixture(scope="module")
def api():
    """(flask_app, db) with the email outbox tables created on the target DB."""
    _configure_environment()

    from swagger_server.__main__ import app as flask_app
    from swagger_server.database.db import db
    from swagger_server.database.models.events import (
        DomainEvent,
        EmailOutbox,
        EmailTemplate,
    )
    from sqlalchemy import text

    def _drop():
        EmailOutbox.__table__.drop(bind=db.engine, checkfirst=True)
        DomainEvent.__table__.drop(bind=db.engine, checkfirst=True)
        EmailTemplate.__table__.drop(bind=db.engine, checkfirst=True)
        db.session.execute(text("DROP TYPE IF EXISTS enumemailoutboxstatus"))
        db.session.commit()

    with flask_app.app_context():
        _drop()  # clean slate in case a prior run aborted mid-way
        DomainEvent.__table__.create(bind=db.engine)
        EmailTemplate.__table__.create(bind=db.engine)
        EmailOutbox.__table__.create(bind=db.engine)
    yield flask_app, db
    with flask_app.app_context():
        _drop()


def _seed(db):
    """Three templates, two events, six outbox rows (one per status)."""
    from swagger_server.database.models.events import (
        DomainEvent,
        EmailOutbox,
        EmailTemplate,
        EnumEmailOutboxStatus,
    )

    db.session.query(EmailOutbox).delete()
    db.session.query(DomainEvent).delete()
    db.session.query(EmailTemplate).delete()
    db.session.commit()

    templates = [
        EmailTemplate(
            uuid="tmpl-uuid-add",
            key="project_add_member",
            subject="FABRIC: added to project {0}",
            body_text="Hello {1}, you were added to project {0}.",
            enabled=True,
            version=1,
        ),
        EmailTemplate(
            uuid="tmpl-uuid-create",
            key="project_create",
            subject="FABRIC: new project {0}",
            body_text="Hello {1}, your project {0} is ready.",
            enabled=True,
            version=1,
        ),
        EmailTemplate(
            uuid="tmpl-uuid-remove",
            key="project_remove_member",
            subject="FABRIC: removed from project {0}",
            body_text="Hello {1}, you were removed from project {0}.",
            enabled=False,
            version=3,
        ),
    ]
    db.session.add_all(templates)

    ev_create = DomainEvent(
        uuid="ev-uuid-create",
        event_type="project_create",
        subject_type="projects",
        subject_uuid="proj-uuid-1",
    )
    ev_add = DomainEvent(
        uuid="ev-uuid-add",
        event_type="project_add_member",
        subject_type="projects",
        subject_uuid="proj-uuid-1",
    )
    db.session.add_all([ev_create, ev_add])
    db.session.commit()

    def _row(idx, uuid, event, status, **kwargs):
        defaults = dict(
            uuid=uuid,
            domain_event_id=event.id,
            status=status,
            attempts=0,
            created_at=_BASE_TIME + timedelta(minutes=idx),
            next_attempt_at=_BASE_TIME + timedelta(minutes=idx),
            recipient_email="user{0}@example.com".format(idx),
            recipient_people_uuid="people-uuid-{0}".format(idx),
            rendered_subject="subject {0}".format(idx),
            rendered_body="body {0}".format(idx),
        )
        defaults.update(kwargs)
        return EmailOutbox(**defaults)

    rows = [
        _row(
            0,
            "row-pending",
            ev_create,
            EnumEmailOutboxStatus.pending,
            recipient_email="alice@example.com",
        ),
        _row(
            1,
            "row-failed",
            ev_create,
            EnumEmailOutboxStatus.failed,
            recipient_email="bob@example.com",
            attempts=2,
            error_json={"error": "SMTPException('boom')", "attempts": 2},
        ),
        _row(
            2,
            "row-dead",
            ev_add,
            EnumEmailOutboxStatus.dead,
            attempts=5,
            error_json={"error": "SMTPException('boom')", "attempts": 5},
        ),
        _row(
            3,
            "row-sent",
            ev_add,
            EnumEmailOutboxStatus.sent,
            sent_at=_BASE_TIME + timedelta(minutes=3),
        ),
        _row(
            4,
            "row-suppressed-rendered",
            ev_create,
            EnumEmailOutboxStatus.suppressed,
            error_json={
                "reason": "suppressed by administrator",
                "by": "token-services",
            },
        ),
        _row(
            5,
            "row-suppressed-unrendered",
            ev_add,
            EnumEmailOutboxStatus.suppressed,
            rendered_subject=None,
            rendered_body=None,
            error_json={"reason": "template missing", "template_key": "nope"},
        ),
        _row(
            -1,
            "row-suppressed-optout",
            ev_add,
            EnumEmailOutboxStatus.suppressed,
            error_json={"reason": "recipient opted out (receive_promotional_email)"},
        ),
    ]
    db.session.add_all(rows)
    db.session.commit()


def _get_json(response):
    return json.loads(response.data)


def _services_headers():
    return {"Authorization": "Bearer {0}".format(_SERVICES_TOKEN)}


def _readonly_headers():
    return {"Authorization": "Bearer {0}".format(_READONLY_TOKEN)}


def _outbox_row(db, uuid):
    from swagger_server.database.models.events import EmailOutbox

    db.session.expire_all()
    return EmailOutbox.query.filter_by(uuid=uuid).one()


def _template_row(db, key):
    from swagger_server.database.models.events import EmailTemplate

    db.session.expire_all()
    return EmailTemplate.query.filter_by(key=key).one()


# ---------------------------------------------------------------------------
# AuthN / AuthZ
# ---------------------------------------------------------------------------


def test_admin_email_operations_require_authentication(api):
    flask_app, _db = api
    client = flask_app.test_client()
    assert client.get("/admin/email/templates").status_code == 401
    assert client.get("/admin/email/templates/project_create").status_code == 401
    assert (
        client.patch(
            "/admin/email/templates/project_create", json={"enabled": False}
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/admin/email/templates/project_create/preview", json={}
        ).status_code == 401
    )
    assert client.get("/admin/email/outbox").status_code == 401
    assert client.get("/admin/email/outbox/row-pending").status_code == 401
    assert client.post("/admin/email/outbox/row-failed/retry").status_code == 401
    assert client.post("/admin/email/outbox/row-pending/suppress").status_code == 401
    assert (
        client.post("/admin/email/outbox/row-suppressed-rendered/resume").status_code
        == 401
    )


def test_admin_email_operations_forbid_non_operator(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()
    headers = _readonly_headers()
    assert client.get("/admin/email/templates", headers=headers).status_code == 403
    assert (
        client.get("/admin/email/templates/project_create", headers=headers).status_code
        == 403
    )
    assert (
        client.patch(
            "/admin/email/templates/project_create",
            headers=headers,
            json={"enabled": False},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/admin/email/templates/project_create/preview", headers=headers, json={}
        ).status_code
        == 403
    )
    assert client.get("/admin/email/outbox", headers=headers).status_code == 403
    assert (
        client.get("/admin/email/outbox/row-pending", headers=headers).status_code
        == 403
    )
    assert (
        client.post("/admin/email/outbox/row-failed/retry", headers=headers).status_code
        == 403
    )
    assert (
        client.post(
            "/admin/email/outbox/row-pending/suppress", headers=headers
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/admin/email/outbox/row-suppressed-rendered/resume", headers=headers
        ).status_code
        == 403
    )


# ---------------------------------------------------------------------------
# GET /admin/email/templates + /admin/email/templates/{key}
# ---------------------------------------------------------------------------


def test_templates_list_paginates_ordered_by_key(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()

    page1 = client.get(
        "/admin/email/templates?offset=0&limit=2", headers=_services_headers()
    )
    assert page1.status_code == 200
    data = _get_json(page1)
    assert data["type"] == "admin_email_templates"
    assert data["total"] == 3
    assert data["size"] == 2
    assert [r["key"] for r in data["results"]] == [
        "project_add_member",
        "project_create",
    ]
    assert "offset=2" in data["links"]["next"]

    page2 = client.get(
        "/admin/email/templates?offset=2&limit=2", headers=_services_headers()
    )
    data2 = _get_json(page2)
    assert [r["key"] for r in data2["results"]] == ["project_remove_member"]
    assert data2["links"].get("next") is None


def test_template_get_by_key(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()

    ok = client.get(
        "/admin/email/templates/project_create", headers=_services_headers()
    )
    assert ok.status_code == 200
    data = _get_json(ok)
    assert data["type"] == "admin_email_templates.details"
    (result,) = data["results"]
    assert result["key"] == "project_create"
    assert result["subject"] == "FABRIC: new project {0}"
    assert result["enabled"] is True
    assert result["version"] == 1

    missing = client.get("/admin/email/templates/nope", headers=_services_headers())
    assert missing.status_code == 404


# ---------------------------------------------------------------------------
# PATCH /admin/email/templates/{key}
# ---------------------------------------------------------------------------


def test_template_patch_updates_content_and_bumps_version(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()

    ok = client.patch(
        "/admin/email/templates/project_create",
        headers=_services_headers(),
        json={
            "subject": "FABRIC: project {0} created",
            "body_text": "Hi {1}, project {0} is live.",
        },
    )
    assert ok.status_code == 200
    with flask_app.app_context():
        row = _template_row(db, "project_create")
        assert row.subject == "FABRIC: project {0} created"
        assert row.body_text == "Hi {1}, project {0} is live."
        assert row.version == 2
        assert row.modified is not None


def test_template_patch_enabled_only_does_not_bump_version(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()

    ok = client.patch(
        "/admin/email/templates/project_create",
        headers=_services_headers(),
        json={"enabled": False},
    )
    assert ok.status_code == 200
    with flask_app.app_context():
        row = _template_row(db, "project_create")
        assert row.enabled is False
        assert row.version == 1


def test_template_patch_rejects_unrenderable_template(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()

    bad = client.patch(
        "/admin/email/templates/project_create",
        headers=_services_headers(),
        json={"subject": "boom {5}"},
    )
    assert bad.status_code == 400
    with flask_app.app_context():
        row = _template_row(db, "project_create")
        assert row.subject == "FABRIC: new project {0}"  # unchanged
        assert row.version == 1


def test_template_patch_validation_errors(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()

    empty = client.patch(
        "/admin/email/templates/project_create",
        headers=_services_headers(),
        json={"subject": "   "},
    )
    assert empty.status_code == 400

    no_body = client.patch(
        "/admin/email/templates/project_create", headers=_services_headers()
    )
    assert no_body.status_code == 400

    missing = client.patch(
        "/admin/email/templates/nope",
        headers=_services_headers(),
        json={"enabled": True},
    )
    assert missing.status_code == 404


# ---------------------------------------------------------------------------
# POST /admin/email/templates/{key}/preview
# ---------------------------------------------------------------------------


def test_template_preview_renders_stored_text_with_sample_context(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()

    ok = client.post(
        "/admin/email/templates/project_create/preview",
        headers=_services_headers(),
        json={},
    )
    assert ok.status_code == 200
    data = _get_json(ok)
    assert data["type"] == "admin_email_templates.preview"
    (result,) = data["results"]
    assert result["key"] == "project_create"
    assert "Example Project" in result["rendered_subject"]
    assert "Example User" in result["rendered_body"]

    missing = client.post(
        "/admin/email/templates/nope/preview", headers=_services_headers(), json={}
    )
    assert missing.status_code == 404


def test_template_preview_accepts_context_and_candidate_overrides(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()

    ok = client.post(
        "/admin/email/templates/project_create/preview",
        headers=_services_headers(),
        json={
            "project_info": "Fabric Demo (deadbeef)",
            "body_text": "Candidate body for {0}.",
        },
    )
    assert ok.status_code == 200
    (result,) = _get_json(ok)["results"]
    assert result["rendered_subject"] == "FABRIC: new project Fabric Demo (deadbeef)"
    assert result["rendered_body"] == "Candidate body for Fabric Demo (deadbeef)."
    # preview persisted nothing
    with flask_app.app_context():
        row = _template_row(db, "project_create")
        assert row.body_text == "Hello {1}, your project {0} is ready."
        assert row.version == 1


def test_template_preview_rejects_unrenderable_candidate(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()

    bad = client.post(
        "/admin/email/templates/project_create/preview",
        headers=_services_headers(),
        json={"body_text": "boom {9}"},
    )
    assert bad.status_code == 400


# ---------------------------------------------------------------------------
# GET /admin/email/outbox + /admin/email/outbox/{uuid}
# ---------------------------------------------------------------------------


def test_outbox_list_orders_newest_first_and_paginates(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()

    page = client.get(
        "/admin/email/outbox?offset=0&limit=4", headers=_services_headers()
    )
    assert page.status_code == 200
    data = _get_json(page)
    assert data["type"] == "admin_email_outbox"
    assert data["total"] == 7
    assert [r["uuid"] for r in data["results"]] == [
        "row-suppressed-unrendered",
        "row-suppressed-rendered",
        "row-sent",
        "row-dead",
    ]
    assert "offset=4" in data["links"]["next"]


def test_outbox_list_filters(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()

    by_status = client.get(
        "/admin/email/outbox?status=failed", headers=_services_headers()
    )
    assert [r["uuid"] for r in _get_json(by_status)["results"]] == ["row-failed"]

    bad_status = client.get(
        "/admin/email/outbox?status=nope", headers=_services_headers()
    )
    assert bad_status.status_code == 400

    by_event = client.get(
        "/admin/email/outbox?event_type=project_create&limit=10",
        headers=_services_headers(),
    )
    assert {r["uuid"] for r in _get_json(by_event)["results"]} == {
        "row-pending",
        "row-failed",
        "row-suppressed-rendered",
    }

    by_recipient = client.get(
        "/admin/email/outbox?recipient_email=BOB@EXAMPLE.COM",
        headers=_services_headers(),
    )
    assert [r["uuid"] for r in _get_json(by_recipient)["results"]] == ["row-failed"]


def test_outbox_get_by_uuid(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()

    ok = client.get("/admin/email/outbox/row-failed", headers=_services_headers())
    assert ok.status_code == 200
    data = _get_json(ok)
    assert data["type"] == "admin_email_outbox.details"
    (result,) = data["results"]
    assert result["uuid"] == "row-failed"
    assert result["status"] == "failed"
    assert result["attempts"] == 2
    assert result["event_type"] == "project_create"
    assert result["event_uuid"] == "ev-uuid-create"
    assert result["recipient_email"] == "bob@example.com"

    missing = client.get("/admin/email/outbox/nope", headers=_services_headers())
    assert missing.status_code == 404


# ---------------------------------------------------------------------------
# POST retry / suppress / resume
# ---------------------------------------------------------------------------


def test_outbox_retry_resets_failed_and_dead_rows(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()

    for uuid in ("row-failed", "row-dead"):
        ok = client.post(
            "/admin/email/outbox/{0}/retry".format(uuid), headers=_services_headers()
        )
        assert ok.status_code == 200
        with flask_app.app_context():
            row = _outbox_row(db, uuid)
            assert row.status.name == "pending"
            assert row.attempts == 0
            assert row.error_json is None

    ineligible = client.post(
        "/admin/email/outbox/row-sent/retry", headers=_services_headers()
    )
    assert ineligible.status_code == 400

    missing = client.post("/admin/email/outbox/nope/retry", headers=_services_headers())
    assert missing.status_code == 404


def test_outbox_suppress_pending_row(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()

    ok = client.post(
        "/admin/email/outbox/row-pending/suppress", headers=_services_headers()
    )
    assert ok.status_code == 200
    with flask_app.app_context():
        row = _outbox_row(db, "row-pending")
        assert row.status.name == "suppressed"
        assert row.error_json["reason"] == "suppressed by administrator"

    ineligible = client.post(
        "/admin/email/outbox/row-sent/suppress", headers=_services_headers()
    )
    assert ineligible.status_code == 400


def test_outbox_resume_requires_rendered_deliverable_row(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()

    ok = client.post(
        "/admin/email/outbox/row-suppressed-rendered/resume",
        headers=_services_headers(),
    )
    assert ok.status_code == 200
    with flask_app.app_context():
        row = _outbox_row(db, "row-suppressed-rendered")
        assert row.status.name == "pending"
        assert row.error_json is None

    unrendered = client.post(
        "/admin/email/outbox/row-suppressed-unrendered/resume",
        headers=_services_headers(),
    )
    assert unrendered.status_code == 400
    assert b"before rendering" in unrendered.data
    with flask_app.app_context():
        row = _outbox_row(db, "row-suppressed-unrendered")
        assert row.status.name == "suppressed"

    optout = client.post(
        "/admin/email/outbox/row-suppressed-optout/resume",
        headers=_services_headers(),
    )
    assert optout.status_code == 400
    assert b"only rows suppressed by an administrator" in optout.data
    with flask_app.app_context():
        row = _outbox_row(db, "row-suppressed-optout")
        assert row.status.name == "suppressed"

    ineligible = client.post(
        "/admin/email/outbox/row-pending/resume", headers=_services_headers()
    )
    assert ineligible.status_code == 400


# ---------------------------------------------------------------------------
# Dispatch render-guard end to end (10a hardening the 10d PATCH relies on)
# ---------------------------------------------------------------------------


def test_broken_template_dispatch_suppresses_rows_not_the_batch(api):
    """A template broken behind the PATCH validation (e.g. edited in the DB)
    must yield suppressed rows at dispatch, never a poisoned dispatch loop."""
    from swagger_server.database.models.events import (
        DomainEvent,
        EmailOutbox,
        EmailTemplate,
    )
    from swagger_server.response_code.email_outbox_utils import dispatch_domain_events

    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
        db.session.add(
            EmailTemplate(
                uuid="tmpl-uuid-broken",
                key="broken_template",
                subject="boom {5}",
                body_text="body",
                enabled=True,
                version=1,
            )
        )
        event = DomainEvent(
            uuid="ev-uuid-broken",
            event_type="broken_template",
            subject_type="projects",
            subject_uuid="proj-uuid-1",
            payload_json={
                "email": {
                    "template_key": "broken_template",
                    "recipients": [
                        {"email": "victim@example.com", "people_uuid": None}
                    ],
                    "context": {"project_info": "P", "people_info": "U"},
                    "promotional": False,
                }
            },
        )
        db.session.add(event)
        db.session.commit()

        dispatch_domain_events()

        db.session.expire_all()
        assert (
            DomainEvent.query.filter_by(uuid="ev-uuid-broken").one().dispatched_at
            is not None
        )
        row = EmailOutbox.query.filter_by(recipient_email="victim@example.com").one()
        assert row.status.name == "suppressed"
        assert row.error_json["reason"] == "template render error"
        assert row.rendered_subject is None
