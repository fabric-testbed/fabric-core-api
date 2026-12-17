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


def _create(api, token_class, allowed_operations):
    return _post(
        api,
        "/admin/service-tokens",
        body={
            "name": "allowed-ops probe",
            "token_class": token_class,
            "allowed_operations": allowed_operations,
        },
        cookie=True,
    )


def _token_names(api):
    flask_app, _ = api
    from swagger_server.database.models.service_tokens import ServiceToken

    with flask_app.app_context():
        return [row.name for row in ServiceToken.query.all()]


def test_create_rejects_unknown_and_ungranted_operations_naming_them(api):
    # 18-1 / W1d section 5 item 4: a typo used to mint a token that failed closed
    resp = _create(api, "services", ["quotas_gte"])
    assert resp.status_code == 400
    assert "quotas_gte" in resp.get_data(as_text=True)

    # a real operationId, but storage_operator-only
    resp = _create(api, "services", ["people_get"])
    assert resp.status_code == 400
    assert "people_get" in resp.get_data(as_text=True)

    resp = _create(api, "services", ["quotas_get", "quotas_gte", "people_get", "nope"])
    assert resp.status_code == 400
    text = resp.get_data(as_text=True)
    assert all(bad in text for bad in ("quotas_gte", "people_get", "nope"))

    resp = _create(api, "bastion", ["quotas_get"])
    assert resp.status_code == 400
    assert "quotas_get" in resp.get_data(as_text=True)

    # nothing was minted by any of the refusals
    assert "allowed-ops probe" not in _token_names(api)


@pytest.mark.parametrize(
    "token_class, narrowed",
    [
        ("services", ["quotas_get", "quotas_uuid_get", "quotas_uuid_put"]),
        ("readonly", ["journey_tracker_people_get"]),
        ("storage_operator", ["people_get", "storage_get", "storage_post"]),
        ("bastion", ["bastionkeys_get"]),
    ],
)
def test_create_stores_a_valid_narrowed_list_per_class(api, token_class, narrowed):
    flask_app, _ = api
    from swagger_server.database.models.service_tokens import ServiceToken

    minted = _mint(
        api, name="narrowed", token_class=token_class, allowed_operations=narrowed
    )
    assert minted["allowed_operations"] == narrowed
    with flask_app.app_context():
        row = ServiceToken.query.filter_by(uuid=minted["uuid"]).one()
        assert row.allowed_operations == narrowed

    # rotate takes no body: the stored list survives it untouched
    rotated = _post(
        api, "/admin/service-tokens/{0}/rotate".format(minted["uuid"]), cookie=True
    )
    assert rotated.status_code == 200
    assert rotated.get_json()["results"][0]["allowed_operations"] == narrowed


@pytest.mark.parametrize(
    "token_class", ["storage_operator", "readonly", "services", "bastion"]
)
def test_create_accepts_null_allowed_operations_for_every_class(api, token_class):
    flask_app, _ = api
    from swagger_server.database.models.service_tokens import ServiceToken

    minted = _mint(api, name="class default", token_class=token_class)
    with flask_app.app_context():
        row = ServiceToken.query.filter_by(uuid=minted["uuid"]).one()
        assert row.allowed_operations is None


def test_create_refuses_an_explicit_null_allowed_operations(api):
    """Omitting the key is how class-default privileges are requested; an
    explicit JSON null is a 400 from schema validation and mints nothing."""
    before = _token_names(api)
    resp = _post(
        api,
        "/admin/service-tokens",
        body={
            "name": "explicit null",
            "token_class": "services",
            "allowed_operations": None,
        },
        cookie=True,
    )
    assert resp.status_code == 400, resp.get_data(as_text=True)
    assert _token_names(api) == before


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

    # (was admin_service_tokens_get, which no token class is granted and which
    # creation now refuses; admin_jobs_get is a real services op, just not this one)
    denied = _mint(api, name="scoped wrong op", allowed_operations=["admin_jobs_get"])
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


# ---------------------------------------------------------------------------
# Rotate can set a new expiry (18-1, W1d-6). The old and new credentials are
# presented to a real endpoint; the row is read back from the database.
# ---------------------------------------------------------------------------



def _days_ahead(days):
    from datetime import datetime, timedelta, timezone

    value = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=days)
    return value.isoformat()


# Inside the bound on expires_on (two years): a renewal a year out, and the
# expiry a token under test starts with.
_FAR = _days_ahead(365)
_INITIAL = _days_ahead(30)


def _rotate(api, token_uuid, body=None, cookie=True, bearer=None):
    return _post(
        api,
        "/admin/service-tokens/{0}/rotate".format(token_uuid),
        body=body,
        cookie=cookie,
        bearer=bearer,
    )


def _row_state(api, token_uuid):
    """(token_id, token_hash, expires_on, revoked_at, allowed_operations)."""
    flask_app, _ = api
    from swagger_server.database.models.service_tokens import ServiceToken

    with flask_app.app_context():
        row = ServiceToken.query.filter_by(uuid=token_uuid).one()
        return (
            row.token_id,
            row.token_hash,
            row.expires_on,
            row.revoked_at,
            row.allowed_operations,
        )


def _force_expires_on(api, token_uuid, expires_on):
    """Write expires_on straight to the row (no API can store a past expiry)."""
    flask_app, db = api
    from swagger_server.database.models.service_tokens import ServiceToken

    with flask_app.app_context():
        ServiceToken.query.filter_by(uuid=token_uuid).update(
            {ServiceToken.expires_on: expires_on}
        )
        db.session.commit()


def _works(api, token):
    return _get(api, "/admin/tasks", bearer=token).status_code


def _utc(value):
    from datetime import timezone

    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


@pytest.mark.parametrize("body", [None, {}], ids=["no-body", "empty-object"])
@pytest.mark.parametrize("initial", [None, _INITIAL], ids=["none", "initial"])
def test_rotate_without_expires_on_replaces_credential_and_keeps_expiry(
    api, body, initial
):
    extra = {"expires_on": initial} if initial else {}
    minted = _mint(api, name="rotate keeps expiry", **extra)
    before = _row_state(api, minted["uuid"])
    resp = _rotate(api, minted["uuid"], body=body)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    rotated = resp.get_json()["results"][0]
    after = _row_state(api, minted["uuid"])
    assert after[2] == before[2]
    # .get: whether a null field is emitted depends on the response indent
    assert rotated.get("expires_on") == minted.get("expires_on")
    assert after[0] != before[0] and after[1] != before[1]
    assert _works(api, minted["token"]) == 401
    assert _works(api, rotated["token"]) == 200


@pytest.mark.parametrize("initial", [None, _INITIAL], ids=["none", "initial"])
def test_rotate_with_expires_on_stores_it_and_swaps_the_credential(api, initial):
    from datetime import datetime, timezone

    extra = {"expires_on": initial} if initial else {}
    minted = _mint(api, name="rotate renews", **extra)
    resp = _rotate(api, minted["uuid"], body={"expires_on": _FAR})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    rotated = resp.get_json()["results"][0]
    assert rotated["uuid"] == minted["uuid"]
    assert rotated["token"] != minted["token"]
    token_id, _, expires_on, _, _ = _row_state(api, minted["uuid"])
    assert _utc(expires_on) == datetime.fromisoformat(_FAR)
    assert token_id == rotated["token_id"]
    assert datetime.fromisoformat(rotated["expires_on"]) == _utc(expires_on)
    # the new credential works, the old one is rejected
    assert _works(api, rotated["token"]) == 200
    assert _works(api, minted["token"]) == 401
    # and the details endpoint agrees
    details = _get(
        api, "/admin/service-tokens/{0}".format(minted["uuid"]), cookie=True
    ).get_json()["results"][0]
    assert details["expires_on"] == rotated["expires_on"]


@pytest.mark.parametrize(
    "body",
    [
        {"expires_on": "2020-01-01T00:00:00Z"},
        {"expires_on": "not-a-date"},
        {"expires_on": "10000-01-01T00:00:00Z"},
        {"expires_on": "2031-02-30T00:00:00Z"},
        {"expires_on": ""},
        {"expires_on": None},
        {"expires_on": 1893456000},
        {"expires_on": _FAR, "allowed_operations": ["admin_tasks_get"]},
        {"allowed_operations": ["admin_tasks_get"]},
        {"expires_on": _FAR, "name": "renamed"},
        [],
        _FAR,
    ],
    ids=[
        "past",
        "malformed",
        "year-out-of-range",
        "no-such-day",
        "empty-string",
        "null",
        "number",
        "valid-plus-allowed-operations",
        "allowed-operations-only",
        "valid-plus-name",
        "array-body",
        "string-body",
    ],
)
def test_rotate_with_a_bad_body_is_400_and_nothing_changes(api, body):
    minted = _mint(
        api, name="rotate refuses", expires_on=_INITIAL
    )
    before = _row_state(api, minted["uuid"])
    resp = _rotate(api, minted["uuid"], body=body)
    assert resp.status_code == 400, resp.get_data(as_text=True)
    assert _row_state(api, minted["uuid"]) == before
    # the credential included: the original still works
    assert _works(api, minted["token"]) == 200


@pytest.mark.parametrize(
    "value, status",
    [
        ("2020-01-01T00:00:00Z", 400),
        (None, 400),
        (7, 400),
        (_FAR, 200),
        (_FAR.replace("+00:00", "Z"), 200),
        (_FAR.replace("+00:00", ""), 400),
        ("2099-01-01T00:00:00Z", 400),
        ("not-a-date", 400),
    ],
    ids=[
        "past",
        "null",
        "number",
        "offset",
        "z",
        "naive",
        "beyond-the-bound",
        "malformed",
    ],
)
def test_rotate_and_create_answer_alike_on_expires_on(api, value, status):
    """The same value through both endpoints, which share one validator."""
    minted = _mint(api, name="rotate vs create")
    create = _post(
        api,
        "/admin/service-tokens",
        body={"name": "create probe", "token_class": "services", "expires_on": value},
        cookie=True,
    )
    rotate = _rotate(api, minted["uuid"], body={"expires_on": value})
    assert (create.status_code, rotate.status_code) == (status, status)
    if status == 200:
        assert (
            rotate.get_json()["results"][0]["expires_on"]
            == create.get_json()["results"][0]["expires_on"]
        )


def _cookie_client(api):
    flask_app, _ = api
    client = flask_app.test_client()
    name, value = next(iter(_vouch_cookie().items()))
    client.set_cookie("localhost", name, value)
    return client


def test_rotate_with_a_json_content_type_and_no_bytes_is_now_400(api):
    """KNOWN CHANGE. While rotate declared no body, a request carrying
    Content-Type: application/json and zero bytes was served (nothing read
    the body). Now the generated controller calls get_json() on it, as it
    does for every body-taking operation, and Werkzeug answers 400. Nothing
    is rotated. A request with no body and no JSON content type is unchanged
    (pinned above). Held here so the change is deliberate, not discovered."""
    minted = _mint(api, name="bare content type")
    before = _row_state(api, minted["uuid"])
    resp = _cookie_client(api).post(
        "/admin/service-tokens/{0}/rotate".format(minted["uuid"]),
        content_type="application/json",
    )
    assert resp.status_code == 400
    assert _row_state(api, minted["uuid"]) == before
    assert _works(api, minted["token"]) == 200


@pytest.mark.parametrize("body", [None, {}, {"expires_on": _FAR}])
def test_rotate_is_403_for_every_token_class_whatever_the_body(api, body):
    target = _mint(api, name="rotate authz target")
    before = _row_state(api, target["uuid"])
    callers = {
        "env services": _SERVICES_TOKEN,
        "env readonly": _READONLY_TOKEN,
    }
    for token_class in ("services", "readonly", "storage_operator"):
        callers["managed " + token_class] = _mint(
            api, name="rotate caller", token_class=token_class
        )["token"]
    for label, bearer in callers.items():
        resp = _rotate(api, target["uuid"], body=body, cookie=False, bearer=bearer)
        assert resp.status_code == 403, label
    # a token cannot rotate itself either
    resp = _rotate(api, target["uuid"], body=body, cookie=False, bearer=target["token"])
    assert resp.status_code == 403
    # a bastion-class token is not a bearer identity at all: 401, as on every op
    bastion = _mint(api, name="rotate caller", token_class="bastion")["token"]
    resp = _rotate(api, target["uuid"], body=body, cookie=False, bearer=bastion)
    assert resp.status_code == 401
    # and no credential is 401
    assert _rotate(api, target["uuid"], body=body, cookie=False).status_code == 401
    assert _row_state(api, target["uuid"]) == before
    assert _works(api, target["token"]) == 200


@pytest.mark.parametrize("body", [None, {}, {"expires_on": _FAR}])
def test_rotate_of_a_revoked_token_is_400_whatever_the_body(api, body):
    """As before: revoked is final, and a new expires_on does not undo it."""
    minted = _mint(api, name="revoked stays revoked")
    resp = _post(
        api, "/admin/service-tokens/{0}/revoke".format(minted["uuid"]), cookie=True
    )
    assert resp.status_code == 200
    before = _row_state(api, minted["uuid"])
    assert before[3] is not None
    resp = _rotate(api, minted["uuid"], body=body)
    assert resp.status_code == 400
    assert "revoked" in resp.get_data(as_text=True)
    assert _row_state(api, minted["uuid"]) == before
    assert _works(api, minted["token"]) == 401


@pytest.mark.parametrize("body", [None, {}], ids=["no-body", "empty-object"])
def test_rotate_of_an_expired_token_without_expires_on_stays_expired(api, body):
    """As before: rotate never looked at expires_on. An expired token gets a
    new credential, and neither the old nor the new one verifies."""
    from datetime import datetime, timedelta, timezone

    minted = _mint(api, name="expired rotates")
    assert _works(api, minted["token"]) == 200
    expired = datetime.now(timezone.utc) - timedelta(days=3)
    _force_expires_on(api, minted["uuid"], expired)
    assert _works(api, minted["token"]) == 401
    resp = _rotate(api, minted["uuid"], body=body)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    rotated = resp.get_json()["results"][0]
    assert rotated["token"] != minted["token"]
    assert _utc(_row_state(api, minted["uuid"])[2]) == expired
    assert _works(api, minted["token"]) == 401
    assert _works(api, rotated["token"]) == 401


def test_rotate_with_expires_on_brings_an_expired_token_back(api):
    """Owner ruling, 2026-12-15: allowed. Expired and not revoked: a rotate
    with a future expires_on renews it. The pre-expiry credential stays dead."""
    from datetime import datetime, timedelta, timezone

    minted = _mint(api, name="expired renewed")
    _force_expires_on(
        api, minted["uuid"], datetime.now(timezone.utc) - timedelta(days=3)
    )
    assert _works(api, minted["token"]) == 401
    resp = _rotate(api, minted["uuid"], body={"expires_on": _FAR})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    rotated = resp.get_json()["results"][0]
    assert _utc(_row_state(api, minted["uuid"])[2]) == datetime.fromisoformat(_FAR)
    assert _works(api, rotated["token"]) == 200
    assert _works(api, minted["token"]) == 401


def test_rotate_does_not_validate_or_change_a_stored_allowed_operations(api):
    """A stored list that create would now refuse survives a renewing rotate."""
    flask_app, db = api
    from swagger_server.database.models.service_tokens import ServiceToken

    minted = _mint(api, name="stale scope", allowed_operations=["admin_tasks_get"])
    stale = ["admin_tasks_gte", "admin_service_tokens_get"]
    with flask_app.app_context():
        ServiceToken.query.filter_by(uuid=minted["uuid"]).update(
            {ServiceToken.allowed_operations: stale}
        )
        db.session.commit()
    resp = _rotate(api, minted["uuid"], body={"expires_on": _FAR})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert resp.get_json()["results"][0]["allowed_operations"] == stale
    state = _row_state(api, minted["uuid"])
    assert state[4] == stale
    from datetime import datetime

    assert state[2] is not None and _utc(state[2]) == datetime.fromisoformat(_FAR)


# ---------------------------------------------------------------------------
# A rotate body that is not a JSON object is refused before anything is
# written (review of #396, finding 1). The body schema is nullable so that a
# bodiless rotate validates; that also switches off Connexion's own 415, and
# the generated controller only reads a body whose content type is JSON. So a
# form-encoded {"expires_on": ...} (curl -d without -H) used to rotate the
# credential and drop the expiry on the floor.
# ---------------------------------------------------------------------------


def _soon(days=300):
    return _days_ahead(days)


def _rotate_raw(api, token_uuid, **kwargs):
    return _cookie_client(api).post(
        "/admin/service-tokens/{0}/rotate".format(token_uuid), **kwargs
    )


def _expiry_json():
    return json.dumps({"expires_on": _soon()})


_NOT_A_JSON_OBJECT = {
    # curl -X POST .../rotate -d '{"expires_on": ...}' sends exactly this
    "form-encoded": (
        lambda: {
            "data": _expiry_json(),
            "content_type": "application/x-www-form-urlencoded",
        },
        415,
    ),
    "form-encoded-fields": (
        lambda: {
            "data": {"expires_on": _soon()},
            "content_type": "application/x-www-form-urlencoded",
        },
        415,
    ),
    "text-plain": (
        lambda: {"data": _expiry_json(), "content_type": "text/plain"},
        415,
    ),
    "multipart": (
        lambda: {
            "data": {"expires_on": _soon()},
            "content_type": "multipart/form-data",
        },
        415,
    ),
    "octet-stream": (
        lambda: {"data": _expiry_json(), "content_type": "application/octet-stream"},
        415,
    ),
    "no-content-type": (lambda: {"data": _expiry_json()}, 415),
    "json-null": (lambda: {"data": "null", "content_type": "application/json"}, 400),
    "json-array": (lambda: {"data": "[]", "content_type": "application/json"}, 400),
    "json-string": (
        lambda: {"data": json.dumps(_soon()), "content_type": "application/json"},
        400,
    ),
    "json-number": (lambda: {"data": "7", "content_type": "application/json"}, 400),
    "json-true": (lambda: {"data": "true", "content_type": "application/json"}, 400),
    "json-malformed": (
        lambda: {"data": '{"expires_on": ', "content_type": "application/json"},
        400,
    ),
    "json-whitespace-only": (
        lambda: {"data": "  ", "content_type": "application/json"},
        400,
    ),
}


@pytest.mark.parametrize("case", sorted(_NOT_A_JSON_OBJECT))
def test_rotate_body_that_is_not_a_json_object_is_refused_and_nothing_changes(
    api, case
):
    make_kwargs, status = _NOT_A_JSON_OBJECT[case]
    minted = _mint(api, name="rotate raw body " + case, expires_on=_soon(30))
    before = _row_state(api, minted["uuid"])
    kwargs = make_kwargs()
    resp = _rotate_raw(api, minted["uuid"], **kwargs)
    if "content_type" not in kwargs:
        # the case is only what it says if no content type went out
        assert not resp.request.content_type
    assert resp.status_code == status, resp.get_data(as_text=True)
    after = _row_state(api, minted["uuid"])
    # stored hash and expiry unchanged (and everything else read back)
    assert after[1] == before[1]
    assert after[2] == before[2]
    assert after == before
    # the old credential still authenticates
    assert _works(api, minted["token"]) == 200


@pytest.mark.parametrize(
    "bearer", [None, _SERVICES_TOKEN], ids=["anonymous", "env-services-token"]
)
def test_rotate_with_a_form_body_tells_an_unauthorized_caller_nothing_new(api, bearer):
    """The body check runs after authn and authz: 401 and 403 are unchanged."""
    minted = _mint(api, name="rotate raw body authz")
    before = _row_state(api, minted["uuid"])
    headers = {"Authorization": "Bearer {0}".format(bearer)} if bearer else {}
    resp = _client(api).post(
        "/admin/service-tokens/{0}/rotate".format(minted["uuid"]),
        data=_expiry_json(),
        content_type="application/x-www-form-urlencoded",
        headers=headers,
    )
    assert resp.status_code == (403 if bearer else 401)
    assert _row_state(api, minted["uuid"]) == before


@pytest.mark.parametrize(
    "content_type",
    [None, "application/x-www-form-urlencoded", "text/plain"],
    ids=["no-content-type", "form", "text"],
)
def test_rotate_with_no_body_bytes_still_rotates(api, content_type):
    """No bytes is no body, whatever a non-JSON content type header says."""
    minted = _mint(api, name="rotate no bytes", expires_on=_soon(30))
    before = _row_state(api, minted["uuid"])
    kwargs = {"content_type": content_type} if content_type else {}
    resp = _rotate_raw(api, minted["uuid"], **kwargs)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    after = _row_state(api, minted["uuid"])
    assert after[2] == before[2]
    assert after[0] != before[0] and after[1] != before[1]
    assert _works(api, minted["token"]) == 401
    assert _works(api, resp.get_json()["results"][0]["token"]) == 200



# ---------------------------------------------------------------------------
# expires_on has an upper bound, on create and on rotate (review of #396,
# finding 2). Without one, 9999-12-31T23:59:59-01:00 is stored as year 10000,
# which psycopg2 cannot read back: the write commits, the response is a 500,
# and every later read of that row (and of any list page holding it) is a 500.
# ---------------------------------------------------------------------------


def _db_now(api):
    flask_app, db = api
    from sqlalchemy import func

    with flask_app.app_context():
        return _utc(db.session.query(func.now()).scalar())


def _max_days():
    from swagger_server.response_code import admin_service_tokens_controller

    return admin_service_tokens_controller._EXPIRES_ON_MAX_DAYS


def _create_with_expiry(api, value, name="bound probe"):
    return _post(
        api,
        "/admin/service-tokens",
        body={"name": name, "token_class": "services", "expires_on": value},
        cookie=True,
    )


def _token_count(api):
    flask_app, _ = api
    from swagger_server.database.models.service_tokens import ServiceToken

    with flask_app.app_context():
        return ServiceToken.query.count()


def _every_token_is_readable(api):
    """List every page and read every row: a bricked row is a 500 here."""
    total = _token_count(api)
    resp = _get(
        api, "/admin/service-tokens?limit={0}".format(max(total, 1)), cookie=True
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert len(resp.get_json()["results"]) == total


# The far end of what Postgres and Python can each hold, with each sign of
# offset: the first is the reviewer's request, the last two overflow datetime
# itself when normalised to UTC.
_BEYOND_ANY_BOUND = [
    "9999-12-31T23:59:59-01:00",
    "9999-12-31T23:59:59Z",
    "9999-12-31T23:59:59.999999+00:00",
    "9999-12-31T23:59:59+23:59",
    "9999-12-31T23:59:59-23:59",
    "9999-12-31T23:59:59.999999-23:59",
    "9999-01-01T00:00:00+00:00",
    "2099-01-01T00:00:00Z",
]


def test_the_default_bound_is_two_years():
    assert _max_days() == 730


@pytest.mark.parametrize("value", _BEYOND_ANY_BOUND)
def test_rotate_refuses_an_expires_on_beyond_the_bound(api, value):
    minted = _mint(api, name="bound rotate", expires_on=_soon(30))
    before = _row_state(api, minted["uuid"])
    resp = _rotate(api, minted["uuid"], body={"expires_on": value})
    assert resp.status_code == 400, resp.get_data(as_text=True)
    assert _row_state(api, minted["uuid"]) == before
    assert _works(api, minted["token"]) == 200
    _every_token_is_readable(api)


@pytest.mark.parametrize("value", _BEYOND_ANY_BOUND)
def test_create_refuses_an_expires_on_beyond_the_bound(api, value):
    count = _token_count(api)
    resp = _create_with_expiry(api, value)
    assert resp.status_code == 400, resp.get_data(as_text=True)
    assert _token_count(api) == count
    _every_token_is_readable(api)


@pytest.mark.parametrize("hours, accepted", [(-1, True), (1, False)])
def test_the_bound_is_measured_on_the_database_clock(api, hours, accepted):
    """An hour inside the bound is stored; an hour outside is a 400."""
    from datetime import timedelta

    edge = (_db_now(api) + timedelta(days=_max_days(), hours=hours)).replace(
        microsecond=0
    )
    value = edge.isoformat()

    count = _token_count(api)
    created = _create_with_expiry(api, value, name="bound edge create")
    minted = _mint(api, name="bound edge rotate", expires_on=_soon(30))
    before = _row_state(api, minted["uuid"])
    rotated = _rotate(api, minted["uuid"], body={"expires_on": value})
    if accepted:
        assert (created.status_code, rotated.status_code) == (200, 200)
        created_uuid = created.get_json()["results"][0]["uuid"]
        assert _utc(_row_state(api, created_uuid)[2]) == edge
        assert _utc(_row_state(api, minted["uuid"])[2]) == edge
        assert _works(api, rotated.get_json()["results"][0]["token"]) == 200
    else:
        assert (created.status_code, rotated.status_code) == (400, 400)
        for resp in (created, rotated):
            assert "no more than {0} days".format(_max_days()) in resp.get_data(
                as_text=True
            )
        assert _token_count(api) == count + 1  # the rotate target only
        assert _row_state(api, minted["uuid"]) == before
        assert _works(api, minted["token"]) == 200
    _every_token_is_readable(api)


@pytest.mark.parametrize(
    "value, instant",
    [
        ("{d}T12:00:00+05:30", "{d}T06:30:00+00:00"),
        ("{d}T23:30:00-08:00", "{n}T07:30:00+00:00"),
    ],
)
def test_an_accepted_expires_on_is_stored_and_returned_as_utc(api, value, instant):
    from datetime import datetime, timedelta

    day = (_db_now(api) + timedelta(days=200)).date()
    value = value.format(d=day.isoformat())
    expected = datetime.fromisoformat(
        instant.format(d=day.isoformat(), n=(day + timedelta(days=1)).isoformat())
    )
    minted = _mint(api, name="utc rotate", expires_on=_soon(30))
    rotated = _rotate(api, minted["uuid"], body={"expires_on": value})
    created = _create_with_expiry(api, value, name="utc create")
    for resp in (rotated, created):
        assert resp.status_code == 200, resp.get_data(as_text=True)
        result = resp.get_json()["results"][0]
        returned = datetime.fromisoformat(result["expires_on"])
        assert returned == expected
        assert returned.utcoffset() == timedelta(0)
        assert _utc(_row_state(api, result["uuid"])[2]) == expected


# ---------------------------------------------------------------------------
# A UTC offset of 24 hours or more is not an offset (review of #396, finding
# 3). It used to raise outside the handler's parse guard: a 500. The dates are
# inside the bound so that the bound is not what refuses them.
# ---------------------------------------------------------------------------

_OFFSET_OUT_OF_RANGE = ["+25:00", "-25:00", "+24:00", "-24:00", "+99:59", "-48:30"]


@pytest.mark.parametrize("offset", _OFFSET_OUT_OF_RANGE)
def test_an_offset_of_24_hours_or_more_is_400_on_rotate_and_create(api, offset):
    value = _days_ahead(200)[:19] + offset
    minted = _mint(api, name="offset rotate", expires_on=_INITIAL)
    before = _row_state(api, minted["uuid"])
    count = _token_count(api)
    rotated = _rotate(api, minted["uuid"], body={"expires_on": value})
    created = _create_with_expiry(api, value, name="offset create")
    assert (rotated.status_code, created.status_code) == (400, 400)
    for resp in (rotated, created):
        assert "RFC" in resp.get_data(as_text=True)
    assert _row_state(api, minted["uuid"]) == before
    assert _token_count(api) == count
    assert _works(api, minted["token"]) == 200


# ---------------------------------------------------------------------------
# expires_on is a strict RFC 3339 date-time with an explicit offset or Z, on
# create and on rotate (review of #396, finding 4). dateutil took "28", "Sat"
# and "2030" and stored an expiry nobody meant; and on create a string it
# could not parse raised in the generated controller, a 500.
# ---------------------------------------------------------------------------

_EXPECTED_FORM = "YYYY-MM-DDThh:mm:ss"


def _not_rfc3339():
    stamp = _days_ahead(200)  # inside the bound: the form is what is refused
    day, clock = stamp[:10], stamp[11:19]
    year = int(day[:4])
    return {
        # the reviewer's five, each of which was a 200 that replaced the credential
        "day-of-month": "28",
        "weekday": "Sat",
        "bare-year": "2030",
        "bare-year-inside-the-bound": str(year),
        "us-date": "12/11/2099",
        "zone-name": "2099-01-01T00:00:00 EST",
        "zone-name-inside-the-bound": "{0}T{1} EST".format(day, clock),
        # no offset
        "naive": "{0}T{1}".format(day, clock),
        "date-only": day,
        "naive-fraction": "{0}T{1}.5".format(day, clock),
        # nearly
        "space-separator": "{0} {1}Z".format(day, clock),
        "no-seconds": "{0}T{1}Z".format(day, clock[:5]),
        "offset-without-colon": "{0}T{1}+0000".format(day, clock),
        "offset-hours-only": "{0}T{1}+00".format(day, clock),
        "offset-minute-60": "{0}T{1}+00:60".format(day, clock),
        "basic-format": "{0}T{1}Z".format(day.replace("-", ""), clock.replace(":", "")),
        "leading-space": " {0}T{1}Z".format(day, clock),
        "trailing-newline": "{0}T{1}Z\n".format(day, clock),
        "trailing-junk": "{0}T{1}Zjunk".format(day, clock),
        "empty-fraction": "{0}T{1}.Z".format(day, clock),
        "comma-fraction": "{0}T{1},5Z".format(day, clock),
        "arabic-indic-digits": "{0}T{1}Z".format(
            day.translate({ord(str(d)): 0x0660 + d for d in range(10)}), clock
        ),
        # well formed, not a real instant
        "hour-24": "{0}T24:00:00Z".format(day),
        "minute-60": "{0}T00:60:00Z".format(day),
        "second-60": "{0}T23:59:60Z".format(day),
        "month-13": "{0}-13-01T00:00:00Z".format(year),
        "day-0": "{0}-01-00T00:00:00Z".format(year),
        # what create answered with a 500
        "not-a-date": "not-a-date",
        "empty": "",
        "blank": "   ",
        "feb-30": "{0}-02-30T00:00:00Z".format(year + 1),
        "five-digit-year": "10000-01-01T00:00:00Z",
        "year-0": "0000-01-01T00:00:00Z",
        "epoch-seconds": "1893456000",
        "very-long": "9" * 5000,
    }


@pytest.mark.parametrize("case", sorted(_not_rfc3339()))
def test_an_expires_on_that_is_not_rfc3339_is_400_on_rotate_and_create(api, case):
    value = _not_rfc3339()[case]
    minted = _mint(api, name="strict rotate", expires_on=_INITIAL)
    before = _row_state(api, minted["uuid"])
    count = _token_count(api)
    rotated = _rotate(api, minted["uuid"], body={"expires_on": value})
    created = _create_with_expiry(api, value, name="strict create")
    assert (rotated.status_code, created.status_code) == (400, 400)
    for resp in (rotated, created):
        # the answer names the form that is expected
        assert _EXPECTED_FORM in resp.get_data(as_text=True)
    assert _row_state(api, minted["uuid"]) == before
    assert _token_count(api) == count
    assert _works(api, minted["token"]) == 200


def _rfc3339_forms():
    """(sent, the UTC instant it names) for every accepted spelling."""
    from datetime import datetime, timedelta, timezone

    base = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=200)
    stamp = base.strftime("%Y-%m-%dT%H:%M:%S")
    return {
        "z": (stamp + "Z", base),
        "lowercase-t-and-z": (stamp.replace("T", "t") + "z", base),
        "plus-zero": (stamp + "+00:00", base),
        "minus-zero": (stamp + "-00:00", base),
        "plus-0530": (stamp + "+05:30", base - timedelta(hours=5, minutes=30)),
        "minus-0800": (stamp + "-08:00", base + timedelta(hours=8)),
        "plus-2359": (stamp + "+23:59", base - timedelta(hours=23, minutes=59)),
        "tenths": (stamp + ".5Z", base + timedelta(milliseconds=500)),
        "microseconds": (stamp + ".123456Z", base + timedelta(microseconds=123456)),
        # finer than the column holds: cut, not rounded
        "nanoseconds": (stamp + ".123456789Z", base + timedelta(microseconds=123456)),
    }


@pytest.mark.parametrize("case", sorted(_rfc3339_forms()))
def test_every_rfc3339_spelling_is_accepted_and_names_the_same_instant(api, case):
    value, instant = _rfc3339_forms()[case]
    minted = _mint(api, name="strict ok rotate", expires_on=_INITIAL)
    rotated = _rotate(api, minted["uuid"], body={"expires_on": value})
    created = _create_with_expiry(api, value, name="strict ok create")
    for resp in (rotated, created):
        assert resp.status_code == 200, resp.get_data(as_text=True)
        result = resp.get_json()["results"][0]
        assert abs(_utc(_row_state(api, result["uuid"])[2]) - instant).total_seconds() < 5
    assert _works(api, rotated.get_json()["results"][0]["token"]) == 200
    assert _works(api, minted["token"]) == 401


@pytest.mark.parametrize("value", [None, 7, 7.5, True, [], {}])
def test_create_refuses_an_expires_on_that_is_not_a_string(api, value):
    count = _token_count(api)
    assert _create_with_expiry(api, value).status_code == 400
    assert _token_count(api) == count


# ---------------------------------------------------------------------------
# A database error on the create INSERT or the rotate UPDATE must not put the
# new token_hash in a log line. SQLAlchemy's message for a failed statement
# carries the statement and its bound parameters, and the handlers logged
# str(exc). The collision is forced: the next minted token_id is one that
# already exists, which violates constraint_service_tokens_token_id.
# ---------------------------------------------------------------------------


def _force_token_id_collision(monkeypatch, existing_token_id):
    """Make the next mint collide. Returns (plaintext, its stored hash)."""
    from swagger_server.response_code import admin_service_tokens_controller as rc

    plaintext = "fabt_{0}_{1}".format(existing_token_id, "collision-probe-not-a-secret")
    monkeypatch.setattr(rc, "_mint_token", lambda: (existing_token_id, plaintext))
    return plaintext, rc.token_sha256(plaintext)


def _assert_nothing_of_the_credential_leaked(resp, caplog, plaintext, token_hash):
    assert resp.status_code == 500
    logged = "\n".join(
        [caplog.text] + [str(record.__dict__) for record in caplog.records]
    )
    wire = resp.get_data(as_text=True) + repr(list(resp.headers))
    for where in (logged, wire):
        assert token_hash not in where
        assert plaintext not in where
        assert "collision-probe-not-a-secret" not in where
        assert "[parameters:" not in where and "[SQL:" not in where
    # the failure is still logged, by what kind of error it was
    assert "IntegrityError" in logged


def test_a_failed_rotate_update_does_not_log_the_new_token_hash(
    api, monkeypatch, caplog
):
    other = _mint(api, name="hash leak other")
    minted = _mint(api, name="hash leak rotate", expires_on=_INITIAL)
    before = _row_state(api, minted["uuid"])
    plaintext, token_hash = _force_token_id_collision(monkeypatch, other["token_id"])
    with caplog.at_level("DEBUG"):
        resp = _rotate(api, minted["uuid"], body={"expires_on": _FAR})
    _assert_nothing_of_the_credential_leaked(resp, caplog, plaintext, token_hash)
    assert _row_state(api, minted["uuid"]) == before
    assert _works(api, minted["token"]) == 200
    assert _works(api, other["token"]) == 200


def test_a_failed_create_insert_does_not_log_the_new_token_hash(
    api, monkeypatch, caplog
):
    other = _mint(api, name="hash leak other")
    count = _token_count(api)
    plaintext, token_hash = _force_token_id_collision(monkeypatch, other["token_id"])
    with caplog.at_level("DEBUG"):
        resp = _create_with_expiry(api, _FAR, name="hash leak create")
    _assert_nothing_of_the_credential_leaked(resp, caplog, plaintext, token_hash)
    assert _token_count(api) == count
    assert _works(api, other["token"]) == 200
