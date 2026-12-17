"""Step-16a live auth A/B suite: the ported auth stack against the legacy
gates over one seeded throwaway Postgres.

What runs A/B (same credentials, both stacks):
  * the strict-gate 401 matrix — legacy @login_required (via GET
    /people/preferences) and @login_or_token_required (via GET /whoami)
    against two probe routes mounted on the pilot app that exercise
    cookie_identity / cookie_or_bearer_identity over HTTP;
  * the bearer identity tiers on the REAL optional-auth route
    GET /projects/{uuid} — env static tokens, managed fabt_ tokens
    (valid / scoped-allowed / scoped-denied / revoked / expired /
    hash-mismatch / malformed), and CM JWTs (valid / revoked / bad
    signature) — raw bytes compared;
  * the terminal-401 rule: an invalid Authorization header 401s even when a
    valid cookie rides the same request (no cookie fallback).

Single-stack (pilot) assertions:
  * the credential is validated exactly once per request;
  * PSK single-flight: with the advisory lock held elsewhere the request
    serves the stored (stale) key and performs no fetch; with it free,
    exactly one fetch refreshes the row (same lock keys as the sync stack).

CM identity uses a test RSA keypair: the public JWK is seeded into the PSK
tracker row exactly as the worker would store it; tokens are signed locally.

Later sections reuse the same credential corpus for the ported read domains:
17c-4 (journey-tracker, 22 shapes) and 17d-4 (the seven people reads: 28
shapes x 7 ops, target permutations on /people/{uuid}, request shapes, the
last_used_at 2 -> 1 stamp and single-AUTHN-line pins, and the uis 403-stream
consumer's exact request).

Gates: pytest.importorskip("fastapi") + FASTAPI_PILOT_TEST_DSN (see
test_fastapi_pilot_live.py for the throwaway-Postgres recipe).
"""

import hashlib
import json
import logging
import os
import shlex
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

_DSN = os.getenv("FASTAPI_PILOT_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live auth A/B test requires FASTAPI_PILOT_TEST_DSN (a reachable Postgres)",
)

# MUST precede any fabric_api / fastapi-dependent import (opt-in dep group).
fastapi = pytest.importorskip("fastapi")

from swagger_server.test import _pilot_fixture as fixture  # noqa: E402
from swagger_server.test import test_golden_responses as golden  # noqa: E402

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_THIS_DIR)))

# --- distinct env static tokens (env.template ships all three identical) ---
_ENV_TOKENS = {
    "ANSIBLE_AUTHORIZATION_TOKEN": "live-env-storage-operator-token",
    "READONLY_AUTHORIZATION_TOKEN": "live-env-readonly-token",
    "SERVICES_AUTHORIZATION_TOKEN": "live-env-services-token",
}

# --- managed fabt_ token corpus: (fixture key, class, kwargs) ---
_P1_PATH = None  # set at import of fixture constants below

_PERSONNEL_KEYS = (
    "project_creators",
    "project_members",
    "project_owners",
    "token_holders",
)


def _configure_environment():
    from sqlalchemy.engine import make_url

    url = make_url(_DSN)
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
    os.environ["POSTGRES_USER"] = url.username or "postgres"
    os.environ["POSTGRES_PASSWORD"] = url.password or ""
    os.environ["POSTGRES_SERVER"] = url.host or "127.0.0.1"
    os.environ["POSTGRES_PORT"] = str(url.port or 5432)
    os.environ["POSTGRES_DB"] = url.database or "postgres"
    os.environ["NGINX_ACCESS_CONTROL_ALLOW_ORIGIN"] = "https://127.0.0.1:8443"
    os.environ["CORS_ALLOWED_ORIGINS"] = fixture.EXTRA_ALLOWED_ORIGIN
    # same test vouch credentials as the spike module (process-global env)
    os.environ["VOUCH_COOKIE_NAME"] = "PilotVouchCookie"
    os.environ["VOUCH_JWT_SECRET"] = "pilot-spike-vouch-secret"
    # distinct env static tokens so class resolution is deterministic
    os.environ.update(_ENV_TOKENS)
    # the CM is never reachable in tests; fetches are monkeypatched fakes
    os.environ["FABRIC_CREDENTIAL_MANAGER"] = "http://127.0.0.1:9"


# ---------------------------------------------------------------------------
# CM test keypair + token minting
# ---------------------------------------------------------------------------


def _make_keypair():
    from cryptography.hazmat.primitives.asymmetric import rsa

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    from jwt.algorithms import RSAAlgorithm

    jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk.update(alg="RS256", use="sig", kid="step16a-test-key")
    return private_key, jwk


def _mint_cm_token(private_key, sub, name="CM Test User", minutes=60):
    import jwt as pyjwt

    now = datetime.now(timezone.utc)
    return pyjwt.encode(
        {
            "aud": "cilogon:/client_id/step16a",
            "email": "cm-user@example.org",
            "family_name": "User",
            "given_name": "CM",
            "iss": "https://cilogon.org",
            "name": name,
            "sub": sub,
            "iat": now,
            "exp": now + timedelta(minutes=minutes),
        },
        private_key,
        algorithm="RS256",
    )


def _sha256(text):
    digest = hashlib.new("sha256")
    digest.update(text.encode())
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# world fixture: seeded PG + tracker rows + managed tokens + both apps
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def auth_world(request):
    _configure_environment()

    from swagger_server.__main__ import app as flask_app
    from swagger_server.database.db import db
    from swagger_server.database.models.service_tokens import (
        EnumServiceTokenClass,
        ServiceToken,
    )
    from swagger_server.database.models.tasktracker import TaskTimeoutTracker
    from swagger_server.response_code import announcements_controller, cors_response

    # Registered before anything is seeded, so the database is handed back
    # empty however this module exits -- including a setup failure part-way
    # through seeding (#253). pytest runs it after the yield's own teardown,
    # i.e. once the pilot TestClient has exited and its engine is disposed.
    request.addfinalizer(lambda: fixture.reset_schema(db, flask_app))

    os.environ["CORE_API_JSON_RESPONSE_INDENT"] = str(cors_response._INDENT)
    os.environ["CORE_API_SERVER_URL"] = announcements_controller._SERVER_URL

    fixture.seed_announcements(db, flask_app)
    fixture.seed_projects_world(db, flask_app)
    fixture.seed_metrics_world(db, flask_app)
    fixture.seed_identity_world(db, flask_app)
    fixture.seed_people_world(db, flask_app)
    fixture.seed_storage_world(db, flask_app)
    fixture.seed_quotas_world(db, flask_app)

    private_key, jwk = _make_keypair()
    # distinct claims on purpose: RS256/PKCS1v15 is deterministic, so a token
    # minted in the same second with identical claims would be byte-identical
    # to this one — and therefore also on the TRL
    revoked_cm_token = _mint_cm_token(
        private_key,
        fixture.SUBS[fixture.MEMBER_UUID],
        name="Revoked CM User",
        minutes=30,
    )

    def _mint_managed(token_class, index, **kwargs):
        token_id = "16a%013x" % index
        plaintext = "fabt_{0}_{1}".format(token_id, "secret-{0}".format(index))
        record = ServiceToken()
        record.name = "step16a-{0}-{1}".format(token_class.name, index)
        record.token_class = token_class
        record.token_hash = _sha256(plaintext)
        record.token_id = token_id
        record.uuid = "16a00000-0000-4000-8000-%012x" % index
        for attr, value in kwargs.items():
            setattr(record, attr, value)
        db.session.add(record)
        return plaintext

    now = datetime.now(timezone.utc)
    with flask_app.app_context():
        # PSK/TRL tracker rows exactly as the worker stores them
        for name_env, value, timeout in (
            ("PSK_NAME", json.dumps(jwk), 86400),
            ("TRL_NAME", json.dumps([_sha256(revoked_cm_token)]), 300),
        ):
            tracker = TaskTimeoutTracker.query.filter_by(
                name=os.getenv(name_env)
            ).one_or_none()
            if tracker is None:
                tracker = TaskTimeoutTracker()
                tracker.name = os.getenv(name_env)
                tracker.description = "step16a live auth cache row"
                tracker.uuid = "16a-" + os.getenv(name_env)
                tracker.timeout_in_seconds = timeout
                db.session.add(tracker)
            tracker.value = value
            tracker.last_updated = now
            tracker.timeout_in_seconds = timeout

        ServiceToken.query.filter(ServiceToken.name.like("step16a-%")).delete(
            synchronize_session=False
        )
        managed = {
            "readonly": _mint_managed(EnumServiceTokenClass.readonly, 1),
            "scoped_allowed": _mint_managed(
                EnumServiceTokenClass.readonly,
                2,
                allowed_operations=["projects_uuid_get"],
            ),
            "scoped_denied": _mint_managed(
                EnumServiceTokenClass.readonly,
                3,
                allowed_operations=["version_get"],
            ),
            "revoked": _mint_managed(EnumServiceTokenClass.readonly, 4, revoked_at=now),
            "expired": _mint_managed(
                EnumServiceTokenClass.readonly,
                5,
                expires_on=now - timedelta(days=1),
            ),
            # 17d-4: the two classes the people reads distinguish beyond
            # readonly -- services passes services-auth for any sub, and a
            # storage_operator row is the one token arm of people_get
            "services": _mint_managed(EnumServiceTokenClass.services, 6),
            "storage_operator": _mint_managed(EnumServiceTokenClass.storage_operator, 7),
            # 18-1: a live, unscoped bastion row -- valid on bastionkeys_get
            # and worth nothing anywhere else
            "bastion": _mint_managed(EnumServiceTokenClass.bastion, 8),
        }
        # the row uuids, for the AUTHN audit-line pins (17d-4)
        managed_uuids = {
            name: ServiceToken.query.filter_by(
                token_id=plaintext.split("_")[1]
            ).one().uuid
            for name, plaintext in managed.items()
        }
        db.session.commit()

    from fastapi.testclient import TestClient
    from starlette.responses import JSONResponse

    from fabric_api.deps.auth import (
        IdentityContext,
        cookie_identity,
        cookie_or_bearer_identity,
    )
    from fabric_api.main import create_app

    os.environ["FASTAPI_PILOT_DATABASE_URI"] = _DSN
    pilot_app = create_app()

    def _identity_summary(identity: IdentityContext):
        return JSONResponse(
            {
                "authenticated": identity.authenticated,
                "source": identity.source,
                "subject": identity.subject,
                "token_class": identity.token_class,
                "service_token_uuid": identity.service_token_uuid,
                "active": identity.active,
                "display_name": identity.display_name,
            }
        )

    @pilot_app.get("/probe/cookie", operation_id="probe_cookie")
    async def probe_cookie(
        identity: IdentityContext = fastapi.Depends(cookie_identity),
    ):
        return _identity_summary(identity)

    @pilot_app.get("/probe/either", operation_id="probe_either")
    async def probe_either(
        identity: IdentityContext = fastapi.Depends(cookie_or_bearer_identity),
    ):
        return _identity_summary(identity)

    connexion_client = flask_app.test_client()
    with TestClient(pilot_app) as pilot_client:
        yield World(
            connexion_client=connexion_client,
            pilot_client=pilot_client,
            flask_app=flask_app,
            managed=managed,
            managed_uuids=managed_uuids,
            private_key=private_key,
            revoked_cm_token=revoked_cm_token,
            jwk=jwk,
        )


class World:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


# ---------------------------------------------------------------------------
# request helpers
# ---------------------------------------------------------------------------


def _connexion_get(client, path, cookie=None, authorization=None):
    """The Werkzeug client only honors cookies through its jar (a raw Cookie
    header is dropped), so identity rides set_cookie/delete_cookie."""
    cookie_name = os.environ["VOUCH_COOKIE_NAME"]
    if cookie is not None:
        client.set_cookie("localhost", cookie_name, cookie)
    headers = {"Authorization": authorization} if authorization else {}
    resp = client.get(path, headers=headers)
    if cookie is not None:
        client.delete_cookie("localhost", cookie_name)
    return resp.status_code, dict(resp.headers.items()), resp.get_data()


def _pilot_get(client, path, cookie=None, authorization=None):
    headers = {}
    if cookie is not None:
        headers["Cookie"] = "{0}={1}".format(os.environ["VOUCH_COOKIE_NAME"], cookie)
    if authorization:
        headers["Authorization"] = authorization
    resp = client.get(path, headers=headers)
    return resp.status_code, dict(resp.headers.items()), resp.content


def _normalize_personnel_order(body_text):
    try:
        parsed = json.loads(body_text)
    except ValueError:
        return body_text
    for result in parsed.get("results") or []:
        if not isinstance(result, dict):
            continue
        for key in _PERSONNEL_KEYS:
            value = result.get(key)
            if isinstance(value, list):
                result[key] = sorted(value, key=lambda person: str(person.get("uuid")))
    indent = int(os.environ.get("CORE_API_JSON_RESPONSE_INDENT", "0"))
    if indent != 0:
        return json.dumps(parsed, indent=indent, sort_keys=True)
    return json.dumps(parsed, sort_keys=True)


def _assert_ab(name, a, b, failures):
    a_status, a_headers, a_raw = a
    b_status, b_headers, b_raw = b
    if a_status != b_status:
        failures.append((name, "status", a_status, b_status, a_raw[:200], b_raw[:200]))
        return
    if golden.contract_headers(a_headers) != golden.contract_headers(b_headers):
        failures.append(
            (
                name,
                "headers",
                golden.contract_headers(a_headers),
                golden.contract_headers(b_headers),
            )
        )
    if a_raw != b_raw and _normalize_personnel_order(
        a_raw.decode("utf-8")
    ) != _normalize_personnel_order(b_raw.decode("utf-8")):
        failures.append((name, "body", a_raw[:300], b_raw[:300]))


# ---------------------------------------------------------------------------
# the strict-gate 401 matrix (legacy decorators vs probe routes)
# ---------------------------------------------------------------------------


def test_strict_gate_401_matrix_ab(auth_world):
    """Every denial case: status, X-Error, body bytes, and header contract
    must match the legacy decorators byte for byte."""
    valid_cookie = fixture.mint_vouch_cookie(fixture.SUBS[fixture.MEMBER_UUID])
    bad_bearer = "Bearer not-a-valid-anything"
    cases = [
        # (name, legacy_path, probe_path, cookie, authorization)
        ("cookie_missing", "/people/preferences", "/probe/cookie", None, None),
        (
            "cookie_garbage",
            "/people/preferences",
            "/probe/cookie",
            "not-a-cookie",
            None,
        ),
        (
            # a cookie-only gate must not accept a bearer credential
            "cookie_only_ignores_bearer",
            "/people/preferences",
            "/probe/cookie",
            None,
            "Bearer " + os.environ["READONLY_AUTHORIZATION_TOKEN"],
        ),
        ("either_missing", "/whoami", "/probe/either", None, None),
        ("either_bad_bearer", "/whoami", "/probe/either", None, bad_bearer),
        (
            # the legacy hard stop: invalid header NEVER falls back to cookie
            "either_bad_bearer_valid_cookie_terminal",
            "/whoami",
            "/probe/either",
            valid_cookie,
            bad_bearer,
        ),
        ("either_garbage_cookie", "/whoami", "/probe/either", "not-a-cookie", None),
    ]
    failures = []
    for name, legacy_path, probe_path, cookie, authorization in cases:
        a = _connexion_get(
            auth_world.connexion_client, legacy_path, cookie, authorization
        )
        b = _pilot_get(auth_world.pilot_client, probe_path, cookie, authorization)
        assert a[0] == 401, (name, "legacy expected 401", a[0], a[2][:200])
        _assert_ab(name, a, b, failures)
    assert not failures, failures


def test_valid_credentials_pass_the_gates(auth_world):
    """The accept side of each gate (bodies differ by design; status + the
    resolved identity are the assertions)."""
    valid_cookie = fixture.mint_vouch_cookie(fixture.SUBS[fixture.MEMBER_UUID])
    a_status, _h, a_raw = _connexion_get(
        auth_world.connexion_client, "/people/preferences", cookie=valid_cookie
    )
    assert a_status == 200, a_raw[:200]
    b_status, _h, b_raw = _pilot_get(
        auth_world.pilot_client, "/probe/cookie", cookie=valid_cookie
    )
    assert b_status == 200, b_raw[:200]
    identity = json.loads(b_raw)
    assert identity["authenticated"] is True
    assert identity["source"] == "cookie-vouch-proxy"
    assert identity["active"] is True

    # bearer accept on the either-gate: managed readonly token
    b_status, _h, b_raw = _pilot_get(
        auth_world.pilot_client,
        "/probe/either",
        authorization="Bearer " + auth_world.managed["readonly"],
    )
    assert b_status == 200, b_raw[:200]
    identity = json.loads(b_raw)
    assert identity["source"] == "token-readonly"
    assert identity["token_class"] == "readonly"
    assert identity["service_token_uuid"] is not None
    assert identity["authenticated"] is True
    assert identity["active"] is False  # blank person, never a borrowed human

    # CM user token resolves to the seeded person
    b_status, _h, b_raw = _pilot_get(
        auth_world.pilot_client,
        "/probe/either",
        authorization="Bearer "
        + _mint_cm_token(auth_world.private_key, fixture.SUBS[fixture.MEMBER_UUID]),
    )
    assert b_status == 200, b_raw[:200]
    identity = json.loads(b_raw)
    assert identity["source"] == "token-user"
    assert identity["subject"] == fixture.SUBS[fixture.MEMBER_UUID]
    assert identity["active"] is True

    # a REVOKED CM token is a terminal 401 on the strict path (TRL enforced)
    b_status, _h, b_raw = _pilot_get(
        auth_world.pilot_client,
        "/probe/either",
        authorization="Bearer " + auth_world.revoked_cm_token,
    )
    assert b_status == 401, b_raw[:200]


# ---------------------------------------------------------------------------
# bearer tiers on the real optional-auth route, A/B
# ---------------------------------------------------------------------------


def test_bearer_tiers_on_projects_ab(auth_world):
    """GET /projects/{uuid} with every bearer shape: raw bytes must match the
    legacy stack (personnel ordering excepted). Notable expectations, all
    verified against BOTH stacks at once:
      * a service-token identity (blank person) is 403'd by the active-user
        check; the anonymous tier is 200 for the public project — so
        scoped-allowed (403) vs scoped-denied (200 anonymous) also proves
        the operationId reached the scoping check on the FastAPI side;
      * a revoked-but-validly-signed CM token is SERVED on this path — the
        legacy optional path never consulted the TRL, and effective access
        must not change before step 18 (docs/step16-auth-evidence.md)."""
    path = "/projects/" + fixture.PROJECT_P1_UUID
    member_cm = _mint_cm_token(
        auth_world.private_key, fixture.SUBS[fixture.MEMBER_UUID]
    )
    other_key, _jwk = _make_keypair()
    bad_sig_cm = _mint_cm_token(other_key, fixture.SUBS[fixture.MEMBER_UUID])
    cases = [
        ("env_readonly", os.environ["READONLY_AUTHORIZATION_TOKEN"]),
        ("env_services", os.environ["SERVICES_AUTHORIZATION_TOKEN"]),
        ("env_storage_operator", os.environ["ANSIBLE_AUTHORIZATION_TOKEN"]),
        ("managed_readonly", auth_world.managed["readonly"]),
        ("managed_scoped_allowed", auth_world.managed["scoped_allowed"]),
        ("managed_scoped_denied", auth_world.managed["scoped_denied"]),
        ("managed_revoked", auth_world.managed["revoked"]),
        ("managed_expired", auth_world.managed["expired"]),
        ("managed_hash_mismatch", auth_world.managed["readonly"][:-4] + "XXXX"),
        ("managed_malformed", "fabt_zznotahexstring_x"),
        ("cm_valid_member", member_cm),
        ("cm_revoked_still_served", auth_world.revoked_cm_token),
        ("cm_bad_signature", bad_sig_cm),
    ]
    failures = []
    statuses = {}
    for name, token in cases:
        a = _connexion_get(
            auth_world.connexion_client, path, authorization="Bearer " + token
        )
        b = _pilot_get(auth_world.pilot_client, path, authorization="Bearer " + token)
        statuses[name] = (a[0], b[0])
        _assert_ab(name, a, b, failures)
    assert not failures, failures

    # the tier expectations themselves (asserted on the legacy status so a
    # shared regression cannot satisfy the A/B comparison silently)
    assert statuses["managed_scoped_allowed"][0] == 403  # blank person, inactive
    assert statuses["managed_scoped_denied"][0] == 200  # degraded to anonymous
    assert statuses["managed_revoked"][0] == 200  # degraded to anonymous
    assert statuses["cm_valid_member"][0] == 200
    assert statuses["cm_revoked_still_served"][0] == 200
    assert statuses["cm_bad_signature"][0] == 200  # degraded to anonymous


# ---------------------------------------------------------------------------
# validate-once + single-flight (pilot-side mechanics)
# ---------------------------------------------------------------------------


def test_bearer_validated_exactly_once_per_request(auth_world, monkeypatch):
    from fabric_api.security import service_tokens

    calls = {"n": 0}
    real = service_tokens.resolve_static_token

    async def counting(*args, **kwargs):
        calls["n"] += 1
        return await real(*args, **kwargs)

    monkeypatch.setattr(service_tokens, "resolve_static_token", counting)
    status, _h, _raw = _pilot_get(
        auth_world.pilot_client,
        "/probe/either",
        authorization="Bearer " + auth_world.managed["readonly"],
    )
    assert status == 200
    assert calls["n"] == 1, (
        "the credential must be resolved exactly once per request "
        "(legacy resolves it 2-3 times); saw %s" % calls["n"]
    )


def test_psk_single_flight_and_stored_value_service(auth_world, monkeypatch):
    """With the PSK row stale past the fallback bound:
      1. lock held elsewhere -> the request serves the STORED key, no fetch;
      2. lock free -> exactly one fetch refreshes the row.
    The lock key is the same int the sync stack derives, so 'elsewhere'
    includes the legacy stack and the worker."""
    from sqlalchemy import text

    from swagger_server.database.db import db
    from swagger_server.database.models.tasktracker import TaskTimeoutTracker

    from fabric_api.security import auth_cache

    def _set_psk_age(days):
        with auth_world.flask_app.app_context():
            tracker = TaskTimeoutTracker.query.filter_by(
                name=os.getenv("PSK_NAME")
            ).one()
            tracker.last_updated = datetime.now(timezone.utc) - timedelta(days=days)
            db.session.commit()

    fetches = {"n": 0}

    def fake_fetch():
        fetches["n"] += 1
        return auth_world.jwk

    monkeypatch.setattr(auth_cache, "_fetch_signing_jwks", fake_fetch)

    cm_auth = "Bearer " + _mint_cm_token(
        auth_world.private_key, fixture.SUBS[fixture.MEMBER_UUID]
    )

    # (1) hold the advisory lock on a separate sync connection
    _set_psk_age(5)  # 5 days > 3 x 86400s
    with auth_world.flask_app.app_context():
        holder = db.engine.connect().execution_options(isolation_level="AUTOCOMMIT")
        try:
            acquired = holder.execute(
                text("SELECT pg_try_advisory_lock(:key)"),
                {"key": auth_cache.PSK_REFRESH_LOCK_KEY},
            ).scalar()
            assert acquired, "test could not take the PSK advisory lock"
            status, _h, raw = _pilot_get(
                auth_world.pilot_client, "/probe/either", authorization=cm_auth
            )
            assert status == 200, raw[:200]  # stored stale key still verifies
            assert fetches["n"] == 0, "loser of the lock race must not fetch"
        finally:
            holder.execute(
                text("SELECT pg_advisory_unlock(:key)"),
                {"key": auth_cache.PSK_REFRESH_LOCK_KEY},
            )
            holder.close()

    # (2) lock free: exactly one fetch, and the row is fresh afterwards
    status, _h, raw = _pilot_get(
        auth_world.pilot_client, "/probe/either", authorization=cm_auth
    )
    assert status == 200, raw[:200]
    assert fetches["n"] == 1
    with auth_world.flask_app.app_context():
        tracker = TaskTimeoutTracker.query.filter_by(name=os.getenv("PSK_NAME")).one()
        age = (datetime.now(timezone.utc) - tracker.last_updated).total_seconds()
        assert age < 60, "the winning fallback must refresh last_updated"

    # (3) fresh row: no further fetches
    status, _h, _raw = _pilot_get(
        auth_world.pilot_client, "/probe/either", authorization=cm_auth
    )
    assert status == 200
    assert fetches["n"] == 1


# ---------------------------------------------------------------------------
# 17c-4: journey-tracker (domain 2) across every credential shape
# ---------------------------------------------------------------------------

_JT_WINDOW_QUERY = {
    "start_date": fixture.JT_WINDOW_START.isoformat(),
    "end_date": fixture.JT_WINDOW_END.isoformat(),
}


def _jt_path(query=None, raw_query=None):
    from urllib.parse import urlencode

    path = "/journey-tracker/people"
    if raw_query is not None:
        return path + "?" + raw_query
    return path + ("?" + urlencode(query) if query else "")


def _jt_strict_ab(name, a, b, failures):
    """Status, header contract and RAW bytes -- no normalization of any kind:
    journey-tracker carries no personnel arrays, and after 17c-1 its row
    order is total, so any byte difference is a real one."""
    if a[0] != b[0]:
        failures.append((name, "status", a[0], b[0], a[2][:200], b[2][:200]))
    elif golden.contract_headers(a[1]) != golden.contract_headers(b[1]):
        failures.append(
            (name, "headers", golden.contract_headers(a[1]),
             golden.contract_headers(b[1]))
        )
    elif a[2] != b[2]:
        failures.append((name, "body", a[2][:300], b[2][:300]))


# expected legacy outcome per identity: 200, "A" (the anonymous 401 --
# authentication failed, or never happened) or "D" (the guard's denial --
# authenticated, not authorized). Asserted on the LEGACY response, so a
# shared regression cannot satisfy the A/B comparison by itself.
_JT_EXPECTED = {
    "anonymous": "A",
    "malformed_bearer": "A",
    "env_readonly": 200,
    "env_services": "D",
    "env_storage_operator": "D",
    "managed_readonly_null_scope": 200,
    "managed_readonly_scoped_in": 200,
    "managed_readonly_scoped_out": "A",
    "managed_readonly_scoped_elsewhere": "A",
    "managed_revoked": "A",
    "managed_expired": "A",
    "managed_hash_mismatch": "A",
    "managed_unknown_id": "A",
    "cm_unprivileged_member": "D",
    "cm_facility_operator": 200,
    "cm_revoked": "A",
    "cm_bad_signature": "A",
    "cookie_facility_operator": 200,
    "cookie_facility_viewer": "D",
    "cookie_unprivileged_member": "D",
    "cookie_inactive_person": "D",
    "cookie_sub_not_in_db": "D",
}


def _jt_identities(world):
    """(name, cookie, authorization) for every credential shape the strict
    `login_or_token_required` path distinguishes."""
    other_key, _jwk = _make_keypair()
    bearer = lambda token: "Bearer " + token  # noqa: E731
    return [
        ("anonymous", None, None),
        ("malformed_bearer", None, "Bearer not-a-token"),
        ("env_readonly", None, bearer(os.environ["READONLY_AUTHORIZATION_TOKEN"])),
        ("env_services", None, bearer(os.environ["SERVICES_AUTHORIZATION_TOKEN"])),
        ("env_storage_operator", None,
         bearer(os.environ["ANSIBLE_AUTHORIZATION_TOKEN"])),
        ("managed_readonly_null_scope", None, bearer(world.managed["readonly"])),
        ("managed_readonly_scoped_in", None,
         bearer(fixture.JT_READONLY_SCOPED_IN_TOKEN)),
        ("managed_readonly_scoped_out", None,
         bearer(fixture.JT_READONLY_SCOPED_OUT_TOKEN)),
        # auth_world's scoped token names projects_uuid_get: a second,
        # independently minted out-of-scope row
        ("managed_readonly_scoped_elsewhere", None,
         bearer(world.managed["scoped_allowed"])),
        ("managed_revoked", None, bearer(world.managed["revoked"])),
        ("managed_expired", None, bearer(world.managed["expired"])),
        ("managed_hash_mismatch", None,
         bearer(world.managed["readonly"][:-4] + "XXXX")),
        ("managed_unknown_id", None,
         bearer("fabt_0000000000000bad_nosuchtokenanywhere")),
        ("cm_unprivileged_member", None, bearer(
            _mint_cm_token(world.private_key, fixture.SUBS[fixture.MEMBER_UUID]))),
        ("cm_facility_operator", None, bearer(
            _mint_cm_token(world.private_key, fixture.SUBS[fixture.FACILITY_UUID],
                           name="CM Facility Operator"))),
        ("cm_revoked", None, bearer(world.revoked_cm_token)),
        ("cm_bad_signature", None, bearer(
            _mint_cm_token(other_key, fixture.SUBS[fixture.FACILITY_UUID]))),
        ("cookie_facility_operator",
         fixture.mint_vouch_cookie(fixture.SUBS[fixture.FACILITY_UUID]), None),
        ("cookie_facility_viewer",
         fixture.mint_vouch_cookie(fixture.SUBS[fixture.FACILITY_VIEWER_UUID]), None),
        ("cookie_unprivileged_member",
         fixture.mint_vouch_cookie(fixture.SUBS[fixture.MEMBER_UUID]), None),
        ("cookie_inactive_person",
         fixture.mint_vouch_cookie(fixture.SUBS[fixture.INACTIVE_UUID]), None),
        ("cookie_sub_not_in_db", fixture.mint_vouch_cookie(fixture.UNKNOWN_SUB), None),
    ]


def test_journey_tracker_identity_matrix_ab(auth_world):
    """Every credential shape on the strict path, both stacks, byte-for-byte.

    Pins, on the legacy response, which identities reach the body (200),
    which fail AUTHENTICATION (the anonymous 401 A) and which authenticate
    and fail the guard (the 401 denial D). The last split is the one
    tripwire (d) depends on, and the one a port gets wrong most quietly: a
    scoped-out token must be A, not D, and a revoked CM token -- served on the
    OPTIONAL path (test_bearer_tiers_on_projects_ab) -- must be A here,
    because the strict path consults the TRL.

    And every 200 is the SAME bytes whichever credential produced it: three
    `readonly`-class tokens (env, managed, managed scoped-in) resolve to an
    empty FabricPeople, while the operator's cookie and CM token resolve to a
    real person, so a caller leaking into the payload diverges here.

    Each identity is driven twice: over the valid window, and with a garbage
    start_date. The second pins guard-before-parse for EVERY credential
    shape: an admitted caller gets the 400, and every other caller gets the
    same 401 it got over the valid window -- including the scoped-out
    tokens, whose rejection a port could misplace after date parsing.
    """
    path = _jt_path(_JT_WINDOW_QUERY)
    bad_date = _jt_path({"start_date": "not-a-date", "end_date": "2026-01-01"})
    identities = _jt_identities(auth_world)
    assert {name for name, _c, _a in identities} == set(_JT_EXPECTED)
    failures = []
    outcome = {}
    bad_date_outcome = {}
    ok_bodies = {}

    def _classify(status, body):
        if status == 200:
            return 200
        if status == 400 and b"start_date / end_date" in body:
            return 400
        if status == 401 and b"Login or Valid Token required" in body:
            return "A"
        if status == 401 and b"Permission Denied" in body:
            return "D"
        return (status, body[:120])

    for name, cookie, authorization in identities:
        a = _connexion_get(auth_world.connexion_client, path, cookie, authorization)
        b = _pilot_get(auth_world.pilot_client, path, cookie, authorization)
        _jt_strict_ab(name, a, b, failures)
        outcome[name] = _classify(a[0], a[2])
        if a[0] == 200:
            ok_bodies[name] = a[2]
        a = _connexion_get(auth_world.connexion_client, bad_date, cookie, authorization)
        b = _pilot_get(auth_world.pilot_client, bad_date, cookie, authorization)
        _jt_strict_ab(name + "/bad_date", a, b, failures)
        bad_date_outcome[name] = _classify(a[0], a[2])
    assert not failures, "journey-tracker identity A/B divergence: %s" % (failures,)
    assert outcome == _JT_EXPECTED, {
        k: (outcome.get(k), v) for k, v in _JT_EXPECTED.items() if outcome.get(k) != v
    }
    expected_bad_date = {
        k: (400 if v == 200 else v) for k, v in _JT_EXPECTED.items()
    }
    assert bad_date_outcome == expected_bad_date, {
        k: (bad_date_outcome.get(k), v)
        for k, v in expected_bad_date.items()
        if bad_date_outcome.get(k) != v
    }
    assert len(set(ok_bodies.values())) == 1, (
        "the 200 body depends on who asked: %s" % sorted(ok_bodies)
    )
    rows = json.loads(next(iter(ok_bodies.values())))["size"]
    assert rows == fixture.JT_WIDE_WINDOW_ROWS, (rows, fixture.JT_WIDE_WINDOW_ROWS)


def test_journey_tracker_revoked_cm_token_is_refused_by_the_trl_not_by_expiry(
    auth_world,
):
    """`cm_revoked` = A must mean the TRL refused it. The token is minted at
    module setup with a 30-minute lifetime; if it had lapsed, A would come
    from expiry and the matrix row would stop pinning revocation."""
    import jwt as pyjwt

    claims = pyjwt.decode(
        auth_world.revoked_cm_token, options={"verify_signature": False}
    )
    remaining = claims["exp"] - datetime.now(timezone.utc).timestamp()
    assert remaining > 60, "the revoked CM token has (nearly) expired: %ss" % remaining


def test_journey_tracker_admits_an_inactive_facility_operator_ab(auth_world):
    """Legacy's guard reads the operator ROLE and never `active`.

    `cookie_inactive_person` = D in the matrix only because that person holds
    no role, so it says nothing about activity. This flips the facility
    operator inactive for the duration: legacy still admits them, and the
    port must too -- a port that added an `active` check would be a stricter
    guard, which is a behaviour change, not parity.
    """
    from swagger_server.database.db import db
    from swagger_server.database.models.people import FabricPeople

    path = _jt_path(_JT_WINDOW_QUERY)
    cookie = fixture.mint_vouch_cookie(fixture.SUBS[fixture.FACILITY_UUID])
    with auth_world.flask_app.app_context():
        person = FabricPeople.query.filter_by(uuid=fixture.FACILITY_UUID).one()
        assert person.active is True
        person.active = False
        db.session.commit()
    try:
        a = _connexion_get(auth_world.connexion_client, path, cookie)
        b = _pilot_get(auth_world.pilot_client, path, cookie)
        failures = []
        _jt_strict_ab("inactive_facility_operator", a, b, failures)
        assert not failures, failures
        assert a[0] == 200, (a[0], a[2][:200])
    finally:
        with auth_world.flask_app.app_context():
            person = FabricPeople.query.filter_by(uuid=fixture.FACILITY_UUID).one()
            person.active = True
            db.session.commit()


# Request shapes an authorized caller can send that the canonical spec does
# not describe. The consumer's real encoding is tier-only (parity-cases §6.2);
# these pin that both stacks answer every plausible one identically.
_JT_REQUEST_SHAPES = [
    ("window_encoded", _jt_path(_JT_WINDOW_QUERY), {}),
    # an unencoded '+' is a space after query decoding: the ISO branch misses
    # and the naive branch rejects it
    # (both ends sent: a lone start_date defaults the end to `now`, which is
    # months past the fixture and 400s on the range, not on the encoding)
    ("plus_unencoded", _jt_path(
        raw_query="start_date=2025-12-31T00:00:00+00:00&end_date=2026-01-01T00:00:00+00:00"
    ), {}),
    ("plus_encoded", _jt_path(
        raw_query="start_date=2025-12-31T00:00:00%2B00:00"
        "&end_date=2026-01-01T00:00:00%2B00:00"
    ), {}),
    ("space_as_plus_naive",
     _jt_path(raw_query="start_date=2025-12-31+00:00:00&end_date=2026-01-01+00:00:00"),
     {}),
    # which of two values wins is framework behaviour, not handler behaviour.
    # One value is valid and one is garbage, and the end is pinned, so the
    # status says which one the handler saw.
    ("repeated_start_date",
     _jt_path(raw_query="start_date=not-a-date&start_date=2025-12-31+00:00:00"
                        "&end_date=2026-01-01+00:00:00"), {}),
    ("repeated_start_date_reversed",
     _jt_path(raw_query="start_date=2025-12-31+00:00:00&start_date=not-a-date"
                        "&end_date=2026-01-01+00:00:00"), {}),
    ("unknown_param", _jt_path(raw_query="since=2025-12-31"), {}),
    ("trailing_slash", "/journey-tracker/people/", {}),
    ("allowed_origin", _jt_path(_JT_WINDOW_QUERY), {"Origin": fixture.EXTRA_ALLOWED_ORIGIN}),
    ("disallowed_origin", _jt_path(_JT_WINDOW_QUERY), {"Origin": "https://evil.example.org"}),
]


def test_journey_tracker_request_shapes_ab(auth_world):
    """Authorized request shapes, both stacks, status + headers + raw bytes.

    Driven with the env readonly token: an anonymous shape stops at the 401
    before the query is ever read, which is why the golden harness's
    anonymous request-shape matrix cannot reach any of this.
    """
    token = "Bearer " + os.environ["READONLY_AUTHORIZATION_TOKEN"]
    failures = []
    statuses = {}
    for name, path, extra in _JT_REQUEST_SHAPES:
        headers = dict(extra, Authorization=token)
        a_resp = auth_world.connexion_client.get(path, headers=headers)
        b_resp = auth_world.pilot_client.get(path, headers=headers)
        a = (a_resp.status_code, dict(a_resp.headers.items()), a_resp.get_data())
        b = (b_resp.status_code, dict(b_resp.headers.items()), b_resp.content)
        statuses[name] = a[0]
        _jt_strict_ab(name, a, b, failures)
    assert not failures, "journey-tracker request-shape divergence: %s" % (failures,)
    # every status, not just A/B agreement: a shared 307 or 500 must not pass
    assert statuses == {
        "window_encoded": 200,
        "plus_unencoded": 400,
        "plus_encoded": 200,
        "space_as_plus_naive": 200,
        # the LAST repeated value wins, on both stacks (Connexion's
        # resolve_params takes values[-1]; Starlette's multidict .get too)
        "repeated_start_date": 200,
        "repeated_start_date_reversed": 400,
        "unknown_param": 200,
        "trailing_slash": 404,
        "allowed_origin": 200,
        "disallowed_origin": 200,
    }, statuses


# ---------------------------------------------------------------------------
# 17d-4: the seven people reads (domain 3) across every credential shape
# ---------------------------------------------------------------------------
# docs/step17-17d-parity-cases.md §1 is the measured Connexion truth; the
# letters below name its error BODIES (World legend), not plan §4's
# identities. Three authentication shapes on one domain:
#   * the four option lists are cookie-only (E for every bearer, a valid CM
#     token included; the header is ignored even when malformed);
#   * people_get / people_uuid_get are cookie-or-bearer with the in-body
#     active-person 403 (B for a token's blank person, D for a named inactive
#     one) -- storage_operator's exact lookup is the ONE token arm (C
#     otherwise), on people_get only;
#   * services-auth: the services class for any sub, else own sub only (F).

_D3_RICH = fixture.D3_RICH_UUID
_D3_RICH_SUB = fixture.D3_SUBS[fixture.D3_RICH_UUID]
_D3_U = "/people/"
_D3_LIST_OPS = (
    ("people_preferences_get", "/people/preferences"),
    ("people_profile_otheridentity_types_get", "/people/profile/otheridentity-types"),
    ("people_profile_preferences_get", "/people/profile/preferences"),
    ("people_profile_personalpage_types_get", "/people/profile/personalpage-types"),
)
_D3_OPS = (
    ("people_get", "/people?limit=5"),
    ("people_uuid_get", _D3_U + _D3_RICH),
) + _D3_LIST_OPS + (
    ("people_services_auth_get", "/people/services-auth?sub=" + _D3_RICH_SUB),
)
# parity-cases §2: one framework-400 shape per op. Connexion validates the
# query BEFORE the decorator runs, so these 400 for EVERY caller -- the
# inverse of 17c's guard-before-parse, pinned for every credential shape.
_D3_OPS_400 = {
    "people_get": "/people?search=ab",
    "people_uuid_get": _D3_U + _D3_RICH + "?as_self=garbage",
    "people_services_auth_get": "/people/services-auth",
}
_D3_OPS_400.update((op, path + "?search=ab") for op, path in _D3_LIST_OPS)

_D3_B = b"User: 'None' is not registered as an active FABRIC user"
_D3_C = b"storage operator token may only look up people with 'search' and 'exact_match=true'"
_D3_F = b"User: Does not have permission to access this information."


def _d3_classify(status, body):
    """The World legend letter of a denial body, else the status. Decided on
    status + fragment BEFORE any parse, so an unexpected 200 fails on the
    expected table and never on a KeyError."""
    if status == 200:
        return 200
    if status == 400 and b"Validation error or other malformed request type: " in body:
        return 400
    if status == 401 and b"Login or Valid Token required" in body:
        return "A"
    if status == 401 and b"Login required: " in body and b"Valid Token" not in body:
        return "E"
    if status == 403:
        if _D3_B in body:
            return "B"
        if b"is not registered as an active FABRIC user" in body:
            return "D"
        if _D3_C in body:
            return "C"
        if _D3_F in body:
            return "F"
    if status == 404 and b"No match for Person with" in body:
        return 404
    return (status, body[:120])


def _d3_identities(world):
    """The 22 strict-path shapes of _jt_identities, plus the ones this
    domain distinguishes: a CM token and a cookie for the RICH person (the
    non-self target, so these are SELF), managed rows of the two other
    classes, and the two both-credentials shapes (the header decides on the
    cookie-or-bearer ops, even malformed; the cookie decides on the lists)."""
    bearer = lambda token: "Bearer " + token  # noqa: E731
    facop_cookie = fixture.mint_vouch_cookie(fixture.SUBS[fixture.FACILITY_UUID])
    return _jt_identities(world) + [
        ("cm_rich", None, bearer(
            _mint_cm_token(world.private_key, _D3_RICH_SUB, name="CM Rich Person"))),
        ("cookie_rich", fixture.mint_vouch_cookie(_D3_RICH_SUB), None),
        ("managed_services_null_scope", None, bearer(world.managed["services"])),
        ("managed_storage_operator_null_scope", None,
         bearer(world.managed["storage_operator"])),
        ("readonly_bearer_and_facop_cookie", facop_cookie,
         bearer(os.environ["READONLY_AUTHORIZATION_TOKEN"])),
        ("malformed_bearer_and_facop_cookie", facop_cookie, "Bearer not-a-token"),
    ]


# (people_get, people_uuid_get, each of the four lists, services-auth) --
# parity-cases §1.1-§1.4, asserted on the LEGACY response. The lists' column
# is one value because the four behave identically (§1.3).
_D3_EXPECTED = {
    "anonymous": ("A", "A", "E", "A"),
    "malformed_bearer": ("A", "A", "E", "A"),
    "env_readonly": ("B", "B", "E", "F"),
    "env_services": ("B", "B", "E", 200),
    "env_storage_operator": ("C", "B", "E", "F"),
    "managed_readonly_null_scope": ("B", "B", "E", "F"),
    # scoped to journey_tracker_people_get: OUT of scope on every people op,
    # so the decorator's A, never the handler's B
    "managed_readonly_scoped_in": ("A", "A", "E", "A"),
    "managed_readonly_scoped_out": ("A", "A", "E", "A"),
    "managed_readonly_scoped_elsewhere": ("A", "A", "E", "A"),
    "managed_revoked": ("A", "A", "E", "A"),
    "managed_expired": ("A", "A", "E", "A"),
    "managed_hash_mismatch": ("A", "A", "E", "A"),
    "managed_unknown_id": ("A", "A", "E", "A"),
    "cm_unprivileged_member": (200, 200, "E", "F"),
    # the operator's role rides the person, not the credential: full view on
    # the uuid op, every email on the list -- and still F on services-auth
    "cm_facility_operator": (200, 200, "E", "F"),
    "cm_revoked": ("A", "A", "E", "A"),
    "cm_bad_signature": ("A", "A", "E", "A"),
    "cookie_facility_operator": (200, 200, 200, "F"),
    "cookie_facility_viewer": (200, 200, 200, "F"),
    "cookie_unprivileged_member": (200, 200, 200, "F"),
    "cookie_inactive_person": ("D", "D", 200, "F"),
    "cookie_sub_not_in_db": ("B", "B", 200, "F"),
    "cm_rich": (200, 200, "E", 200),
    "cookie_rich": (200, 200, 200, 200),
    "managed_services_null_scope": ("B", "B", "E", 200),
    "managed_storage_operator_null_scope": ("C", "B", "E", "F"),
    "readonly_bearer_and_facop_cookie": ("B", "B", 200, "F"),
    "malformed_bearer_and_facop_cookie": ("A", "A", 200, "A"),
}
_D3_PRIVILEGED = {"cm_facility_operator", "cookie_facility_operator", "cookie_facility_viewer"}
_D3_UNPRIVILEGED = {"cm_unprivileged_member", "cookie_unprivileged_member", "cm_rich", "cookie_rich"}


def _d3_expected_for(name, op):
    people, uuid, lists, services = _D3_EXPECTED[name]
    if op == "people_get":
        return people
    if op == "people_uuid_get":
        return uuid
    if op == "people_services_auth_get":
        return services
    return lists


def _d3_ab(world, path, cookie=None, authorization=None, headers=None):
    """(legacy, pilot) triples; `headers` adds to both requests."""
    if headers:
        a_resp = world.connexion_client.get(path, headers=headers)
        b_resp = world.pilot_client.get(path, headers=headers)
        return (
            (a_resp.status_code, dict(a_resp.headers.items()), a_resp.get_data()),
            (b_resp.status_code, dict(b_resp.headers.items()), b_resp.content),
        )
    a = _connexion_get(world.connexion_client, path, cookie, authorization)
    b = _pilot_get(world.pilot_client, path, cookie, authorization)
    return a, b


def test_people_identity_matrix_ab(auth_world):
    """28 credential shapes x 7 people reads, both stacks, byte-for-byte --
    and every cell's outcome asserted against parity-cases §1 on the LEGACY
    response, so a port that denies everything cannot pass by agreeing.

    Status, header contract and raw body (no normalization: after 17d-1 the
    people orders are total). The classification happens on status and body
    fragment before any parse (the 17c-4 review lesson): a cell that 200s
    where B was expected fails on the table, not on a decode.

    Second pass: the §2 shape of every op (search=ab, as_self=garbage, a
    missing sub) is driven by every identity and must 400 for ALL of them
    with bytes that do not depend on who asked -- Connexion validates before
    the decorator, so this domain's order is the inverse of 17c's
    guard-before-parse, and a port resolving identity through `Depends`
    would 401 the anonymous row here.

    The 200 bodies fall into the documented classes and no others:
    people_get is binary (operator/viewer bytes vs everyone else's), the
    uuid op's full view (operator/viewer) differs from the other view (every
    unprivileged caller, RICH on self included -- self without as_self is
    the other view of self), each list is one body, and services-auth's 200
    is the same bytes for the services class and RICH's own credentials.
    """
    identities = _d3_identities(auth_world)
    assert [n for n, _c, _a in identities] == list(_D3_EXPECTED), "table drift"
    failures = []
    outcome = {}
    bodies = {}
    for name, cookie, authorization in identities:
        for op, path in _D3_OPS:
            a, b = _d3_ab(auth_world, path, cookie, authorization)
            _jt_strict_ab("%s/%s" % (name, op), a, b, failures)
            outcome[(name, op)] = _d3_classify(a[0], a[2])
            bodies[(name, op)] = a[2]
        for op, path in _D3_OPS_400.items():
            a, b = _d3_ab(auth_world, path, cookie, authorization)
            _jt_strict_ab("%s/%s/400" % (name, op), a, b, failures)
            outcome[(name, op, 400)] = _d3_classify(a[0], a[2])
            bodies[(name, op, 400)] = a[2]
    assert not failures, "people identity A/B divergence: %s" % (failures,)

    expected = {
        (name, op): _d3_expected_for(name, op) for name in _D3_EXPECTED for op, _p in _D3_OPS
    }
    expected.update({(name, op, 400): 400 for name in _D3_EXPECTED for op in _D3_OPS_400})
    assert outcome == expected, {
        k: (outcome.get(k), v) for k, v in expected.items() if outcome.get(k) != v
    }
    # the 400 bytes never depend on the caller
    for op in _D3_OPS_400:
        assert len({bodies[(name, op, 400)] for name in _D3_EXPECTED}) == 1, op

    # the 200 classes, by bytes
    def ok(op):
        return {name: bodies[(name, op)] for name in _D3_EXPECTED
                if outcome[(name, op)] == 200}

    people = ok("people_get")
    assert set(people) == _D3_PRIVILEGED | _D3_UNPRIVILEGED, sorted(people)
    assert len({people[n] for n in _D3_PRIVILEGED}) == 1
    assert len({people[n] for n in _D3_UNPRIVILEGED}) == 1
    assert people["cookie_facility_operator"] != people["cookie_unprivileged_member"], (
        "people_get must project every email for operators and viewers only"
    )
    person = ok("people_uuid_get")
    assert set(person) == _D3_PRIVILEGED | _D3_UNPRIVILEGED, sorted(person)
    assert len({person[n] for n in _D3_PRIVILEGED}) == 1, "the full view is one body"
    assert len({person[n] for n in _D3_UNPRIVILEGED}) == 1, (
        "the other view is one body, RICH on self without as_self included"
    )
    assert person["cookie_facility_operator"] != person["cookie_unprivileged_member"], (
        "the tripwire-(d) discriminator: full view bytes == other view bytes"
    )
    for op, _p in _D3_LIST_OPS:
        lists = ok(op)
        assert set(lists) == {
            n for n in _D3_EXPECTED if _d3_expected_for(n, op) == 200
        }
        assert len(set(lists.values())) == 1, op
    services = ok("people_services_auth_get")
    assert set(services) == {
        "env_services", "managed_services_null_scope", "cm_rich", "cookie_rich"
    }, sorted(services)
    assert len(set(services.values())) == 1, "services-auth's 200 is one body"


# --- (b) target permutations on /people/{uuid} -------------------------------

# (name, caller, path) -> expected legacy outcome. Callers are cookie subs
# except "cm:<sub>" and "env:<ENV>"; as_self parsing is Connexion's boolean
# (`true`/`false` case-insensitively, nothing else) and the LAST repeated
# value wins, measured 2026-10-10 on both stacks.
_D3_TARGET_CELLS = [
    ("rich_self", _D3_RICH_SUB, _D3_U + _D3_RICH, 200),
    ("rich_self_as_self", _D3_RICH_SUB, _D3_U + _D3_RICH + "?as_self=true", 200),
    ("cm_rich_self_as_self", "cm:" + _D3_RICH_SUB, _D3_U + _D3_RICH + "?as_self=true", 200),
    ("rich2_self_as_self", fixture.D3_RICH_SUB_2, _D3_U + _D3_RICH + "?as_self=true", 200),
    ("unpriv_other", fixture.SUBS[fixture.MEMBER_UUID], _D3_U + _D3_RICH, 200),
    ("unpriv_other_as_self", fixture.SUBS[fixture.MEMBER_UUID],
     _D3_U + _D3_RICH + "?as_self=true", 200),
    ("facop_other", fixture.SUBS[fixture.FACILITY_UUID], _D3_U + _D3_RICH, 200),
    ("viewer_other", fixture.SUBS[fixture.FACILITY_VIEWER_UUID], _D3_U + _D3_RICH, 200),
    ("unpriv_inactive_target", fixture.SUBS[fixture.MEMBER_UUID],
     _D3_U + fixture.D3_INACTIVE_TARGET_UUID, 200),
    ("facop_inactive_target", fixture.SUBS[fixture.FACILITY_UUID],
     _D3_U + fixture.D3_INACTIVE_TARGET_UUID, 200),
    ("unpriv_unknown", fixture.SUBS[fixture.MEMBER_UUID], _D3_U + fixture.D3_UNKNOWN_UUID, 404),
    ("facop_unknown", fixture.SUBS[fixture.FACILITY_UUID], _D3_U + fixture.D3_UNKNOWN_UUID, 404),
    ("unpriv_upper", fixture.SUBS[fixture.MEMBER_UUID], _D3_U + _D3_RICH.upper(), 404),
    # the active gate precedes the lookup: a token's blank person is B even
    # on an unknown uuid, and an inactive caller is D
    ("env_services_unknown", "env:SERVICES_AUTHORIZATION_TOKEN",
     _D3_U + fixture.D3_UNKNOWN_UUID, "B"),
    ("inactive_caller_unknown", fixture.SUBS[fixture.INACTIVE_UUID],
     _D3_U + fixture.D3_UNKNOWN_UUID, "D"),
    # as_self parsing, RICH on self
    ("as_self_True", _D3_RICH_SUB, _D3_U + _D3_RICH + "?as_self=True", 200),
    ("as_self_TRUE", _D3_RICH_SUB, _D3_U + _D3_RICH + "?as_self=TRUE", 200),
    ("as_self_false", _D3_RICH_SUB, _D3_U + _D3_RICH + "?as_self=false", 200),
    ("as_self_False", _D3_RICH_SUB, _D3_U + _D3_RICH + "?as_self=False", 200),
    ("as_self_1", _D3_RICH_SUB, _D3_U + _D3_RICH + "?as_self=1", 400),
    ("as_self_0", _D3_RICH_SUB, _D3_U + _D3_RICH + "?as_self=0", 400),
    ("as_self_yes", _D3_RICH_SUB, _D3_U + _D3_RICH + "?as_self=yes", 400),
    ("as_self_garbage", _D3_RICH_SUB, _D3_U + _D3_RICH + "?as_self=garbage", 400),
    ("as_self_empty", _D3_RICH_SUB, _D3_U + _D3_RICH + "?as_self=", 400),
    ("as_self_bare", _D3_RICH_SUB, _D3_U + _D3_RICH + "?as_self", 400),
    ("as_self_true_then_false", _D3_RICH_SUB,
     _D3_U + _D3_RICH + "?as_self=true&as_self=false", 200),
    ("as_self_false_then_true", _D3_RICH_SUB,
     _D3_U + _D3_RICH + "?as_self=false&as_self=true", 200),
    ("anon_as_self_garbage", None, _D3_U + _D3_RICH + "?as_self=garbage", 400),
    ("trailing_slash", fixture.SUBS[fixture.MEMBER_UUID], _D3_U + _D3_RICH + "/", 404),
]


def _d3_caller(world, caller):
    """(cookie, authorization) for a _D3_TARGET_CELLS caller spec."""
    if caller is None:
        return None, None
    if caller.startswith("cm:"):
        return None, "Bearer " + _mint_cm_token(world.private_key, caller[3:])
    if caller.startswith("env:"):
        return None, "Bearer " + os.environ[caller[4:]]
    return fixture.mint_vouch_cookie(caller), None


def test_people_uuid_get_target_permutations_ab(auth_world):
    """The domain's tripwire-(d) row: self / as_self / other / operator /
    viewer / inactive target / unknown uuid, plus every as_self spelling,
    byte-identical per cell with the status pinned on the legacy side.

    Full view iff (as_self AND self) OR facility operator/viewer: self
    without as_self is the OTHER view of self, as_self=true on someone
    else's uuid is silently the other view, and the two views are
    different bytes on the same target -- the discriminator the 17d-5 flip
    grammar's `200!C` reads. An inactive TARGET is served in both views
    (only the caller is gated), the lookup is case-sensitive, and the
    active gate precedes the lookup (a blank-person token is B on an
    unknown uuid, never 404).
    """
    failures = []
    outcome = {}
    bodies = {}
    for name, caller, path, _expected in _D3_TARGET_CELLS:
        cookie, authorization = _d3_caller(auth_world, caller)
        a, b = _d3_ab(auth_world, path, cookie, authorization)
        _jt_strict_ab(name, a, b, failures)
        outcome[name] = _d3_classify(a[0], a[2])
        bodies[name] = a[2]
    assert not failures, "people_uuid_get target A/B divergence: %s" % (failures,)
    expected = {name: exp for name, _c, _p, exp in _D3_TARGET_CELLS}
    # the trailing slash is a framework 404 (Flask's HTML-free JSON `detail`
    # body, which the pilot reproduces), not the handler's
    assert outcome == {
        **expected, "trailing_slash": (404, bodies["trailing_slash"][:120])
    }, {k: (outcome.get(k), v) for k, v in expected.items() if outcome.get(k) != v}
    assert b"No match for Person with uuid = '%s'" % _D3_RICH.upper().encode() in bodies["unpriv_upper"]

    full = bodies["rich_self_as_self"]
    other = bodies["rich_self"]
    assert full != other, "D-200 == C-200: the discriminator is gone"
    assert bodies["facop_other"] == full
    assert bodies["viewer_other"] == full
    assert bodies["cm_rich_self_as_self"] == full
    assert bodies["rich2_self_as_self"] == full, "any of the person's subs IS the person"
    assert bodies["as_self_True"] == full and bodies["as_self_TRUE"] == full
    assert bodies["as_self_false_then_true"] == full, "the last repeated value wins"
    assert bodies["unpriv_other"] == other
    assert bodies["unpriv_other_as_self"] == other, "as_self on another uuid is ignored"
    assert bodies["as_self_false"] == other and bodies["as_self_False"] == other
    assert bodies["as_self_true_then_false"] == other
    # parsed only now, behind the status table
    full_row = json.loads(full)["results"][0]
    other_row = json.loads(other)["results"][0]
    # absent at indent 0, an explicit null at indent 2 (legacy delete_none runs
    # only at indent 0); the bytes are already pinned A/B above
    assert full_row.get("email_addresses") and full_row.get("user_sub_identities")
    assert other_row.get("email_addresses") is None and other_row.get("user_sub_identities") is None
    inactive = json.loads(bodies["unpriv_inactive_target"])["results"][0]
    assert inactive["active"] is False and inactive["uuid"] == fixture.D3_INACTIVE_TARGET_UUID
    assert bodies["facop_inactive_target"] != bodies["unpriv_inactive_target"]
    for name in ("as_self_1", "as_self_0", "as_self_yes", "as_self_garbage",
                 "as_self_empty", "as_self_bare", "anon_as_self_garbage"):
        assert b"Wrong type, expected 'boolean' for query parameter 'as_self'" in bodies[name], name
    assert len({bodies[n] for n in ("as_self_garbage", "anon_as_self_garbage")}) == 1, (
        "the 400 does not depend on who asked"
    )


# --- (c) request shapes ------------------------------------------------------

_D3_UNPRIV_SUB = fixture.SUBS[fixture.MEMBER_UUID]
_D3_FACOP_SUB = fixture.SUBS[fixture.FACILITY_UUID]

# (name, cookie sub, path, expected legacy status). Parity-cases §4; the
# repeated-parameter and garbage rows were measured 2026-10-10 (Connexion
# takes values[-1]; Starlette's multidict .get too; int() accepts " 5").
_D3_PEOPLE_GET_SHAPES = [
    ("default", _D3_UNPRIV_SUB, "/people", 200),
    ("limit_1", _D3_UNPRIV_SUB, "/people?limit=1", 200),
    ("limit_5", _D3_UNPRIV_SUB, "/people?limit=5", 200),
    ("limit_20", _D3_UNPRIV_SUB, "/people?limit=20", 200),
    # NOPREF (no show_email row) sorts at row 37 of this world: the named
    # 500 for every non-facility caller (§4.1); operators never read the row
    ("limit_200_unpriv", _D3_UNPRIV_SUB, "/people?limit=200", 500),
    ("limit_200_facop", _D3_FACOP_SUB, "/people?limit=200", 200),
    ("limit_201", _D3_UNPRIV_SUB, "/people?limit=201", 400),
    ("limit_0", _D3_UNPRIV_SUB, "/people?limit=0", 400),
    ("limit_neg", _D3_UNPRIV_SUB, "/people?limit=-1", 400),
    ("limit_garbage", _D3_UNPRIV_SUB, "/people?limit=abc", 400),
    ("limit_float", _D3_UNPRIV_SUB, "/people?limit=5.0", 400),
    ("limit_leading_space", _D3_UNPRIV_SUB, "/people?limit=%205", 200),
    ("limit_repeated_5_then_1", _D3_UNPRIV_SUB, "/people?limit=5&limit=1", 200),
    ("limit_repeated_1_then_5", _D3_UNPRIV_SUB, "/people?limit=1&limit=5", 200),
    ("limit_repeated_201_then_5", _D3_UNPRIV_SUB, "/people?limit=201&limit=5", 200),
    ("limit_repeated_5_then_201", _D3_UNPRIV_SUB, "/people?limit=5&limit=201", 400),
    ("offset_0", _D3_UNPRIV_SUB, "/people?offset=0&limit=5", 200),
    ("offset_neg", _D3_UNPRIV_SUB, "/people?offset=-1", 400),
    ("offset_garbage", _D3_UNPRIV_SUB, "/people?offset=abc", 400),
    ("offset_3", _D3_UNPRIV_SUB, "/people?offset=3&limit=5", 200),
    ("offset_7", _D3_UNPRIV_SUB, "/people?offset=7&limit=5", 200),
    ("offset_9999", _D3_UNPRIV_SUB, "/people?offset=9999&limit=5", 200),
    ("unknown_param", _D3_UNPRIV_SUB, "/people?foo=bar", 200),
    ("trailing_slash", _D3_UNPRIV_SUB, "/people/", 404),
    ("search_short", _D3_UNPRIV_SUB, "/people?search=ab", 400),
    ("search_empty", _D3_UNPRIV_SUB, "/people?search=", 400),
    ("search_pct_only", _D3_UNPRIV_SUB, "/people?search=%25", 400),
    ("search_space", _D3_UNPRIV_SUB, "/people?search=Probe%20Rich&limit=1", 200),
    ("search_pct", _D3_UNPRIV_SUB, "/people?search=100%25", 200),
    ("search_us", _D3_UNPRIV_SUB, "/people?search=_done", 200),
    ("search_pct_us_raw", _D3_UNPRIV_SUB, "/people?search=100%25+_d", 200),
    ("search_pct_us_encoded", _D3_UNPRIV_SUB, "/people?search=100%25%20_d", 200),
    ("exact_pct", _D3_UNPRIV_SUB, "/people?search=Probe%20100%25%20_done&exact_match=true", 200),
    ("exact_email", _D3_UNPRIV_SUB, "/people?search=rich@example.org&exact_match=true", 200),
    ("exact_email_upper", _D3_UNPRIV_SUB, "/people?search=RICH@EXAMPLE.ORG&exact_match=true", 200),
    ("exact_partial_name", _D3_UNPRIV_SUB, "/people?search=Probe%20Rich&exact_match=true", 200),
    ("exact_false", _D3_UNPRIV_SUB, "/people?search=Probe%20Rich&exact_match=false", 200),
    ("exact_True", _D3_UNPRIV_SUB, "/people?search=Probe%20Rich&exact_match=True", 200),
    ("exact_1", _D3_UNPRIV_SUB, "/people?search=Probe%20Rich&exact_match=1", 400),
    ("exact_empty", _D3_UNPRIV_SUB, "/people?search=Probe%20Rich&exact_match=", 400),
    ("exact_garbage", _D3_UNPRIV_SUB, "/people?search=Probe%20Rich&exact_match=maybe", 400),
    ("exact_repeated_true_then_false", _D3_UNPRIV_SUB,
     "/people?search=Probe%20Rich&exact_match=true&exact_match=false", 200),
    ("search_uuid", _D3_UNPRIV_SUB, "/people?search=" + _D3_RICH, 200),
    ("search_uuid_upper", _D3_UNPRIV_SUB, "/people?search=" + _D3_RICH.upper(), 200),
    ("exact_uuid_upper", _D3_UNPRIV_SUB,
     "/people?search=" + _D3_RICH.upper() + "&exact_match=true", 200),
    ("search_inactive_name", _D3_UNPRIV_SUB, "/people?search=Probe%20Inactive", 200),
    ("exact_inactive_uuid_facop", _D3_FACOP_SUB,
     "/people?search=" + fixture.D3_INACTIVE_TARGET_UUID + "&exact_match=true", 200),
    ("search_nopref_unpriv", _D3_UNPRIV_SUB, "/people?search=Probe%20Nopref", 500),
    ("search_nopref_facop", _D3_FACOP_SUB, "/people?search=Probe%20Nopref", 200),
]


def _d3_uuids(raw):
    return [r["uuid"] for r in json.loads(raw)["results"]]


def test_people_get_request_shapes_ab(auth_world):
    """Pagination, repeated parameters, boolean spellings and search shapes
    on people_get, both stacks, with every status asserted (not just agreed).

    Pins the §4 quirks the port must carry: the LAST repeated value wins
    (`limit=5&limit=1` is a one-row page, `limit=5&limit=201` is the 400);
    offsets truncate to a page boundary while links use the raw offset;
    `%` and `_` are LIKE wildcards on the ilike arm and literals on the
    exact arm; the exact arm case-folds the uuid and the ilike arm does
    not; `links` embed `search` UN-ENCODED (the space as sent) and never
    carry `exact_match`; and the named 500 for a non-facility page that
    reaches the person without a show_email row.
    """
    failures = []
    statuses = {}
    bodies = {}
    for name, sub, path, _expected in _D3_PEOPLE_GET_SHAPES:
        a, b = _d3_ab(auth_world, path, fixture.mint_vouch_cookie(sub))
        _jt_strict_ab(name, a, b, failures)
        statuses[name] = a[0]
        bodies[name] = a[2]
    assert not failures, "people_get request-shape divergence: %s" % (failures,)
    expected = {name: exp for name, _s, _p, exp in _D3_PEOPLE_GET_SHAPES}
    assert statuses == expected, {
        k: (statuses[k], v) for k, v in expected.items() if statuses[k] != v
    }
    # the last repeated value wins, on both stacks
    assert bodies["limit_repeated_5_then_1"] == bodies["limit_1"]
    assert bodies["limit_repeated_1_then_5"] == bodies["limit_5"]
    assert bodies["limit_repeated_201_then_5"] == bodies["limit_5"]
    assert bodies["limit_repeated_5_then_201"] == bodies["limit_201"]
    assert bodies["exact_repeated_true_then_false"] == bodies["exact_false"]
    assert bodies["limit_leading_space"] == bodies["limit_5"]
    assert bodies["unknown_param"] == bodies["default"] == bodies["limit_5"]
    # offsets truncate to the page; the links do not
    page_3 = json.loads(bodies["offset_3"])
    assert _d3_uuids(bodies["offset_3"]) == _d3_uuids(bodies["offset_0"])
    assert page_3["offset"] == 3 and page_3["links"]["next"].endswith("offset=8&limit=5")
    assert page_3["links"].get("prev") is None  # absent at indent 0, null at indent 2
    page_7 = json.loads(bodies["offset_7"])
    assert page_7["links"]["prev"].endswith("offset=2&limit=5")
    beyond = json.loads(bodies["offset_9999"])
    assert beyond["results"] == [] and beyond["links"].get("next") is None
    assert beyond["links"]["prev"].endswith("offset=9994&limit=5")
    # search is un-encoded in links, exact_match is dropped from them
    assert b'"first": "https://127.0.0.1:8443/people?search=Probe Rich&offset=0&limit=1"' in bodies["search_space"]
    assert b'?search=Probe 100% _done&offset=0&limit=5"' in bodies["exact_pct"]
    assert b"exact_match" not in bodies["exact_pct"]
    # wildcards on the ilike arm, literals on the exact arm
    both = {fixture.D3_PCT_UUID, fixture.D3_PCT_DECOY_UUID}
    for name in ("search_pct", "search_us", "search_pct_us_raw", "search_pct_us_encoded"):
        assert set(_d3_uuids(bodies[name])) == both, name
    assert bodies["search_pct_us_raw"] == bodies["search_pct_us_encoded"]
    assert _d3_uuids(bodies["exact_pct"]) == [fixture.D3_PCT_UUID]
    # the exact arm is whole-value and case-folded; the ilike uuid arm is not
    assert _d3_uuids(bodies["exact_partial_name"]) == []
    assert _d3_uuids(bodies["exact_email"]) == _d3_uuids(bodies["exact_email_upper"]) == [_D3_RICH]
    assert _d3_uuids(bodies["exact_True"]) == []
    assert _d3_uuids(bodies["search_uuid"]) == [_D3_RICH]
    assert _d3_uuids(bodies["search_uuid_upper"]) == []
    assert _d3_uuids(bodies["exact_uuid_upper"]) == [_D3_RICH]
    assert _d3_uuids(bodies["search_inactive_name"]) == []
    assert _d3_uuids(bodies["exact_inactive_uuid_facop"]) == []
    assert json.loads(bodies["limit_200_facop"])["size"] == json.loads(bodies["limit_1"])["total"]
    for name in ("limit_200_unpriv", "search_nopref_unpriv"):
        assert b"An internal server error occurred." in bodies[name], name


# (name, path, expected) with the static services token -- parity-cases §6
_D3_SERVICES_AUTH_SHAPES = [
    ("sub_missing", "/people/services-auth", 400),
    ("sub_empty", "/people/services-auth?sub=", 400),
    ("sub_short", "/people/services-auth?sub=ab", 400),
    ("sub_rich", "/people/services-auth?sub=" + _D3_RICH_SUB, 200),
    ("sub_rich_2", "/people/services-auth?sub=" + fixture.D3_RICH_SUB_2, 200),
    ("sub_rich_3", "/people/services-auth?sub=" + fixture.D3_RICH_SUB_3, 200),
    ("sub_member", "/people/services-auth?sub=" + fixture.SUBS[fixture.MEMBER_UUID], 200),
    ("sub_facop", "/people/services-auth?sub=" + _D3_FACOP_SUB, 200),
    ("sub_inactive", "/people/services-auth?sub=" + fixture.SUBS[fixture.INACTIVE_UUID], 200),
    ("sub_unknown", "/people/services-auth?sub=" + fixture.D3_UNKNOWN_SUB, 404),
    ("sub_rich_upper", "/people/services-auth?sub=" + _D3_RICH_SUB.upper(), 404),
    ("sub_nul_suffix", "/people/services-auth?sub=" + _D3_RICH_SUB + "%00", 404),
    ("sub_nul_prefix", "/people/services-auth?sub=%00abc", 404),
    ("sub_repeated_unknown_then_rich",
     "/people/services-auth?sub=" + fixture.D3_UNKNOWN_SUB + "&sub=" + _D3_RICH_SUB, 200),
    ("sub_repeated_rich_then_unknown",
     "/people/services-auth?sub=" + _D3_RICH_SUB + "&sub=" + fixture.D3_UNKNOWN_SUB, 404),
    ("trailing_slash", "/people/services-auth/", 404),
]


def test_people_services_auth_sub_shapes_ab(auth_world):
    """`sub` shapes with the services class (the any-sub arm): a missing sub
    is the V6 400 (required, and validation precedes the gate), a short or
    empty one V1, an unknown one the 404 echoing the sub, any of a person's
    subs resolves to the same bytes, an inactive TARGET is served with
    `roles: []`, a NUL byte is the 404 on both stacks (legacy's inner try,
    kept by the port at the 17d-3 review), and the last repeated value wins.
    """
    token = "Bearer " + os.environ["SERVICES_AUTHORIZATION_TOKEN"]
    failures = []
    statuses = {}
    bodies = {}
    for name, path, _expected in _D3_SERVICES_AUTH_SHAPES:
        a, b = _d3_ab(auth_world, path, authorization=token)
        _jt_strict_ab(name, a, b, failures)
        statuses[name] = a[0]
        bodies[name] = a[2]
    assert not failures, "services-auth sub-shape divergence: %s" % (failures,)
    expected = {name: exp for name, _p, exp in _D3_SERVICES_AUTH_SHAPES}
    assert statuses == expected, {
        k: (statuses[k], v) for k, v in expected.items() if statuses[k] != v
    }
    assert b"Missing query parameter 'sub'" in bodies["sub_missing"]
    assert b"'' is too short" in bodies["sub_empty"]
    assert b"'ab' is too short" in bodies["sub_short"]
    assert bodies["sub_rich"] == bodies["sub_rich_2"] == bodies["sub_rich_3"]
    assert bodies["sub_repeated_unknown_then_rich"] == bodies["sub_rich"]
    assert bodies["sub_repeated_rich_then_unknown"] == bodies["sub_unknown"]
    assert (b"No match for Person with sub = '" + fixture.D3_UNKNOWN_SUB.encode() + b"'") in bodies["sub_unknown"]
    assert b"No match for Person with sub" in bodies["sub_nul_suffix"]
    assert json.loads(bodies["sub_inactive"])["results"][0]["roles"] == []
    rich = json.loads(bodies["sub_rich"])["results"][0]
    assert rich["uuid"] == _D3_RICH and rich["bastion_login"] == "probe_0001"
    assert sorted(rich) == ["bastion_login", "email", "name", "roles", "uuid"]
    # the as-self role list: the private-project role is present
    assert fixture.PROJECT_P2_UUID + "-pm" in [r["name"] for r in rich["roles"]]


# (name, path suffix, expected status, expected size or None) with an
# unprivileged cookie -- parity-cases §5
_D3_LIST_SHAPES = [
    ("none", "", 200),
    ("search_show", "?search=show", 200),
    ("search_SHOW_EM", "?search=SHOW_EM", 200),
    ("search_git", "?search=git", 200),
    ("search_OTH", "?search=OTH", 200),
    ("search_zzz", "?search=zzz", 200),
    ("search_ab", "?search=ab", 400),
    ("search_empty", "?search=", 400),
    ("search_pct", "?search=%25", 400),
    ("search_pct_long", "?search=%25%25%25", 200),
    ("search_us_long", "?search=___", 200),
    ("search_repeated", "?search=zzz&search=show", 200),
    ("unknown_param", "?foo=bar", 200),
    ("trailing_slash", "/", 404),
]
_D3_LIST_SIZES = {
    # op -> (none, show, SHOW_EM, git, OTH, zzz, repeated)
    "people_preferences_get": (6, 6, 1, 0, 0, 0, 6),
    "people_profile_otheridentity_types_get": (4, 0, 0, 0, 1, 0, 0),
    "people_profile_preferences_get": (7, 7, 0, 0, 1, 0, 7),
    "people_profile_personalpage_types_get": (12, 0, 0, 2, 1, 0, 0),
}


def test_people_option_list_shapes_ab(auth_world):
    """The four lists x the §5 search shapes with an unprivileged cookie:
    case-folded substring match, an empty match is a 200 with size 0, a
    3+ character `%`/`_` term is a plain substring (no LIKE: zero rows, not
    every row), minLength 400s precede the gate, the last repeated value
    wins. Sizes pinned per list so a port that serves the wrong file (or an
    unsorted one) cannot agree its way through."""
    cookie = fixture.mint_vouch_cookie(_D3_UNPRIV_SUB)
    failures = []
    for op, base in _D3_LIST_OPS:
        statuses = {}
        bodies = {}
        for name, suffix, _expected in _D3_LIST_SHAPES:
            a, b = _d3_ab(auth_world, base + suffix, cookie)
            _jt_strict_ab("%s/%s" % (op, name), a, b, failures)
            statuses[name] = a[0]
            bodies[name] = a[2]
        expected = {name: exp for name, _s, exp in _D3_LIST_SHAPES}
        assert statuses == expected, (op, {
            k: (statuses[k], v) for k, v in expected.items() if statuses[k] != v
        })
        sizes = tuple(
            json.loads(bodies[n])["size"]
            for n in ("none", "search_show", "search_SHOW_EM", "search_git",
                      "search_OTH", "search_zzz", "search_repeated")
        )
        assert sizes == _D3_LIST_SIZES[op], (op, sizes)
        assert json.loads(bodies["search_pct_long"])["size"] == 0, op
        assert json.loads(bodies["search_us_long"])["size"] == 0, op
        assert bodies["unknown_param"] == bodies["none"]
        results = json.loads(bodies["none"])["results"]
        assert results == sorted(results, key=str.casefold), (op, results)
        assert json.loads(bodies["none"])["type"] == op[:-4].replace("_", "."), op
    assert not failures, "option-list shape divergence: %s" % (failures,)


# --- (d) side channels: last_used_at stamps and the AUTHN audit line --------


class _AuthnCapture(logging.Handler):
    """Collects the AUTHN acceptance lines the metricsLogger writes."""

    def __init__(self):
        super().__init__(level=logging.INFO)
        self.lines = []

    def emit(self, record):
        message = record.getMessage()
        if message.startswith("AUTHN") and " accepted: " in message:
            self.lines.append(message)


@contextmanager
def _authn_lines():
    from swagger_server.api_logger import metricsLogger

    capture = _AuthnCapture()
    metricsLogger.addHandler(capture)
    try:
        yield capture.lines
    finally:
        metricsLogger.removeHandler(capture)


@contextmanager
def _count_last_used_stamps(monkeypatch):
    """Counts record_managed_token_use ATTEMPTS at both legacy call sites
    (decorator, then claim resolution) and the pilot's one dependency,
    without reaching the row -- the row write is throttled to one real
    UPDATE per hour per token, so the column cannot tell 2 from 1."""
    from fabric_api.deps import auth as pilot_auth
    from swagger_server.response_code import decorators as legacy_decorators
    from swagger_server.response_code import vouch_utils as legacy_vouch

    calls = {"legacy": [], "pilot": []}
    monkeypatch.setattr(
        legacy_decorators, "record_managed_token_use",
        lambda record: calls["legacy"].append("decorator"),
    )
    monkeypatch.setattr(
        legacy_vouch, "record_managed_token_use",
        lambda record: calls["legacy"].append("claims"),
    )
    real_record = pilot_auth.service_tokens.record_managed_token_use

    async def _counted(session_factory, record):
        calls["pilot"].append("dependency")
        return await real_record(session_factory, record)

    monkeypatch.setattr(pilot_auth.service_tokens, "record_managed_token_use", _counted)
    yield calls


# (id, path, managed token key, class, expected status on both stacks)
_D3_MANAGED_CELLS = [
    pytest.param("/people/services-auth?sub=" + _D3_RICH_SUB, "services", 200,
                 id="services-auth/managed-services"),
    pytest.param("/people?search=rich@example.org&exact_match=true", "storage_operator", 200,
                 id="people_get/managed-storage_operator-exact"),
    # a DENIED cell: legacy stamps in the decorator and again when the
    # handler resolves the claims, before the active gate says B
    pytest.param(_D3_U + _D3_RICH, "services", 403,
                 id="people_uuid_get/managed-services-denied"),
    pytest.param("/people?limit=5", "readonly", 403,
                 id="people_get/managed-readonly-denied"),
]


@pytest.mark.parametrize("path, key, expected", _D3_MANAGED_CELLS)
def test_people_managed_token_stamps_two_legacy_one_pilot(
    auth_world, monkeypatch, path, key, expected
):
    """A managed token on a people read attempts the `last_used_at` stamp
    TWICE on Connexion and ONCE on the pilot -- a deliberate divergence, the
    same one 17a (metrics) and 17c-4 (journey-tracker) recorded.

    Legacy's two call sites, `login_or_token_required` and the handler's
    `get_person_by_login_claims` -> `token_get_custom_claims`, each stamp
    because neither knows about the other; the pilot resolves identity once
    per request (`cookie_or_bearer_identity`, called in the handler body on
    this domain rather than through `Depends`, still once). The stamp is
    throttled to one real write per hour per token on both stacks, so the
    column that `GET /admin/service-tokens` shows moves identically; what
    differs is the attempt count, and a soak must not read 2 -> 1 as a
    regression. Pinned on an admitted cell per class AND on a denied cell:
    the second legacy stamp lands before the active gate's 403.
    """
    token = "Bearer " + auth_world.managed[key]
    with _count_last_used_stamps(monkeypatch) as calls:
        a = _connexion_get(auth_world.connexion_client, path, authorization=token)
        legacy = list(calls["legacy"])
        b = _pilot_get(auth_world.pilot_client, path, authorization=token)
        pilot = list(calls["pilot"])
    assert a[0] == b[0] == expected, (a[0], b[0], a[2][:200], b[2][:200])
    assert a[2] == b[2], (a[2][:300], b[2][:300])
    assert legacy == ["decorator", "claims"], legacy
    assert pilot == ["dependency"], pilot


@pytest.mark.parametrize("path, key, expected", _D3_MANAGED_CELLS)
def test_people_managed_token_writes_one_authn_line_per_request(
    auth_world, path, key, expected
):
    """Exactly ONE `AUTHN managed-token accepted` line per request on each
    stack (#251): legacy accepts the token at both call sites and dedupes
    the audit through the per-request WSGI environ; the pilot accepts it
    once. The line names the class, the row uuid and the path without its
    query string. Pinned on admitted and denied cells alike -- the audit
    records acceptance of the credential, not the handler's verdict."""
    token = "Bearer " + auth_world.managed[key]
    token_uuid = auth_world.managed_uuids[key]
    with _authn_lines() as lines:
        a = _connexion_get(auth_world.connexion_client, path, authorization=token)
        legacy = list(lines)
        del lines[:]
        b = _pilot_get(auth_world.pilot_client, path, authorization=token)
        pilot = list(lines)
    assert a[0] == b[0] == expected, (a[0], b[0])
    prefix = "AUTHN managed-token accepted: class={0} uuid={1} ".format(key, token_uuid)
    for label, got in (("legacy", legacy), ("pilot", pilot)):
        assert len(got) == 1, (label, got)
        assert got[0].startswith(prefix), (label, got)
        assert got[0].endswith(" path={0}".format(path.split("?")[0])), (label, got)


# A managed token whose scope does not name the op is rejected during
# authentication, before either stack stamps `last_used_at` or writes the
# acceptance line (legacy decorators.py checks scope before both). Bytes
# cannot see a port that stamps or audits first -- it 401s identically --
# so the side channel is pinned by count. The scope names version_get.
_D3_SCOPED_OUT_CELLS = [
    pytest.param("/people?limit=5", 401, id="people_get"),
    pytest.param(_D3_U + _D3_RICH, 401, id="people_uuid_get"),
    pytest.param("/people/services-auth?sub=" + _D3_RICH_SUB, 401, id="services_auth"),
    # cookie-only: the bearer is never read, so nothing to stamp either
    pytest.param("/people/preferences", 401, id="people_preferences_get"),
]


@pytest.mark.parametrize("path, expected", _D3_SCOPED_OUT_CELLS)
def test_people_scoped_out_managed_token_leaves_no_side_channel(
    auth_world, monkeypatch, path, expected
):
    """Zero `last_used_at` stamp attempts and zero `AUTHN managed-token
    accepted` lines on BOTH stacks for an out-of-scope managed token, with
    the anonymous / cookie-gate 401 byte-identical. Mutation-checked at
    17d-4 review: a pilot that stamped and audited before the scope check
    passed every other suite."""
    token = "Bearer " + auth_world.managed["scoped_denied"]
    with _count_last_used_stamps(monkeypatch) as calls, _authn_lines() as lines:
        a = _connexion_get(auth_world.connexion_client, path, authorization=token)
        legacy_lines = list(lines)
        del lines[:]
        b = _pilot_get(auth_world.pilot_client, path, authorization=token)
        pilot_lines = list(lines)
        stamps = {k: list(v) for k, v in calls.items()}
    assert a[0] == b[0] == expected, (a[0], b[0], a[2][:200], b[2][:200])
    assert a[2] == b[2], (a[2][:300], b[2][:300])
    assert stamps == {"legacy": [], "pilot": []}, stamps
    for label, got in (("legacy", legacy_lines), ("pilot", pilot_lines)):
        assert not [line for line in got if "accepted" in line], (label, got)


# --- (e) the uis 403-stream consumer's exact request shape -------------------

# The daemon measured in docs/step17-17d-plan.md §6 / §9: python-requests,
# the shared static services token, no query, then the domain-1 fallback.
_D3_CONSUMER_HEADERS = {
    "Authorization": "Bearer " + _ENV_TOKENS["SERVICES_AUTHORIZATION_TOKEN"],
    "User-Agent": "python-requests/2.32.3",
    "Accept": "*/*",
    "Accept-Encoding": "gzip, deflate",
    "Connection": "keep-alive",
}


def _d3_ab_with_authn(world, path, headers):
    """(legacy, pilot, legacy AUTHN lines, pilot AUTHN lines) -- each stack's
    request captured in its own window."""
    with _authn_lines() as lines:
        a_resp = world.connexion_client.get(path, headers=headers)
        legacy = list(lines)
        del lines[:]
        b_resp = world.pilot_client.get(path, headers=headers)
        pilot = list(lines)
    return (
        (a_resp.status_code, dict(a_resp.headers.items()), a_resp.get_data()),
        (b_resp.status_code, dict(b_resp.headers.items()), b_resp.content),
        legacy,
        pilot,
    )


def test_the_uis_403_stream_consumer_shape_ab(auth_world, monkeypatch):
    """`GET /people/{uuid}` with the static services token and nothing else
    -- the 3,432/day uis 403 stream -- is B on both stacks, byte-identical,
    with one `AUTHN static-token accepted: class=services` line per
    request on each stack and no `last_used_at` stamp (no managed row).

    The tier measured 187 B; at this module's indent 0 the body is 151 B,
    and the SAME dict rendered at the tiers' indent 2 is the 187 -- the
    length is the serialisation mode, not the body. The daemon's fallback,
    `core-api-metrics/people-details/{uuid}` (domain 1, already cut over),
    is the 200 that lets it self-heal, A/B identical too.
    """
    path = _D3_U + _D3_RICH
    with _count_last_used_stamps(monkeypatch) as calls:
        a, b, legacy, pilot = _d3_ab_with_authn(auth_world, path, _D3_CONSUMER_HEADERS)
        stamps = {k: list(v) for k, v in calls.items()}
    assert stamps == {"legacy": [], "pilot": []}, stamps  # a static token has no row
    failures = []
    _jt_strict_ab("consumer", a, b, failures)
    assert not failures, failures
    assert a[0] == 403 and _d3_classify(a[0], a[2]) == "B", a[2]
    indent = os.environ.get("CORE_API_JSON_RESPONSE_INDENT", "0")
    if indent in ("0", "2"):
        assert len(a[2]) == {"0": 151, "2": 187}[indent], (indent, len(a[2]), a[2])
    rendered_at_tier_indent = json.dumps(json.loads(a[2]), indent=2, sort_keys=True)
    assert len(rendered_at_tier_indent) == 187, len(rendered_at_tier_indent)
    x_error = [
        {k.lower(): v for k, v in h.items()}.get("x-error") for h in (a[1], b[1])
    ]
    assert x_error == ["User: 'None' is not registered as an active FABRIC user"] * 2, x_error
    for label, got in (("legacy", legacy), ("pilot", pilot)):
        assert len(got) == 1, (label, got)
        assert got[0].startswith("AUTHN static-token accepted: class=services "), (label, got)
        assert got[0].endswith(" path=" + path), (label, got)

    # the fallback: domain 1's people-details, same credential, 200 A/B
    fallback = "/core-api-metrics/people-details/" + _D3_RICH
    a, b, legacy, pilot = _d3_ab_with_authn(auth_world, fallback, _D3_CONSUMER_HEADERS)
    assert a[0] == b[0] == 200, (a[0], b[0], a[2][:200], b[2][:200])
    assert a[2] == b[2], (a[2][:300], b[2][:300])
    assert json.loads(a[2])["results"][0]["uuid"] == _D3_RICH
    for label, got in (("legacy", legacy), ("pilot", pilot)):
        assert len(got) == 1, (label, got)
        assert got[0].startswith("AUTHN static-token accepted: class=services "), (label, got)


# --- (f) 18-1: a bastion token on a read it does not gate --------------------

# W1d made `bastion` an accepted class on ONE operation (bastionkeys_get,
# through secret_required). Everywhere else the class stays out of
# _BEARER_TOKEN_CLASSES, so a live bastion token must be worth exactly what
# no credential is worth.
#
#   * optional-auth reads (projects_get, projects_uuid_get: no runtime gate,
#     the handler resolves claims leniently -- vouch_utils
#     token_get_custom_claims / fabric_api _lenient_bearer_identity): the
#     credential degrades to the anonymous tier and the public answer is
#     served;
#   * a strict cookie-or-bearer read (people_uuid_get): the anonymous answer
#     there is the 401, and the bastion token gets the same one.
#
# (path, anonymous status, stacks). projects_get is not ported: the pilot app
# has no such route, so that cell is Connexion's alone.
_BOTH = ("legacy", "pilot")
_BASTION_ELSEWHERE_CELLS = [
    pytest.param(
        "/projects/" + fixture.PROJECT_P1_UUID,
        200,
        _BOTH,
        id="projects_uuid_get/optional-auth",
    ),
    pytest.param(
        "/projects?limit=5", 200, ("legacy",), id="projects_get/optional-auth"
    ),
    pytest.param(_D3_U + _D3_RICH, 401, _BOTH, id="people_uuid_get/strict-gate"),
]


class _AuthnEverything(logging.Handler):
    """Every AUTHN line the metricsLogger writes: accepted AND rejected."""

    def __init__(self):
        super().__init__(level=logging.INFO)
        self.lines = []

    def emit(self, record):
        message = record.getMessage()
        if message.startswith("AUTHN"):
            self.lines.append(message)


@contextmanager
def _every_authn_line():
    from swagger_server.api_logger import metricsLogger

    capture = _AuthnEverything()
    metricsLogger.addHandler(capture)
    try:
        yield capture.lines
    finally:
        metricsLogger.removeHandler(capture)


def _same_answer(got, anonymous):
    """Status, contract headers and body (personnel ordering excepted)."""
    if got[0] != anonymous[0]:
        return False
    if golden.contract_headers(got[1]) != golden.contract_headers(anonymous[1]):
        return False
    return got[2] == anonymous[2] or _normalize_personnel_order(
        got[2].decode("utf-8")
    ) == _normalize_personnel_order(anonymous[2].decode("utf-8"))


def _bastion_last_used_at(world):
    from swagger_server.database.db import db
    from swagger_server.database.models.service_tokens import ServiceToken

    with world.flask_app.app_context():
        db.session.rollback()
        row = ServiceToken.query.filter_by(
            uuid=world.managed_uuids["bastion"]
        ).one()
        return row.revoked_at, row.expires_on, row.last_used_at


@pytest.mark.parametrize("path, expected, stacks", _BASTION_ELSEWHERE_CELLS)
def test_a_bastion_token_is_the_anonymous_caller_off_its_one_operation(
    auth_world, monkeypatch, path, expected, stacks
):
    """On each stack the response to a LIVE bastion bearer is the response
    to no credential at all -- status, contract headers, body -- and the
    token leaves no trace of acceptance: zero `AUTHN ... accepted` lines,
    zero `last_used_at` stamp attempts, and the column itself still NULL
    after an unpatched round of requests.

    The rejection line is asserted too, because it is what makes the rest
    meaningful: `reason=class-bastion-not-bearer` is written only after the
    row was found, its hash verified and its revocation and expiry checked.
    Without it, an unknown token would pass this test just as well."""
    token = "Bearer " + auth_world.managed["bastion"]
    get = {
        "legacy": lambda authorization=None: _connexion_get(
            auth_world.connexion_client, path, authorization=authorization
        ),
        "pilot": lambda authorization=None: _pilot_get(
            auth_world.pilot_client, path, authorization=authorization
        ),
    }
    token_id = auth_world.managed["bastion"].split("_")[1]
    rejection = (
        "AUTHN managed-token rejected: reason=class-bastion-not-bearer "
        "token_id={0} path={1}".format(token_id, path.split("?")[0])
    )
    assert _bastion_last_used_at(auth_world) == (None, None, None)
    anonymous = {stack: get[stack]() for stack in stacks}
    answers, authn = {}, {}
    with _count_last_used_stamps(monkeypatch) as calls, _every_authn_line() as lines:
        for stack in stacks:
            del lines[:]
            answers[stack] = get[stack](token)
            authn[stack] = list(lines)
        stamps = {k: list(v) for k, v in calls.items()}
    for stack in stacks:
        got, anon = answers[stack], anonymous[stack]
        assert anon[0] == expected, (stack, anon[0], anon[2][:300])
        assert _same_answer(got, anon), (stack, got[0], got[2][:300], anon[2][:300])
        assert not [line for line in authn[stack] if "accepted" in line], (
            stack,
            authn[stack],
        )
        assert authn[stack] and set(authn[stack]) == {rejection}, (stack, authn[stack])
    assert stamps == {"legacy": [], "pilot": []}, stamps

    # and with nothing patched: the row's column does not move on either stack
    monkeypatch.undo()
    for stack in stacks:
        assert get[stack](token)[0] == expected, stack
    assert _bastion_last_used_at(auth_world) == (None, None, None)
