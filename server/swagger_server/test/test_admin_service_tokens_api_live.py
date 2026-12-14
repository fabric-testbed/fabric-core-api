"""API-level tests for the W1a /admin/service-tokens operations and the managed
fabt_ bearer path, driven through the REAL Connexion app (spec routing, the
login_or_token_required gate, allowed_operations scoping in the decorator, and
the response_code handlers) against a real Postgres.

Two identities are exercised, neither needing COmanage:

  * a facility-operator HUMAN via a minted vouch cookie (the test signs the
    HS256 vouch JWT itself with the seeded VOUCH_JWT_SECRET, gzip+base64url
    encoded exactly as vouch-proxy would) — authorized for the admin surface;
  * the step-6 env static tokens and W1a managed fabt_ tokens — which must be
    REJECTED (403) by the admin surface's human-only gate, while managed
    services-class tokens authenticate normally on other services-token ops
    (/admin/tasks is the probe target).

The scoping tests double as the pin for the Connexion endpoint-format claim in
static_tokens._current_operation_id (the '_controller_' rsplit).

Skips cleanly unless a reachable DSN is provided::

    export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
    docker run --rm -d --name pg -e POSTGRES_PASSWORD="$PGPW" -p 5433:5432 postgres:14
    SERVICE_TOKENS_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
        uv run pytest server/swagger_server/test/test_admin_service_tokens_api_live.py -q
"""

import base64
from concurrent.futures import ThreadPoolExecutor
import gzip
import json
import os
import shlex
import threading

import pytest

_DSN = os.getenv("SERVICE_TOKENS_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason=(
        "live service-tokens API test requires SERVICE_TOKENS_TEST_DSN "
        "(a reachable Postgres)"
    ),
)

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_THIS_DIR)))

_SERVICES_TOKEN = "test-services-token-w1a"
_READONLY_TOKEN = "test-readonly-token-w1a"
_VOUCH_SECRET = "test-vouch-secret-w1a"
_FACOP_SUB = "http://cilogon.org/serverT/users/w1a-facop"
_FACOP_UUID = "w1a-facop-uuid-0000"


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
    os.environ["ANSIBLE_AUTHORIZATION_TOKEN"] = "test-ansible-token-unused"
    os.environ["VOUCH_JWT_SECRET"] = _VOUCH_SECRET


@pytest.fixture(scope="module")
def api():
    """(flask_app, db) against the target DB with the full schema present.

    The app's before_first_request hook runs db.create_all() anyway, so the
    fixture creates the whole schema up front (idempotent) and does row-level
    cleanup of the tables this suite touches — dropping individual tables
    fights the auto-create and the task_runs FK.
    """
    _configure_environment()

    from swagger_server.__main__ import app as flask_app
    from swagger_server.database.db import db
    from swagger_server.database.models.people import (
        FabricPeople,
        FabricRoles,
        UserSubjectIdentifiers,
    )
    from swagger_server.database.models.service_tokens import ServiceToken

    def _clean_rows():
        db.session.query(ServiceToken).delete()
        db.session.query(UserSubjectIdentifiers).delete()
        db.session.query(FabricRoles).delete()
        db.session.query(FabricPeople).delete()
        db.session.commit()

    with flask_app.app_context():
        db.create_all()
        _clean_rows()
        _seed_facility_operator(db)
    yield flask_app, db
    with flask_app.app_context():
        _clean_rows()


def _seed_facility_operator(db):
    from swagger_server.database.models.people import (
        FabricPeople,
        FabricRoles,
        UserSubjectIdentifiers,
    )

    from datetime import datetime, timezone

    person = FabricPeople()
    person.uuid = _FACOP_UUID
    person.oidc_claim_sub = _FACOP_SUB
    person.display_name = "W1a Facility Operator"
    person.preferred_email = "w1a-facop@example.net"
    person.updated = datetime.now(timezone.utc)
    db.session.add(person)
    db.session.flush()
    db.session.add(UserSubjectIdentifiers(people_id=person.id, sub=_FACOP_SUB))
    db.session.add(
        FabricRoles(
            affiliation="member",
            co_cou_id=100,
            co_person_id=1,
            co_person_role_id=1,
            name=os.getenv("COU_NAME_FACILITY_OPERATORS"),
            people_id=person.id,
            status="Active",
        )
    )
    db.session.commit()


def _vouch_cookie() -> dict:
    """Mint the cookie exactly as vouch-proxy would: HS256 JWT -> gzip -> b64url."""
    import jwt as pyjwt

    claims = {
        "CustomClaims": {
            "aud": "test",
            "email": "w1a-facop@example.net",
            "family_name": "Operator",
            "given_name": "W1a",
            "iss": "https://cilogon.org",
            "name": "W1a Facility Operator",
            "sub": _FACOP_SUB,
        }
    }
    token = pyjwt.encode(claims, _VOUCH_SECRET, algorithm="HS256")
    if isinstance(token, str):
        token = token.encode("utf-8")
    cookie = base64.urlsafe_b64encode(gzip.compress(token)).decode("ascii")
    return {os.getenv("VOUCH_COOKIE_NAME"): cookie}


def _client(api):
    flask_app, _ = api
    return flask_app.test_client()


def _get(api, path, cookie=False, bearer=None):
    client = _client(api)
    headers = {}
    if bearer:
        headers["Authorization"] = "Bearer {0}".format(bearer)
    if cookie:
        name, value = next(iter(_vouch_cookie().items()))
        # Flask 2.2 test-client signature: (server_name, key, value)
        client.set_cookie("localhost", name, value)
    return client.get(path, headers=headers)


def _post(api, path, body=None, cookie=False, bearer=None):
    client = _client(api)
    headers = {}
    if bearer:
        headers["Authorization"] = "Bearer {0}".format(bearer)
    if cookie:
        name, value = next(iter(_vouch_cookie().items()))
        # Flask 2.2 test-client signature: (server_name, key, value)
        client.set_cookie("localhost", name, value)
    kwargs = {"headers": headers}
    if body is not None:
        kwargs["data"] = json.dumps(body)
        kwargs["content_type"] = "application/json"
    return client.post(path, **kwargs)


def _get_with_cookie_value(api, path, cookie_value, bearer=None):
    client = _client(api)
    client.set_cookie("localhost", os.getenv("VOUCH_COOKIE_NAME"), cookie_value)
    headers = {}
    if bearer:
        headers["Authorization"] = "Bearer {0}".format(bearer)
    return client.get(path, headers=headers)


def _mint(api, name="probe token", token_class="services", **extra):
    body = {"name": name, "token_class": token_class}
    body.update(extra)
    resp = _post(api, "/admin/service-tokens", body=body, cookie=True)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    result = resp.get_json()["results"][0]
    assert result["token"].startswith("fabt_")
    return result


def _last_used_at(api, token_uuid):
    flask_app, _ = api
    from swagger_server.database.models.service_tokens import ServiceToken

    with flask_app.app_context():
        return ServiceToken.query.filter_by(uuid=token_uuid).one().last_used_at


# ---------------------------------------------------------------------------
# Admin-surface authn/authz: human-only
# ---------------------------------------------------------------------------


def test_admin_surface_requires_credentials(api):
    assert _get(api, "/admin/service-tokens").status_code == 401


def test_admin_surface_rejects_env_services_token(api):
    resp = _get(api, "/admin/service-tokens", bearer=_SERVICES_TOKEN)
    assert resp.status_code == 403


def test_admin_surface_rejects_managed_services_token(api):
    minted = _mint(api, name="self-escalation probe")
    resp = _get(api, "/admin/service-tokens", bearer=minted["token"])
    assert resp.status_code == 403


def test_facility_operator_cookie_lists_tokens(api):
    minted = _mint(api, name="listable token")
    resp = _get(api, "/admin/service-tokens?limit=200", cookie=True)
    assert resp.status_code == 200
    payload = resp.get_json()
    assert payload["type"] == "admin_service_tokens"
    uuids = [r["uuid"] for r in payload["results"]]
    assert minted["uuid"] in uuids
    # token_hash and plaintext must never appear in list/detail payloads
    for row in payload["results"]:
        assert "token_hash" not in row
        assert "token" not in row


def test_details_and_404(api):
    minted = _mint(api, name="detail token")
    resp = _get(api, "/admin/service-tokens/{0}".format(minted["uuid"]), cookie=True)
    assert resp.status_code == 200
    assert resp.get_json()["results"][0]["token_id"] == minted["token_id"]
    missing = _get(api, "/admin/service-tokens/no-such-uuid", cookie=True)
    assert missing.status_code == 404


# ---------------------------------------------------------------------------
# Create validation
# ---------------------------------------------------------------------------


def test_create_rejects_bad_class_and_empty_scope(api):
    resp = _post(
        api,
        "/admin/service-tokens",
        body={"name": "x", "token_class": "nonsense"},
        cookie=True,
    )
    assert resp.status_code == 400
    resp = _post(
        api,
        "/admin/service-tokens",
        body={"name": "x", "token_class": "services", "allowed_operations": []},
        cookie=True,
    )
    assert resp.status_code == 400


def test_create_rejects_past_expiry(api):
    resp = _post(
        api,
        "/admin/service-tokens",
        body={
            "name": "born dead",
            "token_class": "services",
            "expires_on": "2020-01-01T00:00:00Z",
        },
        cookie=True,
    )
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Managed bearer path end-to-end (probe target: /admin/tasks, which accepts
# the services class in-body)
# ---------------------------------------------------------------------------


def test_managed_services_token_authenticates(api):
    minted = _mint(api, name="working token")
    resp = _get(api, "/admin/tasks", bearer=minted["token"])
    assert resp.status_code == 200

    # first accepted use records last_used_at (bounded auth-plane bookkeeping)
    flask_app, db = api
    from swagger_server.database.models.service_tokens import ServiceToken

    with flask_app.app_context():
        row = ServiceToken.query.filter_by(uuid=minted["uuid"]).one()
        assert row.last_used_at is not None


def test_bastion_class_token_does_not_authenticate_bearer(api):
    minted = _mint(api, name="bastion reserved", token_class="bastion")
    resp = _get(api, "/admin/tasks", bearer=minted["token"])
    assert resp.status_code == 401
    assert _last_used_at(api, minted["uuid"]) is None


def test_scoped_token_allows_listed_and_rejects_unlisted(api):
    # This is the live pin for _current_operation_id's '_controller_' rsplit:
    # the listed operationId must actually resolve at request time.
    allowed = _mint(api, name="scoped ok", allowed_operations=["admin_tasks_get"])
    assert _get(api, "/admin/tasks", bearer=allowed["token"]).status_code == 200

    denied = _mint(
        api, name="scoped wrong op", allowed_operations=["admin_service_tokens_get"]
    )
    assert _get(api, "/admin/tasks", bearer=denied["token"]).status_code == 401
    assert _last_used_at(api, denied["uuid"]) is None


def test_optional_auth_claim_resolution_honors_scope(api):
    denied = _mint(
        api,
        name="optional auth scope probe",
        allowed_operations=["admin_tasks_get"],
    )
    # /projects permits anonymous access.  A scoped credential that does not
    # list projects_get must be discarded and the request handled as anonymous,
    # without recording a successful managed-token use.
    resp = _get(api, "/projects", bearer=denied["token"])
    assert resp.status_code == 200
    assert _last_used_at(api, denied["uuid"]) is None


def test_cookie_only_route_rejects_dummy_cookie_and_managed_authorization(api):
    managed = _mint(api, name="cookie confusion probe", token_class="storage_operator")
    resp = _get_with_cookie_value(
        api,
        "/projects/preferences",
        cookie_value="not-a-signed-vouch-cookie",
        bearer=managed["token"],
    )
    assert resp.status_code == 401
    assert _last_used_at(api, managed["uuid"]) is None


# ---------------------------------------------------------------------------
# Revoke / rotate lifecycle
# ---------------------------------------------------------------------------


def test_revoke_kills_token_and_is_guarded(api):
    minted = _mint(api, name="revocable token")
    assert _get(api, "/admin/tasks", bearer=minted["token"]).status_code == 200
    resp = _post(
        api, "/admin/service-tokens/{0}/revoke".format(minted["uuid"]), cookie=True
    )
    assert resp.status_code == 200
    assert _get(api, "/admin/tasks", bearer=minted["token"]).status_code == 401
    again = _post(
        api, "/admin/service-tokens/{0}/revoke".format(minted["uuid"]), cookie=True
    )
    assert again.status_code == 400
    rotate = _post(
        api, "/admin/service-tokens/{0}/rotate".format(minted["uuid"]), cookie=True
    )
    assert rotate.status_code == 400


def test_rotate_replaces_credential(api):
    minted = _mint(api, name="rotatable token")
    resp = _post(
        api, "/admin/service-tokens/{0}/rotate".format(minted["uuid"]), cookie=True
    )
    assert resp.status_code == 200
    rotated = resp.get_json()["results"][0]
    assert rotated["token"].startswith("fabt_")
    assert rotated["token"] != minted["token"]
    assert rotated["token_id"] != minted["token_id"]
    # old credential dead, new credential live, same record uuid
    assert _get(api, "/admin/tasks", bearer=minted["token"]).status_code == 401
    assert _get(api, "/admin/tasks", bearer=rotated["token"]).status_code == 200
    assert rotated["uuid"] == minted["uuid"]


def test_concurrent_rotations_have_one_winner(api, monkeypatch):
    from swagger_server.response_code import (
        admin_service_tokens_controller as controller,
    )

    minted = _mint(api, name="concurrent rotation probe")
    barrier = threading.Barrier(2)
    original = controller._guarded_service_token_update

    def synchronized_update(item, values):
        barrier.wait(timeout=10)
        return original(item, values)

    monkeypatch.setattr(controller, "_guarded_service_token_update", synchronized_update)
    path = "/admin/service-tokens/{0}/rotate".format(minted["uuid"])
    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(
            executor.map(lambda _index: _post(api, path, cookie=True), range(2))
        )

    assert sorted(response.status_code for response in responses) == [200, 400]
    winner = next(response for response in responses if response.status_code == 200)
    winning_token_id = winner.get_json()["results"][0]["token_id"]

    flask_app, _ = api
    from swagger_server.database.models.service_tokens import ServiceToken

    with flask_app.app_context():
        row = ServiceToken.query.filter_by(uuid=minted["uuid"]).one()
        assert row.token_id == winning_token_id


def test_concurrent_rotate_and_revoke_have_one_winner(api, monkeypatch):
    from swagger_server.response_code import (
        admin_service_tokens_controller as controller,
    )

    minted = _mint(api, name="concurrent lifecycle probe")
    barrier = threading.Barrier(2)
    original = controller._guarded_service_token_update

    def synchronized_update(item, values):
        barrier.wait(timeout=10)
        return original(item, values)

    monkeypatch.setattr(controller, "_guarded_service_token_update", synchronized_update)
    base = "/admin/service-tokens/{0}".format(minted["uuid"])

    def request(action):
        return action, _post(api, "{0}/{1}".format(base, action), cookie=True)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(request, ("rotate", "revoke")))

    assert sorted(response.status_code for _, response in results) == [200, 400]
    winning_action = next(
        action for action, response in results if response.status_code == 200
    )

    flask_app, _ = api
    from swagger_server.database.models.service_tokens import ServiceToken

    with flask_app.app_context():
        row = ServiceToken.query.filter_by(uuid=minted["uuid"]).one()
        if winning_action == "revoke":
            assert row.revoked_at is not None
            assert row.token_id == minted["token_id"]
        else:
            assert row.revoked_at is None
            assert row.token_id != minted["token_id"]
