"""Step-14b live spike suite: async projects_uuid_get A/B parity + the gate
measurement harness (SQL statement counts and p50/p95 latency, Connexion vs
pilot on the same seeded Postgres).

Identity per stack: BOTH stacks get the same minted vouch cookie (HS256
with the test-controlled VOUCH_JWT_SECRET) — since 16a the pilot resolves
identity through the ported auth stack (deps/auth.optional_identity), so
the real cookie path is the test path on both sides.

Parity oracle: raw bytes + header contract per tier case, with ONE scoped
relaxation — the legacy wire order of the four personnel arrays
(project_creators/members/owners/token_holders) is UNSPECIFIED: the
relationships declare no order_by, so subqueryload (legacy) and selectinload
(pilot) can return people in different heap orders, and the legacy order
itself varies between seeds. A raw-byte mismatch is accepted ONLY when
re-serializing both bodies with those four arrays sorted by uuid makes them
identical; anything else fails. This indeterminism is a step-14 gate
evidence item, not a pilot defect.

Gates: pytest.importorskip("fastapi") + FASTAPI_PILOT_TEST_DSN (see
test_fastapi_pilot_live.py for the throwaway-Postgres recipe).
"""

import json
import os
import shlex
import statistics
import time
from contextlib import contextmanager
from datetime import timedelta

import pytest

_DSN = os.getenv("FASTAPI_PILOT_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live pilot spike test requires FASTAPI_PILOT_TEST_DSN (a reachable Postgres)",
)

# MUST precede any fabric_api / fastapi-dependent import (opt-in dep group).
fastapi = pytest.importorskip("fastapi")

from swagger_server.test import _pilot_fixture as fixture  # noqa: E402
from swagger_server.test import test_golden_responses as golden  # noqa: E402

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_THIS_DIR)))

PERSONNEL_KEYS = (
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
    # test-controlled vouch cookie credentials (call-time reads in the app)
    os.environ["VOUCH_COOKIE_NAME"] = "PilotVouchCookie"
    os.environ["VOUCH_JWT_SECRET"] = "pilot-spike-vouch-secret"
    # the three env static tokens (17e-3: the storage matrix drives all
    # three classes); env.template ships one placeholder for all three, and
    # both stacks compare every class per call, so they must be distinct
    os.environ["ANSIBLE_AUTHORIZATION_TOKEN"] = "spike-env-storage-operator-token"
    os.environ["READONLY_AUTHORIZATION_TOKEN"] = "spike-env-readonly-token"
    os.environ["SERVICES_AUTHORIZATION_TOKEN"] = "spike-env-services-token"
    # the CM user arms (17e-3 review): the PSK is a seeded tracker row, so the
    # Credential Manager itself must be unreachable rather than reached
    os.environ["FABRIC_CREDENTIAL_MANAGER"] = "http://127.0.0.1:9"


@pytest.fixture(scope="module")
def spike_clients(request):
    """(connexion_client, pilot_client, flask_app, pilot_app) over one seeded PG."""
    _configure_environment()

    from swagger_server.__main__ import app as flask_app
    from swagger_server.database.db import db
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
    fixture.seed_service_tokens(db, flask_app)
    fixture.seed_storage_world(db, flask_app)
    fixture.seed_quotas_world(db, flask_app)
    _d4_seed_cm_signing_key(db, flask_app)

    from fastapi.testclient import TestClient

    from fabric_api.main import create_app

    os.environ["FASTAPI_PILOT_DATABASE_URI"] = _DSN
    connexion_client = flask_app.test_client()
    with TestClient(create_app()) as pilot_client:
        yield connexion_client, pilot_client, flask_app, pilot_client.app


def _connexion_get(client, path, sub):
    cookie_name = os.environ["VOUCH_COOKIE_NAME"]
    if sub:
        client.set_cookie("localhost", cookie_name, fixture.mint_vouch_cookie(sub))
    resp = client.get(path)
    if sub:
        client.delete_cookie("localhost", cookie_name)
    return resp.status_code, dict(resp.headers.items()), resp.get_data()


def _pilot_get(client, path, sub):
    headers = _pilot_identity_headers(sub)
    resp = client.get(path, headers=headers)
    return resp.status_code, dict(resp.headers.items()), resp.content


def _pilot_identity_headers(sub):
    """The same minted vouch cookie Connexion gets, as a raw Cookie header
    (the cookie value is urlsafe base64, so no quoting is needed)."""
    if not sub:
        return {}
    cookie_name = os.environ["VOUCH_COOKIE_NAME"]
    return {"Cookie": "{0}={1}".format(cookie_name, fixture.mint_vouch_cookie(sub))}


def _bearer_headers(token):
    """A managed service token as both stacks receive it from nginx."""
    return {"Authorization": "Bearer {0}".format(token)}


def _connexion_get_token(client, path, token):
    resp = client.get(path, headers=_bearer_headers(token))
    return resp.status_code, dict(resp.headers.items()), resp.get_data()


def _pilot_get_token(client, path, token):
    resp = client.get(path, headers=_bearer_headers(token))
    return resp.status_code, dict(resp.headers.items()), resp.content


@contextmanager
def _measurement_requests(connexion_client, pilot_client, path, sub):
    """Yield request-only callables for an apples-to-apples timing window.

    Vouch normally mints the Connexion cookie before the request reaches this
    service. Do that setup once here, outside both the SQL-count and latency
    windows, just as the pilot identity header is prepared once.
    """
    cookie_name = os.environ["VOUCH_COOKIE_NAME"]
    headers = _pilot_identity_headers(sub)
    if sub:
        connexion_client.set_cookie(
            "localhost", cookie_name, fixture.mint_vouch_cookie(sub)
        )
    try:
        yield (
            lambda: connexion_client.get(path),
            lambda: pilot_client.get(path, headers=headers),
        )
    finally:
        if sub:
            connexion_client.delete_cookie("localhost", cookie_name)


def _normalize_personnel_order(body_text):
    """Re-serialize with the four personnel arrays sorted by uuid (the ONLY
    tolerated divergence — legacy list order is heap-dependent)."""
    try:
        parsed = json.loads(body_text)
    except ValueError:
        return body_text
    for result in parsed.get("results") or []:
        if not isinstance(result, dict):
            continue
        for key in PERSONNEL_KEYS:
            value = result.get(key)
            if isinstance(value, list):
                result[key] = sorted(value, key=lambda person: str(person.get("uuid")))
    indent = int(os.environ.get("CORE_API_JSON_RESPONSE_INDENT", "0"))
    if indent != 0:
        return json.dumps(parsed, indent=indent, sort_keys=True)
    return json.dumps(parsed, sort_keys=True)


def test_project_tier_matrix_ab(spike_clients):
    """All identity tiers: status, headers, and bytes match A/B (personnel
    order excepted, and only when sorting alone reconciles the bodies)."""
    connexion_client, pilot_client, _flask_app, _pilot_app = spike_clients
    failures = []
    order_only = []
    for name, path, sub in fixture.PROJECT_TIER_MATRIX:
        a_status, a_headers, a_raw = _connexion_get(connexion_client, path, sub)
        b_status, b_headers, b_raw = _pilot_get(pilot_client, path, sub)
        if a_status != b_status:
            failures.append((name, "status", a_status, b_status))
            continue
        if golden.contract_headers(a_headers) != golden.contract_headers(b_headers):
            failures.append(
                (
                    name,
                    "headers",
                    golden.contract_headers(a_headers),
                    golden.contract_headers(b_headers),
                )
            )
        a_body = a_raw.decode("utf-8")
        b_body = b_raw.decode("utf-8")
        if a_body != b_body:
            if _normalize_personnel_order(a_body) == _normalize_personnel_order(b_body):
                order_only.append(name)
            else:
                failures.append((name, "body", a_body[:400], b_body[:400]))
    assert not failures, "A/B divergence beyond personnel ordering: %s" % failures


def test_metrics_tier_matrix_ab(spike_clients):
    """core-api-metrics across four identities, both stacks, byte-for-byte.

    The golden harness drives every request anonymously, so for seven of these
    eight operations it can only pin the anonymous 401. Everything that
    actually distinguishes this domain -- the serialized bodies, the
    authorization guard, the 404-vs-empty-200 split -- lives behind a
    credential and is only reachable here.

    No personnel-order normalization, unlike the projects matrix: after
    17a-1's pins the two loaders must agree exactly, so any body difference is
    a real failure rather than an ordering artifact.
    """
    connexion_client, pilot_client, _flask_app, _pilot_app = spike_clients
    failures = []
    seen_status = {}
    for name, path, sub in fixture.METRICS_TIER_MATRIX:
        a_status, a_headers, a_raw = _connexion_get(connexion_client, path, sub)
        b_status, b_headers, b_raw = _pilot_get(pilot_client, path, sub)
        seen_status[name] = a_status
        if a_status != b_status:
            failures.append((name, "status", a_status, b_status))
            continue
        if golden.contract_headers(a_headers) != golden.contract_headers(b_headers):
            failures.append((name, "headers", name, name))
            continue
        if a_raw != b_raw:
            failures.append(
                (name, "body", a_raw.decode()[:300], b_raw.decode()[:300])
            )
    assert not failures, "metrics A/B divergence: %s" % (failures,)

    # The matrix is only meaningful if it actually reached the guarded bodies.
    # Assert the shape of what it saw, so a future change that 401s everything
    # cannot pass by making both stacks equally wrong.
    assert seen_status["metrics_people_facop"] == 200, seen_status
    assert seen_status["metrics_people_facview"] == 200, seen_status
    assert seen_status["metrics_people_unpriv"] == 401, seen_status
    assert seen_status["metrics_people_anon"] == 401, seen_status
    assert seen_status["metrics_overview_anon"] == 200, seen_status
    assert seen_status["metrics_people_details_missing_facop"] == 404, seen_status
    # a membership op on an unknown uuid is an empty 200, NOT a 404
    assert seen_status["metrics_ev_people_missing_facop"] == 200, seen_status


def test_metrics_token_class_matrix_ab(spike_clients):
    """The guard's OTHER arm: `services` passes on token class, not on a role.

    The four cookie identities in test_metrics_tier_matrix_ab all resolve
    through `is_facility_operator()` / `is_facility_viewer()`. Not one of them
    reaches `identity.source == token-services`, so a port that dropped the
    class arm entirely would pass that matrix completely. This drives the same
    ten paths with two MANAGED service tokens instead -- one of each class the
    guard treats differently -- and pins the split.
    """
    connexion_client, pilot_client, _flask_app, _pilot_app = spike_clients
    failures = []
    seen_status = {}
    for name, path, token in fixture.METRICS_TOKEN_MATRIX:
        a_status, a_headers, a_raw = _connexion_get_token(connexion_client, path, token)
        b_status, b_headers, b_raw = _pilot_get_token(pilot_client, path, token)
        seen_status[name] = a_status
        if a_status != b_status:
            failures.append((name, "status", a_status, b_status))
            continue
        if golden.contract_headers(a_headers) != golden.contract_headers(b_headers):
            failures.append(
                (
                    name,
                    "headers",
                    golden.contract_headers(a_headers),
                    golden.contract_headers(b_headers),
                )
            )
            continue
        if a_raw != b_raw:
            failures.append((name, "body", a_raw.decode()[:300], b_raw.decode()[:300]))
    assert not failures, "metrics token-class A/B divergence: %s" % (failures,)

    # `services` is admitted everywhere; `readonly` only on the anonymous op.
    # people_details on an absent uuid is the domain's one 404 -- a membership
    # op on the same uuid is an empty 200, and pinning both keeps a guard that
    # 404s everything from reading as "admitted".
    for case, _path in fixture.METRICS_PATHS:
        services = seen_status["metrics_{0}_services".format(case)]
        readonly = seen_status["metrics_{0}_readonly".format(case)]
        expected = 404 if case == "people_details_missing" else 200
        assert services == expected, (case, services, expected)
        if case == "overview":
            assert readonly == 200, "the anonymous op admits every caller"
        else:
            assert readonly == 401, (
                "%s: readonly must be DENIED. The guard's error string names "
                "'fabric read-only service user', which reads as though this "
                "token should pass; measured on alpha-6 it does not." % case
            )


def test_the_class_arm_and_the_role_arm_return_the_same_bytes(spike_clients):
    """A `services` token and a facility operator get byte-identical bodies.

    Measured on alpha-6 2026-09-05 for identities C and D. It matters because
    the two callers are not the same shape: a service token resolves to an
    EMPTY FabricPeople (synthetic claims carry no `sub`), so any handler that
    let the caller leak into the payload would diverge here and nowhere else
    in the suite.
    """
    connexion_client, pilot_client, _flask_app, _pilot_app = spike_clients
    facop = fixture.SUBS[fixture.FACILITY_UUID]
    for client, get_cookie, get_token, label in (
        (connexion_client, _connexion_get, _connexion_get_token, "connexion"),
        (pilot_client, _pilot_get, _pilot_get_token, "pilot"),
    ):
        for case, path in fixture.METRICS_PATHS:
            role_status, _h, role_raw = get_cookie(client, path, facop)
            class_status, _h2, class_raw = get_token(
                client, path, fixture.SERVICES_TOKEN
            )
            assert role_status == class_status, (label, case, role_status, class_status)
            assert role_raw == class_raw, (
                "%s/%s: the class arm and the role arm returned different "
                "bytes -- the caller is leaking into the payload" % (label, case)
            )


def test_the_readonly_denial_is_the_unprivileged_401_not_the_anonymous_one(
    spike_clients,
):
    """A denied token must read as denied, not as absent.

    Same discrimination as test_metrics_denies_the_unprivileged_with_its_own_401,
    on the bearer path: `readonly` authenticates and then fails authorization,
    so it must get the "Permission Denied" body. Collapsing onto the anonymous
    "Login or Valid Token required" would say the credential never arrived --
    which is exactly what D8 tripwire (d) watches for, and it would be
    indistinguishable from a token stripped at the proxy hop.
    """
    connexion_client, pilot_client, _flask_app, _pilot_app = spike_clients
    path = "/core-api-metrics/people"
    for client, get_cookie, get_token, label in (
        (connexion_client, _connexion_get, _connexion_get_token, "connexion"),
        (pilot_client, _pilot_get, _pilot_get_token, "pilot"),
    ):
        anon_status, _h, anon_raw = get_cookie(client, path, None)
        ro_status, _h2, ro_raw = get_token(client, path, fixture.READONLY_TOKEN)
        unpriv_status, _h3, unpriv_raw = get_cookie(
            client, path, fixture.SUBS[fixture.MEMBER_UUID]
        )
        assert anon_status == ro_status == unpriv_status == 401, label
        assert b"Permission Denied" in ro_raw, (label, ro_raw[:200])
        assert ro_raw != anon_raw, (
            "%s: a denied readonly token is indistinguishable from an "
            "anonymous request" % label
        )
        # authenticated-and-denied is one answer, however the caller
        # authenticated
        assert ro_raw == unpriv_raw, (label, ro_raw[:200], unpriv_raw[:200])


def test_an_unknown_or_revoked_token_never_reaches_the_guard(spike_clients):
    """Authentication fails closed BEFORE authorization, on both stacks.

    Nothing authenticated, so there is no identity to deny: both an unknown
    token_id and a REVOKED row must land on the anonymous 401, never on the
    guard's "Permission Denied". The revoked case is the sharper of the two --
    its row says `services`, so a port that read the class before checking
    revocation would admit it outright, and one that denied it at the guard
    would report a live credential as merely unprivileged.
    """
    connexion_client, pilot_client, _flask_app, _pilot_app = spike_clients
    path = "/core-api-metrics/people"
    cases = (
        ("unknown", "fabt_0000000000000bad_nosuchtokenanywhere"),
        ("revoked", fixture.REVOKED_TOKEN),
    )
    for client, get_token, label in (
        (connexion_client, _connexion_get_token, "connexion"),
        (pilot_client, _pilot_get_token, "pilot"),
    ):
        for why, token in cases:
            status, _h, raw = get_token(client, path, token)
            assert status == 401, (label, why, status)
            assert b"Login or Valid Token required" in raw, (label, why, raw[:200])
            assert b"Permission Denied" not in raw, (label, why, raw[:200])


# The two request-path side channels of an accepted managed token, driven on
# each domain's ADMITTED class: services on metrics (domain 1), readonly on
# journey-tracker (domain 2, 17c-4). Same mechanics, opposite classes.
_ACCEPTED_TOKEN_CASES = [
    pytest.param("/core-api-metrics/people", "services", id="metrics-services"),
    pytest.param(
        "/journey-tracker/people?start_date=2025-10-03T00:00:00%2B00:00"
        "&end_date=2026-01-01T00:00:00%2B00:00",
        "readonly",
        id="journey-readonly",
    ),
]


def _accepted_token(token_class):
    return {
        "services": fixture.SERVICES_TOKEN,
        "readonly": fixture.READONLY_TOKEN,
    }[token_class]


@pytest.mark.parametrize("path, token_class", _ACCEPTED_TOKEN_CASES)
def test_the_token_last_used_write_count_is_two_legacy_one_pilot(
    spike_clients, monkeypatch, path, token_class
):
    """The one request-path write the gated metrics operations still make.

    Domain 1 was chosen partly for being side-effect-free, and at the HANDLER
    level it is. The auth path is not: an accepted managed token stamps
    `last_used_at`. Legacy does it TWICE per request -- once in
    `login_or_token_required` and again when the controller resolves claims --
    because the two call sites do not know about each other. The pilot does it
    ONCE: `cookie_or_bearer_identity` is a FastAPI dependency and the result
    is cached for the request.

    Measured here rather than argued, because `last_used_at` is observable
    through `GET /admin/service-tokens` and a soak could otherwise read the
    2 -> 1 change as a regression. Both are throttled to one real write per
    hour per token and both use their own session, so the visible column moves
    identically; what differs is the number of attempts.
    """
    connexion_client, pilot_client, _flask_app, _pilot_app = spike_clients
    token = _accepted_token(token_class)

    from fabric_api.deps import auth as pilot_auth
    from swagger_server.response_code import decorators as legacy_decorators
    from swagger_server.response_code import vouch_utils as legacy_vouch

    legacy_calls = []
    pilot_calls = []

    monkeypatch.setattr(
        legacy_decorators,
        "record_managed_token_use",
        lambda record: legacy_calls.append("decorator"),
    )
    monkeypatch.setattr(
        legacy_vouch,
        "record_managed_token_use",
        lambda record: legacy_calls.append("claims"),
    )

    real_record = pilot_auth.service_tokens.record_managed_token_use

    async def _counted(session_factory, record):
        pilot_calls.append("dependency")
        return await real_record(session_factory, record)

    monkeypatch.setattr(
        pilot_auth.service_tokens, "record_managed_token_use", _counted
    )

    a_status, _h, _raw = _connexion_get_token(connexion_client, path, token)
    b_status, _h2, _raw2 = _pilot_get_token(pilot_client, path, token)
    assert a_status == b_status == 200

    assert legacy_calls == ["decorator", "claims"], legacy_calls
    assert pilot_calls == ["dependency"], pilot_calls


@pytest.mark.parametrize("path, token_class", _ACCEPTED_TOKEN_CASES)
def test_an_accepted_token_writes_one_authn_audit_line_on_both_stacks(
    spike_clients, path, token_class
):
    """#251: one AUTHN audit line per request, driven through both real stacks.

    Legacy accepts the token twice per request (the decorator, then claim
    resolution -- the same two call sites as the last_used_at count above) and
    used to audit both, so the metrics audit log carried every acceptance twice
    with an identical timestamp. The audit line is now written once per
    request; the last_used_at ATTEMPT count deliberately stays two legacy / one
    pilot. Both stacks log through the same metricsLogger, so one capture
    handler observes either.
    """
    import logging

    from swagger_server.api_logger import metricsLogger

    connexion_client, pilot_client, _flask_app, _pilot_app = spike_clients
    token = _accepted_token(token_class)
    token_uuid = dict((t, u) for _c, t, u in fixture.SERVICE_TOKENS)[token]
    accepted = []

    class _Capture(logging.Handler):
        def emit(self, record):
            message = record.getMessage()
            if message.startswith("AUTHN") and " accepted: " in message:
                accepted.append(message)

    capture = _Capture(level=logging.INFO)
    metricsLogger.addHandler(capture)
    try:
        a_status, _h, _raw = _connexion_get_token(connexion_client, path, token)
        legacy_lines = list(accepted)
        del accepted[:]
        b_status, _h2, _raw2 = _pilot_get_token(pilot_client, path, token)
        pilot_lines = list(accepted)
    finally:
        metricsLogger.removeHandler(capture)

    assert a_status == b_status == 200
    for label, lines in (("legacy", legacy_lines), ("pilot", pilot_lines)):
        assert len(lines) == 1, (label, lines)
        assert lines[0].startswith(
            "AUTHN managed-token accepted: class={0} uuid={1} ".format(
                token_class, token_uuid
            )
        ), (label, lines)
        # the audit line records the path WITHOUT its query string
        assert lines[0].endswith(" path={0}".format(path.split("?")[0])), (
            label,
            lines,
        )


def test_metrics_wire_quirks_are_preserved(spike_clients):
    """Two shipped quirks the spec disagrees with. Both stacks must keep them.

    These are the changes a schema-first port makes by accident and a
    well-meaning reviewer makes on purpose, and neither shows up as anything
    but a byte diff:

    * ``project_is_pubic`` -- the typo is live (measured on alpha-6
      2026-09-05) while swagger.yaml declares ``project_is_public``. It is
      also PER-OPERATION: the events shape spells it correctly, so one shared
      schema field would silently fix two operations and break both.
    * ``roles`` -- the spec says array-of-string; the wire carries
      ``{description, name}`` objects.
    """
    connexion_client, pilot_client, _flask_app, _pilot_app = spike_clients
    facop = fixture.SUBS[fixture.FACILITY_UUID]

    for client, label in ((connexion_client, "connexion"), (pilot_client, "pilot")):
        get = _connexion_get if label == "connexion" else _pilot_get

        _s, _h, raw = get(client, "/core-api-metrics/projects", facop)
        assert b'"project_is_pubic"' in raw, (label, "typo lost in projects")
        assert b'"project_is_public"' not in raw, (label, "typo 'fixed' in projects")

        _s, _h, raw = get(
            client,
            "/core-api-metrics/projects-details/" + fixture.PROJECT_P1_UUID,
            facop,
        )
        assert b'"project_is_pubic"' in raw, (label, "typo lost in projects-details")

        # ...and the SAME field is correctly spelled in the events shape
        _s, _h, raw = get(
            client,
            "/core-api-metrics/events"
            "?event_type=all&start_date=2026-01-01%2000%3A00%3A00"
            "&end_date=2026-03-01%2000%3A00%3A00",
            facop,
        )
        assert b'"project_is_public"' in raw, (label, "events spelling changed")
        assert b'"project_is_pubic"' not in raw, (label, "typo leaked into events")

        _s, _h, raw = get(
            client,
            "/core-api-metrics/people-details/" + fixture.FACILITY_UUID,
            facop,
        )
        body = json.loads(raw)
        roles = body["results"][0]["roles"]
        assert roles and isinstance(roles[0], dict), (label, roles[:2])
        assert set(roles[0]) == {"description", "name"}, (label, roles[0])


def test_metrics_denies_the_unprivileged_with_its_own_401(spike_clients):
    """The two 401s are different bodies -- which is what makes A2's probe work.

    Anonymous gets "Login or Valid Token required"; authenticated-without-role
    gets "Permission Denied: must be fabric read-only service user or fabric
    facility operator". If a lost identity ever collapses the second onto the
    first, that is D8 tripwire (d) firing, and it is visible only because
    these two strings differ. Both stacks must agree on both.
    """
    connexion_client, pilot_client, _flask_app, _pilot_app = spike_clients
    path = "/core-api-metrics/people"
    for client, label in ((connexion_client, "connexion"), (pilot_client, "pilot")):
        get = _connexion_get if label == "connexion" else _pilot_get
        anon_status, _h, anon_raw = get(client, path, None)
        unpriv_status, _h2, unpriv_raw = get(
            client, path, fixture.SUBS[fixture.MEMBER_UUID]
        )
        assert anon_status == unpriv_status == 401, (label, anon_status, unpriv_status)
        assert anon_raw != unpriv_raw, (
            "%s: the anonymous and unprivileged 401 bodies are identical, so an "
            "identity lost in transit would be indistinguishable from an "
            "anonymous request" % label
        )
        assert b"Permission Denied" in unpriv_raw, (label, unpriv_raw[:200])
        assert b"Login or Valid Token required" in anon_raw, (label, anon_raw[:200])


def test_fabric_matrix_resolves_through_the_profile(spike_clients):
    """fabric_matrix must resolve via profiles_projects, not the project id.

    W8 (gate decision D7) corrected this on both stacks. The fixture still
    forces project.id != profile.id and still plants a decoy on the wrong
    id space, so a regression to the old lookup is caught rather than
    hidden by the two ids coinciding.
    """
    connexion_client, pilot_client, flask_app, _pilot_app = spike_clients
    from swagger_server.database.models.projects import FabricProjects

    with flask_app.app_context():
        project = FabricProjects.query.filter_by(uuid=fixture.PROJECT_P1_UUID).one()
        assert project.id != project.profile.id

    path = "/projects/" + fixture.PROJECT_P1_UUID
    a_status, _a_headers, a_raw = _connexion_get(connexion_client, path, None)
    b_status, _b_headers, b_raw = _pilot_get(pilot_client, path, None)
    assert a_status == b_status == 200
    assert a_raw == b_raw
    matrix = json.loads(a_raw)["results"][0]["fabric_matrix"]
    assert matrix["url"] == "https://example.org/correct-profile-matrix"
    assert matrix["url"] != "https://example.org/matrix"


def test_anonymous_is_denied_a_private_project(spike_clients):
    """W8: the anonymous tier must not disclose a private project.

    The A/B matrix asserts parity, which a shared regression would satisfy
    on both stacks at once. This asserts the status itself, on each stack.
    """
    connexion_client, pilot_client, _flask_app, _pilot_app = spike_clients
    path = "/projects/" + fixture.PROJECT_P2_UUID

    a_status, _a_headers, a_raw = _connexion_get(connexion_client, path, None)
    b_status, _b_headers, b_raw = _pilot_get(pilot_client, path, None)
    assert a_status == 403, a_raw[:400]
    assert b_status == 403, b_raw[:400]

    # the denial must not carry the row it is withholding
    for raw in (a_raw, b_raw):
        assert b"Pilot Project Two" not in raw
        assert fixture.PROJECT_P2_UUID.encode() not in raw


def test_anonymous_locked_flags_come_from_the_row(spike_clients):
    """W8: is_locked/review_required were ProjectsOne constructor defaults on
    the anonymous branch. P1 is seeded review_required=False, which the old
    behaviour reported as true."""
    connexion_client, pilot_client, _flask_app, _pilot_app = spike_clients
    path = "/projects/" + fixture.PROJECT_P1_UUID

    _a_status, _a_headers, a_raw = _connexion_get(connexion_client, path, None)
    _b_status, _b_headers, b_raw = _pilot_get(pilot_client, path, None)
    for raw in (a_raw, b_raw):
        one = json.loads(raw)["results"][0]
        assert one["is_locked"] is False
        assert one["review_required"] is False


def test_pilot_ignores_x_pilot_sub_header(spike_clients):
    """The retired dev-shim header must be inert against the real auth stack:
    a caller-supplied X-Pilot-Sub with no credential is served the anonymous
    tier (the D3 gate, asserted at runtime; the absence pin lives in
    test_fastapi_pilot.test_identity_shim_is_gone)."""
    connexion_client, pilot_client, _flask_app, _pilot_app = spike_clients
    path = "/projects/" + fixture.PROJECT_P1_UUID
    anon_status, _h, anon_raw = _pilot_get(pilot_client, path, None)
    resp = pilot_client.get(
        path, headers={"X-Pilot-Sub": fixture.SUBS[fixture.LEAD_UUID]}
    )
    assert resp.status_code == anon_status == 200
    assert resp.content == anon_raw, "an identity header must never resolve identity"


# ---------------------------------------------------------------------------
# Measurement harness: SQL statements per request + p50/p95 latency
# ---------------------------------------------------------------------------

MEASURE_CASES = [
    ("anonymous", "/projects/" + fixture.PROJECT_P1_UUID, None),
    (
        "member",
        "/projects/" + fixture.PROJECT_P1_UUID,
        fixture.SUBS[fixture.MEMBER_UUID],
    ),
    (
        "facility_operator",
        "/projects/" + fixture.PROJECT_P1_UUID,
        fixture.SUBS[fixture.FACILITY_UUID],
    ),
]

LATENCY_SAMPLES = 40


def _count_sql(engine, fn):
    from sqlalchemy import event

    statements = []

    def _hook(_conn, _cursor, statement, _params, _context, _executemany):
        statements.append(statement)

    event.listen(engine, "after_cursor_execute", _hook)
    try:
        fn()
    finally:
        event.remove(engine, "after_cursor_execute", _hook)
    return len(statements)


def _latency(fn, samples=LATENCY_SAMPLES):
    fn()  # warm-up (connection pools, statement caches)
    times = []
    for _ in range(samples):
        start = time.perf_counter()
        fn()
        times.append((time.perf_counter() - start) * 1000.0)
    quantiles = statistics.quantiles(times, n=100)
    return round(quantiles[49], 2), round(quantiles[94], 2)


@contextmanager
def _without_bulk_members(flask_app):
    """Temporarily shrink P1 from 22 listed members to its two core members."""
    from sqlalchemy import func, select

    from swagger_server.database.db import db
    from swagger_server.database.models.people import FabricPeople
    from swagger_server.database.models.projects import FabricProjects, projects_members

    with flask_app.app_context():
        project = FabricProjects.query.filter_by(uuid=fixture.PROJECT_P1_UUID).one()
        bulk_ids = [
            person.id
            for person in FabricPeople.query.filter(
                FabricPeople.uuid.like("d1000000-0000-4000-8000-%")
            ).all()
        ]
        assert len(bulk_ids) == fixture.BULK_MEMBER_COUNT
        large_count = db.session.scalar(
            select(func.count())
            .select_from(projects_members)
            .where(projects_members.c.projects_id == project.id)
        )
        small_count = large_count - len(bulk_ids)
        assert small_count == 2
        db.session.execute(
            projects_members.delete().where(
                projects_members.c.projects_id == project.id,
                projects_members.c.people_id.in_(bulk_ids),
            )
        )
        db.session.commit()
        project_id = project.id
    try:
        yield small_count, large_count
    finally:
        with flask_app.app_context():
            db.session.execute(
                projects_members.insert(),
                [
                    {"projects_id": project_id, "people_id": people_id}
                    for people_id in bulk_ids
                ],
            )
            db.session.commit()


def test_measurements(spike_clients, tmp_path):
    """The 14b gate numbers: per-tier SQL counts and latency for both stacks.

    Emits the full table for the 14c evidence package.

    The spike's original claim — explicit eager loading beats the legacy
    lazy/N+1 plan — was measured when Connexion's personnel loop issued one
    SELECT per listed person. **W9 discharged that N+1 on the legacy stack**
    (projects_utils.get_projects_personnel now batches the preference lookup
    into a single IN query), so the growth assertion below now pins O(1) on
    BOTH stacks rather than pinning the defect on one of them. The historical
    gate numbers are preserved in docs/step14-gate-evidence.md; this test
    asserts present behaviour, which is the only thing a live test can
    honestly assert.

    What survives is a constant-factor edge, not a scaling one: the pilot
    still issues marginally fewer statements for the privileged tiers. That
    is asserted as <= rather than <, because a one-statement margin is a
    fixture detail, not a property worth failing a suite over.
    """
    connexion_client, pilot_client, flask_app, pilot_app = spike_clients
    from swagger_server.database.db import db

    with flask_app.app_context():
        sync_engine = db.engine
    async_engine = pilot_app.state.engine.sync_engine

    report = {
        "dataset": fixture.DATASET,
        "latency_samples": LATENCY_SAMPLES,
        "tiers": {},
    }
    for name, path, sub in MEASURE_CASES:
        with _measurement_requests(connexion_client, pilot_client, path, sub) as (
            conn_fn,
            pilot_fn,
        ):
            conn_queries = _count_sql(sync_engine, conn_fn)
            pilot_queries = _count_sql(async_engine, pilot_fn)
            conn_p50, conn_p95 = _latency(conn_fn)
            pilot_p50, pilot_p95 = _latency(pilot_fn)
            report["tiers"][name] = {
                "connexion": {
                    "queries": conn_queries,
                    "p50_ms": conn_p50,
                    "p95_ms": conn_p95,
                },
                "pilot": {
                    "queries": pilot_queries,
                    "p50_ms": pilot_p50,
                    "p95_ms": pilot_p95,
                },
            }

    # Prove the asymptotic claim instead of inferring it from one fixture size:
    # remove the 20 bulk members, re-count, then restore the exact seed state.
    growth = {}
    with _without_bulk_members(flask_app) as (small_count, large_count):
        for name, path, sub in MEASURE_CASES[1:]:
            with _measurement_requests(connexion_client, pilot_client, path, sub) as (
                conn_fn,
                pilot_fn,
            ):
                growth[name] = {
                    "listed_members": {"small": small_count, "large": large_count},
                    "connexion": {
                        "small": _count_sql(sync_engine, conn_fn),
                        "large": report["tiers"][name]["connexion"]["queries"],
                    },
                    "pilot": {
                        "small": _count_sql(async_engine, pilot_fn),
                        "large": report["tiers"][name]["pilot"]["queries"],
                    },
                }
    for row in growth.values():
        for stack in ("connexion", "pilot"):
            row[stack]["delta"] = row[stack]["large"] - row[stack]["small"]
    report["query_growth"] = growth

    measure_dir = os.environ.get("FASTAPI_PILOT_MEASURE_DIR") or str(tmp_path)
    os.makedirs(measure_dir, exist_ok=True)
    out_path = os.path.join(
        measure_dir,
        "spike_measurements.json",
    )
    with open(out_path, "w") as fh:
        json.dump(report, fh, indent=2, sort_keys=True)
        fh.write("\n")

    lines = ["", "step-14b spike measurements (fixture dataset, in-process):"]
    for name, row in report["tiers"].items():
        lines.append(
            "  %-18s connexion: %2d queries, p50 %6.2fms, p95 %6.2fms | "
            "pilot: %2d queries, p50 %6.2fms, p95 %6.2fms"
            % (
                name,
                row["connexion"]["queries"],
                row["connexion"]["p50_ms"],
                row["connexion"]["p95_ms"],
                row["pilot"]["queries"],
                row["pilot"]["p50_ms"],
                row["pilot"]["p95_ms"],
            )
        )
    for name, row in report["query_growth"].items():
        lines.append(
            "  %-18s growth %2d->%2d members | connexion: %+d queries | "
            "pilot: %+d queries"
            % (
                name,
                row["listed_members"]["small"],
                row["listed_members"]["large"],
                row["connexion"]["delta"],
                row["pilot"]["delta"],
            )
        )
    print("\n".join(lines))

    for tier in ("member", "facility_operator"):
        assert (
            report["tiers"][tier]["pilot"]["queries"]
            <= report["tiers"][tier]["connexion"]["queries"]
        ), (
            "explicit eager loading should not need more statements than the "
            "legacy plan for the %s tier: %s" % (tier, report["tiers"][tier])
        )
        # Post-W9 both stacks are flat in listed-member count. Adding
        # fixture.BULK_MEMBER_COUNT members must add NO statements on either
        # side; a non-zero delta here means an N+1 has been reintroduced.
        assert report["query_growth"][tier]["connexion"]["delta"] == 0, (
            "legacy personnel loading regressed to O(members) for the %s tier: %s"
            % (tier, report["query_growth"][tier])
        )
        assert report["query_growth"][tier]["pilot"]["delta"] == 0


def test_identity_world_reaches_the_journey_handler(spike_clients):
    """17c-2: the fixture actually exercises journey-tracker (Connexion only).

    The 17a-2 lesson, applied before the port instead of after: a world the
    handler cannot see makes an A/B matrix green having compared nothing. So
    this pins, on the legacy oracle, that the exact-90-day window admits both
    inclusive edges and excludes both off-by-one people, that the 17c-1
    tiebreak orders the small tie (higher id first), and that a person with
    no roles still carries `fabric_roles: []` (delete_none drops None, not an
    empty list). The pilot half joins at 17c-4.
    """
    import json

    connexion_client, _, _, _ = spike_clients
    resp = connexion_client.get(
        "/journey-tracker/people",
        query_string={
            "start_date": fixture.JT_WINDOW_START.isoformat(),
            "end_date": fixture.JT_WINDOW_END.isoformat(),
        },
        headers={"Authorization": "Bearer " + fixture.READONLY_TOKEN},
    )
    assert resp.status_code == 200, resp.get_data()[:200]
    rows = json.loads(resp.get_data())["results"]
    journey = [r["fabric_uuid"] for r in rows if r["fabric_uuid"].startswith("d2")]
    assert journey == [
        fixture.JT_NO_ROLES_UUID,
        fixture.JT_TIE_B_UUID,
        fixture.JT_TIE_A_UUID,
        fixture.JT_EDGE_START_UUID,
    ], journey
    no_roles = next(r for r in rows if r["fabric_uuid"] == fixture.JT_NO_ROLES_UUID)
    assert no_roles["fabric_roles"] == [], no_roles
    fixed = [r for r in rows if not r["fabric_uuid"].startswith("d2")]
    assert fixed and all(
        r["fabric_last_seen"] == str(fixture.FIXED_STAMP) for r in fixed
    ), "only the FIXED_STAMP mass and the four in-window journey people belong here"

    scoped = {
        fixture.JT_READONLY_SCOPED_IN_TOKEN: 200,
        fixture.JT_READONLY_SCOPED_OUT_TOKEN: 401,
    }
    for token, want in scoped.items():
        got = connexion_client.get(
            "/journey-tracker/people",
            query_string={"start_date": fixture.JT_WINDOW_START.isoformat(),
                          "end_date": fixture.JT_WINDOW_END.isoformat()},
            headers={"Authorization": "Bearer " + token},
        )
        assert got.status_code == want, (token[:21], got.status_code)
    out = connexion_client.get(
        "/journey-tracker/people",
        headers={"Authorization": "Bearer " + fixture.JT_READONLY_SCOPED_OUT_TOKEN},
    )
    assert b"Login or Valid Token required" in out.get_data(), (
        "a scoped-out managed token must get the ANONYMOUS 401, not the denial"
    )


# --- 17c-3: journey-tracker port, byte-for-byte against the oracle -----------

_JT_PATH = "/journey-tracker/people"


def _jt_path(**query):
    from urllib.parse import urlencode

    return _JT_PATH + ("?" + urlencode(query) if query else "")


_JT_WINDOW = {
    "start_date": fixture.JT_WINDOW_START.isoformat(),
    "end_date": fixture.JT_WINDOW_END.isoformat(),
}

# parity-cases §3, driven by an authorized caller so each shape reaches the
# parser. `now`-relative shapes are safe to A/B: both stacks default the
# missing end to their own `now`, microseconds apart, over rows stamped
# months earlier.
_JT_DATE_SHAPES = [
    ("none", {}),
    ("window_exact_90d", _JT_WINDOW),
    ("iso_offset", {"start_date": "2025-12-31T00:00:00+00:00",
                    "end_date": "2026-01-01T00:00:00+00:00"}),
    ("naive_space", {"start_date": "2025-12-31 00:00:00",
                     "end_date": "2026-01-01 00:00:00"}),
    ("python_offset", {"start_date": "2025-12-31 00:00:00+0000",
                       "end_date": "2026-01-01 00:00:00+0000"}),
    ("edges_equal", {"start_date": fixture.FIXED_STAMP.isoformat(),
                     "end_date": fixture.FIXED_STAMP.isoformat()}),
    ("over_90d_by_1s", {
        "start_date": (fixture.JT_WINDOW_START
                       - timedelta(seconds=1)).isoformat(),
        "end_date": fixture.JT_WINDOW_END.isoformat()}),
    ("start_only_long_ago", {"start_date": "2025-12-01 00:00:00+00:00"}),
    ("start_after_end", {"start_date": "2026-01-01 00:00:00+00:00",
                         "end_date": "2025-12-01 00:00:00+00:00"}),
    ("naive_t", {"start_date": "2025-12-31T00:00:00"}),
    ("z_suffix", {"start_date": "2025-12-31T00:00:00Z"}),
    ("date_only", {"start_date": "2025-12-31"}),
    ("negative_offset", {"start_date": "2025-12-31 19:00:00-05:00"}),
    ("empty_strings", {"start_date": "", "end_date": ""}),
    ("garbage", {"start_date": "not-a-date"}),
    ("month_13", {"start_date": "2025-13-01 00:00:00+00:00"}),
    # OverflowError is not a ValueError: a 500 on both stacks, not a 400
    ("year_9999", {"start_date": "9999-12-31 00:00:00+00:00",
                   "end_date": "9999-12-31 00:00:00+00:00"}),
]

# (name, cookie sub or None, bearer token or None). The full identity x
# token-class matrix -- scoped, revoked, unknown, CM tokens, last_used_at,
# AUTHN lines -- is 17c-4's; this is the port's own proof.
_JT_IDENTITIES = [
    ("anon", None, None),
    ("readonly", None, fixture.READONLY_TOKEN),
    ("services", None, fixture.SERVICES_TOKEN),
    ("facop", fixture.SUBS[fixture.FACILITY_UUID], None),
    ("facview", fixture.SUBS[fixture.FACILITY_VIEWER_UUID], None),
    ("unpriv", fixture.SUBS[fixture.MEMBER_UUID], None),
]


def _jt_ab(connexion_client, pilot_client, path, sub, token):
    if token is not None:
        a = _connexion_get_token(connexion_client, path, token)
        b = _pilot_get_token(pilot_client, path, token)
    else:
        a = _connexion_get(connexion_client, path, sub)
        b = _pilot_get(pilot_client, path, sub)
    return a, b


def _jt_diff(name, a, b):
    if a[0] != b[0]:
        return (name, "status", a[0], b[0])
    if golden.contract_headers(a[1]) != golden.contract_headers(b[1]):
        return (name, "headers", golden.contract_headers(a[1]),
                golden.contract_headers(b[1]))
    if a[2] != b[2]:
        return (name, "body", a[2].decode()[:300], b[2].decode()[:300])
    return None


def test_journey_tracker_matrix_ab(spike_clients):
    """Identity x date shape, both stacks, status + header contract + raw bytes.

    Every date shape is driven by every identity: for the denied identities
    that pins the guard-before-parse order (§2) -- a malformed date must
    still get the 401, never the 400.
    """
    connexion_client, pilot_client, _flask_app, _pilot_app = spike_clients
    failures = []
    seen = {}
    for who, sub, token in _JT_IDENTITIES:
        for shape, query in _JT_DATE_SHAPES:
            name = "jt_%s_%s" % (who, shape)
            a, b = _jt_ab(connexion_client, pilot_client, _jt_path(**query), sub, token)
            seen[name] = a[0]
            diff = _jt_diff(name, a, b)
            if diff:
                failures.append(diff)
    assert not failures, "journey-tracker A/B divergence: %s" % (failures,)

    # Non-vacuity: the matrix reached the bodies, the guard, the parser, and
    # the 500 -- so a change that 401s everything cannot pass by making both
    # stacks equally wrong.
    for who in ("readonly", "facop"):
        assert seen["jt_%s_window_exact_90d" % who] == 200, seen
        assert seen["jt_%s_over_90d_by_1s" % who] == 400, seen
        assert seen["jt_%s_garbage" % who] == 400, seen
        assert seen["jt_%s_year_9999" % who] == 500, seen
    for who in ("anon", "services", "facview", "unpriv"):
        assert seen["jt_%s_window_exact_90d" % who] == 401, seen
        assert seen["jt_%s_garbage" % who] == 401, seen


def test_journey_tracker_denials_are_distinct_ab(spike_clients):
    """Denied-authenticated 401 (D) differs from the anonymous 401 (A) by
    bytes, on both stacks -- tripwire (d) depends on telling them apart."""
    connexion_client, pilot_client, _flask_app, _pilot_app = spike_clients
    path = _jt_path(**_JT_WINDOW)
    anon_a, anon_b = _jt_ab(connexion_client, pilot_client, path, None, None)
    svc_a, svc_b = _jt_ab(
        connexion_client, pilot_client, path, None, fixture.SERVICES_TOKEN
    )
    assert anon_a[2] == anon_b[2] and svc_a[2] == svc_b[2]
    assert b"Login or Valid Token required" in anon_a[2]
    assert b"Permission Denied" in svc_a[2]
    assert anon_a[2] != svc_a[2]


def test_journey_tracker_roles_follow_database_collation_ab(spike_clients):
    """Role names sort in SQL, under the database's collation -- not Python's.

    Production carries `Jupyterhub` beside lower-case COU names. Code-point
    order puts the capital first; en_US.utf8 does not. A port that loaded
    roles by id and re-sorted in Python would match legacy on an all-lower-
    case fixture and diverge on real people. Adds three roles to one journey
    person for the duration of the test.
    """
    from sqlalchemy import text

    from swagger_server.database.db import db
    from swagger_server.database.models.people import FabricPeople, FabricRoles

    connexion_client, pilot_client, flask_app, _pilot_app = spike_clients
    names = ["Jupyterhub", "approval-committee", "Zeta-role"]
    with flask_app.app_context():
        collation_order = [
            row[0]
            for row in db.session.execute(
                text(
                    "SELECT n FROM unnest(CAST(:names AS text[])) AS n ORDER BY n"
                ),
                {"names": names + ["fabric-active-users"]},
            )
        ]
        person = FabricPeople.query.filter_by(uuid=fixture.JT_TIE_A_UUID).one()
        added = []
        for idx, name in enumerate(names):
            role = FabricRoles()
            role.affiliation = "member"
            role.co_cou_id = 700 + idx
            role.co_person_id = 9700 + idx
            role.co_person_role_id = 9800 + idx
            role.name = name
            role.description = name
            role.people_id = person.id
            role.status = "Active"
            db.session.add(role)
            added.append(role)
        db.session.commit()
        added_ids = [r.id for r in added]
    try:
        a, b = _jt_ab(
            connexion_client, pilot_client, _jt_path(**_JT_WINDOW), None,
            fixture.READONLY_TOKEN,
        )
        diff = _jt_diff("jt_roles_collation", a, b)
        assert diff is None, diff
        row = next(
            r for r in json.loads(a[2])["results"]
            if r["fabric_uuid"] == fixture.JT_TIE_A_UUID
        )
        assert row["fabric_roles"] == collation_order, row["fabric_roles"]
    finally:
        with flask_app.app_context():
            FabricRoles.query.filter(FabricRoles.id.in_(added_ids)).delete(
                synchronize_session=False
            )
            db.session.commit()
    if collation_order == sorted(collation_order):
        pytest.skip(
            "database collation sorts like code points here (C/POSIX?): parity "
            "held, but this run could not tell SQL order from Python order"
        )


def test_journey_tracker_statement_count_is_flat(spike_clients):
    """The port's loader plan does not grow with the rows it returns.

    Legacy is 1 + 2N (a role query and an organization lookup per person).
    The port is three statements whatever N is: a 4-person window and the
    32-person window must cost the pilot the same number of statements, and
    exactly two more than an empty window (people only -- the role and org
    lookups are skipped). The identity path costs the same on every request,
    so the differences cancel it out and pin the loader alone.
    """
    connexion_client, pilot_client, flask_app, pilot_app = spike_clients
    from swagger_server.database.db import db

    sub = fixture.SUBS[fixture.FACILITY_UUID]
    narrow = _jt_path(
        start_date=fixture.JT_WINDOW_START.isoformat(),
        end_date=(fixture.JT_WINDOW_END - timedelta(seconds=1)).isoformat(),
    )
    wide = _jt_path(**_JT_WINDOW)
    # start after end: legacy returns 0 rows rather than a 400 (§3)
    empty = _jt_path(
        start_date=fixture.JT_WINDOW_END.isoformat(),
        end_date=fixture.JT_WINDOW_START.isoformat(),
    )
    pilot_engine = pilot_app.state.engine.sync_engine
    with flask_app.app_context():
        legacy_engine = db.engine
    counts = {}
    sizes = {}
    for label, path in (("empty", empty), ("narrow", narrow), ("wide", wide)):
        _pilot_get(pilot_client, path, sub)  # warm the identity path
        counts[("pilot", label)] = _count_sql(
            pilot_engine, lambda p=path: _pilot_get(pilot_client, p, sub)
        )
        counts[("connexion", label)] = _count_sql(
            legacy_engine, lambda p=path: _connexion_get(connexion_client, p, sub)
        )
        sizes[label] = json.loads(_pilot_get(pilot_client, path, sub)[2])["size"]
    assert sizes == {"empty": 0, "narrow": 4, "wide": fixture.JT_WIDE_WINDOW_ROWS}, sizes
    assert counts[("pilot", "narrow")] == counts[("pilot", "wide")], counts
    assert counts[("pilot", "wide")] - counts[("pilot", "empty")] == 2, counts
    # and the oracle really is the N+1 this replaces
    assert counts[("connexion", "wide")] > counts[("connexion", "narrow")], counts


# --- 17d-2: the people-reads (domain 3) world --------------------------------
# The 17a-2 lesson applied before the port, as 17c-2 did: a world the handler
# cannot see makes an A/B matrix green having compared nothing. These pin, on
# the Connexion oracle only, that the fixture reaches every people-read shape
# it was built for. The pilot half joins at 17d-4.

_D3_LISTS = [
    "/people/preferences",
    "/people/profile/otheridentity-types",
    "/people/profile/preferences",
    "/people/profile/personalpage-types",
]


def _d3_body(status_headers_raw):
    status, _headers, raw = status_headers_raw
    return status, json.loads(raw)


def _d3_without_nulls(value):
    """The semantic body, whatever CORE_API_JSON_RESPONSE_INDENT is.

    Legacy cors_200 runs delete_none only at indent 0; at indent 2 (env.template
    and every tier) the other view carries every unassigned PeopleOne field as
    an explicit null. These reach tests assert what a projection gate EXPOSES,
    so a null and an absent key are the same answer here; byte parity at both
    indents is the A/B matrices' job, not this helper's.
    """
    if isinstance(value, dict):
        return {k: _d3_without_nulls(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_d3_without_nulls(v) for v in value if v is not None]
    return value


def _d3_person(connexion_client, uuid, sub, **query):
    from urllib.parse import urlencode

    path = "/people/" + uuid + ("?" + urlencode(query) if query else "")
    status, body = _d3_body(_connexion_get(connexion_client, path, sub))
    return status, (_d3_without_nulls(body["results"][0]) if status == 200 else body)


def test_people_world_reaches_people_uuid_get(spike_clients):
    """Full view, other view, every projection gate, and the three pins the
    17d-1 ordering change made client-visible (email dedupe in id order,
    id-ordered subs/affiliations/pages, the private-project role drop)."""
    connexion_client, _, _, _ = spike_clients
    rich, member = fixture.D3_SUBS[fixture.D3_RICH_UUID], fixture.SUBS[fixture.MEMBER_UUID]
    facop, viewer = fixture.SUBS[fixture.FACILITY_UUID], fixture.SUBS[fixture.FACILITY_VIEWER_UUID]

    status, me = _d3_person(connexion_client, fixture.D3_RICH_UUID, rich, as_self="true")
    assert status == 200, me
    assert me["email_addresses"] == [
        "rich@example.org", "zed.rich@example.org", "alpha.rich@example.org"
    ], me["email_addresses"]
    assert me["user_sub_identities"] == [rich, fixture.D3_RICH_SUB_2, fixture.D3_RICH_SUB_3]
    assert me["user_org_affiliations"] == ["faculty", "staff", "member"]
    role_names = [r["name"] for r in me["roles"]]
    assert fixture.PROJECT_P1_UUID + "-pm" in role_names, role_names
    assert fixture.PROJECT_P2_UUID + "-pm" in role_names, role_names
    assert [(k["fabric_key_type"], k["comment"]) for k in me["sshkeys"]] == [
        ("sliver", "0001-sliver-active"),
        ("bastion", "0001-bastion-active"),
    ], me["sshkeys"]
    for field in ("bastion_login", "gecos", "eppn", "fabric_id"):
        assert me.get(field), (field, me.get(field))
    assert [p["type"] for p in me["profile"]["personal_pages"]] == ["github", "other"]
    assert len(me["profile"]["other_identities"]) == 2, me["profile"]

    # facility viewer: full view without as_self (facop/viewer never need it)
    status, seen_by_viewer = _d3_person(connexion_client, fixture.D3_RICH_UUID, viewer)
    assert status == 200 and seen_by_viewer["email_addresses"] == me["email_addresses"]
    assert seen_by_viewer["user_sub_identities"] == me["user_sub_identities"]

    # unprivileged other view: the private P2 role is dropped, P1 kept; only
    # the active sliver key; email present because show_email is true
    status, other = _d3_person(connexion_client, fixture.D3_RICH_UUID, member)
    assert status == 200, other
    other_roles = [r["name"] for r in other["roles"]]
    assert fixture.PROJECT_P1_UUID + "-pm" in other_roles, other_roles
    assert fixture.PROJECT_P2_UUID + "-pm" not in other_roles, other_roles
    assert [k["comment"] for k in other["sshkeys"]] == ["0001-sliver-active"], other["sshkeys"]
    assert other["email"] == "rich@example.org"
    assert other["project_lead_approved"] is False
    assert "user_sub_identities" not in other and "email_addresses" not in other

    # every preference off: the gated fields are absent (indent 0) or null
    status, hidden = _d3_person(connexion_client, fixture.D3_HIDDEN_UUID, member)
    assert status == 200, hidden
    for field in ("email", "eppn", "profile", "roles", "sshkeys"):
        assert field not in hidden, (field, hidden)
    assert hidden["user_org_affiliations"] == []

    # profile prefs split
    status, partial = _d3_person(connexion_client, fixture.D3_PARTIAL_UUID, member)
    assert status == 200, partial
    profile = partial["profile"]
    assert {"bio", "cv", "job"} <= set(profile), profile
    for field in ("other_identities", "personal_pages", "pronouns", "website"):
        assert field not in profile, (field, profile)

    # an inactive TARGET is served (only the caller's active flag is checked)
    status, inactive = _d3_person(connexion_client, fixture.D3_INACTIVE_TARGET_UUID, facop)
    assert status == 200 and inactive["active"] is False, inactive
    # ... with its keys: the facop full view lists the active sliver+bastion
    # pair, and the seeder put four keys (two deactivated) on this person
    assert sorted(k["fabric_key_type"] for k in inactive["sshkeys"]) == ["bastion", "sliver"], inactive["sshkeys"]
    assert {k["comment"][-11:] for k in inactive["sshkeys"]} == {"iver-active", "tion-active"}, inactive["sshkeys"]

    status, missing = _d3_person(connexion_client, fixture.D3_UNKNOWN_UUID, member)
    assert status == 404 and "No match for Person with uuid" in missing["errors"][0]["details"]


def _d3_people_get(connexion_client, sub, query):
    status, body = _d3_body(_connexion_get(connexion_client, "/people?" + query, sub))
    return status, body


def test_people_world_reaches_people_get(spike_clients):
    """The tie (17d-1 tiebreak), the unescaped ilike, the inactive filter,
    the one deliberate NOPREF 500 and the show_email backfill that confines
    it: before 17d-2 every unprivileged page past row 20 was a 500."""
    from urllib.parse import quote

    connexion_client, _, flask_app, _ = spike_clients
    facop, member = fixture.SUBS[fixture.FACILITY_UUID], fixture.SUBS[fixture.MEMBER_UUID]

    def uuids(body):
        return [r["uuid"] for r in body["results"]]

    status, tie = _d3_people_get(
        connexion_client, facop, "search=" + quote("Probe Tie Name") + "&exact_match=true"
    )
    assert status == 200 and uuids(tie) == [fixture.D3_TIE_A_UUID, fixture.D3_TIE_B_UUID], tie

    status, wild = _d3_people_get(connexion_client, facop, "search=100%25")
    assert status == 200, wild
    assert set(uuids(wild)) == {fixture.D3_PCT_UUID, fixture.D3_PCT_DECOY_UUID}, uuids(wild)

    # exact_match is whole-column equality (lower-cased), so the decoy's
    # "100x ydone" cannot match and the wildcards are literal
    status, exact = _d3_people_get(
        connexion_client, facop, "search=" + quote("Probe 100% _done") + "&exact_match=true"
    )
    assert status == 200 and uuids(exact) == [fixture.D3_PCT_UUID], exact

    status, probe = _d3_people_get(connexion_client, facop, "search=Probe&limit=50")
    assert status == 200 and fixture.D3_INACTIVE_TARGET_UUID not in uuids(probe), probe
    assert fixture.D3_NOPREF_UUID in uuids(probe), "facop never reads show_email"

    status, body = _d3_people_get(connexion_client, member, "search=Nopref")
    assert status == 500, body
    assert body["errors"][0]["details"] == "An internal server error occurred.", body
    status, body = _d3_people_get(connexion_client, facop, "search=Nopref")
    assert status == 200 and uuids(body) == [fixture.D3_NOPREF_UUID], body

    status, body = _d3_people_get(connexion_client, member, "limit=200")
    assert status == 500, "the full page reaches NOPREF"
    status, body = _d3_people_get(connexion_client, member, "limit=20")
    assert status == 200 and len(body["results"]) == 20, body
    # the backfill: rows 21-30 (journey + Pilot people) serve; a page that
    # ran on to NOPREF at row ~37 would not
    status, body = _d3_people_get(connexion_client, member, "offset=20&limit=10")
    assert status == 200, body
    assert any(u.startswith("d2") for u in uuids(body)), "journey people are on this page"

    from swagger_server.database.models.people import FabricPeople

    with flask_app.app_context():
        for uuid in fixture.D3_SHOW_EMAIL_BACKFILL_UUIDS:
            person = FabricPeople.query.filter_by(uuid=uuid).one()
            assert [p.key for p in person.preferences].count("show_email") == 1, uuid
        nopref = FabricPeople.query.filter_by(uuid=fixture.D3_NOPREF_UUID).one()
        assert nopref.preferences == [], "NOPREF is the single deliberate trigger"


def test_people_world_reaches_services_auth_and_lists(spike_clients):
    """services-auth resolves ANY of a person's subs (RICH has three) and the
    four option lists are cookie-only: their anonymous 401 is 'Login
    required', not the lists' sibling 'Login or Valid Token required'."""
    connexion_client, _, _, _ = spike_clients
    member = fixture.SUBS[fixture.MEMBER_UUID]
    rich = fixture.D3_SUBS[fixture.D3_RICH_UUID]

    path = "/people/services-auth?sub=" + fixture.D3_RICH_SUB_2
    status, body = _d3_body(_connexion_get_token(connexion_client, path, fixture.SERVICES_TOKEN))
    assert status == 200 and body["results"][0]["uuid"] == fixture.D3_RICH_UUID, body

    path = "/people/services-auth?sub=" + fixture.D3_UNKNOWN_SUB
    status, body = _d3_body(_connexion_get_token(connexion_client, path, fixture.SERVICES_TOKEN))
    assert status == 404 and "No match for Person with sub" in body["errors"][0]["details"]

    status, body = _d3_body(
        _connexion_get(connexion_client, "/people/services-auth?sub=" + rich, member)
    )
    assert status == 403, body

    for path in _D3_LISTS:
        status, body = _d3_body(_connexion_get(connexion_client, path, member))
        assert status == 200 and body["size"] > 0, (path, body)
        status, body = _d3_body(_connexion_get(connexion_client, path, None))
        assert status == 401, (path, body)
        details = body["errors"][0]["details"]
        assert details.startswith("Login required"), (path, details)
        assert "Valid Token" not in details, (path, details)


def test_noprofile_people_are_scoped(spike_clients):
    """Why the two profile-less people are NOT in the seeded world: while they
    exist, core_api_metrics_people_get is a 500 on both stacks (domain 1,
    already cut over). Inside the block the people_uuid_get 500 arms are
    reachable; after it the world is exactly as seed_people_world left it."""
    from swagger_server.database.db import db
    from swagger_server.database.models.people import FabricPeople

    connexion_client, _, flask_app, _ = spike_clients
    facop, member = fixture.SUBS[fixture.FACILITY_UUID], fixture.SUBS[fixture.MEMBER_UUID]
    metrics = "/core-api-metrics/people"
    both = [fixture.D3_NOPROFILE_UUID, fixture.D3_NOPROFILE_HIDDEN_UUID]

    assert _connexion_get(connexion_client, metrics, facop)[0] == 200
    inside = {}
    with fixture.noprofile_people(db, flask_app) as ids:
        inside["ids"] = ids
        inside["metrics"] = _connexion_get(connexion_client, metrics, facop)[0]
        inside["self"] = _d3_person(
            connexion_client, fixture.D3_NOPROFILE_UUID,
            fixture.D3_SUBS[fixture.D3_NOPROFILE_UUID], as_self="true",
        )[0]
        inside["other"] = _d3_person(connexion_client, fixture.D3_NOPROFILE_UUID, member)[0]
        inside["hidden"] = _d3_person(connexion_client, fixture.D3_NOPROFILE_HIDDEN_UUID, member)[0]
    # post-block assertions first: a mid-block failure must not poison the
    # module's other metrics assertions, and the finally must have deleted
    assert _connexion_get(connexion_client, metrics, facop)[0] == 200
    with flask_app.app_context():
        assert FabricPeople.query.filter(FabricPeople.uuid.in_(both)).count() == 0
    assert set(inside["ids"]) == set(both), inside
    assert inside["metrics"] == 500, inside
    assert inside["self"] == 500, inside
    assert inside["other"] == 500, "show_profile true dereferences the missing profile"
    assert inside["hidden"] == 200, "show_profile false never touches profile"


# --- 17d-3: people-reads port, byte-for-byte against the oracle --------------
# The port's own proof (17c-3 precedent): cookies and the fixture's managed
# tokens over the request shapes of docs/step17-17d-parity-cases.md §2-§6.
# The full identity x token-class matrix (CM tokens, static env tokens,
# last_used_at, AUTHN lines) is 17d-4's.

_D3_U = "/people/"
_D3_RICH_SUB = fixture.D3_SUBS[fixture.D3_RICH_UUID]

# (name, cookie sub or None, bearer token or None)
_D3_IDENTITIES = [
    ("anon", None, None),
    ("facop", fixture.SUBS[fixture.FACILITY_UUID], None),
    ("facview", fixture.SUBS[fixture.FACILITY_VIEWER_UUID], None),
    ("unpriv", fixture.SUBS[fixture.MEMBER_UUID], None),
    ("rich", _D3_RICH_SUB, None),
    ("rich2", fixture.D3_RICH_SUB_2, None),
    ("inactive", fixture.SUBS[fixture.INACTIVE_UUID], None),
    ("unknown", fixture.UNKNOWN_SUB, None),
    ("readonly", None, fixture.READONLY_TOKEN),
    ("services", None, fixture.SERVICES_TOKEN),
    ("scoped_out", None, fixture.JT_READONLY_SCOPED_OUT_TOKEN),
]

# (shape, path) -- parity-cases §3-§6, driven by every identity
_D3_SHAPES = [
    ("list_default", "/people"),
    ("list_limit_1", "/people?limit=1"),
    ("list_limit_21", "/people?limit=21"),
    ("list_limit_200", "/people?limit=200"),
    ("list_limit_201", "/people?limit=201"),
    ("list_limit_0", "/people?limit=0"),
    ("list_offset_neg", "/people?offset=-1"),
    ("list_offset_3", "/people?offset=3&limit=5"),
    ("list_offset_7", "/people?offset=7&limit=5"),
    ("list_offset_9999", "/people?offset=9999&limit=5"),
    ("list_search_short", "/people?search=ab"),
    ("list_search_probe_200", "/people?search=Probe&limit=200"),
    ("list_search_rich_1", "/people?search=Probe%20Rich&limit=1"),
    ("list_exact_lower", "/people?search=probe%20rich%20person&exact_match=true&limit=1"),
    ("list_exact_maybe", "/people?search=Probe%20Rich&exact_match=maybe"),
    ("list_exact_person", "/people?search=person&exact_match=true"),
    ("list_wild_pct_us", "/people?search=100%25+_d"),
    ("list_wild_pct", "/people?search=100%25"),
    ("list_wild_us", "/people?search=_done"),
    ("list_exact_pct", "/people?search=Probe%20100%25%20_done&exact_match=true"),
    ("list_tie", "/people?search=Probe%20Tie&exact_match=false"),
    ("list_exact_email", "/people?search=rich@example.org&exact_match=true"),
    ("list_search_pct_only", "/people?search=%25"),
    ("uuid_rich", _D3_U + fixture.D3_RICH_UUID),
    ("uuid_rich_self", _D3_U + fixture.D3_RICH_UUID + "?as_self=true"),
    ("uuid_rich_self_false", _D3_U + fixture.D3_RICH_UUID + "?as_self=false"),
    ("uuid_rich_self_garbage", _D3_U + fixture.D3_RICH_UUID + "?as_self=garbage"),
    ("uuid_hidden", _D3_U + fixture.D3_HIDDEN_UUID),
    ("uuid_partial", _D3_U + fixture.D3_PARTIAL_UUID),
    ("uuid_nopref", _D3_U + fixture.D3_NOPREF_UUID),
    ("uuid_inactive_target", _D3_U + fixture.D3_INACTIVE_TARGET_UUID),
    ("uuid_lead", _D3_U + fixture.LEAD_UUID),
    ("uuid_unknown", _D3_U + fixture.D3_UNKNOWN_UUID),
    ("uuid_rich_upper", _D3_U + fixture.D3_RICH_UUID.upper()),
    ("uuid_facop_self", _D3_U + fixture.FACILITY_UUID + "?as_self=true"),
    ("uuid_member_self", _D3_U + fixture.MEMBER_UUID + "?as_self=true"),
    ("opt_prefs", "/people/preferences"),
    ("opt_prefs_search", "/people/preferences?search=SHOW_EM"),
    ("opt_prefs_short", "/people/preferences?search=ab"),
    ("opt_prefs_pct", "/people/preferences?search=%25"),
    ("opt_oi_types", "/people/profile/otheridentity-types?search=OTH"),
    ("opt_pp_types", "/people/profile/personalpage-types?search=git"),
    ("opt_profile_prefs", "/people/profile/preferences?search=zzz"),
    ("sa_missing", "/people/services-auth"),
    ("sa_short", "/people/services-auth?sub=ab"),
    ("sa_rich", "/people/services-auth?sub=" + _D3_RICH_SUB),
    ("sa_rich2", "/people/services-auth?sub=" + fixture.D3_RICH_SUB_2),
    ("sa_member", "/people/services-auth?sub=" + fixture.SUBS[fixture.MEMBER_UUID]),
    ("sa_inactive", "/people/services-auth?sub=" + fixture.SUBS[fixture.INACTIVE_UUID]),
    ("sa_unknown", "/people/services-auth?sub=" + fixture.D3_UNKNOWN_SUB),
    ("sa_facop", "/people/services-auth?sub=" + fixture.SUBS[fixture.FACILITY_UUID]),
]

# Non-vacuity: the Connexion status each (identity, shape) must produce, so a
# port that 401s everything cannot pass by making both stacks equally wrong.
_D3_EXPECTED = {
    ("facop", "list_limit_200"): 200,
    ("facview", "list_limit_200"): 200,
    ("unpriv", "list_limit_200"): 500,  # NOPREF at row 37 (parity-cases §4.1)
    ("unpriv", "list_limit_21"): 200,  # the 17d-2 show_email backfill
    ("unpriv", "list_search_probe_200"): 500,
    ("facop", "list_search_probe_200"): 200,
    ("unpriv", "list_offset_3"): 200,
    ("unpriv", "list_offset_9999"): 200,
    ("unpriv", "list_wild_pct_us"): 200,
    ("anon", "list_search_short"): 400,  # validation before auth (§2)
    ("anon", "sa_missing"): 400,
    ("anon", "list_default"): 401,
    ("anon", "uuid_rich"): 401,
    ("scoped_out", "list_default"): 401,
    ("readonly", "list_default"): 403,
    ("services", "list_default"): 403,
    ("readonly", "uuid_rich"): 403,
    ("inactive", "list_default"): 403,
    ("inactive", "uuid_rich"): 403,
    ("unknown", "list_default"): 403,
    ("unknown", "uuid_rich"): 403,
    ("unpriv", "uuid_rich"): 200,
    ("unpriv", "uuid_rich_self"): 200,
    ("rich", "uuid_rich"): 200,
    ("rich", "uuid_rich_self"): 200,
    ("rich2", "uuid_rich_self"): 200,  # any of the person's subs IS the person
    ("facop", "uuid_rich"): 200,
    ("facview", "uuid_rich"): 200,
    ("unpriv", "uuid_hidden"): 200,
    ("unpriv", "uuid_inactive_target"): 200,
    ("unpriv", "uuid_unknown"): 404,
    ("unpriv", "uuid_rich_upper"): 404,
    ("unpriv", "uuid_rich_self_garbage"): 400,
    ("anon", "uuid_rich_self_garbage"): 400,
    ("unpriv", "opt_prefs"): 200,
    ("inactive", "opt_prefs"): 200,  # the lists never resolve a person
    ("unknown", "opt_prefs"): 200,
    ("readonly", "opt_prefs"): 401,
    ("services", "opt_prefs"): 401,
    ("anon", "opt_prefs"): 401,
    ("anon", "opt_prefs_short"): 400,
    ("unpriv", "opt_prefs_pct"): 400,
    ("services", "sa_rich"): 200,
    ("services", "sa_rich2"): 200,
    ("services", "sa_inactive"): 200,  # the TARGET is not gated on active
    ("services", "sa_unknown"): 404,
    ("rich", "sa_rich"): 200,
    ("rich", "sa_rich2"): 200,  # own second sub
    ("rich2", "sa_rich"): 200,
    ("facop", "sa_rich"): 403,  # no operator arm
    ("facview", "sa_rich"): 403,
    ("facop", "sa_facop"): 200,
    ("unpriv", "sa_rich"): 403,
    ("inactive", "sa_inactive"): 403,  # inactive callers have no subs
    ("readonly", "sa_rich"): 403,
    ("anon", "sa_rich"): 401,
}


def _d3_ab(connexion_client, pilot_client, path, sub, token):
    if token is not None:
        a = _connexion_get_token(connexion_client, path, token)
        b = _pilot_get_token(pilot_client, path, token)
    else:
        a = _connexion_get(connexion_client, path, sub)
        b = _pilot_get(pilot_client, path, sub)
    return a, b


def _d3_ab_cells(connexion_client, pilot_client, identities, shapes):
    """(failures, {(who, shape): connexion (status, raw)}) over the product."""
    failures = []
    seen = {}
    for who, sub, token in identities:
        for shape, path in shapes:
            a, b = _d3_ab(connexion_client, pilot_client, path, sub, token)
            seen[(who, shape)] = (a[0], a[2])
            diff = _jt_diff("%s/%s" % (who, shape), a, b)
            if diff:
                failures.append(diff)
    return failures, seen


def _d3_results(raw):
    return json.loads(raw)["results"]


def test_people_matrix_ab(spike_clients):
    """Identity x shape, both stacks, status + header contract + raw bytes.

    Every shape is driven by every identity, so the matrix pins: the
    framework 400 reaching an anonymous caller (the domain's inversion of
    17c §2), the three 403 bodies, the two 401 bodies, the NOPREF 500 for
    unprivileged pages that reach row 37, the other/full view split on
    `as_self` and on facility roles, the un-escaped ilike, the truncated
    page offsets, and the services-auth own-sub rule.
    """
    connexion_client, pilot_client, _flask_app, _pilot_app = spike_clients
    failures, seen = _d3_ab_cells(connexion_client, pilot_client, _D3_IDENTITIES, _D3_SHAPES)
    assert not failures, "people A/B divergence: %s" % (failures,)

    got = {k: seen[k][0] for k in _D3_EXPECTED}
    assert got == _D3_EXPECTED, {k: (got[k], v) for k, v in _D3_EXPECTED.items() if got[k] != v}

    # the view split by bytes, not by status
    # (nulls stripped: at indent 2 the other view carries them explicitly --
    # the bytes are pinned above and by test_people_uuid_views_ab_at_both_indents)
    def view(key):
        return _d3_without_nulls(_d3_results(seen[key][1])[0])

    unpriv_other = view(("unpriv", "uuid_rich"))
    unpriv_as_self = view(("unpriv", "uuid_rich_self"))
    rich_other = view(("rich", "uuid_rich"))
    rich_full = view(("rich", "uuid_rich_self"))
    facop_full = view(("facop", "uuid_rich"))
    assert "email_addresses" not in unpriv_other
    assert "email_addresses" not in unpriv_as_self, "as_self on another uuid is ignored"
    assert "email_addresses" not in rich_other, "self without as_self is the other view"
    assert "email_addresses" in rich_full
    assert "email_addresses" in facop_full, "operators get the full view without as_self"
    assert seen[("facop", "uuid_rich")][1] == seen[("facview", "uuid_rich")][1]
    assert seen[("rich", "uuid_rich_self")][1] == seen[("rich2", "uuid_rich_self")][1]
    # the lists' 401 is the cookie gate's, not the bearer one's
    assert b"Login required" in seen[("readonly", "opt_prefs")][1]
    assert b"Valid Token" not in seen[("readonly", "opt_prefs")][1]
    # the ilike wildcards: both the target and the decoy
    wild = {r["uuid"] for r in _d3_results(seen[("unpriv", "list_wild_pct_us")][1])}
    assert wild == {fixture.D3_PCT_UUID, fixture.D3_PCT_DECOY_UUID}, wild
    exact = [r["uuid"] for r in _d3_results(seen[("unpriv", "list_exact_pct")][1])]
    assert exact == [fixture.D3_PCT_UUID], exact
    # the offset truncation: offset=3 serves page 1 and links to offset=8
    page = json.loads(seen[("unpriv", "list_offset_3")][1])
    assert page["offset"] == 3 and page["links"]["next"].endswith("offset=8&limit=5")
    assert [r["uuid"] for r in page["results"]] == [
        r["uuid"] for r in _d3_results(seen[("unpriv", "list_default")][1])
    ]


# (caller sub, target uuid, query) -- every projection the uuid op has: the
# other view with all / none / some preferences, self without as_self, the
# full view by as_self and by facility role, the inactive target.
_D3_INDENT_CELLS = [
    ("unpriv_on_rich", fixture.SUBS[fixture.MEMBER_UUID], fixture.D3_RICH_UUID, ""),
    ("unpriv_on_hidden", fixture.SUBS[fixture.MEMBER_UUID], fixture.D3_HIDDEN_UUID, ""),
    ("unpriv_on_partial", fixture.SUBS[fixture.MEMBER_UUID], fixture.D3_PARTIAL_UUID, ""),
    ("rich_on_self", _D3_RICH_SUB, fixture.D3_RICH_UUID, ""),
    ("rich_as_self", _D3_RICH_SUB, fixture.D3_RICH_UUID, "?as_self=true"),
    ("facop_on_rich", fixture.SUBS[fixture.FACILITY_UUID], fixture.D3_RICH_UUID, ""),
    ("unpriv_on_inactive", fixture.SUBS[fixture.MEMBER_UUID], fixture.D3_INACTIVE_TARGET_UUID, ""),
]


def test_people_uuid_views_ab_at_both_indents(spike_clients, monkeypatch):
    """Byte parity of every /people/{uuid} projection at indent 0 AND indent 2,
    whatever the run's own CORE_API_JSON_RESPONSE_INDENT.

    legacy cors_200 runs delete_none only at indent 0. At indent 2 -- the
    template value and every tier's -- PeopleOne.to_dict() emits each
    attribute the handler never assigned as an explicit null. The 17d-3 port
    built the other view without those keys, byte-identical at indent 0 (the
    only indent any local run set) and divergent at indent 2; the fabric-dev-1
    verify kit, which runs its live gate at the template's indent, caught it
    at 17d-4. Legacy caches the indent in cors_response._INDENT at import and
    the pilot reads the env per request, so both are forced here.

    Asserted, not just agreed: at indent 2 the legacy other view carries
    `"user_sub_identities": null` and the full view does not.
    """
    from swagger_server.response_code import cors_response

    connexion_client, pilot_client, _flask_app, _pilot_app = spike_clients
    failures = []
    for indent in (0, 2):
        monkeypatch.setattr(cors_response, "_INDENT", indent)
        monkeypatch.setenv("CORE_API_JSON_RESPONSE_INDENT", str(indent))
        bodies = {}
        for name, sub, target, query in _D3_INDENT_CELLS:
            path = _D3_U + target + query
            a = _connexion_get(connexion_client, path, sub)
            b = _pilot_get(pilot_client, path, sub)
            assert a[0] == 200, (indent, name, a[0], a[2][:300])
            if (a[0], a[2]) != (b[0], b[2]):
                failures.append((indent, name, a[2][:400], b[2][:400]))
            bodies[name] = a[2]
        null_subs = b'"user_sub_identities": null'
        if indent == 2:
            for name in ("unpriv_on_rich", "unpriv_on_hidden", "rich_on_self"):
                assert null_subs in bodies[name], (name, bodies[name][:400])
            assert b'"project_lead_approved": false' in bodies["unpriv_on_hidden"]
            for name in ("rich_as_self", "facop_on_rich"):
                assert null_subs not in bodies[name], name
        else:
            for name, body in bodies.items():
                assert b": null" not in body and b":null" not in body, (name, body[:400])
    assert not failures, "people uuid A/B divergence by indent: %s" % (failures,)


def _every_ported_success_cell(connexion_client):
    """(name, path, cookie sub) -- one 200 per ported operation, every domain.

    The facility operator's cookie reaches every gated op (metrics, journey-
    tracker, the people reads); version, announcements and the public
    project are also driven anonymously. The announcement uuid is read from
    the list so the cell follows the seeder.
    """
    from urllib.parse import urlencode

    facop = fixture.SUBS[fixture.FACILITY_UUID]
    unpriv = fixture.SUBS[fixture.MEMBER_UUID]
    status, listing = _d3_body(_connexion_get(connexion_client, "/announcements", None))
    assert status == 200 and listing["results"], listing
    ann_uuid = listing["results"][0]["uuid"]
    jt = "/journey-tracker/people?" + urlencode(_JT_WINDOW)
    return [
        ("version_get", "/version", None),
        ("announcements_get", "/announcements", None),
        ("announcements_uuid_get", "/announcements/" + ann_uuid, None),
        ("projects_uuid_get/anon", "/projects/" + fixture.PROJECT_P1_UUID, None),
        ("projects_uuid_get/facop", "/projects/" + fixture.PROJECT_P1_UUID, facop),
        ("core_api_metrics_overview_get", "/core-api-metrics/overview", facop),
        ("core_api_metrics_events_get", "/core-api-metrics/events", facop),
        ("core_api_metrics_events_people_membership_uuid_get",
         "/core-api-metrics/events/people-membership/" + fixture.MEMBER_UUID, facop),
        ("core_api_metrics_events_projects_membership_uuid_get",
         "/core-api-metrics/events/projects-membership/" + fixture.PROJECT_P1_UUID, facop),
        ("core_api_metrics_people_get", "/core-api-metrics/people", facop),
        ("core_api_metrics_people_details_uuid_get",
         "/core-api-metrics/people-details/" + fixture.FACILITY_UUID, facop),
        ("core_api_metrics_projects_get", "/core-api-metrics/projects", facop),
        ("core_api_metrics_projects_details_uuid_get",
         "/core-api-metrics/projects-details/" + fixture.PROJECT_P1_UUID, facop),
        ("journey_tracker_people_get", jt, facop),
        ("people_get/unpriv", "/people?limit=5", unpriv),
        ("people_get/facop", "/people?limit=5", facop),
        ("people_uuid_get/other", _D3_U + fixture.D3_RICH_UUID, unpriv),
        ("people_uuid_get/full", _D3_U + fixture.D3_RICH_UUID, facop),
        ("people_preferences_get", "/people/preferences", unpriv),
        ("people_profile_otheridentity_types_get", "/people/profile/otheridentity-types", unpriv),
        ("people_profile_personalpage_types_get", "/people/profile/personalpage-types", unpriv),
        ("people_profile_preferences_get", "/people/profile/preferences", unpriv),
        ("people_services_auth_get", "/people/services-auth?sub=" + facop, facop),
        # step 17 domain 4 (17e-3): the three storage reads
        ("storage_get", "/storage?limit=5", facop),
        ("storage_sites_get", "/storage/sites", unpriv),
        ("storage_uuid_get", "/storage/" + fixture.D4_STG_ALPHA, facop),
        # step 17 domain 5 (17f-3): the two quotas reads -- the writes are
        # A/B'd through the state oracle in test_fastapi_quotas_port_live
        ("quotas_get", "/quotas?limit=5", facop),
        ("quotas_get/project", "/quotas?project_uuid=" + fixture.D5_POST_PROJECT_UUID, facop),
        ("quotas_uuid_get", "/quotas/" + fixture.D5_QTA_PUT, facop),
    ]


def test_every_ported_success_body_ab_at_both_indents(spike_clients, monkeypatch):
    """One 200 per ported operation (all 20, domains 16c, 1, 2 and 3), A/B
    byte-identical at indent 0 AND indent 2, whatever the run's own
    CORE_API_JSON_RESPONSE_INDENT.

    The indent-2 branch of legacy cors_200 skips delete_none, so a port
    whose success dict omits a key the swagger model emits as null diverges
    only at indent 2 -- the tiers' indent. The rest of the A/B suite renders
    at whatever indent the run set, and the slices were built at 0, so a
    dropped key on an already-flipped op (17d-4 review: journey-tracker's
    `deactivated_date`) passed every indent-0 run. This forces both stacks
    to each indent (legacy caches cors_response._INDENT at import, the pilot
    reads the env per request) for every op, so parity at the tiers' indent
    no longer depends on how the run was launched.
    """
    from swagger_server.response_code import cors_response

    connexion_client, pilot_client, _flask_app, _pilot_app = spike_clients
    cells = _every_ported_success_cell(connexion_client)
    ops = {name.split("/")[0] for name, _, _ in cells}
    from swagger_server.test.test_fastapi_pilot_live import _PORTED_OPERATION_IDS

    assert ops == set(_PORTED_OPERATION_IDS), sorted(ops ^ set(_PORTED_OPERATION_IDS))
    failures = []
    for indent in (0, 2):
        monkeypatch.setattr(cors_response, "_INDENT", indent)
        monkeypatch.setenv("CORE_API_JSON_RESPONSE_INDENT", str(indent))
        for name, path, sub in cells:
            a = _connexion_get(connexion_client, path, sub)
            b = _pilot_get(pilot_client, path, sub)
            assert a[0] == 200, (indent, name, a[0], a[2][:300])
            if indent == 2:
                assert a[2].startswith(b"{\n  "), (name, a[2][:80])
            if (a[0], a[2]) != (b[0], b[2]):
                failures.append((indent, name, a[2][:300], b[2][:300]))
    assert not failures, "success-body A/B divergence by indent: %s" % (failures,)


def test_people_regex_arm_only_paths_ab(spike_clients):
    """17d-5a: what the `~^GET:/people/[^/]+$` arm sends to FastAPI that is
    not a uuid, and what the literal arms send that is not an operation.
    nginx tests the six literals first and matches them case-INSENSITIVELY,
    while the regex arm is case-sensitive. So `/people/profile` (the parent
    of three literal lists, not itself an operation) reaches the regex, and
    case variants of a literal (`/PEOPLE`, `/people/Preferences`) reach
    FastAPI through the literal arm. Both frameworks route paths by exact
    case: a one-segment variant lands on people_uuid_get with that string as
    the uuid, a whole-path variant matches no route. After the flip each
    must answer exactly as Connexion does today, for every caller."""
    connexion_client, pilot_client, _flask_app, _pilot_app = spike_clients
    callers = [
        ("anon", None),
        ("unpriv", fixture.SUBS[fixture.MEMBER_UUID]),
        ("facop", fixture.SUBS[fixture.FACILITY_UUID]),
    ]
    failures, seen = [], {}
    for path in (
        "/people/profile",
        "/people/Preferences",
        "/people/SERVICES-AUTH",
        "/PEOPLE",
        "/PEOPLE/PREFERENCES",
        "/people/Profile/Preferences",
    ):
        for name, sub in callers:
            a = _connexion_get(connexion_client, path, sub)
            b = _pilot_get(pilot_client, path, sub)
            seen[(path, name)] = a
            ctype = [
                {k.lower(): v for k, v in h.items()}.get("content-type") for h in (a[1], b[1])
            ]
            if (a[0], a[2]) != (b[0], b[2]) or ctype[0] != ctype[1]:
                failures.append((path, name, a[0], b[0], ctype, a[2][:200], b[2][:200]))
    assert not failures, "regex-arm-only path A/B divergence: %s" % (failures,)
    # a whole-path case variant matches no route on either stack: the 404
    for path in ("/PEOPLE", "/PEOPLE/PREFERENCES", "/people/Profile/Preferences"):
        for name, _sub in callers:
            assert seen[(path, name)][0] == 404, (path, name, seen[(path, name)][:1])
    # asserted on legacy, not just agreed: anonymous is the A 401, an
    # authenticated caller gets the uuid op's 404 for that literal string
    for path in ("/people/profile", "/people/Preferences", "/people/SERVICES-AUTH"):
        assert seen[(path, "anon")][0] == 401, seen[(path, "anon")]
        for name in ("unpriv", "facop"):
            status, _h, body = seen[(path, name)]
            assert status == 404, (path, name, status, body[:200])
            assert b"No match for Person with uuid" in body, (path, name, body[:200])


def test_people_noprofile_targets_ab(spike_clients):
    """The two latent-500 populations (plan §2), A/B inside the scope that
    holds the profile-less people; the world is clean again after it."""
    from swagger_server.database.db import db

    connexion_client, pilot_client, flask_app, _pilot_app = spike_clients
    shapes = [
        ("np_other", _D3_U + fixture.D3_NOPROFILE_UUID),
        ("np_self", _D3_U + fixture.D3_NOPROFILE_UUID + "?as_self=true"),
        ("np_hidden", _D3_U + fixture.D3_NOPROFILE_HIDDEN_UUID),
    ]
    identities = [
        ("facop", fixture.SUBS[fixture.FACILITY_UUID], None),
        ("unpriv", fixture.SUBS[fixture.MEMBER_UUID], None),
        ("np_self", fixture.D3_SUBS[fixture.D3_NOPROFILE_UUID], None),
    ]
    with fixture.noprofile_people(db, flask_app):
        failures, seen = _d3_ab_cells(connexion_client, pilot_client, identities, shapes)
    metrics = "/core-api-metrics/people"
    assert _connexion_get(connexion_client, metrics, fixture.SUBS[fixture.FACILITY_UUID])[0] == 200
    assert _pilot_get(pilot_client, metrics, fixture.SUBS[fixture.FACILITY_UUID])[0] == 200
    assert not failures, "no-profile A/B divergence: %s" % (failures,)
    statuses = {k: v[0] for k, v in seen.items()}
    assert statuses == {
        ("facop", "np_other"): 500,
        ("facop", "np_self"): 500,
        ("facop", "np_hidden"): 500,  # the full view always reads profile.id
        ("unpriv", "np_other"): 500,  # show_profile true
        ("unpriv", "np_self"): 500,
        ("unpriv", "np_hidden"): 200,  # show_profile false never touches it
        ("np_self", "np_other"): 500,
        ("np_self", "np_self"): 500,
        ("np_self", "np_hidden"): 200,
    }, statuses


@contextmanager
def _managed_token(flask_app, token_class, index, **kwargs):
    """A managed ServiceToken row for one test (test_fastapi_auth_live's
    _mint_managed, scoped). Yields the plaintext."""
    import hashlib

    from swagger_server.database.db import db
    from swagger_server.database.models.service_tokens import (
        EnumServiceTokenClass,
        ServiceToken,
    )

    token_id = "17d%013x" % index
    plaintext = "fabt_{0}_{1}".format(token_id, "secret-{0}".format(index))
    with flask_app.app_context():
        record = ServiceToken()
        record.name = "step17d3-{0}-{1}".format(token_class, index)
        record.token_class = EnumServiceTokenClass[token_class]
        record.token_hash = hashlib.sha256(plaintext.encode()).hexdigest()
        record.token_id = token_id
        record.uuid = "17d30000-0000-4000-8000-%012x" % index
        for attr, value in kwargs.items():
            setattr(record, attr, value)
        db.session.add(record)
        db.session.commit()
    try:
        yield plaintext
    finally:
        with flask_app.app_context():
            ServiceToken.query.filter_by(token_id=token_id).delete(synchronize_session=False)
            db.session.commit()


def test_people_storage_operator_arm_ab(spike_clients):
    """The one token arm of people_get (W1b): a storage_operator token has no
    person, so it is granted exactly one capability -- an exact lookup -- and
    is denied everywhere else with the active-gate 403, never the 401."""
    connexion_client, pilot_client, flask_app, _pilot_app = spike_clients
    shapes = [
        ("so_list", "/people"),
        ("so_search", "/people?search=rich@example.org"),
        ("so_exact_email", "/people?search=rich@example.org&exact_match=true"),
        ("so_exact_uuid", "/people?search=" + fixture.D3_RICH_UUID + "&exact_match=true"),
        ("so_exact_nopref", "/people?search=nopref@example.org&exact_match=true"),
        ("so_uuid", _D3_U + fixture.D3_RICH_UUID),
        ("so_sa", "/people/services-auth?sub=" + _D3_RICH_SUB),
        ("so_opt", "/people/preferences"),
    ]
    with _managed_token(flask_app, "storage_operator", 1) as token:
        failures, seen = _d3_ab_cells(
            connexion_client, pilot_client, [("so", None, token)], shapes
        )
    assert not failures, "storage_operator A/B divergence: %s" % (failures,)
    statuses = {shape: seen[("so", shape)][0] for shape, _ in shapes}
    assert statuses == {
        "so_list": 403,
        "so_search": 403,
        "so_exact_email": 200,
        "so_exact_uuid": 200,
        "so_exact_nopref": 500,  # the projection reads show_email too
        "so_uuid": 403,
        "so_sa": 403,
        "so_opt": 401,
    }, statuses
    assert b"storage operator token may only look up" in seen[("so", "so_list")][1]
    assert b"User: 'None' is not registered" in seen[("so", "so_uuid")][1]
    assert b"Does not have permission" in seen[("so", "so_sa")][1]
    assert b"Login required" in seen[("so", "so_opt")][1]
    rows = _d3_results(seen[("so", "so_exact_email")][1])
    assert [r["uuid"] for r in rows] == [fixture.D3_RICH_UUID], rows
    assert rows[0]["email"] == "rich@example.org", "non-privileged projection, show_email true"


def test_people_denials_are_distinct_ab(spike_clients):
    """Six denial bodies, six byte lengths at indent 0 (parity-cases World
    legend A/E/B/D/F/C), byte-identical A/B -- tripwire (d) and the 17d-5
    flip grammar (401A / 401L / 403) depend on telling them apart."""
    connexion_client, pilot_client, flask_app, _pilot_app = spike_clients
    if os.environ.get("CORE_API_JSON_RESPONSE_INDENT") != "0":
        pytest.skip("byte lengths are the indent-0 ones")
    cells = [
        ("A", "/people", None, None, 177),
        ("E", "/people/preferences", None, fixture.READONLY_TOKEN, 162),
        ("B", "/people", None, fixture.READONLY_TOKEN, 151),
        ("D", "/people", fixture.SUBS[fixture.INACTIVE_UUID], None, 161),
        ("F", "/people/services-auth?sub=" + _D3_RICH_SUB,
         fixture.SUBS[fixture.MEMBER_UUID], None, 154),
    ]
    bodies = {}
    for label, path, sub, token, length in cells:
        a, b = _d3_ab(connexion_client, pilot_client, path, sub, token)
        assert a[2] == b[2], (label, a[2][:200], b[2][:200])
        assert len(a[2]) == length, (label, len(a[2]), a[2])
        bodies[label] = a[2]
    with _managed_token(flask_app, "storage_operator", 2) as token:
        a, b = _d3_ab(connexion_client, pilot_client, "/people", None, token)
    assert a[2] == b[2] and len(a[2]) == 200, (len(a[2]), a[2])
    bodies["C"] = a[2]
    assert len(set(bodies.values())) == 6, bodies
    assert b"Login or Valid Token required" in bodies["A"]
    assert b"Login required" in bodies["E"] and b"Valid Token" not in bodies["E"]
    assert b"User: 'None' is not registered" in bodies["B"]
    assert b"User: 'Pilot Inactive' is not registered" in bodies["D"]


# parity-cases §2 + V-legend: the framework 400s, with the exact fragment
_D3_VALIDATION_SHAPES = [
    ("v1_search", "/people?search=ab", b"'ab' is too short"),
    ("v2_limit_high", "/people?limit=201", b"201 is greater than the maximum of 200"),
    ("v3_limit_low", "/people?limit=0", b"0 is less than the minimum of 1"),
    ("v4_offset", "/people?offset=-1", b"-1 is less than the minimum of 0"),
    ("v5_as_self", _D3_U + fixture.D3_RICH_UUID + "?as_self=garbage",
     b"Wrong type, expected 'boolean' for query parameter 'as_self'"),
    ("v5_exact", "/people?search=Probe%20Rich&exact_match=maybe",
     b"Wrong type, expected 'boolean' for query parameter 'exact_match'"),
    ("v6_sub_missing", "/people/services-auth", b"Missing query parameter 'sub'"),
    ("v1_sub_short", "/people/services-auth?sub=ab", b"'ab' is too short"),
    ("v7_pct", "/people/preferences?search=%25", b"'%' is too short"),
    ("v1_opt", "/people/profile/preferences?search=ab", b"'ab' is too short"),
]


def test_people_validation_precedes_authentication_ab(spike_clients):
    """Connexion validates query parameters BEFORE the auth decorator, so a
    400 reaches an anonymous caller, a malformed bearer and an unknown-sub
    cookie alike -- the inverse of 17c §2. FastAPI solves dependencies before
    it raises the validation error, which is why the people routers resolve
    identity in the handler body; a `Depends` identity would 401 here."""
    connexion_client, pilot_client, _flask_app, _pilot_app = spike_clients
    identities = [
        ("anon", None, None),
        ("malformed", None, "not-a-token"),
        ("unknown", fixture.UNKNOWN_SUB, None),
    ]
    failures, seen = _d3_ab_cells(
        connexion_client, pilot_client, identities,
        [(shape, path) for shape, path, _frag in _D3_VALIDATION_SHAPES],
    )
    assert not failures, "validation A/B divergence: %s" % (failures,)
    for shape, _path, fragment in _D3_VALIDATION_SHAPES:
        bodies = {who: seen[(who, shape)] for who, _s, _t in identities}
        for who, (status, raw) in bodies.items():
            assert status == 400, (who, shape, status, raw[:200])
            assert fragment in raw, (who, shape, raw[:300])
            assert b"Validation error or other malformed request type: " in raw
        assert len({raw for _s, raw in bodies.values()}) == 1, (
            "the 400 must not depend on who asked: %s" % shape
        )


def test_people_statement_counts_are_flat(spike_clients):
    """The port's loader plans do not grow with the page or the role count.

    Legacy people_get is 2N + 5 (a FabricPeople re-fetch and a preferences
    load per row); the other view of a person with three project roles is 32
    (one FabricProjects lookup per -pm/-po/-tk role). The pilot's people_get
    costs the same at limit 1, 5 and 20, and its other view is bounded. The
    identity path is counted on both stacks (parity-cases §8 counts it too).

    Measured 2026-10-10 (connexion, pilot): people_get limit 1/5/20 unpriv
    (7, 5) / (15, 5) / (45, 5), limit 25 facop (55, 5); people_uuid_get
    other view on RICH (32, 15), full view as facop (16, 14); services-auth
    with the managed services token (5, 3); an option list (0, 0) -- it was
    (0, 2) until #308, and those two statements doubled the lists' median on
    alpha-6 and tripped D8 (c) (17d evidence §11.1), so the pin is exact.
    """
    connexion_client, pilot_client, flask_app, pilot_app = spike_clients
    from swagger_server.database.db import db

    unpriv = fixture.SUBS[fixture.MEMBER_UUID]
    facop = fixture.SUBS[fixture.FACILITY_UUID]
    pilot_engine = pilot_app.state.engine.sync_engine
    with flask_app.app_context():
        legacy_engine = db.engine

    def measure(path, sub=None, token=None):
        def pilot_call():
            if token:
                return _pilot_get_token(pilot_client, path, token)
            return _pilot_get(pilot_client, path, sub)

        def legacy_call():
            if token:
                return _connexion_get_token(connexion_client, path, token)
            return _connexion_get(connexion_client, path, sub)

        pilot_call()  # warm the identity path and statement caches
        legacy_call()
        return {
            "pilot": _count_sql(pilot_engine, pilot_call),
            "connexion": _count_sql(legacy_engine, legacy_call),
            "status": pilot_call()[0],
        }

    counts = {
        "list_1": measure("/people?limit=1", unpriv),
        "list_5": measure("/people?limit=5", unpriv),
        "list_20": measure("/people?limit=20", unpriv),
        "list_25_facop": measure("/people?limit=25", facop),
        "uuid_other": measure(_D3_U + fixture.D3_RICH_UUID, unpriv),
        "uuid_full_facop": measure(_D3_U + fixture.D3_RICH_UUID, facop),
        "sa_services": measure(
            "/people/services-auth?sub=" + _D3_RICH_SUB, token=fixture.SERVICES_TOKEN
        ),
        "opt": measure("/people/preferences", unpriv),
    }
    assert all(c["status"] == 200 for c in counts.values()), counts
    # the documented legacy baseline (parity-cases §8)
    legacy = {k: v["connexion"] for k, v in counts.items()}
    assert legacy["list_1"] == 7 and legacy["list_5"] == 15 and legacy["list_20"] == 45, legacy
    assert legacy["list_25_facop"] == 55, legacy
    assert legacy["uuid_other"] == 32 and legacy["uuid_full_facop"] == 16, legacy
    # §8's 3 was measured with the STATIC env token (no statement); a managed
    # token adds its row lookup and the last_used_at stamp on the legacy side
    assert legacy["sa_services"] == 5, legacy
    # the pilot: flat in N, bounded on the uuid op
    pilot = {k: v["pilot"] for k, v in counts.items()}
    assert pilot["list_1"] == pilot["list_5"] == pilot["list_20"], pilot
    assert pilot["list_1"] <= 5, pilot
    assert pilot["list_25_facop"] == pilot["list_1"], pilot
    assert pilot["uuid_other"] <= 16, pilot
    assert pilot["uuid_full_facop"] <= 16, pilot
    assert pilot["sa_services"] <= 3, pilot
    # cookie only, like legacy: no person lookup (#308; a +2 allowance here
    # once hid the cost that tripped alpha-6)
    assert legacy["opt"] == 0 and pilot["opt"] == 0, (legacy, pilot)


def test_people_ordering_pins_survive_the_port(spike_clients):
    """The 17d-1 pins, on the PILOT's bytes (and A/B identical): the
    display_name tie falls through to id, email_addresses is the id-ordered
    first-occurrence dedupe, every nested collection is in id order."""
    from sqlalchemy import text

    from swagger_server.database.db import db

    connexion_client, pilot_client, flask_app, _pilot_app = spike_clients
    facop = fixture.SUBS[fixture.FACILITY_UUID]
    # 17d-1's churn: a fresh heap already lies in id order, so a dropped
    # tiebreak stays green until the tie's heap order is reversed. Re-version
    # every row in (display_name, id DESC) order, then GUARD that the tie
    # really is id-descending in the heap, so a silently-failed churn reads
    # red rather than green.
    with flask_app.app_context():
        ids = [
            r[0]
            for r in db.session.execute(
                text("SELECT id FROM people ORDER BY display_name, id DESC")
            )
        ]
        for row_id in ids:
            db.session.execute(
                text("UPDATE people SET modified = modified WHERE id = :i"), {"i": row_id}
            )
        db.session.commit()
        heap = [
            r[0]
            for r in db.session.execute(
                text("SELECT uuid FROM people WHERE display_name = 'Probe Tie Name'")
            )
        ]
        db.session.commit()
    assert heap == [fixture.D3_TIE_B_UUID, fixture.D3_TIE_A_UUID], (
        "churn precondition: the tie must be id-descending in the heap: %s" % heap
    )
    tie = "/people?search=Probe%20Tie%20Name&exact_match=true"
    a, b = _d3_ab(connexion_client, pilot_client, tie, facop, None)
    assert a[2] == b[2]
    assert [r["uuid"] for r in _d3_results(b[2])] == [
        fixture.D3_TIE_A_UUID,
        fixture.D3_TIE_B_UUID,
    ]
    a, b = _d3_ab(
        connexion_client, pilot_client, _D3_U + fixture.D3_RICH_UUID + "?as_self=true",
        _D3_RICH_SUB, None,
    )
    assert a[2] == b[2]
    rich = _d3_results(b[2])[0]
    assert rich["email_addresses"] == [
        "rich@example.org",
        "zed.rich@example.org",
        "alpha.rich@example.org",
    ], rich["email_addresses"]
    assert rich["user_org_affiliations"] == ["faculty", "staff", "member"]
    assert rich["user_sub_identities"] == [
        _D3_RICH_SUB,
        fixture.D3_RICH_SUB_2,
        fixture.D3_RICH_SUB_3,
    ]
    key_uuids = [k["uuid"] for k in rich["sshkeys"]]
    assert key_uuids == sorted(key_uuids) and len(key_uuids) == 2, key_uuids
    assert [p["type"] for p in rich["profile"]["personal_pages"]] == ["github", "other"]
    names = [r["name"] for r in rich["roles"]]
    assert names == sorted(names, key=str.casefold), names


def test_people_review_round_branches_ab(spike_clients):
    """Two branches the first matrix did not reach (17d-3 review).

    A `sub` carrying a NUL byte is a driver error inside the services-auth
    lookup; legacy wraps that lookup in its own `try` and answers the 404,
    so the port must too (the first cut answered the 500). And a
    `-pm/-po/-tk` role whose project row is MISSING -- not merely private --
    is dropped from the other view by `fab_project and fab_project.is_public`;
    the fixture has no such role, so one is inserted on RICH here and
    removed again.
    """
    import json

    from swagger_server.database.db import db
    from swagger_server.database.models.people import FabricPeople, FabricRoles

    connexion_client, pilot_client, flask_app, _pilot_app = spike_clients
    facop = fixture.SUBS[fixture.FACILITY_UUID]
    member = fixture.SUBS[fixture.MEMBER_UUID]

    for nul_sub in ("%00abc", "abc%00", _D3_RICH_SUB + "%00"):
        path = "/people/services-auth?sub=" + nul_sub
        a, b = _d3_ab(connexion_client, pilot_client, path, None, fixture.SERVICES_TOKEN)
        assert a[0] == 404, (nul_sub, a[0], a[2][:200])
        assert _jt_diff(nul_sub, a, b) is None, (a[2][:300], b[2][:300])

    missing_role = fixture.PROJECT_MISSING_UUID + "-pm"
    with flask_app.app_context():
        rich = FabricPeople.query.filter_by(uuid=fixture.D3_RICH_UUID).one()
        role = FabricRoles()
        role.affiliation = "member"
        role.co_cou_id = 17_300
        role.co_person_id = 9000 + 17_300
        role.co_person_role_id = 9500 + 17_300
        role.name = missing_role
        role.description = missing_role
        role.people_id = rich.id
        role.status = "Active"
        db.session.add(role)
        db.session.commit()
        role_id = role.id
    try:
        path = _D3_U + fixture.D3_RICH_UUID
        other_a, other_b = _d3_ab(connexion_client, pilot_client, path, member, None)
        full_a, full_b = _d3_ab(connexion_client, pilot_client, path, facop, None)
    finally:
        with flask_app.app_context():
            FabricRoles.query.filter_by(id=role_id).delete(synchronize_session=False)
            db.session.commit()
    assert _jt_diff("other", other_a, other_b) is None
    assert _jt_diff("full", full_a, full_b) is None
    other_roles = [r["name"] for r in json.loads(other_a[2])["results"][0]["roles"]]
    full_roles = [r["name"] for r in json.loads(full_a[2])["results"][0]["roles"]]
    assert missing_role not in other_roles and missing_role in full_roles, (
        other_roles,
        full_roles,
    )
    assert fixture.PROJECT_P2_UUID + "-pm" not in other_roles, other_roles


# --- 17e-3: storage port, byte-for-byte AND state-for-state against the oracle
# The first write domain. Reads are the 17d-3 shape (identity x request
# shape, status + header contract + raw bytes, at indent 0 AND 2). Writes go
# through _storage_oracle.observe on both stacks -- status, masked body md5,
# the persisted state diff and the audit lines -- with
# fixture.restore_storage_world between the two observations and after each
# case. The two legacy half-commits (docs/step17-17e-plan.md §1.2,
# parity-cases §6.1 "partial commit" / §6.2 "after other fields") are the
# NAMED deviations: the port, one transaction per write, persists nothing and
# writes no audit line on those two error paths; the response bytes are
# identical. Everything else must agree on every facet.

from swagger_server.test import _storage_oracle as _oracle  # noqa: E402

_D4_S = "/storage/"
_D4_S1 = fixture.D4_PROJECT_S1_UUID
_D4_ENV_STORAGE_OPERATOR = "spike-env-storage-operator-token"
_D4_ENV_READONLY = "spike-env-readonly-token"
_D4_ENV_SERVICES = "spike-env-services-token"


def _d4_make_keypair():
    """test_fastapi_auth_live's CM test keypair: the public JWK is seeded into
    the PSK tracker row both stacks read, the private key mints user JWTs."""
    import json as _json

    from cryptography.hazmat.primitives.asymmetric import rsa
    from jwt.algorithms import RSAAlgorithm

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = _json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk.update(alg="RS256", use="sig", kid="step17e3-test-key")
    return private_key, jwk


def _d4_mint_cm_token(private_key, sub, name):
    import jwt as pyjwt
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    return pyjwt.encode(
        {
            "aud": "cilogon:/client_id/step17e3",
            "email": "cm-user@example.org",
            "family_name": "User",
            "given_name": "CM",
            "iss": "https://cilogon.org",
            "name": name,
            "sub": sub,
            "iat": now,
            "exp": now + timedelta(hours=6),
        },
        private_key,
        algorithm="RS256",
    )


_D4_CM_PRIVATE_KEY, _D4_CM_JWK = _d4_make_keypair()
# the two CM user arms of parity-cases §1: the facility operator and the S1
# member, each as a Credential Manager JWT (no AUTHN line, no stamp)
_D4_CM_OPERATOR_TOKEN = _d4_mint_cm_token(
    _D4_CM_PRIVATE_KEY, fixture.SUBS[fixture.FACILITY_UUID], "CM Facop"
)
_D4_CM_MEMBER_TOKEN = _d4_mint_cm_token(
    _D4_CM_PRIVATE_KEY, fixture.D4_SUBS[fixture.D4_MEMBER_UUID], "CM Storage Member"
)


def _d4_seed_cm_signing_key(db, flask_app):
    """The PSK tracker row exactly as the worker stores it (auth_live's
    recipe; no TRL row -- the list fails OPEN on both stacks)."""
    from datetime import datetime, timezone

    from swagger_server.database.models.tasktracker import TaskTimeoutTracker

    with flask_app.app_context():
        name = os.getenv("PSK_NAME")
        tracker = TaskTimeoutTracker.query.filter_by(name=name).one_or_none()
        if tracker is None:
            tracker = TaskTimeoutTracker()
            tracker.name = name
            tracker.description = "step17e3 live auth cache row"
            tracker.uuid = "17e3-" + name
            db.session.add(tracker)
        tracker.value = json.dumps(_D4_CM_JWK)
        tracker.last_updated = datetime.now(timezone.utc)
        tracker.timeout_in_seconds = 86400
        db.session.commit()

# (name, cookie sub or None, bearer token or None)
_D4_IDENTITIES = [
    ("anon", None, None),
    ("malformed", None, "not-a-token"),
    ("facop", fixture.SUBS[fixture.FACILITY_UUID], None),
    ("facview", fixture.SUBS[fixture.FACILITY_VIEWER_UUID], None),
    ("member", fixture.D4_SUBS[fixture.D4_MEMBER_UUID], None),
    ("owner", fixture.D4_SUBS[fixture.D4_OWNER_UUID], None),
    ("creator", fixture.D4_SUBS[fixture.D4_CREATOR_UUID], None),
    ("nonmember", fixture.D4_SUBS[fixture.D4_NONMEMBER_UUID], None),
    ("p1member", fixture.SUBS[fixture.MEMBER_UUID], None),
    ("inactive", fixture.SUBS[fixture.INACTIVE_UUID], None),
    ("unknown", fixture.UNKNOWN_SUB, None),
    ("env_readonly", None, _D4_ENV_READONLY),
    ("env_services", None, _D4_ENV_SERVICES),
    ("env_storage_operator", None, _D4_ENV_STORAGE_OPERATOR),
    ("managed_storage_operator", None, fixture.D4_MANAGED_STORAGE_OPERATOR_TOKEN),
    ("managed_scoped_out", None, fixture.D4_MANAGED_STORAGE_OPERATOR_SCOPED_TOKEN),
    ("managed_readonly", None, fixture.READONLY_TOKEN),
    ("managed_services", None, fixture.SERVICES_TOKEN),
    ("cm_operator", None, _D4_CM_OPERATOR_TOKEN),
    ("cm_member", None, _D4_CM_MEMBER_TOKEN),
]

# (shape, path) -- parity-cases §1-§4, §8
_D4_READ_SHAPES = [
    ("list_default", "/storage"),
    ("list_limit_1", "/storage?limit=1"),
    ("list_limit_2", "/storage?limit=2"),
    ("list_limit_3", "/storage?limit=3"),
    ("list_limit_16", "/storage?limit=16"),
    ("list_limit_17", "/storage?limit=17"),
    ("list_limit_200", "/storage?limit=200"),
    ("list_limit_201", "/storage?limit=201"),
    ("list_limit_0", "/storage?limit=0"),
    ("list_limit_five", "/storage?limit=five"),
    ("list_offset_neg", "/storage?offset=-1"),
    ("list_offset_1", "/storage?offset=1&limit=5"),
    ("list_offset_4", "/storage?offset=4&limit=5"),
    ("list_offset_5", "/storage?offset=5&limit=5"),
    ("list_offset_6", "/storage?offset=6&limit=5"),
    ("list_offset_10", "/storage?offset=10&limit=5"),
    ("list_offset_15", "/storage?offset=15&limit=5"),
    ("list_offset_16", "/storage?offset=16&limit=5"),
    ("list_offset_17", "/storage?offset=17&limit=5"),
    ("list_offset_1_limit_2", "/storage?offset=1&limit=2"),
    ("list_offset_2_limit_2", "/storage?offset=2&limit=2"),
    ("list_offset_3_limit_2", "/storage?offset=3&limit=2"),
    ("list_offset_9999", "/storage?offset=9999&limit=5"),
    ("list_s1", "/storage?project_uuid=" + _D4_S1 + "&limit=200"),
    ("list_s1_limit_3", "/storage?project_uuid=" + _D4_S1 + "&limit=3"),
    ("list_s1_offset_3", "/storage?project_uuid=" + _D4_S1 + "&offset=3&limit=3"),
    ("list_s2", "/storage?project_uuid=" + fixture.D4_PROJECT_S2_UUID + "&limit=200"),
    ("list_s3", "/storage?project_uuid=" + fixture.D4_PROJECT_S3_UUID + "&limit=200"),
    ("list_p1", "/storage?project_uuid=" + fixture.PROJECT_P1_UUID),
    ("list_prj_unknown", "/storage?project_uuid=" + fixture.PROJECT_MISSING_UUID),
    ("list_prj_empty", "/storage?project_uuid="),
    ("list_prj_upper", "/storage?project_uuid=" + _D4_S1.upper()),
    ("uuid_alpha", _D4_S + fixture.D4_STG_ALPHA),
    ("uuid_inactive", _D4_S + fixture.D4_STG_INACTIVE),
    ("uuid_expired", _D4_S + fixture.D4_STG_EXPIRED),
    ("uuid_five", _D4_S + fixture.D4_STG_FIVE),
    ("uuid_orphan", _D4_S + fixture.D4_STG_ORPHAN),
    ("uuid_shared_s2", _D4_S + fixture.D4_STG_SHARED_S2),
    ("uuid_beta_inact", _D4_S + fixture.D4_STG_BETA_INACT),
    ("uuid_retired", _D4_S + fixture.D4_STG_RETIRED),
    ("uuid_vol_p1", _D4_S + fixture.STORAGE_P1_UUID),
    ("uuid_unknown", _D4_S + fixture.D4_STG_UNKNOWN),
    ("uuid_upper", _D4_S + fixture.D4_STG_ALPHA.upper()),
    ("sites", "/storage/sites"),
    ("sites_renc", "/storage/sites?search=renc"),
    ("sites_RENC", "/storage/sites?search=RENC"),
    ("sites_uky", "/storage/sites?search=uky"),
    ("sites_edu", "/storage/sites?search=edu"),
    ("sites_uni", "/storage/sites?search=uni"),
    ("sites_pct", "/storage/sites?search=%25%25%25"),
    ("sites_ab", "/storage/sites?search=ab"),
    ("sites_empty", "/storage/sites?search="),
]

# Non-vacuity: the Connexion status each (identity, shape) must produce
# (parity-cases §1.1-§1.3, §2, §3, §4), so both stacks cannot pass by being
# equally wrong.
_D4_READ_EXPECTED = {
    ("anon", "list_default"): 401,
    ("anon", "list_limit_201"): 400,  # validation before auth (§2)
    ("anon", "list_limit_five"): 400,
    ("anon", "sites_ab"): 400,
    ("anon", "sites"): 401,
    ("anon", "uuid_alpha"): 401,
    ("malformed", "list_default"): 401,
    ("malformed", "sites"): 401,
    ("facop", "list_default"): 200,
    ("facop", "list_offset_9999"): 200,
    ("facop", "list_prj_unknown"): 404,
    ("facop", "list_prj_upper"): 404,
    ("facop", "list_prj_empty"): 200,
    ("facop", "list_s3"): 200,
    ("facop", "uuid_alpha"): 200,
    ("facop", "uuid_orphan"): 200,
    ("facop", "uuid_unknown"): 404,
    ("facop", "uuid_upper"): 404,
    ("facop", "sites_empty"): 400,
    ("facview", "list_default"): 200,  # the D1 shape: an empty page, total 16
    ("facview", "uuid_alpha"): 403,
    ("member", "list_default"): 200,
    ("member", "uuid_alpha"): 200,
    ("member", "uuid_vol_p1"): 403,
    ("owner", "uuid_alpha"): 200,
    ("owner", "uuid_shared_s2"): 403,
    ("creator", "uuid_alpha"): 200,
    ("nonmember", "list_default"): 200,
    ("nonmember", "uuid_alpha"): 403,
    ("nonmember", "list_prj_unknown"): 404,  # before the permission filter
    ("p1member", "uuid_vol_p1"): 200,
    ("inactive", "list_default"): 403,
    ("inactive", "uuid_alpha"): 403,
    ("inactive", "uuid_unknown"): 403,  # gate before lookup
    ("inactive", "sites"): 200,  # the sites list never resolves a person
    ("unknown", "list_default"): 403,
    ("unknown", "sites"): 200,
    ("env_readonly", "list_default"): 200,  # promoted to the facility operator
    ("env_readonly", "uuid_alpha"): 200,
    ("env_readonly", "uuid_unknown"): 404,
    ("env_services", "uuid_alpha"): 200,
    ("env_storage_operator", "list_default"): 200,  # as itself
    ("env_storage_operator", "list_s1"): 200,
    ("env_storage_operator", "uuid_alpha"): 403,  # no storage_operator branch
    ("env_storage_operator", "uuid_unknown"): 403,  # gate before lookup
    ("env_storage_operator", "sites"): 200,
    ("managed_storage_operator", "list_default"): 200,
    ("managed_storage_operator", "uuid_alpha"): 403,
    ("managed_scoped_out", "list_default"): 200,  # scoped TO storage_get
    ("managed_scoped_out", "uuid_alpha"): 401,  # AUTHN rejected elsewhere
    ("managed_scoped_out", "sites"): 401,
    ("managed_readonly", "list_default"): 200,
    ("managed_readonly", "uuid_alpha"): 200,
    ("managed_services", "sites"): 200,
    ("cm_operator", "list_default"): 200,
    ("cm_operator", "uuid_alpha"): 200,
    ("cm_operator", "uuid_vol_p1"): 200,
    ("cm_operator", "sites"): 200,
    ("cm_member", "list_default"): 200,
    ("cm_member", "uuid_alpha"): 200,
    ("cm_member", "uuid_shared_s2"): 200,
    ("cm_member", "uuid_vol_p1"): 403,
    ("cm_member", "sites"): 200,
}


def _d4_call(client, is_pilot, method, path, sub=None, token=None, body=None,
             raw=None, content_type=None):
    """One request through either client; (status, headers, raw bytes).
    ``raw`` sends the bytes under ``content_type`` (the text/plain and
    no-body shapes), ``body`` sends JSON, neither sends nothing."""
    headers = {}
    if token is not None:
        headers.update(_bearer_headers(token))
    if is_pilot:
        headers.update(_pilot_identity_headers(sub))
        kwargs = {}
        if raw is not None:
            kwargs["content"] = raw
            if content_type:
                headers["Content-Type"] = content_type
        elif body is not None:
            kwargs["json"] = body
        resp = client.request(method, path, headers=headers, **kwargs)
        return resp.status_code, dict(resp.headers.items()), resp.content
    cookie_name = os.environ["VOUCH_COOKIE_NAME"]
    if sub:
        client.set_cookie("localhost", cookie_name, fixture.mint_vouch_cookie(sub))
    kwargs = {"headers": headers}
    if raw is not None:
        kwargs["data"] = raw
        if content_type:
            kwargs["content_type"] = content_type
    elif body is not None:
        kwargs["json"] = body
    try:
        resp = client.open(path, method=method, **kwargs)
    finally:
        if sub:
            client.delete_cookie("localhost", cookie_name)
    return resp.status_code, dict(resp.headers.items()), resp.get_data()


def _d4_ab(spike, method, path, sub=None, token=None, **kwargs):
    connexion_client, pilot_client, _flask_app, _pilot_app = spike
    a = _d4_call(connexion_client, False, method, path, sub, token, **kwargs)
    b = _d4_call(pilot_client, True, method, path, sub, token, **kwargs)
    return a, b


@contextmanager
def _d4_indent(monkeypatch, indent):
    """Both stacks at one indent (legacy caches cors_response._INDENT at
    import, the pilot reads the env per request) -- the 17d-4 lesson:
    null-stripping differs at indent 0 only, so every cell runs at both."""
    from swagger_server.response_code import cors_response

    monkeypatch.setattr(cors_response, "_INDENT", indent)
    monkeypatch.setenv("CORE_API_JSON_RESPONSE_INDENT", str(indent))
    yield


@pytest.mark.parametrize("indent", [0, 2])
def test_storage_read_matrix_ab(spike_clients, monkeypatch, indent):
    """Identity x read shape, both stacks, status + header contract + raw
    bytes, at indent 0 and 2: the pagination quirks, the after-pagination
    permission filter (total != size), the readonly/services promotion, the
    storage_operator split (list as itself, detail 403), the D1 viewer
    shape, the sites list's no-person gate, the anonymous 400s."""
    failures, seen = [], {}
    with _d4_indent(monkeypatch, indent):
        for who, sub, token in _D4_IDENTITIES:
            for shape, path in _D4_READ_SHAPES:
                a, b = _d4_ab(spike_clients, "GET", path, sub, token)
                seen[(who, shape)] = (a[0], a[2])
                diff = _jt_diff("%s/%s" % (who, shape), a, b)
                if diff:
                    failures.append(diff)
    assert not failures, "storage read A/B divergence (indent %d): %s" % (indent, failures)
    got = {k: seen[k][0] for k in _D4_READ_EXPECTED}
    assert got == _D4_READ_EXPECTED, {
        k: (got[k], v) for k, v in _D4_READ_EXPECTED.items() if got[k] != v
    }
    # the permission filter after pagination: total is the query's count
    page = json.loads(seen[("facview", "list_default")][1])
    assert (page["total"], page["size"], page["results"]) == (16, 0, [])
    page = json.loads(seen[("owner", "list_limit_200")][1])
    assert (page["total"], page["size"]) == (16, 12)
    # the misaligned offset serves page 1 and advertises offset=6
    page = json.loads(seen[("facop", "list_offset_1")][1])
    assert page["links"]["next"].endswith("offset=6&limit=5") and page["offset"] == 1
    page = json.loads(seen[("facop", "list_offset_9999")][1])
    assert page["links"]["prev"].endswith("offset=9994&limit=5") and page["size"] == 0
    # the (volume_name, id) tie: S1 before S2
    shared = [
        r["uuid"]
        for r in json.loads(seen[("facop", "list_limit_200")][1])["results"]
        if r["volume_name"] == "sharedvol"
    ]
    assert shared == [fixture.D4_STG_SHARED_S1, fixture.D4_STG_SHARED_S2]
    # the indent-2 shape: links.next/prev as explicit nulls
    body = seen[("facop", "list_limit_200")][1]
    if indent == 2:
        assert b'"next": null' in body and b'"prev": null' in body, body[:300]
    else:
        assert b"null" not in body, body[:300]
    assert len(seen[("anon", "list_default")][1]) == (177 if indent == 0 else 213)
    assert [
        r for r in json.loads(seen[("facop", "sites_uky")][1])["results"]
    ] == ["EDUKY", "UKY"]
    assert len(seen) == len(_D4_IDENTITIES) * len(_D4_READ_SHAPES)


# --- the writes ------------------------------------------------------------

_D4_FACOP = fixture.SUBS[fixture.FACILITY_UUID]
_D4_MEMBER = fixture.D4_SUBS[fixture.D4_MEMBER_UUID]
_D4_FACVIEW = fixture.SUBS[fixture.FACILITY_VIEWER_UUID]
_D4_PATCH = _D4_S + fixture.D4_PATCH_TARGET_UUID
_D4_PATCH_DUP = _D4_S + fixture.D4_PATCH_DUP_UUID
_D4_INT32_OVERFLOW = 2147483648  # int32 max + 1: valid to both validators, not to PG


def _d4_post_body(**overrides):
    body = {
        "expires_on": "2026-06-01T00:00:00+00:00",
        "project_uuid": _D4_S1,
        "requested_by_uuid": fixture.D4_MEMBER_UUID,
        "site_list": ["RENC", "UKY"],
        "volume_name": "e-normal-vol",
        "volume_size_gb": 1,
    }
    body.update(overrides)
    for key in [k for k, v in body.items() if v is Ellipsis]:
        del body[key]
    return body


# A write case: (id, identity sub, identity token, [requests], expected
# legacy statuses, deviation). Each request is (method, path, kwargs for
# _d4_call); the requests run in order on one stack, then the world is
# restored and they run on the other. ``deviation`` is None (every facet
# must agree) or the name of a §15 deviation whose exact shape the test
# asserts: the legacy half-commit vs the port's untouched world.
_D4_WRITE_CASES = [
    # --- POST (parity-cases §5)
    ("post_normal", _D4_FACOP, None, [("POST", "/storage", {"body": _d4_post_body()})], [200], None),
    ("post_duplicate", _D4_FACOP, None,
     [("POST", "/storage", {"body": _d4_post_body(volume_name="alpha-vol")})], [409], None),
    ("post_duplicate_case_flipped", _D4_FACOP, None,
     [("POST", "/storage", {"body": _d4_post_body(volume_name="ALPHA-VOL")})], [200], None),
    ("post_unknown_project", _D4_FACOP, None,
     [("POST", "/storage", {"body": _d4_post_body(project_uuid=fixture.PROJECT_MISSING_UUID)})],
     [404], None),
    ("post_unknown_person", _D4_FACOP, None,
     [("POST", "/storage", {"body": _d4_post_body(requested_by_uuid=fixture.D3_UNKNOWN_UUID)})],
     [404], None),
    ("post_duplicate_and_unknown_person", _D4_FACOP, None,
     [("POST", "/storage", {"body": _d4_post_body(
         volume_name="alpha-vol", requested_by_uuid=fixture.D3_UNKNOWN_UUID)})], [409], None),
    ("post_bad_expires_on", _D4_FACOP, None,
     [("POST", "/storage", {"body": _d4_post_body(expires_on="garbage")})], [400], None),
    ("post_bare_date_expires_on", _D4_FACOP, None,
     [("POST", "/storage", {"body": _d4_post_body(expires_on="2026-12-25")})], [400], None),
    ("post_expires_on_2099_s1_overwritten", _D4_FACOP, None,
     [("POST", "/storage", {"body": _d4_post_body(expires_on="2099-01-01T00:00:00+00:00")})],
     [200], None),
    ("post_expires_on_2099_s2_kept", _D4_FACOP, None,
     [("POST", "/storage", {"body": _d4_post_body(
         project_uuid=fixture.D4_PROJECT_S2_UUID, expires_on="2099-01-01T00:00:00+00:00")})],
     [200], None),
    ("post_site_list_omitted", _D4_FACOP, None,
     [("POST", "/storage", {"body": _d4_post_body(site_list=...)})], [200], None),
    ("post_site_list_empty", _D4_FACOP, None,
     [("POST", "/storage", {"body": _d4_post_body(site_list=[])})], [200], None),
    ("post_site_list_dupes", _D4_FACOP, None,
     [("POST", "/storage", {"body": _d4_post_body(site_list=["RENC", "RENC", "NOPE", "renc"])})],
     [200], None),
    ("post_size_0_is_null", _D4_FACOP, None,
     [("POST", "/storage", {"body": _d4_post_body(volume_size_gb=0)})], [200], None),
    ("post_size_omitted", _D4_FACOP, None,
     [("POST", "/storage", {"body": _d4_post_body(volume_size_gb=...)})], [200], None),
    ("post_size_negative", _D4_FACOP, None,
     [("POST", "/storage", {"body": _d4_post_body(volume_size_gb=-5)})], [200], None),
    ("post_five_spaces", _D4_FACOP, None,
     [("POST", "/storage", {"body": _d4_post_body(volume_name="     ")})], [200], None),
    ("post_retired_project", _D4_FACOP, None,
     [("POST", "/storage", {"body": _d4_post_body(project_uuid=fixture.D4_PROJECT_S3_UUID)})],
     [200], None),
    ("post_extra_key", _D4_FACOP, None,
     [("POST", "/storage", {"body": _d4_post_body(bogus=1)})], [200], None),
    ("post_env_storage_operator", None, _D4_ENV_STORAGE_OPERATOR,
     [("POST", "/storage", {"body": _d4_post_body(volume_name="a-static-op-vol")})], [200], None),
    ("post_managed_storage_operator", None, fixture.D4_MANAGED_STORAGE_OPERATOR_TOKEN,
     [("POST", "/storage", {"body": _d4_post_body(volume_name="a-managed-op-vol")})], [200], None),
    ("post_managed_scoped_out", None, fixture.D4_MANAGED_STORAGE_OPERATOR_SCOPED_TOKEN,
     [("POST", "/storage", {"body": _d4_post_body()})], [401], None),
    ("post_cm_operator", None, _D4_CM_OPERATOR_TOKEN,
     [("POST", "/storage", {"body": _d4_post_body(volume_name="a-cm-facop-vol")})], [200], None),
    ("post_cm_member", None, _D4_CM_MEMBER_TOKEN,
     [("POST", "/storage", {"body": _d4_post_body()})], [403], None),
    # int32 overflow: jsonschema and strict pydantic both pass 2**31, the
    # PG integer column does not -- a 500 on both stacks, nothing persisted
    ("post_size_int32_overflow", _D4_FACOP, None,
     [("POST", "/storage", {"body": _d4_post_body(volume_size_gb=_D4_INT32_OVERFLOW)})],
     [500], None),
    ("post_env_readonly", None, _D4_ENV_READONLY,
     [("POST", "/storage", {"body": _d4_post_body()})], [403], None),
    ("post_managed_services", None, fixture.SERVICES_TOKEN,
     [("POST", "/storage", {"body": _d4_post_body()})], [403], None),
    ("post_member", _D4_MEMBER, None,
     [("POST", "/storage", {"body": _d4_post_body()})], [403], None),
    ("post_facview", _D4_FACVIEW, None,
     [("POST", "/storage", {"body": _d4_post_body()})], [403], None),
    ("post_inactive", fixture.SUBS[fixture.INACTIVE_UUID], None,
     [("POST", "/storage", {"body": _d4_post_body()})], [403], None),
    ("post_unknown_sub", fixture.UNKNOWN_SUB, None,
     [("POST", "/storage", {"body": _d4_post_body()})], [403], None),
    ("post_anon_valid", None, None,
     [("POST", "/storage", {"body": _d4_post_body()})], [401], None),
    ("post_anon_short_name", None, None,
     [("POST", "/storage", {"body": _d4_post_body(volume_name="abcd")})], [400], None),
    ("post_inactive_short_name", fixture.SUBS[fixture.INACTIVE_UUID], None,
     [("POST", "/storage", {"body": _d4_post_body(volume_name="abcd")})], [400], None),
    ("post_anon_empty_object", None, None,
     [("POST", "/storage", {"body": {}})], [400], None),
    ("post_anon_null_site_list", None, None,
     [("POST", "/storage", {"body": _d4_post_body(site_list=None)})], [400], None),
    ("post_anon_size_string", None, None,
     [("POST", "/storage", {"body": _d4_post_body(volume_size_gb="ten")})], [400], None),
    ("post_anon_size_bool", None, None,
     [("POST", "/storage", {"body": _d4_post_body(volume_size_gb=True)})], [400], None),
    ("post_facop_no_body", _D4_FACOP, None,
     [("POST", "/storage", {"raw": b""})], [400], None),
    ("post_facop_text_plain", _D4_FACOP, None,
     [("POST", "/storage", {"raw": b"not json", "content_type": "text/plain"})], [415], None),
    ("post_facop_bad_json", _D4_FACOP, None,
     [("POST", "/storage", {"raw": b"{not json", "content_type": "application/json"})], [400], None),
    ("post_facop_json_null", _D4_FACOP, None,
     [("POST", "/storage", {"raw": b"null", "content_type": "application/json"})], [400], None),
    ("post_facop_json_string", _D4_FACOP, None,
     [("POST", "/storage", {"raw": b'"abc"', "content_type": "application/json"})], [400], None),
    # --- PATCH (parity-cases §6)
    ("patch_empty_object_quirk", _D4_FACOP, None, [("PATCH", _D4_PATCH, {"body": {}})], [200], None),
    ("patch_bogus_key", _D4_FACOP, None, [("PATCH", _D4_PATCH, {"body": {"bogus": 1}})], [200], None),
    ("patch_active_false", _D4_FACOP, None,
     [("PATCH", _D4_PATCH, {"body": {"active": False}})], [200], None),
    ("patch_active_true_unchanged", _D4_FACOP, None,
     [("PATCH", _D4_PATCH, {"body": {"active": True}})], [200], None),
    ("patch_expires_on", _D4_FACOP, None,
     [("PATCH", _D4_PATCH, {"body": {"expires_on": "2027-01-15T00:00:00+00:00"}})], [200], None),
    ("patch_expires_on_equal_to_project", _D4_FACOP, None,
     [("PATCH", _D4_PATCH, {"body": {"expires_on": "2027-03-01T00:00:00"}})], [200], None),
    ("patch_expires_on_one_second_over", _D4_FACOP, None,
     [("PATCH", _D4_PATCH, {"body": {"expires_on": "2027-03-01T00:00:01"}})], [400], None),
    ("patch_expires_on_garbage_nop", _D4_FACOP, None,
     [("PATCH", _D4_PATCH, {"body": {"expires_on": "garbage"}})], [200], None),
    ("patch_expires_on_bare_date_nop", _D4_FACOP, None,
     [("PATCH", _D4_PATCH, {"body": {"expires_on": "2026-11-11"}})], [200], None),
    ("patch_expires_on_s2_unbounded", _D4_FACOP, None,
     [("PATCH", _D4_S + fixture.D4_STG_BETA, {"body": {"expires_on": "2099-01-01T00:00:00+00:00"}})],
     [200], None),
    ("patch_expires_on_s3_bounded_by_past", _D4_FACOP, None,
     [("PATCH", _D4_S + fixture.D4_STG_RETIRED, {"body": {"expires_on": "2027-01-01T00:00:00+00:00"}})],
     [400], None),
    ("patch_site_list_empty", _D4_FACOP, None,
     [("PATCH", _D4_PATCH, {"body": {"site_list": []}})], [200], None),
    ("patch_site_list_reordered_same_set", _D4_FACOP, None,
     [("PATCH", _D4_PATCH, {"body": {"site_list": ["UKY", "RENC"]}})], [200], None),
    ("patch_site_list_empty_then_reversed", _D4_FACOP, None,
     [("PATCH", _D4_PATCH, {"body": {"site_list": []}}),
      ("PATCH", _D4_PATCH, {"body": {"site_list": ["UKY", "RENC"]}}),
      ("PATCH", _D4_PATCH, {"body": {"site_list": ["RENC", "UKY"]}})], [200, 200, 200], None),
    ("patch_site_list_dupes", _D4_FACOP, None,
     [("PATCH", _D4_PATCH, {"body": {"site_list": ["RENC", "RENC", "NOPE", "renc"]}})], [200], None),
    ("patch_size_0", _D4_FACOP, None, [("PATCH", _D4_PATCH, {"body": {"volume_size_gb": 0}})], [200], None),
    ("patch_size_negative", _D4_FACOP, None,
     [("PATCH", _D4_PATCH, {"body": {"volume_size_gb": -1}})], [200], None),
    ("patch_size_unchanged", _D4_FACOP, None,
     [("PATCH", _D4_PATCH, {"body": {"volume_size_gb": 70}})], [200], None),
    ("patch_name_same", _D4_FACOP, None,
     [("PATCH", _D4_PATCH, {"body": {"volume_name": "patch-vol"}})], [200], None),
    ("patch_name_new", _D4_FACOP, None,
     [("PATCH", _D4_PATCH, {"body": {"volume_name": "patch-vol-2"}})], [200], None),
    ("patch_name_other_projects_name", _D4_FACOP, None,
     [("PATCH", _D4_PATCH_DUP, {"body": {"volume_name": "beta-vol"}})], [200], None),
    ("patch_all_five_fields", _D4_FACOP, None,
     [("PATCH", _D4_PATCH, {"body": {
         "active": True, "expires_on": "2027-02-02T00:00:00+00:00", "site_list": ["MAX"],
         "volume_name": "patch-vol-final", "volume_size_gb": 77}})], [200], None),
    ("patch_duplicate_name_alone", _D4_FACOP, None,
     [("PATCH", _D4_PATCH_DUP, {"body": {"volume_name": "alpha-vol"}})], [409], None),
    ("patch_duplicate_name_after_other_fields"
     "[legacy:active,expires_on,site_list committed + 3 lines|port:untouched, 0 lines]",
     _D4_FACOP, None,
     [("PATCH", _D4_PATCH_DUP, {"body": {
         "active": False, "expires_on": "2027-01-01T00:00:00+00:00", "site_list": ["STAR"],
         "volume_name": "alpha-vol", "volume_size_gb": 99}})], [409], "duplicate_after_fields"),
    ("patch_partial_commit_expires_on_400"
     "[legacy:active=False committed + 1 line|port:untouched, 0 lines]",
     _D4_FACOP, None,
     [("PATCH", _D4_PATCH, {"body": {
         "active": False, "expires_on": "2028-01-01T00:00:00+00:00", "site_list": ["RENC", "LBNL"],
         "volume_name": "patch-vol-renamed", "volume_size_gb": 71}})], [400], "partial_commit"),
    ("patch_unknown_uuid", _D4_FACOP, None,
     [("PATCH", _D4_S + fixture.D4_STG_UNKNOWN, {"body": {"active": False}})], [404], None),
    ("patch_upper_uuid", _D4_FACOP, None,
     [("PATCH", _D4_PATCH.upper(), {"body": {"active": False}})], [404], None),
    ("patch_inactive_row", _D4_FACOP, None,
     [("PATCH", _D4_S + fixture.D4_STG_INACTIVE, {"body": {"volume_size_gb": 31}})], [200], None),
    ("patch_orphan_row", _D4_FACOP, None,
     [("PATCH", _D4_S + fixture.D4_STG_ORPHAN, {"body": {"volume_size_gb": 61}})], [200], None),
    ("patch_env_storage_operator", None, _D4_ENV_STORAGE_OPERATOR,
     [("PATCH", _D4_PATCH, {"body": {"volume_size_gb": 78}})], [200], None),
    ("patch_managed_storage_operator", None, fixture.D4_MANAGED_STORAGE_OPERATOR_TOKEN,
     [("PATCH", _D4_PATCH, {"body": {"volume_size_gb": 79}})], [200], None),
    ("patch_managed_scoped_out", None, fixture.D4_MANAGED_STORAGE_OPERATOR_SCOPED_TOKEN,
     [("PATCH", _D4_PATCH, {"body": {"volume_size_gb": 79}})], [401], None),
    ("patch_cm_operator", None, _D4_CM_OPERATOR_TOKEN,
     [("PATCH", _D4_PATCH, {"body": {"volume_size_gb": 80}})], [200], None),
    ("patch_cm_member", None, _D4_CM_MEMBER_TOKEN,
     [("PATCH", _D4_PATCH, {"body": {"volume_size_gb": 81}})], [403], None),
    ("patch_size_int32_overflow_alone", _D4_FACOP, None,
     [("PATCH", _D4_PATCH, {"body": {"volume_size_gb": _D4_INT32_OVERFLOW}})], [500], None),
    # the THIRD half-commit class (17e-3 review): a non-IntegrityError
    # failure at the commit AFTER an earlier field's own commit -- legacy's
    # block-5 except swallows the DataError, then the response path 500s on
    # the PendingRollbackError with the earlier field persisted
    ("patch_active_then_size_int32_overflow"
     "[legacy:active=False committed + 1 line, 500|port:untouched, 0 lines, 500]",
     _D4_FACOP, None,
     [("PATCH", _D4_PATCH, {"body": {"active": False, "volume_size_gb": _D4_INT32_OVERFLOW}})],
     [500], "overflow_after_active"),
    ("patch_sites_then_size_int32_overflow"
     "[legacy:site_list=['STAR'] committed + 1 line, 500|port:untouched, 0 lines, 500]",
     _D4_FACOP, None,
     [("PATCH", _D4_PATCH, {"body": {"site_list": ["STAR"], "volume_size_gb": _D4_INT32_OVERFLOW}})],
     [500], "overflow_after_sites"),
    ("patch_member", _D4_MEMBER, None,
     [("PATCH", _D4_PATCH, {"body": {"volume_size_gb": 81}})], [403], None),
    ("patch_env_readonly", None, _D4_ENV_READONLY,
     [("PATCH", _D4_PATCH, {"body": {"volume_size_gb": 81}})], [403], None),
    ("patch_anon_empty_object", None, None, [("PATCH", _D4_PATCH, {"body": {}})], [401], None),
    ("patch_anon_short_name", None, None,
     [("PATCH", _D4_PATCH, {"body": {"volume_name": "abcd"}})], [400], None),
    ("patch_anon_null_fields", None, None,
     [("PATCH", _D4_PATCH, {"body": {"site_list": None}}),
      ("PATCH", _D4_PATCH, {"body": {"volume_name": None}}),
      ("PATCH", _D4_PATCH, {"body": {"volume_size_gb": None}}),
      ("PATCH", _D4_PATCH, {"body": {"active": None}})], [400, 400, 400, 400], None),
    ("patch_anon_active_yes", None, None,
     [("PATCH", _D4_PATCH, {"body": {"active": "yes"}})], [400], None),
    ("patch_anon_unknown_uuid_short_name", None, None,
     [("PATCH", _D4_S + fixture.D4_STG_UNKNOWN, {"body": {"volume_name": "abcd"}})], [400], None),
    ("patch_facop_no_body", _D4_FACOP, None, [("PATCH", _D4_PATCH, {"raw": b""})], [400], None),
    ("patch_facop_text_plain", _D4_FACOP, None,
     [("PATCH", _D4_PATCH, {"raw": b"not json", "content_type": "text/plain"})], [415], None),
    # --- DELETE (parity-cases §7)
    ("delete_normal_then_again", _D4_FACOP, None,
     [("DELETE", _D4_S + fixture.D4_STG_DEL_NORMAL, {}),
      ("DELETE", _D4_S + fixture.D4_STG_DEL_NORMAL, {})], [200, 404], None),
    ("delete_orphan_unheld", _D4_FACOP, None,
     [("DELETE", _D4_S + fixture.D4_STG_ORPHAN, {})], [200], None),
    ("delete_unknown", _D4_FACOP, None,
     [("DELETE", _D4_S + fixture.D4_STG_UNKNOWN, {})], [404], None),
    ("delete_upper", _D4_FACOP, None,
     [("DELETE", _D4_S + fixture.D4_STG_DEL_FACOP.upper(), {})], [404], None),
    ("delete_inactive_row", _D4_FACOP, None,
     [("DELETE", _D4_S + fixture.D4_STG_INACTIVE, {})], [200], None),
    ("delete_retired_inactive_row", _D4_FACOP, None,
     [("DELETE", _D4_S + fixture.D4_STG_RETIRED_INACT, {})], [200], None),
    ("delete_expired_env_storage_operator", None, _D4_ENV_STORAGE_OPERATOR,
     [("DELETE", _D4_S + fixture.D4_STG_EXPIRED, {})], [200], None),
    ("delete_managed_storage_operator", None, fixture.D4_MANAGED_STORAGE_OPERATOR_TOKEN,
     [("DELETE", _D4_S + fixture.D4_STG_DEL_MANAGED, {})], [200], None),
    ("delete_managed_scoped_out", None, fixture.D4_MANAGED_STORAGE_OPERATOR_SCOPED_TOKEN,
     [("DELETE", _D4_S + fixture.D4_STG_DEL_MANAGED, {})], [401], None),
    ("delete_cm_operator", None, _D4_CM_OPERATOR_TOKEN,
     [("DELETE", _D4_S + fixture.D4_STG_DEL_CM, {})], [200], None),
    ("delete_cm_member", None, _D4_CM_MEMBER_TOKEN,
     [("DELETE", _D4_S + fixture.D4_STG_DEL_CM, {})], [403], None),
    ("delete_member", _D4_MEMBER, None,
     [("DELETE", _D4_S + fixture.D4_STG_DEL_FACOP, {})], [403], None),
    ("delete_facview", _D4_FACVIEW, None,
     [("DELETE", _D4_S + fixture.D4_STG_DEL_FACOP, {})], [403], None),
    ("delete_env_readonly", None, _D4_ENV_READONLY,
     [("DELETE", _D4_S + fixture.D4_STG_DEL_FACOP, {})], [403], None),
    ("delete_anon", None, None, [("DELETE", _D4_S + fixture.D4_STG_DEL_FACOP, {})], [401], None),
]


def _d4_remove_born(db, flask_app, born_uuids):
    """A POST under a non-seeded name leaves a fresh row restore_storage_world
    does not touch (its contract); the case that made it removes it."""
    from sqlalchemy import text

    if not born_uuids:
        return
    with flask_app.app_context():
        ids = [
            r[0]
            for r in db.session.execute(
                text("SELECT id FROM storage WHERE uuid = ANY(:u)"), {"u": list(born_uuids)}
            )
        ]
        for sql in (
            "DELETE FROM projects_storage WHERE storage_id = ANY(:i)",
            "DELETE FROM storage_sites WHERE storage_id = ANY(:i)",
            "DELETE FROM storage WHERE id = ANY(:i)",
        ):
            db.session.execute(text(sql), {"i": ids})
        db.session.commit()


def _d4_observe_sequence(spike, is_pilot, sub, token, requests):
    """Run one case's requests on one stack, each through the oracle; return
    the observations plus the header contract of each response."""
    from swagger_server.database.db import db

    connexion_client, pilot_client, flask_app, _pilot_app = spike
    client = pilot_client if is_pilot else connexion_client
    out = []
    for method, path, kwargs in requests:
        headers = {}

        def _one():
            status, hdrs, raw = _d4_call(client, is_pilot, method, path, sub, token, **kwargs)
            headers.update(golden.contract_headers(hdrs))
            return status, raw

        obs = _oracle.observe(db, _one, flask_app=flask_app)
        out.append((obs, dict(headers)))
    return out


def _d4_run_write_case(spike, sub, token, requests):
    """Legacy first, restore, then the port, restore -- so both stacks see
    the seeded world; born rows are removed before each restore."""
    from swagger_server.database.db import db

    _c, _p, flask_app, _a = spike
    legacy = _d4_observe_sequence(spike, False, sub, token, requests)
    _d4_remove_born(db, flask_app, set().union(*(o.born_uuids for o, _h in legacy)))
    fixture.restore_storage_world(db, flask_app)
    port = _d4_observe_sequence(spike, True, sub, token, requests)
    _d4_remove_born(db, flask_app, set().union(*(o.born_uuids for o, _h in port)))
    fixture.restore_storage_world(db, flask_app)
    return legacy, port


@pytest.mark.parametrize("indent", [0, 2])
@pytest.mark.parametrize(
    "case_id, sub, token, requests, expected, deviation",
    _D4_WRITE_CASES,
    ids=[c[0] for c in _D4_WRITE_CASES],
)
def test_storage_write_cases_ab(spike_clients, monkeypatch, indent, case_id, sub, token,
                                requests, expected, deviation):
    """Each write case on both stacks through the state oracle: status,
    masked body md5, header contract, persisted state diff and audit lines
    must agree -- except on the two NAMED deviations, where the legacy
    half-commit and the port's untouched world are asserted exactly (the
    response bytes still identical)."""
    with _d4_indent(monkeypatch, indent):
        legacy, port = _d4_run_write_case(spike_clients, sub, token, requests)
    assert [o.status for o, _h in legacy] == expected, (
        case_id, [(o.status, o.body_bytes[:200]) for o, _h in legacy])
    for step, ((l_obs, l_headers), (p_obs, p_headers)) in enumerate(zip(legacy, port)):
        assert l_headers == p_headers, (case_id, step, l_headers, p_headers)
        differences = _oracle.compare_observations(l_obs, p_obs)
        facets = _oracle.facet_names(differences)
        if deviation is None:
            assert differences == [], (case_id, step, differences)
            continue
        # the deviation: bytes identical, state and lines differ exactly so
        assert facets == ["state_diff", "metrics_lines"], (case_id, differences)
        assert l_obs.body_bytes == p_obs.body_bytes, case_id
        assert p_obs.state_diff == {} and p_obs.metrics_lines == [], (
            "the port persisted something on an error path", p_obs.state_diff, p_obs.metrics_lines)
        target = requests[0][1].rsplit("/", 1)[-1]
        line = "Storage event stg:{0} modify '{{0}}' by usr:{1}".format(target, fixture.FACILITY_UUID)
        if deviation == "overflow_after_sites":
            assert l_obs.status == 500 and b"An internal server error occurred." in l_obs.body_bytes
            assert set(l_obs.state_diff) == {"storage_sites"}, l_obs.state_diff
            assert _oracle._site_names(l_obs.state_diff["storage_sites"]["changed"][target][1]) == ["STAR"]
            assert l_obs.metrics_lines == [line.format("site_list=['STAR']")]
            continue
        changed = l_obs.state_diff["storage"]["changed"][target]
        if deviation in ("partial_commit", "overflow_after_active"):
            assert l_obs.status == (400 if deviation == "partial_commit" else 500)
            assert changed["active"] == (True, False)
            assert set(changed) - _oracle.STAMP_COLUMNS == {"active"}, changed
            assert set(l_obs.state_diff) == {"storage"}, l_obs.state_diff
            assert l_obs.metrics_lines == [line.format("active=False")]
        else:
            assert set(changed) - _oracle.STAMP_COLUMNS == {"active", "expires_on"}, changed
            assert "volume_size_gb" not in changed and "volume_name" not in changed
            assert _oracle._site_names(l_obs.state_diff["storage_sites"]["changed"][target][1]) == ["STAR"]
            assert [m.split("modify ")[1].split(" by")[0] for m in l_obs.metrics_lines] == [
                "'active=False'", "'expires_on=2027-01-01 00:00:00+00:00'", "'site_list=['STAR']'"]
    # the port's one-transaction writes also leave the stamp legacy does not:
    # modified_by_uuid is untouched on PATCH by both (17e-2 measured)
    for o, _h in port:
        for cols in o.state_diff.get("storage", {}).get("changed", {}).values():
            assert "modified_by_uuid" not in cols, (case_id, cols)


def test_storage_write_case_table_is_non_vacuous(spike_clients):
    """The write matrix reaches every status class and both actor labels."""
    statuses = {s for _i, _s, _t, _r, expected, _d in _D4_WRITE_CASES for s in expected}
    assert statuses == {200, 400, 401, 403, 404, 409, 415, 500}
    # the half-commit CLASS (parity-cases §15.1): every legacy failure after
    # an earlier field's commit -- the expires_on 400, the volume_name 409,
    # the int32-overflow 500 after active and after site_list
    deviations = sorted(c[5] for c in _D4_WRITE_CASES if c[5])
    assert deviations == [
        "duplicate_after_fields",
        "overflow_after_active",
        "overflow_after_sites",
        "partial_commit",
    ], deviations
    assert any(t in (_D4_CM_OPERATOR_TOKEN, _D4_CM_MEMBER_TOKEN) for _i, _s, t, _r, _e, _d in _D4_WRITE_CASES)


def test_storage_post_bodies_and_lines_ab(spike_clients):
    """The POST 200 shapes, asserted on legacy (not just agreed): the
    project's expiry overrides the request's on S1 and is kept on S2, size 0
    stores NULL, the site dupes collapse, the env token stores NULL and
    labels itself, the managed token stores its uuid, and the two audit
    lines come in create / modify-add order."""
    from swagger_server.database.db import db

    _c, _p, flask_app, _a = spike_clients
    world = _oracle.snapshot_storage_state(db, flask_app)
    s1_expiry = world["storage"][fixture.D4_STG_ALPHA]["expires_on"].replace(month=3, day=1)
    cases = [
        ("s1", _D4_FACOP, None, _d4_post_body(expires_on="2099-01-01T00:00:00+00:00")),
        ("s2", _D4_FACOP, None, _d4_post_body(
            project_uuid=fixture.D4_PROJECT_S2_UUID, expires_on="2099-01-01T00:00:00+00:00")),
        ("size0", _D4_FACOP, None, _d4_post_body(volume_size_gb=0)),
        ("dupes", _D4_FACOP, None, _d4_post_body(site_list=["RENC", "RENC", "NOPE", "renc"])),
        ("env", None, _D4_ENV_STORAGE_OPERATOR, _d4_post_body(volume_name="a-static-op-vol")),
        ("managed", None, fixture.D4_MANAGED_STORAGE_OPERATOR_TOKEN,
         _d4_post_body(volume_name="a-managed-op-vol")),
        ("cm", None, _D4_CM_OPERATOR_TOKEN, _d4_post_body(volume_name="a-cm-facop-vol")),
    ]
    for name, sub, token, body in cases:
        legacy, port = _d4_run_write_case(
            spike_clients, sub, token, [("POST", "/storage", {"body": body})])
        for label, (obs, _h) in (("legacy", legacy[0]), ("port", port[0])):
            assert obs.status == 200, (name, label, obs.body_bytes[:300])
            (uuid,) = obs.born_uuids
            row = obs.state_diff["storage"]["added"][uuid]
            one = json.loads(obs.body_bytes)["results"][0]
            assert one["uuid"] == uuid and row["active"] is True
            if name == "s1":
                assert row["expires_on"] == s1_expiry
                assert one["expires_on"] == "2027-03-01 00:00:00+00:00"
            if name == "s2":
                assert one["expires_on"] == "2099-01-01 00:00:00+00:00"
            if name == "size0":
                # NULL in the row; absent at indent 0, an explicit null at 2
                assert row["volume_size_gb"] is None and one.get("volume_size_gb") is None
                assert ("volume_size_gb" in one) == (
                    os.environ.get("CORE_API_JSON_RESPONSE_INDENT") != "0"
                )
            if name == "dupes":
                assert one["site_list"] == ["RENC", "NOPE", "renc"]
            if name == "env":
                assert row["created_by_uuid"] is None and row["modified_by_uuid"] is None
                assert obs.metrics_lines[0].endswith(" by tok:env-storage-operator")
            if name == "managed":
                assert row["created_by_uuid"] == fixture.D4_MANAGED_STORAGE_OPERATOR_UUID
                assert obs.metrics_lines[0].endswith(
                    " by tok:" + fixture.D4_MANAGED_STORAGE_OPERATOR_UUID)
            if sub or name == "cm":
                assert row["created_by_uuid"] == fixture.FACILITY_UUID
                assert obs.metrics_lines[0].endswith(" by usr:" + fixture.FACILITY_UUID)
            assert [m.split(" ")[3] for m in obs.metrics_lines] == ["create", "modify-add"], (
                name, label, obs.metrics_lines)
            assert (fixture.D4_PROJECT_S1_UUID if name != "s2" else fixture.D4_PROJECT_S2_UUID,
                    uuid) in obs.state_diff["projects_storage"]["added"]


def test_storage_patch_audit_lines_in_legacy_order_ab(spike_clients):
    """The audit lines of a successful PATCH, asserted on legacy and
    byte-identical on the port: the `{}` quirk (one volume_size_gb line for
    nothing), the per-field lines in active / expires_on / site_list /
    volume_name / volume_size_gb order, the site_list value as a Python
    list repr of the sites AFTER the diff in id order."""
    label = "usr:" + fixture.FACILITY_UUID
    stg = fixture.D4_PATCH_TARGET_UUID
    expectations = [
        ({}, ["modify 'volume_size_gb=70'"]),
        ({"active": True}, ["modify 'active=True'", "modify 'volume_size_gb=70'"]),
        ({"expires_on": "garbage"}, ["modify 'volume_size_gb=70'"]),
        ({"site_list": ["RENC", "RENC", "NOPE", "renc"]},
         ["modify 'site_list=['RENC', 'NOPE', 'renc']'", "modify 'volume_size_gb=70'"]),
        ({"active": True, "expires_on": "2027-02-02T00:00:00+00:00", "site_list": ["MAX"],
          "volume_name": "patch-vol-final", "volume_size_gb": 77},
         ["modify 'active=True'", "modify 'expires_on=2027-02-02 00:00:00+00:00'",
          "modify 'site_list=['MAX']'", "modify 'volume_name=patch-vol-final'",
          "modify 'volume_size_gb=77'"]),
    ]
    for body, verbs in expectations:
        legacy, port = _d4_run_write_case(
            spike_clients, _D4_FACOP, None, [("PATCH", _D4_PATCH, {"body": body})])
        want = ["Storage event stg:{0} {1} by {2}".format(stg, v, label) for v in verbs]
        assert legacy[0][0].metrics_lines == want, (body, legacy[0][0].metrics_lines)
        assert port[0][0].metrics_lines == want, (body, port[0][0].metrics_lines)


def test_storage_statement_counts_are_flat(spike_clients):
    """The port's list plan does not grow with the page: legacy storage_get
    is 8N + 5 (13 / 45 / 133 at limit 1 / 5 / 16 as the operator,
    parity-cases §9); the port costs the same at every limit. Pinned as
    EQUALITIES on the port's own counts (measured 2026-10-20 on port_p,
    identity path included): the operator's list 7 at any limit (2 identity
    -- person + roles -- then the page, its sites, the count, the projects,
    the requesters), a member's or non-member's 8 (+ the one membership
    statement), the env storage_operator's 5 (no person, no membership), the
    promoted env readonly's 7 (the promotion's person + roles replace the
    cookie's), the project filter 8 (+ the project lookup), the detail 6 as
    the operator / 7 as a member, the sites list 0 for a cookie and 1 for a
    managed token (its row lookup; the last_used_at stamp is a second
    session on the same engine, counted on both stacks alike).
    """
    connexion_client, pilot_client, flask_app, pilot_app = spike_clients
    from swagger_server.database.db import db

    pilot_engine = pilot_app.state.engine.sync_engine
    with flask_app.app_context():
        legacy_engine = db.engine

    def measure(path, sub=None, token=None):
        def pilot_call():
            return _d4_call(pilot_client, True, "GET", path, sub, token)

        def legacy_call():
            return _d4_call(connexion_client, False, "GET", path, sub, token)

        pilot_call()
        legacy_call()
        return {
            "pilot": _count_sql(pilot_engine, pilot_call),
            "connexion": _count_sql(legacy_engine, legacy_call),
            "status": pilot_call()[0],
        }

    member = _D4_MEMBER
    nonmember = fixture.D4_SUBS[fixture.D4_NONMEMBER_UUID]
    counts = {
        "list_1": measure("/storage?limit=1", _D4_FACOP),
        "list_5": measure("/storage?limit=5", _D4_FACOP),
        "list_16": measure("/storage?limit=16", _D4_FACOP),
        "list_16_member": measure("/storage?limit=16", member),
        "list_16_nonmember": measure("/storage?limit=16", nonmember),
        "list_5_env_op": measure("/storage?limit=5", token=_D4_ENV_STORAGE_OPERATOR),
        "list_5_env_readonly": measure("/storage?limit=5", token=_D4_ENV_READONLY),
        "list_s1": measure("/storage?project_uuid=" + _D4_S1 + "&limit=200", _D4_FACOP),
        "uuid_facop": measure(_D4_S + fixture.D4_STG_ALPHA, _D4_FACOP),
        "uuid_member": measure(_D4_S + fixture.D4_STG_ALPHA, member),
        "sites": measure("/storage/sites", member),
        "sites_managed": measure("/storage/sites", token=fixture.SERVICES_TOKEN),
    }
    assert all(c["status"] == 200 for c in counts.values()), counts
    legacy = {k: v["connexion"] for k, v in counts.items()}
    pilot = {k: v["pilot"] for k, v in counts.items()}
    # the documented legacy baseline (parity-cases §9: 8N + 5)
    assert (legacy["list_1"], legacy["list_5"], legacy["list_16"]) == (13, 45, 133), legacy
    assert legacy["uuid_facop"] == 12 and legacy["sites"] == 0, legacy
    # the port: flat in N, and the exact numbers
    measured = json.dumps({"legacy": legacy, "pilot": pilot}, sort_keys=True)
    assert pilot["list_1"] == pilot["list_5"] == pilot["list_16"] == 7, measured
    assert pilot["list_s1"] == 8, measured  # + the project lookup
    assert pilot["list_16_member"] == 8 and pilot["list_16_nonmember"] == 8, measured
    assert pilot["list_5_env_op"] == 5, measured
    assert pilot["list_5_env_readonly"] == 7, measured  # the promotion, no membership
    assert pilot["uuid_facop"] == 6 and pilot["uuid_member"] == 7, measured
    assert pilot["sites"] == 0 and pilot["sites_managed"] == 1, measured
    # the legacy member/non-member/token counts of parity-cases §9 hold too
    assert (legacy["list_16_member"], legacy["list_16_nonmember"]) == (131, 101), measured
    assert (legacy["list_5_env_op"], legacy["list_5_env_readonly"]) == (42, 45), measured
    assert legacy["list_s1"] == 115 and legacy["sites_managed"] == 1, measured


# --- 17e-4: storage identity matrix ---------------------------------------
# The 17d-4 credential matrix (docs/step17-17d-evidence.md §3), adapted to
# the storage domain, x the six storage operations, on both stacks at indent
# 0 AND 2: reads direct (status + header contract + raw bytes), writes
# through the state oracle with the world restored between the stacks
# (status, raw bytes where the request bore no row, masked body otherwise,
# state diff, audit lines). Every cell also records, per stack, the
# last_used_at stamp ATTEMPTS and the AUTHN audit lines, so the
# stamp/AUTHN table is measured on the same requests the bytes are.
# Parity-cases §16 is the record.

import re as _d4m_re  # noqa: E402

_D4M_OPS = (
    ("storage_get", "GET", "/storage?limit=5", {}),
    ("storage_uuid_get", "GET", _D4_S + fixture.D4_STG_ALPHA, {}),
    ("storage_sites_get", "GET", "/storage/sites", {}),
    ("storage_post", "POST", "/storage", {"body": _d4_post_body(volume_name="e4-matrix-vol")}),
    ("storage_uuid_patch", "PATCH", _D4_PATCH, {"body": {"volume_size_gb": 71}}),
    ("storage_uuid_delete", "DELETE", _D4_S + fixture.D4_STG_DEL_NORMAL, {}),
)
_D4M_WRITE_OPS = {"storage_post", "storage_uuid_patch", "storage_uuid_delete"}

_D4M_EXPIRED_TOKEN = "fabt_00000000000000b9_pilotstorageexpiredsecret"
_D4M_EXPIRED_UUID = "e5000000-0000-4000-8000-0000000000c9"
_D4M_OTHER_KEY, _D4M_OTHER_JWK = _d4_make_keypair()


def _d4m_mint(private_key, sub, name, aud="cilogon:/client_id/step17e3", hours=6):
    """A CM user JWT with a chosen audience and lifetime (negative = expired)."""
    import jwt as pyjwt
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    return pyjwt.encode(
        {
            "aud": aud,
            "email": "cm-user@example.org",
            "family_name": "User",
            "given_name": "CM",
            "iss": "https://cilogon.org",
            "name": name,
            "sub": sub,
            "iat": now - timedelta(hours=abs(hours) + 1),
            "exp": now + timedelta(hours=hours),
        },
        private_key,
        algorithm="RS256",
    )


_D4M_CM_REVOKED = _d4m_mint(_D4_CM_PRIVATE_KEY, _D4_FACOP, "CM Revoked Facop")
# 17e-4 review: a managed storage_operator scoped to ["storage_post"] (the
# matrix's slot 9: 17d-4's "readonly scoped elsewhere" is the same class as
# slot 8 for storage) and one whose allowed_operations is the EMPTY array
# (malformed: fails closed with reason invalid-allowed-operations). Both
# storage_operator class, so a fail-open would show as a 200 write.
_D4M_POST_SCOPED_TOKEN = "fabt_00000000000000ba_pilotstoragepostscopedsecret"
_D4M_POST_SCOPED_UUID = "e5000000-0000-4000-8000-0000000000ca"
_D4M_EMPTY_SCOPE_TOKEN = "fabt_00000000000000bb_pilotstorageemptyscopesecret"
_D4M_EMPTY_SCOPE_UUID = "e5000000-0000-4000-8000-0000000000cb"
# check_service_tokens_allowed_operations refuses [] on a migrated schema, so
# the [] row is the shape a row older than the constraint would have (the
# fixture re-adds the check NOT VALID around it); [" "] is the malformed
# shape the constraint does admit. Both reason invalid-allowed-operations.
_D4M_BLANK_SCOPE_TOKEN = "fabt_00000000000000bc_pilotstorageblankscopesecret"
_D4M_BLANK_SCOPE_UUID = "e5000000-0000-4000-8000-0000000000cc"
_D4M_SCOPE_CHECK = (
    "ALTER TABLE service_tokens ADD CONSTRAINT check_service_tokens_allowed_operations "
    "CHECK (allowed_operations IS NULL OR CASE "
    "WHEN jsonb_typeof(allowed_operations) = 'array' "
    "THEN jsonb_array_length(allowed_operations) > 0 ELSE false END)"
)
_D4M_NONMEMBER = fixture.D4_SUBS[fixture.D4_NONMEMBER_UUID]

# (name, cookie sub or None, bearer token or None) -- the 28 shapes of 17d-4
# in its order (the storage analogue where the people domain named its own
# target: the S1 member stands for the unprivileged member, the S1 owner for
# RICH, the storage_get-scoped storage_operator for the in-scope managed
# row; 17d-4's "readonly scoped elsewhere" is the same class as "scoped out"
# here, so slot 9 is a storage_operator scoped to storage_post), then the probe project's other cookies and four bearer shapes the
# people matrix did not drive (expired and wrong-audience CM tokens, an
# unknown static token, a storage_operator bearer beside a non-member cookie).
_D4M_SHAPES = [
    ("anonymous", None, None),
    ("malformed_bearer", None, "not-a-token"),
    ("env_readonly", None, _D4_ENV_READONLY),
    ("env_services", None, _D4_ENV_SERVICES),
    ("env_storage_operator", None, _D4_ENV_STORAGE_OPERATOR),
    ("managed_readonly_null_scope", None, fixture.READONLY_TOKEN),
    ("managed_storage_operator_scoped_storage_get", None,
     fixture.D4_MANAGED_STORAGE_OPERATOR_SCOPED_TOKEN),
    ("managed_readonly_scoped_out", None, fixture.JT_READONLY_SCOPED_OUT_TOKEN),
    ("managed_storage_operator_scoped_storage_post", None, _D4M_POST_SCOPED_TOKEN),
    ("managed_revoked", None, fixture.REVOKED_TOKEN),
    ("managed_expired", None, _D4M_EXPIRED_TOKEN),
    ("managed_hash_mismatch", None, fixture.D4_MANAGED_STORAGE_OPERATOR_TOKEN[:-4] + "XXXX"),
    ("managed_unknown_id", None, "fabt_0000000000000bad_nosuchtokenanywhere"),
    ("cm_member", None, _D4_CM_MEMBER_TOKEN),
    ("cm_facility_operator", None, _D4_CM_OPERATOR_TOKEN),
    ("cm_revoked_trl", None, _D4M_CM_REVOKED),
    ("cm_bad_signature", None, _d4m_mint(_D4M_OTHER_KEY, _D4_FACOP, "CM Wrong Key")),
    ("cookie_facility_operator", _D4_FACOP, None),
    ("cookie_facility_viewer", _D4_FACVIEW, None),
    ("cookie_member", _D4_MEMBER, None),
    ("cookie_inactive_person", fixture.SUBS[fixture.INACTIVE_UUID], None),
    ("cookie_sub_not_in_db", fixture.UNKNOWN_SUB, None),
    ("cm_owner", None, _d4m_mint(
        _D4_CM_PRIVATE_KEY, fixture.D4_SUBS[fixture.D4_OWNER_UUID], "CM Storage Owner")),
    ("cookie_owner", fixture.D4_SUBS[fixture.D4_OWNER_UUID], None),
    ("managed_services_null_scope", None, fixture.SERVICES_TOKEN),
    ("managed_storage_operator_null_scope", None, fixture.D4_MANAGED_STORAGE_OPERATOR_TOKEN),
    ("readonly_bearer_and_facop_cookie", _D4_FACOP, _D4_ENV_READONLY),
    ("malformed_bearer_and_facop_cookie", _D4_FACOP, "not-a-token"),
    # beyond the 28
    ("cookie_creator", fixture.D4_SUBS[fixture.D4_CREATOR_UUID], None),
    ("cookie_nonmember", _D4M_NONMEMBER, None),
    ("cookie_p1member", fixture.SUBS[fixture.MEMBER_UUID], None),
    ("cm_expired", None, _d4m_mint(_D4_CM_PRIVATE_KEY, _D4_FACOP, "CM Expired", hours=-1)),
    ("cm_wrong_audience", None, _d4m_mint(
        _D4_CM_PRIVATE_KEY, _D4_FACOP, "CM Wrong Aud", aud="https://elsewhere.example.org")),
    ("unknown_static", None, "spike-env-unknown-static-token"),
    ("storage_operator_bearer_and_nonmember_cookie", _D4M_NONMEMBER,
     fixture.D4_MANAGED_STORAGE_OPERATOR_TOKEN),
]

# Expected LEGACY status per op, in _D4M_OPS order (parity-cases §1.1-§1.6
# after 17e-1's corrections, §13). Write authorization is one axis: the
# storage_operator class or an active facility operator; reads add the
# promotion of readonly/services, the members, and the sites list's
# no-person gate.
_D4M_401 = (401,) * 6
_D4M_OPERATOR = (200,) * 6
_D4M_READER = (200, 200, 200, 403, 403, 403)
_D4M_STORAGE_OP = (200, 403, 200, 200, 200, 200)
_D4M_OUTSIDER = (200, 403, 200, 403, 403, 403)  # an empty page, D on the detail
_D4M_NOBODY = (403, 403, 200, 403, 403, 403)  # inactive / unknown: B, sites served
_D4M_EXPECTED = {
    "anonymous": _D4M_401,
    "malformed_bearer": _D4M_401,
    "env_readonly": _D4M_READER,
    "env_services": _D4M_READER,
    "env_storage_operator": _D4M_STORAGE_OP,
    "managed_readonly_null_scope": _D4M_READER,
    # scoped TO storage_get: admitted there as itself, A everywhere else
    "managed_storage_operator_scoped_storage_get": (200, 401, 401, 401, 401, 401),
    "managed_readonly_scoped_out": _D4M_401,
    # scoped TO storage_post: the storage_operator class there, A elsewhere
    "managed_storage_operator_scoped_storage_post": (401, 401, 401, 200, 401, 401),
    "managed_revoked": _D4M_401,
    "managed_expired": _D4M_401,
    "managed_hash_mismatch": _D4M_401,
    "managed_unknown_id": _D4M_401,
    "cm_member": _D4M_READER,
    "cm_facility_operator": _D4M_OPERATOR,
    "cm_revoked_trl": _D4M_401,
    "cm_bad_signature": _D4M_401,
    "cookie_facility_operator": _D4M_OPERATOR,
    "cookie_facility_viewer": _D4M_OUTSIDER,
    "cookie_member": _D4M_READER,
    "cookie_inactive_person": _D4M_NOBODY,
    "cookie_sub_not_in_db": _D4M_NOBODY,
    "cm_owner": _D4M_READER,
    "cookie_owner": _D4M_READER,
    "managed_services_null_scope": _D4M_READER,
    "managed_storage_operator_null_scope": _D4M_STORAGE_OP,
    "readonly_bearer_and_facop_cookie": _D4M_READER,  # the header decided
    "malformed_bearer_and_facop_cookie": _D4M_401,  # the header decided, even malformed
    "cookie_creator": _D4M_READER,
    "cookie_nonmember": _D4M_OUTSIDER,
    "cookie_p1member": _D4M_OUTSIDER,
    "cm_expired": _D4M_401,
    "cm_wrong_audience": _D4M_OPERATOR,  # verify_aud is off on both stacks
    "unknown_static": _D4M_401,
    "storage_operator_bearer_and_nonmember_cookie": _D4M_STORAGE_OP,
}

# The credential classes of the stamp / AUTHN table.
_D4M_ENV = {"env_readonly", "env_services", "env_storage_operator",
            "readonly_bearer_and_facop_cookie"}
_D4M_MANAGED_ACCEPTED = {"managed_readonly_null_scope", "managed_services_null_scope",
                         "managed_storage_operator_null_scope",
                         "storage_operator_bearer_and_nonmember_cookie"}
_D4M_MANAGED_REJECTED = {"managed_readonly_scoped_out",
                         "managed_revoked", "managed_expired", "managed_hash_mismatch",
                         "managed_unknown_id"}

# the actor label every write identity's audit lines carry (asserted on
# both stacks; PATCH/DELETE lines byte-identical, POST lines up to the
# born uuid)
_D4M_LABELS = {
    "cookie_facility_operator": "usr:" + fixture.FACILITY_UUID,
    "cm_facility_operator": "usr:" + fixture.FACILITY_UUID,
    "cm_wrong_audience": "usr:" + fixture.FACILITY_UUID,
    "env_storage_operator": "tok:env-storage-operator",
    "managed_storage_operator_null_scope": "tok:" + fixture.D4_MANAGED_STORAGE_OPERATOR_UUID,
    "storage_operator_bearer_and_nonmember_cookie":
        "tok:" + fixture.D4_MANAGED_STORAGE_OPERATOR_UUID,
    "managed_storage_operator_scoped_storage_post": "tok:" + _D4M_POST_SCOPED_UUID,
}

# the scoped shapes: (shape, the one op its allowed_operations names)
_D4M_SCOPED = {
    "managed_storage_operator_scoped_storage_get": "storage_get",
    "managed_storage_operator_scoped_storage_post": "storage_post",
}


def _d4m_expected_stamps(shape, op):
    """(legacy, port) last_used_at stamp ATTEMPTS. Legacy stamps in the
    decorator and again when the handler resolves the claims (the sites
    list never does); 17e-1 removed the POST's nested call, so POST is 2
    like every other claim-resolving op. The port resolves identity once."""
    if shape in _D4M_SCOPED:
        return (2, 1) if op == _D4M_SCOPED[shape] else (0, 0)
    if shape in _D4M_MANAGED_ACCEPTED:
        return (1, 1) if op == "storage_sites_get" else (2, 1)
    return (0, 0)


def _d4m_expected_authn(shape, op):
    """(accepted lines, rejected lines) per request, the same on both stacks."""
    if shape in _D4M_SCOPED:
        return (1, 0) if op == _D4M_SCOPED[shape] else (0, 1)
    if shape in _D4M_ENV or shape in _D4M_MANAGED_ACCEPTED:
        return (1, 0)
    if shape in _D4M_MANAGED_REJECTED:
        return (0, 1)
    return (0, 0)


class _D4MProbe:
    """Per-stack last_used_at stamp attempts and AUTHN audit lines. Legacy's
    two stamp call sites are replaced by counters (the 17d-4 recipe); the
    port's is wrapped and still runs. AUTHN lines are attributed to the
    stack whose request is in flight (both write to metricsLogger)."""

    _IP = _d4m_re.compile(r" ip=\S+")

    def __init__(self):
        self.stack = None
        self.stamps = {"legacy": 0, "port": 0}
        self.lines = {"legacy": [], "port": []}

    def stamp(self, stack):
        self.stamps[stack] += 1

    def begin(self, stack):
        self.stack = stack
        self.stamps[stack] = 0
        self.lines[stack] = []

    def end(self):
        stack, self.stack = self.stack, None
        # the caller ip is the transport's (127.0.0.1 vs testclient), masked
        return self.stamps[stack], [self._IP.sub(" ip=<ip>", m) for m in self.lines[stack]]


@contextmanager
def _d4m_probe(monkeypatch):
    import logging

    from fabric_api.deps import auth as pilot_auth
    from swagger_server.api_logger import metricsLogger
    from swagger_server.response_code import decorators as legacy_decorators
    from swagger_server.response_code import vouch_utils as legacy_vouch

    probe = _D4MProbe()
    monkeypatch.setattr(legacy_decorators, "record_managed_token_use",
                        lambda record: probe.stamp("legacy"))
    monkeypatch.setattr(legacy_vouch, "record_managed_token_use",
                        lambda record: probe.stamp("legacy"))
    real_record = pilot_auth.service_tokens.record_managed_token_use

    async def _counted(session_factory, record):
        probe.stamp("port")
        return await real_record(session_factory, record)

    monkeypatch.setattr(pilot_auth.service_tokens, "record_managed_token_use", _counted)

    class _Capture(logging.Handler):
        def emit(self, record):
            message = record.getMessage()
            if message.startswith("AUTHN") and probe.stack is not None:
                probe.lines[probe.stack].append(message)

    capture = _Capture(level=logging.DEBUG)
    metricsLogger.addHandler(capture)
    try:
        yield probe
    finally:
        metricsLogger.removeHandler(capture)


@pytest.fixture
def d4m_world(spike_clients):
    """The credentials the module world lacks: an EXPIRED managed
    storage_operator row (it would pass every write if it were not expired),
    a storage_operator row scoped to ["storage_post"], one whose
    allowed_operations is the empty array, and a TRL row listing one validly
    signed CM token of the facility operator. All are removed afterwards: the 17e-3 tests run without a TRL
    row (the list fails OPEN) and their statement counts assume it."""
    import hashlib
    from datetime import datetime, timezone

    from swagger_server.database.db import db
    from swagger_server.database.models.service_tokens import (
        EnumServiceTokenClass,
        ServiceToken,
    )
    from swagger_server.database.models.tasktracker import TaskTimeoutTracker
    from sqlalchemy import text as sa_text

    _c, _p, flask_app, _a = spike_clients
    trl_name = os.getenv("TRL_NAME")
    with flask_app.app_context():
        assert TaskTimeoutTracker.query.filter_by(name=trl_name).one_or_none() is None
        tracker = TaskTimeoutTracker()
        tracker.name = trl_name
        tracker.description = "step17e4 live TRL row"
        tracker.uuid = "17e4-" + trl_name
        tracker.value = json.dumps([hashlib.sha256(_D4M_CM_REVOKED.encode()).hexdigest()])
        tracker.last_updated = datetime.now(timezone.utc)
        tracker.timeout_in_seconds = 300
        db.session.add(tracker)
        row = ServiceToken()
        row.allowed_operations = None
        row.name = "probe expired storage_operator token"
        row.token_class = EnumServiceTokenClass["storage_operator"]
        row.token_hash = hashlib.sha256(_D4M_EXPIRED_TOKEN.encode()).hexdigest()
        row.token_id = _D4M_EXPIRED_TOKEN.split("_")[1]
        row.uuid = _D4M_EXPIRED_UUID
        row.expires_on = datetime.now(timezone.utc) - timedelta(days=1)
        db.session.add(row)
        for token, uuid, allowed, name in (
            (_D4M_POST_SCOPED_TOKEN, _D4M_POST_SCOPED_UUID, ["storage_post"],
             "probe storage_post-scoped storage_operator token"),
            (_D4M_BLANK_SCOPE_TOKEN, _D4M_BLANK_SCOPE_UUID, [" "],
             "probe blank-scope storage_operator token"),
            (_D4M_EMPTY_SCOPE_TOKEN, _D4M_EMPTY_SCOPE_UUID, [],
             "probe empty-scope storage_operator token"),
        ):
            if allowed == []:
                db.session.flush()
                db.session.execute(sa_text(
                    "ALTER TABLE service_tokens "
                    "DROP CONSTRAINT check_service_tokens_allowed_operations"))
            row = ServiceToken()
            row.allowed_operations = allowed
            row.name = name
            row.token_class = EnumServiceTokenClass["storage_operator"]
            row.token_hash = hashlib.sha256(token.encode()).hexdigest()
            row.token_id = token.split("_")[1]
            row.uuid = uuid
            db.session.add(row)
            if allowed == []:
                db.session.flush()
                db.session.execute(sa_text(_D4M_SCOPE_CHECK + " NOT VALID"))
        db.session.commit()
    _added = (_D4M_EXPIRED_UUID, _D4M_POST_SCOPED_UUID, _D4M_BLANK_SCOPE_UUID,
              _D4M_EMPTY_SCOPE_UUID)
    try:
        yield
    finally:
        with flask_app.app_context():
            TaskTimeoutTracker.query.filter_by(name=trl_name).delete()
            ServiceToken.query.filter(ServiceToken.uuid.in_(_added)).delete(
                synchronize_session=False)
            # the check back as the migration has it: validated
            db.session.execute(sa_text(
                "ALTER TABLE service_tokens "
                "DROP CONSTRAINT check_service_tokens_allowed_operations"))
            db.session.execute(sa_text(_D4M_SCOPE_CHECK))
            db.session.commit()


def _d4m_read_cell(spike, probe, method, path, sub, token, kwargs):
    connexion_client, pilot_client, _f, _a = spike
    out = {}
    for label, client, is_pilot in (("legacy", connexion_client, False),
                                    ("port", pilot_client, True)):
        probe.begin(label)
        resp = _d4_call(client, is_pilot, method, path, sub, token, **kwargs)
        out[label] = (resp, probe.end())
    return out


def _d4m_write_cell(spike, probe, method, path, sub, token, kwargs):
    """_d4_run_write_case with the probe running per stack."""
    from swagger_server.database.db import db

    flask_app = spike[2]
    out = {}
    for label, is_pilot in (("legacy", False), ("port", True)):
        probe.begin(label)
        ((obs, headers),) = _d4_observe_sequence(
            spike, is_pilot, sub, token, [(method, path, kwargs)])
        out[label] = ((obs, headers), probe.end())
        _d4_remove_born(db, flask_app, obs.born_uuids)
        fixture.restore_storage_world(db, flask_app)
    return out


@pytest.mark.parametrize("indent", [0, 2])
def test_storage_identity_matrix_ab(spike_clients, d4m_world, monkeypatch, indent):
    """35 distinct credential shapes (17d-4's 28, slot 9 re-aimed at a
    storage_post-scoped storage_operator, + seven) x the six storage
    operations, both stacks, at indent 0 and 2. Every cell: status, header
    contract and raw bytes identical (a POST that bore a row: the masked
    body, since its uuid4 and created_on are the request's own), and for the
    writes the persisted state diff and the Storage/Project audit lines too.
    Every cell's LEGACY status is pinned against _D4M_EXPECTED, every 401 is
    the anonymous body A for its op, and every cell's last_used_at stamp
    attempts and AUTHN lines are pinned per stack (_d4m_expected_stamps /
    _d4m_expected_authn) -- the AUTHN lines also equal across the stacks
    with only the transport's ip masked."""
    assert len(_D4M_SHAPES) == len(_D4M_EXPECTED) == 35
    assert [n for n, _s, _t in _D4M_SHAPES] == list(_D4M_EXPECTED), "table drift"
    failures, status, bodies = [], {}, {}
    stamps, authn, audit = {}, {}, {}
    with _d4_indent(monkeypatch, indent), _d4m_probe(monkeypatch) as probe:
        for shape, sub, token in _D4M_SHAPES:
            for op, method, path, kwargs in _D4M_OPS:
                cell = "%s/%s" % (shape, op)
                if op not in _D4M_WRITE_OPS:
                    out = _d4m_read_cell(spike_clients, probe, method, path, sub, token, kwargs)
                    (a, a_probe), (b, b_probe) = out["legacy"], out["port"]
                    diff = _jt_diff(cell, a, b)
                    if diff:
                        failures.append(diff)
                    status[(shape, op)], bodies[(shape, op)] = a[0], a[2]
                else:
                    out = _d4m_write_cell(spike_clients, probe, method, path, sub, token, kwargs)
                    ((l_obs, l_h), a_probe), ((p_obs, p_h), b_probe) = out["legacy"], out["port"]
                    if l_h != p_h:
                        failures.append((cell, "headers", l_h, p_h))
                    differences = _oracle.compare_observations(l_obs, p_obs)
                    if differences:
                        failures.append((cell, differences))
                    if not l_obs.born_uuids and l_obs.body_bytes != p_obs.body_bytes:
                        failures.append((cell, "raw body", l_obs.body_bytes[:300],
                                         p_obs.body_bytes[:300]))
                    if op != "storage_post" and l_obs.metrics_lines != p_obs.metrics_lines:
                        failures.append((cell, "raw audit lines", l_obs.metrics_lines,
                                         p_obs.metrics_lines))
                    status[(shape, op)], bodies[(shape, op)] = l_obs.status, l_obs.body_bytes
                    audit[(shape, op)] = (l_obs, p_obs)
                stamps[(shape, op)] = (a_probe[0], b_probe[0])
                authn[(shape, op)] = (a_probe[1], b_probe[1])
    assert not failures, "storage identity A/B divergence (indent %d): %s" % (indent, failures)

    # non-vacuity: the legacy status of every cell
    ops = [op for op, _m, _p, _k in _D4M_OPS]
    expected = {(s, op): _D4M_EXPECTED[s][i] for s in _D4M_EXPECTED for i, op in enumerate(ops)}
    assert status == expected, {k: (status[k], v) for k, v in expected.items() if status[k] != v}
    # every refused credential is A, byte for byte, whatever it was
    for (shape, op), code in status.items():
        if code == 401:
            assert bodies[(shape, op)] == bodies[("anonymous", op)], (shape, op)
    assert len(bodies[("anonymous", "storage_get")]) == (177 if indent == 0 else 213)

    # stamps and AUTHN, per stack, per cell
    got_stamps = {k: v for k, v in stamps.items()}
    want_stamps = {k: _d4m_expected_stamps(*k) for k in stamps}
    assert got_stamps == want_stamps, {
        k: (got_stamps[k], want_stamps[k]) for k in stamps if got_stamps[k] != want_stamps[k]}
    for (shape, op), (l_lines, p_lines) in authn.items():
        # 17e-4 found the port's scope rejection writing path=n/a
        # (parity-cases §16.6); fixed in the same slice -- the strict and
        # lenient bearer paths now hand managed_token_operation_allowed the
        # path they already hold, so every AUTHN line is equal across stacks.
        assert l_lines == p_lines, (shape, op, l_lines, p_lines)
        accepted = sum(" accepted: " in m for m in l_lines)
        rejected = sum(" rejected: " in m for m in l_lines)
        assert (accepted, rejected) == _d4m_expected_authn(shape, op), (shape, op, l_lines)
        if accepted:
            assert l_lines[0].endswith(" path=" + dict(
                (o, p) for o, _m, p, _k in _D4M_OPS)[op].split("?")[0]), l_lines
        if " rejected: reason=op-" in "".join(l_lines):
            assert all(not m.endswith(" path=n/a") for m in p_lines), (shape, op, p_lines)

    # the audit lines of every write identity: the label, on both stacks
    for (shape, op), (l_obs, p_obs) in audit.items():
        if status[(shape, op)] != 200:
            assert l_obs.metrics_lines == p_obs.metrics_lines == [], (shape, op)
            assert l_obs.state_diff == p_obs.state_diff == {}, (shape, op)
            continue
        label = _D4M_LABELS[shape]
        for obs in (l_obs, p_obs):
            verbs = [m.split(" ")[3] for m in obs.metrics_lines]
            assert verbs == {"storage_post": ["create", "modify-add"],
                             "storage_uuid_patch": ["modify"],
                             "storage_uuid_delete": ["delete"]}[op], (shape, op, obs.metrics_lines)
            assert all(m.endswith(" by " + label) for m in obs.metrics_lines), (
                shape, op, obs.metrics_lines)
    assert {s for (s, op) in audit if status[(s, op)] == 200} == set(_D4M_LABELS)


_D4_CASE_CALLERS = (
    ("anon", None, None),
    ("facop", _D4_FACOP, None),
    ("member", _D4_MEMBER, None),
    ("storage_operator", None, fixture.D4_MANAGED_STORAGE_OPERATOR_TOKEN),
)
# 17e-5a review: DELETE/PATCH /storage/sites answer like any unknown uuid,
# by identity -- the case callers plus the two env service tokens.
# (who, cookie sub, token, legacy status, (accepted, rejected) AUTHN lines)
_D4_SITES_CALLERS = tuple(
    (who, sub, token, {"anon": 401, "member": 403}.get(who, 404),
     (1, 0) if who == "storage_operator" else (0, 0))
    for who, sub, token in _D4_CASE_CALLERS
) + (
    ("readonly", None, _D4_ENV_READONLY, 403, (1, 0)),
    ("services", None, "spike-env-services-token", 403, (1, 0)),
)


# 17e-4 review cells, beside the matrix: (name, cookie sub, token, method,
# raw request path, kwargs, legacy status, (accepted, rejected) AUTHN lines,
# the decoded path every AUTHN line must end with or None).
_D4M_PATH_ENC = "/storage/ab%3Fcd", "/storage/ab%23cd", "/storage/ab%20cd"
_D4M_REVIEW_CELLS = (
    # the AUTHN path is the DECODED path on both stacks, delimiter included:
    # a scope rejection (storage_get-scoped token on the detail route) ...
    [("scoped_reject_" + p.rsplit("%", 1)[1][:2], None,
      fixture.D4_MANAGED_STORAGE_OPERATOR_SCOPED_TOKEN, "GET", p, {}, 401, (0, 1),
      p.replace("%3F", "?").replace("%23", "#").replace("%20", " "))
     for p in _D4M_PATH_ENC]
    # ... and an accepted storage_operator request (read and write route)
    + [("accepted_%s_%s" % (m.lower(), p.rsplit("%", 1)[1][:2]), None,
        fixture.D4_MANAGED_STORAGE_OPERATOR_TOKEN, m, p, k, st, (1, 0),
        p.replace("%3F", "?").replace("%23", "#").replace("%20", " "))
       for p in _D4M_PATH_ENC
       for m, k, st in (("GET", {}, 403), ("DELETE", {}, 404))]
    # allowed_operations [] (pre-constraint row) and [" "] are malformed:
    # both fail closed on every op, on both stacks
    + [("%s_scope_%s" % (kind, op), None, tok, m, path, k, 401, (0, 1), path.split("?")[0])
       for kind, tok in (("empty", _D4M_EMPTY_SCOPE_TOKEN), ("blank", _D4M_BLANK_SCOPE_TOKEN))
       for op, m, path, k in _D4M_OPS]
    # Werkzeug routes DELETE/PATCH /storage/sites to /storage/<uuid> with
    # uuid='sites'; the port's {uuid} route does the same: the answer any
    # unknown uuid gets (401/403/404 by identity), identical on both stacks
    + [("sites_%s_%s/%s" % (m.lower(), body_name, who), sub, token, m, "/storage/sites", k,
        want, authn, None)
       for m, body_name, k in (("DELETE", "none", {}),
                               ("PATCH", "size", {"body": {"volume_size_gb": 71}}),
                               ("PATCH", "empty", {"body": {}}))
       for who, sub, token, want, authn in _D4_SITES_CALLERS]
)


@pytest.mark.parametrize("indent", [0, 2])
def test_storage_authn_path_scope_and_sites_ab(spike_clients, d4m_world, monkeypatch, indent):
    """17e-4 review: (1) the AUTHN line's path is the decoded request path on
    both stacks even when it decodes to a ``?``/``#`` (the port read
    ``request.url.path``, which Starlette re-splits, and wrote
    ``path=/storage/ab``); (2) a managed token whose allowed_operations is
    ``[]`` is refused (reason invalid-allowed-operations) on all six ops;
    (3) DELETE/PATCH ``/storage/sites`` answers as any unknown uuid does
    (401 anonymous, 403 member/readonly/services, 404 the operator classes),
    byte-identical, with no state change and no audit line. Status, header contract, raw bytes, state diff, audit and AUTHN
    lines compared; every legacy status pinned."""
    failures, seen = [], {}
    with _d4_indent(monkeypatch, indent), _d4m_probe(monkeypatch) as probe:
        for name, sub, token, method, path, kwargs, want, want_authn, want_path in (
                _D4M_REVIEW_CELLS):
            if method == "GET":
                out = _d4m_read_cell(spike_clients, probe, method, path, sub, token, kwargs)
                (a, (_ls, l_lines)), (b, (_ps, p_lines)) = out["legacy"], out["port"]
                diff = _jt_diff(name, a, b)
                if diff:
                    failures.append(diff)
                status, body = a[0], a[2]
            else:
                out = _d4m_write_cell(spike_clients, probe, method, path, sub, token, kwargs)
                ((l_obs, l_h), (_ls, l_lines)), ((p_obs, p_h), (_ps, p_lines)) = (
                    out["legacy"], out["port"])
                if l_h != p_h:
                    failures.append((name, "headers", l_h, p_h))
                differences = _oracle.compare_observations(l_obs, p_obs)
                if differences:
                    failures.append((name, differences))
                if l_obs.body_bytes != p_obs.body_bytes:
                    failures.append((name, "raw body", l_obs.body_bytes, p_obs.body_bytes))
                assert l_obs.state_diff == p_obs.state_diff == {}, name
                assert l_obs.metrics_lines == p_obs.metrics_lines == [], name
                status, body = l_obs.status, l_obs.body_bytes
            if l_lines != p_lines:
                failures.append((name, "AUTHN", l_lines, p_lines))
            seen[name] = status
            assert status == want, (name, status, body[:300])
            accepted = sum(" accepted: " in m for m in l_lines)
            rejected = sum(" rejected: " in m for m in l_lines)
            assert (accepted, rejected) == want_authn, (name, l_lines)
            if want_path is not None:
                assert all(m.endswith(" path=" + want_path) for m in l_lines + p_lines), (
                    name, l_lines, p_lines)
            if "_scope_" in name:
                assert l_lines[0].startswith(
                    "AUTHN managed-token rejected: reason=invalid-allowed-operations "
                    "token_id=00000000000000b%s " % ("b" if name[0] == "e" else "c")), l_lines
            if name.startswith("sites_") and status == 404:
                assert b"No match for Storage allocation with uuid = 'sites'" in body, body
    assert not failures, "17e-4 review cells diverged (indent %d): %s" % (indent, failures)
    assert len(seen) == len(_D4M_REVIEW_CELLS) == 3 + 6 + 12 + 3 * len(_D4_SITES_CALLERS)


# 17e-5a: nginx matches the three storage LITERAL keys case-insensitively
# (the regex keys only as written), so once domain 4 is flipped a case
# variant of a literal reaches FastAPI where today it reaches Connexion.
# (name, method, path, kwargs) -- every case shape the literal arms admit.
_D4_CASE_SHAPES = (
    ("get_STORAGE", "GET", "/STORAGE", {}),
    ("get_Storage", "GET", "/Storage", {}),
    ("get_STORAGE_SITES", "GET", "/STORAGE/SITES", {}),
    ("get_Storage_sites", "GET", "/Storage/sites", {}),
    ("get_storage_SITES", "GET", "/storage/SITES", {}),
    ("get_storage_Sites", "GET", "/storage/Sites", {}),
    ("post_STORAGE", "POST", "/STORAGE", {"body": _d4_post_body(volume_name="e-case-vol")}),
    ("post_Storage", "POST", "/Storage", {"body": _d4_post_body(volume_name="e-case-vol")}),
)


@pytest.mark.parametrize("indent", [0, 2])
def test_storage_literal_case_variants_ab(spike_clients, monkeypatch, indent):
    """17e-5a: what the case-insensitive literal arms send to FastAPI. Both
    frameworks route by exact case: a whole-path variant (`/STORAGE`,
    `/Storage/sites`, a POST to `/STORAGE`) matches no route on either stack
    and is the same 404; a one-segment variant of the sites literal
    (`/storage/SITES`) reaches the `{uuid}` detail op with that string as the
    uuid on both (401 anonymous, 403 for the storage_operator, else the
    uuid op's 404). Status,
    header contract and raw bytes compared; a POST also through the state
    oracle (no row, no audit line on either stack)."""
    failures, seen = [], {}
    with _d4_indent(monkeypatch, indent):
        for name, method, path, kwargs in _D4_CASE_SHAPES:
            for who, sub, token in _D4_CASE_CALLERS:
                cell = "%s/%s" % (name, who)
                if method == "GET":
                    a, b = _d4_ab(spike_clients, method, path, sub, token, **kwargs)
                    diff = _jt_diff(cell, a, b)
                    if diff:
                        failures.append(diff)
                    seen[cell] = (a[0], a[2])
                    continue
                (l_obs, l_h), (p_obs, p_h) = [
                    _d4_observe_sequence(spike_clients, is_pilot, sub, token,
                                         [(method, path, kwargs)])[0]
                    for is_pilot in (False, True)]
                if l_h != p_h:
                    failures.append((cell, "headers", l_h, p_h))
                differences = _oracle.compare_observations(l_obs, p_obs)
                if differences:
                    failures.append((cell, differences))
                if l_obs.body_bytes != p_obs.body_bytes:
                    failures.append((cell, "raw body", l_obs.body_bytes, p_obs.body_bytes))
                assert l_obs.state_diff == p_obs.state_diff == {}, cell
                assert l_obs.metrics_lines == p_obs.metrics_lines == [], cell
                seen[cell] = (l_obs.status, l_obs.body_bytes)
    assert not failures, "storage case-variant A/B divergence (indent %d): %s" % (
        indent, failures)
    # asserted on legacy, not just agreed
    for name, _m, path, _k in _D4_CASE_SHAPES:
        for who, _s, _t in _D4_CASE_CALLERS:
            status, body = seen["%s/%s" % (name, who)]
            if path.startswith("/storage/"):
                # the detail op's own answers: A, the storage_operator's
                # S-403 (plan section 4), else no row by that uuid
                want = {"anon": 401, "storage_operator": 403}.get(who, 404)
            else:
                want = 404
            assert status == want, (name, who, status, body[:300])
            if path.startswith("/storage/") and want == 404:
                assert (b"No match for Storage allocation with uuid = '%s'"
                        % path.rsplit("/", 1)[1].encode()) in body, (name, who, body[:300])
    assert len(seen) == len(_D4_CASE_SHAPES) * len(_D4_CASE_CALLERS)


# 17e-5a review: raw-path shapes the veto lets through to the domain-4 write
# arms. nginx routes on the decoded $uri, so these take the PATCH/DELETE
# regexes (or, `/%73torage`, the POST literal) and FastAPI parses the raw
# request. In-process only: never driven through uWSGI vs uvicorn (17e
# evidence section 9). (name, method, raw path, kwargs)
_D4_RAW_SHAPES = (
    ("delete_semicolon", "DELETE", "/storage/a;b", {}),
    ("patch_semicolon", "PATCH", "/storage/a;b", {"body": {"active": False}}),
    ("delete_enc_qmark", "DELETE", "/storage/a%3Fb", {}),
    ("patch_enc_qmark", "PATCH", "/storage/a%3Fb", {"body": {"active": False}}),
    ("delete_enc_hash", "DELETE", "/storage/a%23b", {}),
    ("patch_enc_hash", "PATCH", "/storage/a%23b", {"body": {"volume_size_gb": 71}}),
    ("delete_enc_letter", "DELETE", "/storage/%73ites", {}),
    ("patch_enc_letter", "PATCH", "/storage/%73ites", {"body": {}}),
    ("delete_enc_backslash", "DELETE", "/storage/a%5Cb", {}),
    ("patch_enc_backslash", "PATCH", "/storage/a%5Cb", {"body": {"active": False}}),
    ("post_enc_letter", "POST", "/%73torage", {"body": {}}),
)
_D4_RAW_CALLERS = _D4_CASE_CALLERS + (
    ("env_storage_operator", None, _D4_ENV_STORAGE_OPERATOR),
    ("cm_operator", None, _D4_CM_OPERATOR_TOKEN),
    ("readonly", None, _D4_ENV_READONLY),
    ("services", None, "spike-env-services-token"),
)


# A uuid that decodes to a non-latin-1 string (an overlong `%c0%af` or any
# invalid UTF-8 decodes to U+FFFD; `%E2%9C%93` is a valid non-latin-1 char)
# SPLITS the stacks in-process: legacy answers the uuid op's 404, whose
# X-Error header echoes the uuid; the port's parity_response puts the same
# text in X-Error and Starlette refuses to latin-1-encode it (storage raises
# UnicodeEncodeError out of the route; the people/metrics routers answer
# 500). Recorded, not fixed in 17e-5a: what legacy sends through uWSGI for
# that header was never measured (17e evidence section 9).
_D4_NON_LATIN1_SHAPES = (
    ("delete_overlong_slash", "DELETE", "/storage/a%c0%afb", {}),
    ("patch_overlong_slash", "PATCH", "/storage/a%c0%afb", {"body": {"active": False}}),
)


def _d4_raw_ab(spike_clients, monkeypatch, indent, shapes):
    failures, seen = [], {}
    with _d4_indent(monkeypatch, indent):
        for name, method, path, kwargs in shapes:
            for who, sub, token in _D4_RAW_CALLERS:
                cell = "%s/%s" % (name, who)
                (l_obs, l_h), (p_obs, p_h) = [
                    _d4_observe_sequence(spike_clients, is_pilot, sub, token,
                                         [(method, path, kwargs)])[0]
                    for is_pilot in (False, True)]
                if l_h != p_h:
                    failures.append((cell, "headers", l_h, p_h))
                differences = _oracle.compare_observations(l_obs, p_obs)
                if differences:
                    failures.append((cell, differences))
                if l_obs.body_bytes != p_obs.body_bytes:
                    failures.append((cell, "raw body", l_obs.body_bytes, p_obs.body_bytes))
                assert l_obs.state_diff == p_obs.state_diff == {}, cell
                assert l_obs.metrics_lines == p_obs.metrics_lines == [], cell
                seen[cell] = (l_obs.status, l_obs.body_bytes)
    assert not failures, "storage raw-shape A/B divergence (indent %d): %s" % (
        indent, failures)
    wrong = []
    for name, method, _p, _k in shapes:
        for who, _s, _t in _D4_RAW_CALLERS:
            status, body = seen["%s/%s" % (name, who)]
            if method == "POST":
                want = 400
            else:
                want = {"anon": 401, "member": 403, "readonly": 403, "services": 403}.get(who, 404)
            if status != want:
                wrong.append((name, who, status, want, body[:200]))
    assert not wrong, wrong
    assert len(seen) == len(shapes) * len(_D4_RAW_CALLERS)


@pytest.mark.parametrize("indent", [0, 2])
def test_storage_raw_shapes_past_the_veto_ab(spike_clients, monkeypatch, indent):
    """17e-5a review: ``;``, ``%3F``, ``%23``, a percent-encoded letter and
    ``%5C`` on the PATCH/DELETE uuid routes, and ``POST /%73torage``, across
    8 identities on both stacks. The writes answer as any unknown uuid (401
    anonymous, 403 member/readonly/services, 404 the operator classes);
    ``POST /%73torage`` is a 400 for every caller. Status, header contract,
    raw bytes and the state oracle (no state change, no audit line)
    compared; every legacy status pinned."""
    _d4_raw_ab(spike_clients, monkeypatch, indent, _D4_RAW_SHAPES)


@pytest.mark.parametrize("indent", [0, 2])
def test_storage_non_latin1_uuid_is_parity(spike_clients, monkeypatch, indent):
    """Was a strict xfail (17e evidence section 9). Measured under uWSGI the
    legacy answer was a status line, Content-type and a Content-Length with
    no body; both stacks now escape X-Error to latin-1
    (latin1_header_value) and answer the uuid op's normal statuses."""
    _d4_raw_ab(spike_clients, monkeypatch, indent, _D4_NON_LATIN1_SHAPES)


# The same input on the arms already FLIPPED on every tier: domain 3
# GET /people/{uuid} and domain 1 people-details. Before the fix the port
# answered 500 (Starlette refuses a non-latin-1 header).
_NON_LATIN1_READ_SHAPES = [
    ("people_check", "/people/%E2%9C%93"),
    ("people_fffd", "/people/a%e9b"),
    ("people_overlong", "/people/a%c0%afb"),
    ("details_check", "/core-api-metrics/people-details/%E2%9C%93"),
    ("details_fffd", "/core-api-metrics/people-details/a%e9b"),
    # review of #343: CR/LF are latin-1 but break the header (legacy 500,
    # port 404 in-process; under h11 a dropped connection)
    ("people_lf", "/people/a%0Ab"),
    ("people_cr", "/people/a%0Db"),
    ("details_lf", "/core-api-metrics/people-details/a%0Ab"),
]


@pytest.mark.parametrize("indent", [0, 2])
def test_non_latin1_uuid_on_flipped_read_arms_is_parity(spike_clients, monkeypatch, indent):
    connexion_client, pilot_client, _flask_app, _pilot_app = spike_clients
    with _d4_indent(monkeypatch, indent):
        failures, seen = _d3_ab_cells(
            connexion_client, pilot_client, _D3_IDENTITIES, _NON_LATIN1_READ_SHAPES)
    assert not failures, "non-latin-1 A/B divergence (indent %d): %s" % (indent, failures)
    statuses = {k: v[0] for k, v in seen.items()}
    assert 500 not in statuses.values(), statuses
    # someone reaches each lookup and gets the not-found answer
    for shape, _path in _NON_LATIN1_READ_SHAPES:
        assert 404 in {st for (who, sh), st in statuses.items() if sh == shape}, (shape, statuses)


# (shape, cookie sub, token, method, path, request kwargs) -- the write
# paths whose statement counts the port pins (parity-cases §16.4)
_D4M_STATEMENT_SHAPES = [
    ("post_normal", _D4_FACOP, None, "POST", "/storage", {"body": _d4_post_body()}),
    ("post_normal_cm_operator", None, _D4_CM_OPERATOR_TOKEN, "POST", "/storage",
     {"body": _d4_post_body()}),
    ("post_normal_env_storage_operator", None, _D4_ENV_STORAGE_OPERATOR, "POST", "/storage",
     {"body": _d4_post_body()}),
    ("post_normal_managed_storage_operator", None, fixture.D4_MANAGED_STORAGE_OPERATOR_TOKEN,
     "POST", "/storage", {"body": _d4_post_body()}),
    ("post_409_duplicate", _D4_FACOP, None, "POST", "/storage",
     {"body": _d4_post_body(volume_name="alpha-vol")}),
    ("post_404_project", _D4_FACOP, None, "POST", "/storage",
     {"body": _d4_post_body(project_uuid=fixture.PROJECT_MISSING_UUID)}),
    ("post_404_person", _D4_FACOP, None, "POST", "/storage",
     {"body": _d4_post_body(requested_by_uuid=fixture.D3_UNKNOWN_UUID)}),
    ("post_400_expires_on", _D4_FACOP, None, "POST", "/storage",
     {"body": _d4_post_body(expires_on="garbage")}),
    ("post_400_schema", _D4_FACOP, None, "POST", "/storage",
     {"body": _d4_post_body(volume_name="abcd")}),
    ("post_403_member", _D4_MEMBER, None, "POST", "/storage", {"body": _d4_post_body()}),
    ("patch_empty", _D4_FACOP, None, "PATCH", _D4_PATCH, {"body": {}}),
    ("patch_active", _D4_FACOP, None, "PATCH", _D4_PATCH, {"body": {"active": False}}),
    ("patch_expires_on", _D4_FACOP, None, "PATCH", _D4_PATCH,
     {"body": {"expires_on": "2027-01-15T00:00:00+00:00"}}),
    ("patch_site_list", _D4_FACOP, None, "PATCH", _D4_PATCH,
     {"body": {"site_list": ["RENC", "STAR"]}}),
    ("patch_volume_name", _D4_FACOP, None, "PATCH", _D4_PATCH,
     {"body": {"volume_name": "patch-vol-2"}}),
    ("patch_volume_size_gb", _D4_FACOP, None, "PATCH", _D4_PATCH, {"body": {"volume_size_gb": 71}}),
    ("patch_all_fields", _D4_FACOP, None, "PATCH", _D4_PATCH, {"body": {
        "active": True, "expires_on": "2027-02-02T00:00:00+00:00", "site_list": ["MAX"],
        "volume_name": "patch-vol-final", "volume_size_gb": 77}}),
    ("patch_size_env_storage_operator", None, _D4_ENV_STORAGE_OPERATOR, "PATCH", _D4_PATCH,
     {"body": {"volume_size_gb": 71}}),
    ("delete_normal", _D4_FACOP, None, "DELETE", _D4_S + fixture.D4_STG_DEL_NORMAL, {}),
    ("delete_unheld", _D4_FACOP, None, "DELETE", _D4_S + fixture.D4_STG_ORPHAN, {}),
    ("delete_env_storage_operator", None, _D4_ENV_STORAGE_OPERATOR, "DELETE",
     _D4_S + fixture.D4_STG_DEL_NORMAL, {}),
]

# Measured on m4 (2026-10-21), warm, identity path included; the port's are
# the pins, legacy's are the record (parity-cases §16.4). Re-measured in the
# 17e-4 review without d4m_world (no TRL row): unchanged.
_D4M_PORT_STATEMENTS = {
    "post_normal": (200, 8),
    "post_normal_cm_operator": (200, 10),
    "post_normal_env_storage_operator": (200, 6),
    "post_normal_managed_storage_operator": (200, 7),
    "post_409_duplicate": (409, 4),
    "post_404_project": (404, 3),
    "post_404_person": (404, 5),
    "post_400_expires_on": (400, 5),
    "post_400_schema": (400, 0),
    "post_403_member": (403, 2),
    "patch_empty": (200, 4),
    "patch_active": (200, 5),
    "patch_expires_on": (200, 6),
    "patch_site_list": (200, 6),
    "patch_volume_name": (200, 5),
    "patch_volume_size_gb": (200, 5),
    "patch_all_fields": (200, 9),
    "patch_size_env_storage_operator": (200, 3),
    "delete_normal": (200, 6),
    "delete_unheld": (200, 6),
    "delete_env_storage_operator": (200, 4),
}
_D4M_LEGACY_STATEMENTS = {
    "post_normal": (200, 49),
    "post_normal_cm_operator": (200, 52),
    "post_normal_env_storage_operator": (200, 46),
    "post_normal_managed_storage_operator": (200, 48),
    "post_409_duplicate": (409, 10),
    "post_404_project": (404, 4),
    "post_404_person": (404, 11),
    "post_400_expires_on": (400, 11),
    "post_400_schema": (400, 0),
    "post_403_member": (403, 3),
    "patch_empty": (200, 4),
    "patch_active": (200, 6),
    "patch_expires_on": (200, 12),
    "patch_site_list": (200, 12),
    "patch_volume_name": (200, 6),
    "patch_volume_size_gb": (200, 6),
    "patch_all_fields": (200, 29),
    "patch_size_env_storage_operator": (200, 3),
    "delete_normal": (200, 23),
    "delete_unheld": (200, 21),
    "delete_env_storage_operator": (200, 20),
}


def test_storage_write_statement_counts_are_pinned(spike_clients):
    """The port's write paths cost a fixed number of statements per shape --
    pinned as EQUALITIES (each write is one transaction: the identity, the
    lookups, the writes, one COMMIT). Legacy's counts are recorded alongside,
    not pinned. Each shape runs once to warm (and stamp a managed token, so
    the throttle keeps the counted run's stamp out), the world is restored,
    then the counted run, then restored again; the oracle's snapshots sit
    OUTSIDE the counted window. Runs in the module world alone (no
    d4m_world: no TRL row, none of its token rows), like 17e-3's counts."""
    from swagger_server.database.db import db

    connexion_client, pilot_client, flask_app, pilot_app = spike_clients
    pilot_engine = pilot_app.state.engine.sync_engine
    with flask_app.app_context():
        legacy_engine = db.engine

    def run(is_pilot, sub, token, method, path, kwargs, count):
        client, engine = (pilot_client, pilot_engine) if is_pilot else (connexion_client, legacy_engine)
        box = {}

        def call():
            def request():
                box["resp"] = _d4_call(client, is_pilot, method, path, sub, token, **kwargs)

            box["n"] = _count_sql(engine, request) if count else request()
            return box["resp"][0], box["resp"][2]

        obs = _oracle.observe(db, call, flask_app=flask_app)
        _d4_remove_born(db, flask_app, obs.born_uuids)
        fixture.restore_storage_world(db, flask_app)
        return obs.status, box.get("n")

    measured = {}
    for shape, sub, token, method, path, kwargs in _D4M_STATEMENT_SHAPES:
        row = {}
        for label, is_pilot in (("legacy", False), ("port", True)):
            run(is_pilot, sub, token, method, path, kwargs, count=False)
            row[label] = run(is_pilot, sub, token, method, path, kwargs, count=True)
        assert row["legacy"][0] == row["port"][0], (shape, row)
        measured[shape] = {"status": row["port"][0], "legacy": row["legacy"][1],
                           "port": row["port"][1]}
    table = json.dumps(measured, sort_keys=True)
    port = {k: (v["status"], v["port"]) for k, v in measured.items()}
    legacy = {k: (v["status"], v["legacy"]) for k, v in measured.items()}
    assert port == _D4M_PORT_STATEMENTS, table
    assert legacy == _D4M_LEGACY_STATEMENTS, table


def test_storage_modified_stamp_facts(spike_clients):
    """What a successful write does to `modified` / `modified_by_uuid`, read
    from the RAW state diffs (the oracle masks `modified` only inside
    compare_observations).

    * POST: the port stamps `modified = created = now` (Python clock, after
      the request started, > FIXED_STAMP). Legacy sets the same, but a
      later commit of the same request UPDATEs the row, and the `onupdate`
      constant below overwrites it: legacy's POSTed row carries a `modified`
      EARLIER than its `created`. Masked by the oracle; pinned here.
    * PATCH: `modified` moves off FIXED_STAMP on both stacks -- but to
      `TimestampMixin.modified`'s `onupdate`, a constant evaluated when
      `models/mixins.py` was imported (`onupdate=datetime.now(timezone.utc)`,
      not the callable), so it is EARLIER than the request: the stamp is the
      process's import time, not the write's. Pinned as measured on both
      stacks (parity-cases §16.5).
    * PATCH changes `modified_by_uuid` on NEITHER stack, for a human or a
      token (17e-2 measured it on legacy).
    """
    from datetime import datetime, timezone

    from swagger_server.database.models.storage import FabricStorage

    onupdate = FabricStorage.__table__.c.modified.onupdate.arg
    assert isinstance(onupdate, datetime) and onupdate > fixture.FIXED_STAMP, onupdate
    stg = fixture.D4_PATCH_TARGET_UUID
    cases = [
        ("post", _D4_FACOP, None, [("POST", "/storage", {"body": _d4_post_body()})]),
        ("post_env", None, _D4_ENV_STORAGE_OPERATOR,
         [("POST", "/storage", {"body": _d4_post_body()})]),
        ("patch", _D4_FACOP, None, [("PATCH", _D4_PATCH, {"body": {"volume_size_gb": 71}})]),
        ("patch_all", _D4_FACOP, None, [("PATCH", _D4_PATCH, {"body": {
            "active": False, "expires_on": "2027-01-15T00:00:00+00:00", "site_list": ["MAX"],
            "volume_name": "patch-vol-3", "volume_size_gb": 72}})]),
        ("patch_env", None, _D4_ENV_STORAGE_OPERATOR,
         [("PATCH", _D4_PATCH, {"body": {"volume_size_gb": 73}})]),
        ("patch_managed", None, fixture.D4_MANAGED_STORAGE_OPERATOR_TOKEN,
         [("PATCH", _D4_PATCH, {"body": {"active": False}})]),
        ("patch_cm", None, _D4_CM_OPERATOR_TOKEN,
         [("PATCH", _D4_PATCH, {"body": {"volume_name": "patch-vol-4"}})]),
    ]
    for name, sub, token, requests in cases:
        started = datetime.now(timezone.utc)
        legacy, port = _d4_run_write_case(spike_clients, sub, token, requests)
        for label, ((obs, _h),) in (("legacy", legacy), ("port", port)):
            assert obs.status == 200, (name, label, obs.body_bytes[:200])
            if name.startswith("post"):
                (uuid,) = obs.born_uuids
                row = obs.state_diff["storage"]["added"][uuid]
                assert row["created"] >= started > fixture.FIXED_STAMP, (name, label, row)
                if label == "port":
                    assert row["modified"] == row["created"], (name, label, row)
                else:
                    # legacy sets modified = now, then a later commit of the
                    # same request UPDATEs the row and onupdate overwrites it
                    assert row["modified"] == onupdate < row["created"], (name, label, row)
                continue
            changed = obs.state_diff["storage"]["changed"][stg]
            assert changed["modified"] == (fixture.FIXED_STAMP, onupdate), (name, label, changed)
            assert onupdate < started, (name, label, "the onupdate constant is import time")
            assert "modified_by_uuid" not in changed and "created_by_uuid" not in changed, (
                name, label, changed)
