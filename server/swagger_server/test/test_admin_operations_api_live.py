"""API-level tests for the step 11b /admin/operations operations, driven
through the REAL Connexion app (spec routing, parameter validation, the
login_or_token_required gate, and the response_code handlers) against a real
Postgres.

Auth is exercised with the step-6 static service tokens plus a real RS256
user token backed by the step-9c cached public signing key:

  * no credentials      -> 401 from login_or_token_required
  * READONLY bearer     -> 403 from the in-body facility-operator/services gate
  * SERVICES bearer     -> authorized (operator-equivalent)
  * USER bearer         -> may read its own operation details only

Skips cleanly unless a reachable DSN is provided via ADMIN_OPERATIONS_TEST_DSN.
Environment for the app import is seeded from env.template with the DSN's
Postgres coordinates and throwaway static tokens overriding the placeholders.
Pre-creates the admin-operations/auth subset needed for this suite on the
target DB; the real app's first-request hook may create the rest of the loaded
metadata, so teardown drops the loaded metadata set::

    export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
    docker run --rm -d --name pg -e POSTGRES_PASSWORD="$PGPW" -p 5433:5432 postgres:17
    ADMIN_OPERATIONS_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
        uv run pytest server/swagger_server/test/test_admin_operations_api_live.py -q
"""

import json
import os
import shlex
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import jwt
import pytest

_DSN = os.getenv("ADMIN_OPERATIONS_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live admin-operations API test requires ADMIN_OPERATIONS_TEST_DSN (a reachable Postgres)",
)

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_THIS_DIR)))

_SERVICES_TOKEN = "test-services-token-11b"
_READONLY_TOKEN = "test-readonly-token-11b"

_BASE_TIME = datetime(2026, 7, 12, 12, 0, 0, tzinfo=timezone.utc)
_REQUESTER_UUID = "people-uuid-0"
_REQUESTER_SUB = "https://cilogon.example/users/requester"
_STRANGER_UUID = "people-uuid-stranger"
_STRANGER_SUB = "https://cilogon.example/users/stranger"


def _rsa_jwk_and_private_key():
    from cryptography.hazmat.primitives.asymmetric import rsa

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk.update(alg="RS256", use="sig", kid="admin-operations-live")
    return jwk, private_key


_JWK, _PRIVATE_KEY = _rsa_jwk_and_private_key()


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
    os.environ["PSK_NAME"] = "public_signing_key"
    os.environ["TRL_NAME"] = "token_revocation_list"
    os.environ["FABRIC_CREDENTIAL_MANAGER"] = "https://cm.admin-operations.live.test"


@pytest.fixture(scope="module")
def api():
    """(flask_app, db) with this suite's table subset seeded on the target DB."""
    _configure_environment()

    from swagger_server.__main__ import app as flask_app
    from swagger_server.database.db import db
    from swagger_server.database.models.operations import FabricOperation
    from swagger_server.database.models.people import (
        FabricPeople,
        FabricRoles,
        Organizations,
        UserSubjectIdentifiers,
    )
    from swagger_server.database.models.tasktracker import TaskTimeoutTracker
    from sqlalchemy import text

    def _drop():
        db.session.rollback()
        db.Model.metadata.drop_all(bind=db.engine)
        db.session.execute(text("DROP TYPE IF EXISTS enumoperationstatus"))
        db.session.commit()

    with flask_app.app_context():
        _drop()  # clean slate in case a prior run aborted mid-way
        for table in (
            TaskTimeoutTracker.__table__,
            Organizations.__table__,
            FabricPeople.__table__,
            UserSubjectIdentifiers.__table__,
            FabricRoles.__table__,
            FabricOperation.__table__,
        ):
            table.create(bind=db.engine)
        _seed_user_auth(db)
    yield flask_app, db
    with flask_app.app_context():
        _drop()


def _seed(db):
    """Six operations, one per status (created_at ascending in list order)."""
    from swagger_server.database.models.operations import (
        EnumOperationStatus,
        FabricOperation,
    )

    db.session.query(FabricOperation).delete()
    db.session.commit()

    def _operation(idx, uuid, status, **kwargs):
        defaults = dict(
            uuid=uuid,
            operation_type="quotas_update",
            resource_type="quotas",
            resource_uuid="quota-uuid-{0}".format(idx),
            requested_by_uuid="people-uuid-{0}".format(idx),
            status=status,
            created_at=_BASE_TIME + timedelta(minutes=idx),
        )
        defaults.update(kwargs)
        return FabricOperation(**defaults)

    operations = [
        _operation(
            0,
            "op-pending",
            EnumOperationStatus.pending,
            idempotency_key="idem-pending",
            request_json={"resource_type": "core", "resource_unit": "hours"},
        ),
        _operation(
            1,
            "op-running",
            EnumOperationStatus.running,
            lock_owner="worker-1:123",
            lock_expires_at=_BASE_TIME + timedelta(hours=1),
        ),
        _operation(
            2,
            "op-succeeded",
            EnumOperationStatus.succeeded,
            operation_type="quotas_create",
            resource_uuid=None,
            result_json={"quota_uuid": "quota-uuid-new"},
        ),
        _operation(
            3,
            "op-failed",
            EnumOperationStatus.failed,
            error_json={"error": "IntegrityError('duplicate quota')"},
        ),
        _operation(
            4,
            "op-reconcile",
            EnumOperationStatus.needs_reconciliation,
            error_json={
                "reason": "execution lease expired (executor died mid-flight)",
                "lock_owner": "worker-9:666",
            },
        ),
        _operation(
            5,
            "op-cancelled",
            EnumOperationStatus.cancelled,
            error_json={
                "reason": "cancelled by administrator",
                "by": "token-services",
            },
        ),
    ]
    db.session.add_all(operations)
    db.session.commit()


def _seed_user_auth(db):
    """Seed the narrow real-token path needed for operation-requester reads."""
    from swagger_server.database.models.people import (
        FabricPeople,
        FabricRoles,
        UserSubjectIdentifiers,
    )
    from swagger_server.database.models.tasktracker import TaskTimeoutTracker

    db.session.query(UserSubjectIdentifiers).delete()
    db.session.query(FabricRoles).delete()
    db.session.query(FabricPeople).delete()
    db.session.query(TaskTimeoutTracker).delete()
    db.session.commit()

    def _person(uuid, sub, name, email):
        return FabricPeople(
            active=True,
            display_name=name,
            oidc_claim_email=email,
            oidc_claim_family_name="User",
            oidc_claim_given_name=name.split()[0],
            oidc_claim_name=name,
            oidc_claim_sub=sub,
            preferred_email=email,
            updated=_BASE_TIME,
            uuid=uuid,
        )

    requester = _person(
        _REQUESTER_UUID,
        _REQUESTER_SUB,
        "Requester User",
        "requester@example.com",
    )
    stranger = _person(
        _STRANGER_UUID,
        _STRANGER_SUB,
        "Stranger User",
        "stranger@example.com",
    )
    db.session.add_all([requester, stranger])
    db.session.flush()
    db.session.add_all([
        UserSubjectIdentifiers(people_id=requester.id, sub=_REQUESTER_SUB),
        UserSubjectIdentifiers(people_id=stranger.id, sub=_STRANGER_SUB),
        TaskTimeoutTracker(
            description="public signing key",
            last_updated=_BASE_TIME,
            name="public_signing_key",
            timeout_in_seconds=86400,
            uuid=str(uuid4()),
            value=json.dumps(_JWK),
        ),
    ])
    db.session.commit()


def _get_json(response):
    return json.loads(response.data)


def _services_headers():
    return {"Authorization": "Bearer {0}".format(_SERVICES_TOKEN)}


def _readonly_headers():
    return {"Authorization": "Bearer {0}".format(_READONLY_TOKEN)}


def _user_headers(sub):
    token = jwt.encode(
        {
            "aud": "FABRIC",
            "email": "{0}@example.com".format(sub.rsplit("/", 1)[-1]),
            "family_name": "User",
            "given_name": "Test",
            "iss": "https://cilogon.example",
            "name": "Test User",
            "sub": sub,
        },
        _PRIVATE_KEY,
        algorithm="RS256",
    )
    return {"Authorization": "Bearer {0}".format(token)}


def _operation_row(db, uuid):
    from swagger_server.database.models.operations import FabricOperation

    db.session.expire_all()
    return FabricOperation.query.filter_by(uuid=uuid).one()


# ---------------------------------------------------------------------------
# AuthN / AuthZ
# ---------------------------------------------------------------------------


def test_admin_operations_require_authentication(api):
    flask_app, _db = api
    client = flask_app.test_client()
    assert client.get("/admin/operations").status_code == 401
    assert client.get("/admin/operations/op-pending").status_code == 401
    assert client.post("/admin/operations/op-pending/cancel").status_code == 401


def test_admin_operations_forbid_non_operator(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()
    headers = _readonly_headers()
    assert client.get("/admin/operations", headers=headers).status_code == 403
    assert (
        client.get("/admin/operations/op-pending", headers=headers).status_code == 403
    )
    assert (
        client.post("/admin/operations/op-pending/cancel", headers=headers).status_code
        == 403
    )
    with flask_app.app_context():
        assert _operation_row(db, "op-pending").status.name == "pending"


# ---------------------------------------------------------------------------
# GET /admin/operations
# ---------------------------------------------------------------------------


def test_operations_list_newest_first_and_paginates(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()

    page1 = client.get(
        "/admin/operations?offset=0&limit=4", headers=_services_headers()
    )
    assert page1.status_code == 200
    data = _get_json(page1)
    assert data["type"] == "admin_operations"
    assert data["total"] == 6
    assert data["size"] == 4
    assert [r["uuid"] for r in data["results"]] == [
        "op-cancelled",
        "op-reconcile",
        "op-failed",
        "op-succeeded",
    ]
    assert "offset=4" in data["links"]["next"]

    page2 = client.get(
        "/admin/operations?offset=4&limit=4", headers=_services_headers()
    )
    data2 = _get_json(page2)
    assert [r["uuid"] for r in data2["results"]] == ["op-running", "op-pending"]


def test_operations_list_filters(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()

    by_status = _get_json(
        client.get("/admin/operations?status=pending", headers=_services_headers())
    )
    assert [r["uuid"] for r in by_status["results"]] == ["op-pending"]

    by_type = _get_json(
        client.get(
            "/admin/operations?operation_type=quotas_create",
            headers=_services_headers(),
        )
    )
    assert [r["uuid"] for r in by_type["results"]] == ["op-succeeded"]
    assert "operation_type=quotas_create" in by_type["links"]["first"]

    by_resource = _get_json(
        client.get(
            "/admin/operations?resource_uuid=quota-uuid-1",
            headers=_services_headers(),
        )
    )
    assert [r["uuid"] for r in by_resource["results"]] == ["op-running"]

    assert (
        client.get(
            "/admin/operations?status=bogus", headers=_services_headers()
        ).status_code
        == 400
    )


# ---------------------------------------------------------------------------
# GET /admin/operations/{uuid}
# ---------------------------------------------------------------------------


def test_operations_details_by_uuid(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()

    response = client.get("/admin/operations/op-succeeded", headers=_services_headers())
    assert response.status_code == 200
    data = _get_json(response)
    assert data["type"] == "admin_operations.details"
    (result,) = data["results"]
    assert result["uuid"] == "op-succeeded"
    assert result["status"] == "succeeded"
    assert result["operation_type"] == "quotas_create"
    # absent-or-null: cors_200 delete_nones the key at INDENT=0 but keeps
    # "resource_uuid": null under the indent fork — accept both
    assert result.get("resource_uuid") is None
    assert result["result_json"] == {"quota_uuid": "quota-uuid-new"}

    assert (
        client.get(
            "/admin/operations/no-such-op", headers=_services_headers()
        ).status_code
        == 404
    )


def test_operation_requester_can_read_own_details(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()

    response = client.get(
        "/admin/operations/op-pending", headers=_user_headers(_REQUESTER_SUB)
    )

    assert response.status_code == 200
    data = _get_json(response)
    (result,) = data["results"]
    assert result["uuid"] == "op-pending"
    assert result["requested_by_uuid"] == _REQUESTER_UUID

    stranger = client.get(
        "/admin/operations/op-pending", headers=_user_headers(_STRANGER_SUB)
    )
    assert stranger.status_code == 403

    missing = client.get(
        "/admin/operations/no-such-op", headers=_user_headers(_REQUESTER_SUB)
    )
    assert missing.status_code == 403


def test_operation_requester_cannot_use_admin_only_operations(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
        failed = _operation_row(db, "op-failed")
        failed.requested_by_uuid = _REQUESTER_UUID
        db.session.commit()
    client = flask_app.test_client()
    headers = _user_headers(_REQUESTER_SUB)

    assert client.get("/admin/operations", headers=headers).status_code == 403
    assert (
        client.post("/admin/operations/op-pending/cancel", headers=headers).status_code
        == 403
    )
    assert (
        client.post("/admin/operations/op-failed/retry", headers=headers).status_code
        == 403
    )
    with flask_app.app_context():
        assert _operation_row(db, "op-pending").status.name == "pending"
        assert _operation_row(db, "op-failed").status.name == "failed"


# ---------------------------------------------------------------------------
# POST /admin/operations/{uuid}/cancel (pending-only guarded CAS)
# ---------------------------------------------------------------------------


def test_cancel_pending_operation(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()

    response = client.post(
        "/admin/operations/op-pending/cancel", headers=_services_headers()
    )
    assert response.status_code == 200
    with flask_app.app_context():
        row = _operation_row(db, "op-pending")
        assert row.status.name == "cancelled"
        assert row.error_json["reason"] == "cancelled by administrator"
        assert row.error_json["by"] == "token-services"
        assert row.updated_at is not None

    # a cancelled row is no longer cancellable (or re-cancellable)
    again = client.post(
        "/admin/operations/op-pending/cancel", headers=_services_headers()
    )
    assert again.status_code == 400
    assert "must be pending" in _get_json(again)["errors"][0]["details"]


def test_cancel_refuses_non_pending_operations(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()

    for uuid in ("op-running", "op-succeeded", "op-failed", "op-reconcile"):
        response = client.post(
            "/admin/operations/{0}/cancel".format(uuid), headers=_services_headers()
        )
        assert response.status_code == 400, uuid
        assert "must be pending" in _get_json(response)["errors"][0]["details"]

    # a running operation's row is untouched (its executor owns its fate)
    with flask_app.app_context():
        row = _operation_row(db, "op-running")
        assert row.status.name == "running"
        assert row.lock_owner == "worker-1:123"

    assert (
        client.post(
            "/admin/operations/no-such-op/cancel", headers=_services_headers()
        ).status_code
        == 404
    )


def test_retry_failed_mutation_conflict_returns_400(api):
    """A failed resource mutation can coexist with a pending operation on the
    same resource, but retrying it flips failed -> pending and hits the active
    partial unique index before enqueue_job runs."""
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
        failed = _operation_row(db, "op-failed")
        failed.resource_uuid = "quota-uuid-0"  # op-pending already owns this resource
        db.session.commit()

    client = flask_app.test_client()
    response = client.post("/admin/operations/op-failed/retry", headers=_services_headers())

    assert response.status_code == 400
    assert "could not be re-admitted" in _get_json(response)["errors"][0]["details"]
    with flask_app.app_context():
        failed = _operation_row(db, "op-failed")
        assert failed.status.name == "failed"
