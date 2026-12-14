"""17f-3: the quotas port, byte-for-byte AND state-for-state against legacy.

Domain 5 (``quotas_get``, ``quotas_post``, ``quotas_uuid_get``,
``quotas_uuid_put``, ``quotas_uuid_delete``) is ported to FastAPI. This
module is the live A/B proof amendment A4 asks for
(``docs/step15-gate-decision.md`` §A4, boxes (b)-(e)), in the shape of the
17e-3 storage section of ``test_fastapi_pilot_spike_live.py``:

* **Reads** are identity x request shape (the 17f-0 probe's 26 identities,
  ``docs/step17-17f-parity-cases.md`` §1-§4), each cell on both stacks
  through the state oracle: status, header contract plus ``Location``, the
  RAW body bytes (a read generates nothing, so nothing is masked), the
  state diff and the write journal (a read writes nothing but a managed
  token's ``last_used_at``), and the metrics/console lines.
* **Writes** are cases of one or more steps through
  ``_quotas_oracle.observe`` with ``carry``: a request on either stack, a
  SQL step (an operation's status set as an admin or the sweep would), or a
  drain -- the LEGACY worker's ``process_one_job`` with a fixed worker id,
  on both legs, so a ported job is executed exactly as a Connexion one
  (A4(c)). The legacy leg runs, the world is restored, the port leg runs,
  the world is restored. Every facet of every step must agree under the
  oracle's mask rule -- the operation uuid (body and ``Location``), born
  quota uuids, stamps, ids, transactions and the lease owner -- and
  nothing else (A4(e)).
* Both stacks get the same ``X-Real-IP`` header, which is what both read
  for the ``AUTHN ... ip=`` audit field (nginx sets it on a tier), so those
  lines compare byte-for-byte with no mask.

Named deviations (asserted, not masked):

* **Q16** (``print(id_source)`` in legacy ``quotas_get``): legacy writes a
  line to stdout on every admitted-or-denied authenticated list call; the
  port writes nothing. Asserted per read cell.
* **NaN** (parity-cases §12.7, Q21): a post-auth 500 on both stacks with the
  same bytes and nothing committed; the console line carries the driver's
  exception text (SQL, bound parameters, a never-persisted uuid4), which is
  allowed to differ. Every other facet must agree.

INDENT: legacy reads ``CORE_API_JSON_RESPONSE_INDENT`` at import (and
``quotas_operations`` keeps its own copy), so the indent is per PROCESS:
run this module once at 0 and once at 2 (the port is pinned to the same
value through the env). ``QUOTAS_AB_SELF_CHECK=1`` drives the "port" leg
through Connexion too: the harness proving itself (every case must pass
legacy-vs-legacy).

    DSN="$(cat .pgdsn)p17f3_ab"
    for i in 0 2; do
      CORE_API_JSON_RESPONSE_INDENT=$i FASTAPI_PILOT_TEST_DSN="$DSN" \\
        uv run --group dev --group pilot pytest -q \\
        server/swagger_server/test/test_fastapi_quotas_port_live.py -rs
    done

It DROPS AND RECREATES every table at that DSN and installs (then removes)
the oracle's write journal. Skips cleanly without FASTAPI_PILOT_TEST_DSN.
"""

import contextlib
import hashlib
import io
import json
import os
import re
import shlex
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

_DSN = os.getenv("FASTAPI_PILOT_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live quotas A/B test requires FASTAPI_PILOT_TEST_DSN (a reachable Postgres)",
)

# MUST precede any fabric_api / fastapi-dependent import (opt-in dep group).
fastapi = pytest.importorskip("fastapi")

from swagger_server.test import _pilot_fixture as fixture  # noqa: E402
from swagger_server.test import _quotas_oracle as oracle  # noqa: E402

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_THIS_DIR)))

SELF_CHECK = os.getenv("QUOTAS_AB_SELF_CHECK") == "1"
WORKER_ID = "worker:quotas-ab:1"
REAL_IP = {"X-Real-IP": "198.51.100.7"}
ASYNC = {"Prefer": "respond-async"}

ENV_READONLY = "q17f3-env-readonly-token"
ENV_SERVICES = "q17f3-env-services-token"
ENV_STORAGE_OPERATOR = "q17f3-env-storage-operator-token"
UNKNOWN_FABT = "fabt_00000000000000ff_probeunknownsecret"
TRL_UUID = "q17f3-trl"

# --- the world (fixture D5_*; parity-cases §9) -------------------------------
S1, S2, S3 = (
    fixture.D4_PROJECT_S1_UUID,
    fixture.D4_PROJECT_S2_UUID,
    fixture.D4_PROJECT_S3_UUID,
)
P1, P2 = fixture.PROJECT_P1_UUID, fixture.D5_POST_PROJECT_UUID
MISSING_PRJ = fixture.PROJECT_MISSING_UUID
Q_S1_CORE, Q_S1_RAM = fixture.D5_QTA_S1_CORE, fixture.D5_QTA_S1_RAM
Q_S1_DISK, Q_S1_GPU, Q_S1_NAS = (
    fixture.D5_QTA_S1_DISK,
    fixture.D5_QTA_S1_GPU,
    fixture.D5_QTA_S1_NAS,
)
Q_S2_CORE, Q_S2_RAM = fixture.D5_QTA_S2_CORE, fixture.D5_QTA_S2_RAM
Q_S3_CORE = fixture.D5_RETIRED_PROJECT_QUOTA_UUID
Q_ORPHAN = fixture.D5_ORPHAN_UUID
Q_PUT, Q_PUT_DUP = fixture.D5_PUT_TARGET_UUID, fixture.D5_PUT_DUP_UUID
Q_ASYNC, Q_LOCK, Q_ASYNC_DEL = (
    fixture.D5_ASYNC_INVALID_PUT_UUID,
    fixture.D5_LOCK_UUID,
    fixture.D5_ASYNC_DELETE_UUID,
)
(Q_DEL_FACOP, Q_DEL_CM, Q_DEL_STATIC, Q_DEL_MANAGED, Q_DEL_NORMAL, Q_DEL_REPLAY) = (
    fixture.D5_DELETE_FODDER_UUIDS
)
Q_UNKNOWN = fixture.D5_QTA_UNKNOWN
Q_P1_CORE = fixture.QUOTA_P1_CORE_UUID
U = "/quotas/"
L = "/quotas"


# --- CM user tokens (the spike's recipe: a per-run keypair, the public JWK
# seeded as the PSK tracker row both stacks read) -----------------------------


def _make_keypair():
    from cryptography.hazmat.primitives.asymmetric import rsa
    from jwt.algorithms import RSAAlgorithm

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk.update(alg="RS256", use="sig", kid="step17f3-test-key")
    return private_key, jwk


def _mint_cm(private_key, sub, name, hours=6):
    import jwt as pyjwt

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
            "iat": now - timedelta(hours=12) if hours < 0 else now,
            "exp": now + timedelta(hours=hours),
        },
        private_key,
        algorithm="RS256",
    )


_CM_KEY, _CM_JWK = _make_keypair()
_FSUB = fixture.SUBS[fixture.FACILITY_UUID]
CM_MEMBER = _mint_cm(_CM_KEY, fixture.D4_SUBS[fixture.D4_MEMBER_UUID], "CM Member")
CM_OPERATOR = _mint_cm(_CM_KEY, _FSUB, "CM Facop")
CM_REVOKED = _mint_cm(_CM_KEY, _FSUB, "CM Facop Revoked")
CM_EXPIRED = _mint_cm(_CM_KEY, _FSUB, "CM Facop Expired", hours=-1)

# (name, cookie sub or None, bearer token or None): parity-cases §1, all 26
IDENTITIES = [
    ("anon", None, None),
    ("malformed", None, "not-a-token"),
    ("unknown_fabt", None, UNKNOWN_FABT),
    ("revoked_managed_services", None, fixture.REVOKED_TOKEN),
    ("static_readonly", None, ENV_READONLY),
    ("static_services", None, ENV_SERVICES),
    ("static_storage_operator", None, ENV_STORAGE_OPERATOR),
    ("managed_readonly", None, fixture.READONLY_TOKEN),
    ("managed_services", None, fixture.SERVICES_TOKEN),
    ("managed_services_scoped_get", None, fixture.D5_MANAGED_SERVICES_SCOPED_TOKEN),
    ("managed_storage_operator", None, fixture.D4_MANAGED_STORAGE_OPERATOR_TOKEN),
    ("cm_member", None, CM_MEMBER),
    ("cm_operator", None, CM_OPERATOR),
    ("cm_revoked", None, CM_REVOKED),
    ("cm_expired", None, CM_EXPIRED),
    ("facop", _FSUB, None),
    ("facview", fixture.SUBS[fixture.FACILITY_VIEWER_UUID], None),
    ("s1_member", fixture.D4_SUBS[fixture.D4_MEMBER_UUID], None),
    ("s1_owner", fixture.D4_SUBS[fixture.D4_OWNER_UUID], None),
    ("s1_creator", fixture.D4_SUBS[fixture.D4_CREATOR_UUID], None),
    ("nonmember", fixture.D4_SUBS[fixture.D4_NONMEMBER_UUID], None),
    ("inactive", fixture.SUBS[fixture.INACTIVE_UUID], None),
    ("unknown_sub", fixture.UNKNOWN_SUB, None),
    ("readonly_and_facop", _FSUB, ENV_READONLY),
    ("malformed_and_facop", _FSUB, "not-a-token"),
    ("services_and_member", fixture.D4_SUBS[fixture.D4_MEMBER_UUID], ENV_SERVICES),
]
WHO = {name: (sub, token) for name, sub, token in IDENTITIES}

# (shape, path): parity-cases §2 (validation first), §4 (list and detail)
READ_SHAPES = [
    ("list_default", L),
    ("list_limit_5", L + "?limit=5"),
    ("list_limit_200", L + "?limit=200"),
    ("list_limit_1", L + "?limit=1"),
    ("list_limit_2", L + "?limit=2"),
    ("list_limit_3", L + "?limit=3"),
    ("list_limit_22", L + "?limit=22"),
    ("list_limit_23", L + "?limit=23"),
    ("list_offset_1_limit_5", L + "?offset=1&limit=5"),
    ("list_offset_3_limit_2", L + "?offset=3&limit=2"),
    ("list_offset_4_limit_5", L + "?offset=4&limit=5"),
    ("list_offset_5_limit_5", L + "?offset=5&limit=5"),
    ("list_offset_20_limit_5", L + "?offset=20&limit=5"),
    ("list_offset_21_limit_5", L + "?offset=21&limit=5"),
    ("list_offset_22_limit_5", L + "?offset=22&limit=5"),
    ("list_offset_9999_limit_5", L + "?offset=9999&limit=5"),
    ("list_s1", L + "?project_uuid=" + S1 + "&limit=200"),
    ("list_s1_offset_2_limit_2", L + "?project_uuid=" + S1 + "&offset=2&limit=2"),
    ("list_s2", L + "?project_uuid=" + S2 + "&limit=200"),
    ("list_s3_retired", L + "?project_uuid=" + S3 + "&limit=200"),
    ("list_p1", L + "?project_uuid=" + P1),
    ("list_p2_empty", L + "?project_uuid=" + P2),
    ("list_missing_project", L + "?project_uuid=" + MISSING_PRJ),
    ("list_upper_project", L + "?project_uuid=" + S1.upper()),
    ("list_empty_project", L + "?project_uuid="),
    ("list_space_project", L + "?project_uuid=%20"),
    ("list_limit_0", L + "?limit=0"),
    ("list_limit_201", L + "?limit=201"),
    ("list_offset_neg", L + "?offset=-1"),
    ("list_limit_five", L + "?limit=five"),
    ("uuid_s1_core", U + Q_S1_CORE),
    ("uuid_over_limit", U + Q_S1_DISK),
    ("uuid_zero_limit", U + Q_S1_GPU),
    ("uuid_fractional", U + Q_S1_NAS),
    ("uuid_retired_project", U + Q_S3_CORE),
    ("uuid_orphan_project", U + Q_ORPHAN),
    ("uuid_p1_core", U + Q_P1_CORE),
    ("uuid_put_target", U + Q_PUT),
    ("uuid_unknown", U + Q_UNKNOWN),
    ("uuid_upper", U + Q_S1_CORE.upper()),
]

# Non-vacuity: the legacy status each (identity, shape) must produce.
_ADMITTED = (
    "static_services",
    "managed_services",
    "cm_operator",
    "facop",
    "services_and_member",
)
_AUTHN_401 = (
    "anon",
    "malformed",
    "unknown_fabt",
    "revoked_managed_services",
    "cm_revoked",
    "cm_expired",
    "malformed_and_facop",
)
_DENIED = (
    "static_readonly",
    "static_storage_operator",
    "managed_readonly",
    "managed_storage_operator",
    "cm_member",
    "facview",
    "s1_member",
    "s1_owner",
    "s1_creator",
    "nonmember",
    "inactive",
    "unknown_sub",
    "readonly_and_facop",
)
READ_EXPECTED = {}
for _w in _ADMITTED:
    READ_EXPECTED.update(
        {
            (_w, "list_limit_5"): 200,
            (_w, "uuid_s1_core"): 200,
            (_w, "list_missing_project"): 404,
            (_w, "uuid_unknown"): 404,
            (_w, "list_empty_project"): 200,
            (_w, "uuid_orphan_project"): 200,
        }
    )
for _w in _AUTHN_401:
    READ_EXPECTED.update({(_w, "list_limit_5"): 401, (_w, "uuid_s1_core"): 401})
for _w in _DENIED:
    # Q8: quotas_get denies with 401, the other four with 403
    READ_EXPECTED.update({(_w, "list_limit_5"): 401, (_w, "uuid_s1_core"): 403})
for _w, _sub, _tok in IDENTITIES:
    # validation before authentication (§2), for every caller
    READ_EXPECTED.update({(_w, "list_limit_0"): 400, (_w, "list_limit_five"): 400})
READ_EXPECTED.update(
    {
        ("managed_services_scoped_get", "list_limit_5"): 200,
        ("managed_services_scoped_get", "uuid_s1_core"): 401,
        ("facop", "list_p2_empty"): 200,
        ("facop", "list_upper_project"): 404,
        ("facop", "list_space_project"): 404,
        ("facop", "uuid_upper"): 404,
        ("facop", "list_offset_9999_limit_5"): 200,
    }
)


# --- environment + module world ----------------------------------------------


def _configure_environment():
    from sqlalchemy.engine import make_url

    url = make_url(_DSN)
    with open(os.path.join(_REPO_ROOT, "env.template")) as fh:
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
    os.environ["VOUCH_COOKIE_NAME"] = "PilotVouchCookie"
    os.environ["VOUCH_JWT_SECRET"] = "pilot-quotas-ab-vouch-secret-32bytes"
    os.environ["ANSIBLE_AUTHORIZATION_TOKEN"] = ENV_STORAGE_OPERATOR
    os.environ["READONLY_AUTHORIZATION_TOKEN"] = ENV_READONLY
    os.environ["SERVICES_AUTHORIZATION_TOKEN"] = ENV_SERVICES
    # the PSK/TRL are seeded tracker rows; the CM itself must be unreachable
    os.environ["FABRIC_CREDENTIAL_MANAGER"] = "http://127.0.0.1:9"


def _seed_auth_cache_rows(db, flask_app):
    """The PSK row (the per-run JWK) and a TRL row revoking CM_REVOKED, both
    fresh for a day, so no CM path meets a stale cache during the run."""
    from swagger_server.database.models.tasktracker import TaskTimeoutTracker

    now = datetime.now(timezone.utc)
    with flask_app.app_context():
        for name, value, uid in (
            (os.getenv("PSK_NAME"), json.dumps(_CM_JWK), "q17f3-psk"),
            (
                os.getenv("TRL_NAME"),
                json.dumps([hashlib.sha256(CM_REVOKED.encode()).hexdigest()]),
                TRL_UUID,
            ),
        ):
            tracker = TaskTimeoutTracker.query.filter_by(name=name).one_or_none()
            if tracker is None:
                tracker = TaskTimeoutTracker()
                tracker.name = name
                tracker.description = "step17f3 live auth cache row"
                tracker.uuid = uid
                db.session.add(tracker)
            tracker.value = value
            tracker.last_updated = now
            tracker.timeout_in_seconds = 86400
        db.session.commit()


@pytest.fixture(scope="module")
def ab(request):
    _configure_environment()

    from swagger_server.__main__ import app as flask_app
    from swagger_server.database.db import db
    from swagger_server.response_code import cors_response, quotas_operations
    from swagger_server.worker import process_one_job

    request.addfinalizer(lambda: fixture.reset_schema(db, flask_app))
    # LIFO: the journal goes before the reset (which drops the triggers only)
    request.addfinalizer(lambda: oracle.uninstall_journal(db, flask_app))

    indent = cors_response._INDENT
    assert quotas_operations._INDENT == indent, "legacy's two indent copies disagree"
    os.environ["CORE_API_JSON_RESPONSE_INDENT"] = str(indent)
    # A4(e): Location is built from CORE_API_SERVER_URL; pinned equal
    os.environ["CORE_API_SERVER_URL"] = quotas_operations._SERVER_URL
    server_url = quotas_operations._SERVER_URL

    fixture.seed_announcements(db, flask_app)
    fixture.seed_projects_world(db, flask_app)
    fixture.seed_metrics_world(db, flask_app)
    fixture.seed_identity_world(db, flask_app)
    fixture.seed_people_world(db, flask_app)
    fixture.seed_service_tokens(db, flask_app)
    fixture.seed_storage_world(db, flask_app)
    fixture.seed_quotas_world(db, flask_app)
    _seed_auth_cache_rows(db, flask_app)
    journaled = oracle.install_journal(db, flask_app)
    for table in oracle.TABLES + ("service_tokens", "domain_events", "email_outbox"):
        assert table in journaled, table
    seeded = oracle.snapshot_quotas_state(db, flask_app)
    assert len(seeded["quotas"]) == len(fixture.D5_SEEDED_QUOTAS)
    assert seeded["fabric_operations"] == {} and seeded["job_queue"] == {}

    from fastapi.testclient import TestClient

    from fabric_api.main import create_app

    os.environ["FASTAPI_PILOT_DATABASE_URI"] = _DSN
    with TestClient(create_app(), raise_server_exceptions=False) as pilot:
        yield SimpleNamespace(
            flask=flask_app.test_client(),
            pilot=pilot,
            db=db,
            app=flask_app,
            indent=indent,
            server_url=server_url,
            drain=lambda: process_one_job(flask_app, WORKER_ID),
        )


@pytest.fixture(autouse=True)
def _restored(ab):
    yield
    fixture.restore_quotas_world(ab.db, ab.app)


def _sql(ab, statement, **params):
    from sqlalchemy import text

    with ab.app.app_context():
        try:
            ab.db.session.execute(text(statement), params)
            ab.db.session.commit()
        finally:
            ab.db.session.rollback()


# --- one request on either stack -----------------------------------------------

_NOBODY = object()


def _call(
    ab,
    is_port,
    who,
    method,
    path,
    body=_NOBODY,
    raw=None,
    content_type=None,
    headers=None,
):
    """(status, raw body, headers). JSON bodies are sent as the SAME bytes to
    both stacks; ``raw`` sends exact bytes (NaN, a 401-digit integer,
    text/plain, no body)."""
    sub, token = WHO[who]
    hdrs = dict(REAL_IP)
    hdrs.update(headers or {})
    if token is not None:
        hdrs["Authorization"] = "Bearer " + token
    data = None
    if raw is not None:
        data = raw
        ctype = content_type
    elif body is not _NOBODY:
        data = json.dumps(body).encode("utf-8")
        ctype = "application/json"
    else:
        ctype = content_type
    if is_port and not SELF_CHECK:
        if sub:
            hdrs["Cookie"] = "{0}={1}".format(
                os.environ["VOUCH_COOKIE_NAME"], fixture.mint_vouch_cookie(sub)
            )
        if ctype:
            hdrs["Content-Type"] = ctype
        try:
            resp = ab.pilot.request(method, path, headers=hdrs, content=data)
        except Exception as exc:  # report, never crash the matrix
            return 599, ("EXC %r" % (exc,)).encode(), {}
        return resp.status_code, resp.content, dict(resp.headers.items())
    cookie_name = os.environ["VOUCH_COOKIE_NAME"]
    client = ab.flask
    if sub:
        client.set_cookie("localhost", cookie_name, fixture.mint_vouch_cookie(sub))
    kwargs = {"headers": hdrs}
    if data is not None:
        kwargs["data"] = data
    if ctype:
        kwargs["content_type"] = ctype
    try:
        resp = client.open(path, method=method, **kwargs)
    except Exception as exc:
        return 598, ("LEGACY EXC %r" % (exc,)).encode(), {}
    finally:
        if sub:
            client.delete_cookie("localhost", cookie_name)
    return resp.status_code, resp.get_data(), dict(resp.headers.items())


# --- steps ----------------------------------------------------------------------


def R(who, method, path, **kwargs):
    return ("req", who, method, path, kwargs)


def SQL(statement, **params):
    return ("sql", statement, params)


DRAIN = ("drain",)


def _step_fn(ab, is_port, step):
    kind = step[0]
    if kind == "req":
        _k, who, method, path, kwargs = step
        return lambda: _call(ab, is_port, who, method, path, **kwargs)
    if kind == "sql":
        _k, statement, params = step

        def run_sql():
            _sql(ab, statement, **params)
            return "sql"

        return run_sql
    assert kind == "drain", step
    return lambda: "drained" if ab.drain() else "idle"


def _observe(ab, is_port, steps):
    """One leg: every step through the oracle, chained with ``carry``.
    Returns [(observation, stdout)]."""
    out, carry = [], None
    for step in steps:
        fn = _step_fn(ab, is_port, step)
        buf = io.StringIO()

        def run(fn=fn, buf=buf):
            with contextlib.redirect_stdout(buf):
                return fn()

        obs = oracle.observe(ab.db, run, flask_app=ab.app, carry=carry)
        out.append((obs, buf.getvalue()))
        carry = obs
    return out


def _run_ab(ab, steps):
    legacy = _observe(ab, False, steps)
    fixture.restore_quotas_world(ab.db, ab.app)
    port = _observe(ab, True, steps)
    fixture.restore_quotas_world(ab.db, ab.app)
    return legacy, port


# Lines that depend on process state, not on the request (the oracle's
# docstring): the auth caches log by the AGE of their in-process copy, so
# whichever stack meets a cold cache first logs more.
# A cache-refresh line follows the cache's age, not the request. It never
# fires in a full run today (measured at 17f-3 review: 0 lines), and a
# FAILURE line ("TRL read failed ... failing OPEN") is behaviour, so it is
# excluded and compared like any other console line.
_CACHE_LINE = (
    r"^(?!.*(?i:\bfail))(?=.*(PSK|TRL|public signing key|revocation list))"
    r".*(refresh|stale|cache|loaded)"
)


def _ignores_for(l_obs, p_obs):
    lines = l_obs.console_lines + p_obs.console_lines
    if any(re.search(_CACHE_LINE, line) for line in lines):
        return [
            oracle.Ignore(
                "console_lines",
                _CACHE_LINE,
                "auth-cache lines follow the cache's age, not the request",
            )
        ]
    return []


# --- the shared auth layer's console lines: a PRE-EXISTING deviation ---------
# Ruled by the orchestrator at 17f-3: domains 1-4 already ship these lines on
# every tier; the auth layer is outside 17f-3 and is not changed here. Each
# entry is exact: entries 1-3 rewrite ONLY the function prefix (legacy's on
# the legacy line, the port's on the port line) to one shared token, so the
# message text after it must still be byte-equal; entry 4 drops only a
# legacy-line ``DEBUG OIDC - sub not local:`` when the port logged none.
# Every other console line -- the Q16/NaN deviations included -- is compared
# exactly, and an entry that absorbs nothing across a full run is red.
_AUTH_REASON = (
    "shared fabric_api auth layer (deps/auth, security/*), pre-existing since"
    " 16c/domains 1-4; message text after the function prefix is identical;"
    " not compared by the 17e storage harness"
)
AUTH_CONSOLE_DEVIATIONS = [
    {
        "name": "cm_decode_prefix",
        "legacy": re.compile(r"^INFO validate_authorization_token\(\): "),
        "port": re.compile(r"^INFO decode_cm_token\(\): "),
        "reason": _AUTH_REASON,
    },
    {
        "name": "login_gate_prefix_cookie_or_bearer",
        "legacy": re.compile(r"^INFO login_or_token_required\(\): "),
        "port": re.compile(r"^INFO cookie_or_bearer_identity\(\): "),
        "reason": _AUTH_REASON,
    },
    {
        "name": "login_gate_prefix_cookie_gate",
        "legacy": re.compile(r"^INFO login_or_token_required\(\): "),
        "port": re.compile(r"^INFO cookie gate: "),
        "reason": _AUTH_REASON,
    },
    {
        "name": "unknown_sub_debug_legacy_only",
        "legacy_only": re.compile(r"^DEBUG OIDC - sub not local: "),
        "reason": _AUTH_REASON + "; the port logs nothing for an unknown sub",
    },
]
AUTH_DEVIATION_STEPS = {entry["name"]: 0 for entry in AUTH_CONSOLE_DEVIATIONS}
COMPARED = {"read_cells": 0, "write_cases": set()}


def _auth_normalised(l_lines, p_lines):
    """(legacy, port, names of the entries that changed a line)."""
    used = set()
    legacy, port = list(l_lines), list(p_lines)
    for entry in AUTH_CONSOLE_DEVIATIONS:
        if "legacy_only" in entry:
            pat = entry["legacy_only"]
            if not any(pat.search(line) for line in port):
                kept = [line for line in legacy if not pat.search(line)]
                if len(kept) != len(legacy):
                    used.add(entry["name"])
                legacy = kept
            continue
        token = "INFO <auth-prefix:%s>: " % entry["name"]
        new_l = [entry["legacy"].sub(token, line, count=1) for line in legacy]
        new_p = [entry["port"].sub(token, line, count=1) for line in port]
        # only an entry whose PORT prefix occurs is a candidate (2 and 3
        # share legacy's prefix; each is credited by the port's)
        if new_p != port:
            legacy, port = new_l, new_p
            used.add(entry["name"])
    return legacy, port, used


def _compare(l_obs, p_obs):
    """compare_observations after the AUTH_CONSOLE_DEVIATIONS rewrite. An
    entry is credited for a step only if the raw console lines differed and
    the rewritten ones are equal."""
    ignore = _ignores_for(l_obs, p_obs)
    raw = oracle.compare_observations(l_obs, p_obs, ignore=ignore)
    if "console_lines" not in oracle.facet_names(raw):
        return raw
    l_lines, p_lines, used = _auth_normalised(l_obs.console_lines, p_obs.console_lines)
    l2 = l_obs.with_facets(console_lines=l_lines)
    p2 = p_obs.with_facets(console_lines=p_lines)
    differences = oracle.compare_observations(l2, p2, ignore=_ignores_for(l2, p2))
    if "console_lines" not in oracle.facet_names(differences):
        for name in used:
            AUTH_DEVIATION_STEPS[name] += 1
    return differences


def _brief(write):
    status = None
    if "image" in write:
        status = write["image"].get("status")
    elif "status" in write.get("changed", {}):
        status = write["changed"]["status"][1]
    return (write["table"], write["op"], status)


def journal_shape(obs):
    """Commit structure: one list of (table, op, status) per transaction."""
    return [[_brief(w) for w in txn] for txn in oracle.masked_view(obs)["journal"]]


def _diff_report(case, n, l_obs, p_obs, differences):
    lv, pv = oracle.masked_view(l_obs), oracle.masked_view(p_obs)
    return {
        "case": case,
        "step": n,
        "facets": oracle.facet_names(differences),
        "legacy": (lv["status"], lv["body"][:400]),
        "port": (pv["status"], pv["body"][:400]),
        "differences": [d[:1200] for d in differences],
    }


# --- reads --------------------------------------------------------------------


@pytest.mark.parametrize("who", [w for w, _s, _t in IDENTITIES])
def test_quotas_read_matrix_ab(ab, who):
    """One identity x every read shape: every oracle facet equal (raw bytes
    included -- nothing is generated on a read), the legacy status pinned
    where §1-§4 measured it, and Q16 asserted as the named deviation."""
    from sqlalchemy import text

    failures, seen = [], {}
    for shape, path in READ_SHAPES:
        steps = [R(who, "GET", path)]
        legacy = _observe(ab, False, steps)
        _sql(
            ab,
            "UPDATE service_tokens SET last_used_at = NULL WHERE last_used_at IS NOT NULL",
        )
        port = _observe(ab, True, steps)
        (l_obs, l_out), (p_obs, p_out) = legacy[0], port[0]
        if l_obs.state_diff or p_obs.state_diff:
            fixture.restore_quotas_world(ab.db, ab.app)
        else:
            _sql(
                ab,
                "UPDATE service_tokens SET last_used_at = NULL WHERE last_used_at IS NOT NULL",
            )
        seen[shape] = (l_obs.status, l_obs.body_bytes, l_out)
        COMPARED["read_cells"] += 1
        differences = _compare(l_obs, p_obs)
        if l_obs.body_bytes != p_obs.body_bytes and "body" not in oracle.facet_names(
            differences
        ):
            differences.append("body: raw bytes differ (a read generates nothing)")
        if differences:
            failures.append(
                _diff_report("%s/%s" % (who, shape), 0, l_obs, p_obs, differences)
            )
        # Q16, the named non-wire deviation: the port prints nothing, ever
        if p_out and not SELF_CHECK:
            failures.append(
                {
                    "case": "%s/%s" % (who, shape),
                    "Q16": "port wrote stdout",
                    "out": p_out,
                }
            )
        assert not l_obs.state_diff, (
            who,
            shape,
            "a read changed quotas state",
            l_obs.state_diff,
        )
    assert not failures, "quotas read A/B divergence (indent %d): %s" % (
        ab.indent,
        json.dumps(failures, indent=1, default=str),
    )
    got = {k[1]: seen[k[1]][0] for k in READ_EXPECTED if k[0] == who}
    want = {k[1]: v for k, v in READ_EXPECTED.items() if k[0] == who}
    assert got == want, (who, {k: (got[k], want[k]) for k in want if got[k] != want[k]})
    # Q16 exists on legacy: an authenticated quotas_get prints id_source
    if who not in (
        "anon",
        "malformed",
        "unknown_fabt",
        "revoked_managed_services",
        "cm_revoked",
        "cm_expired",
        "malformed_and_facop",
        "managed_services_scoped_get",
    ):
        assert seen["list_limit_5"][2].strip(), (
            who,
            "legacy no longer prints (Q16 gone?)",
        )
    assert len(seen) == len(READ_SHAPES)
    with ab.app.app_context():
        assert (
            ab.db.session.execute(
                text("select count(*) from fabric_operations")
            ).scalar()
            == 0
        )


def test_quotas_read_shapes_are_non_vacuous(ab):
    """The reads reach the shapes §4 names, at this indent."""

    def get(path):
        legacy = _observe(ab, False, [R("facop", "GET", path)])
        return legacy[0][0].status, json.loads(legacy[0][0].body_bytes)

    status, page = get(L + "?limit=200")
    assert status == 200 and page["total"] == 22 and page["size"] == 22
    cores = [r["uuid"] for r in page["results"] if r["resource_type"]["name"] == "core"]
    # Q1: (resource_type, id); the P1 rows are re-inserted first
    assert cores[0] == Q_P1_CORE and len(cores) == 5, cores
    status, page = get(L + "?offset=21&limit=5")
    assert page["links"]["prev"].endswith("offset=16&limit=5"), page["links"]
    status, page = get(L + "?project_uuid=" + P2)
    assert status == 200 and page["results"] == []
    if ab.indent == 0:
        assert page["links"] == {}
    else:
        assert page["links"]["next"] is None
    status, page = get(L + "?project_uuid=")
    assert status == 200 and page["total"] == 22


# --- writes ---------------------------------------------------------------------

POST_OK = {
    "project_uuid": P2,
    "quota_limit": 10.0,
    "quota_used": 0.0,
    "resource_type": "core",
    "resource_unit": "hours",
}
OBJ_RT = {"resource_type": {"name": "p4", "value": "P4"}}
T = U + Q_PUT
BIG_INT = "1" + "0" * 400
KEY255 = "k" * 255
KEY256 = hashlib.sha256(b"q17f3").hexdigest() * 8  # 512 chars, incompressible enough
KEY256 = KEY256[:256]


def post(who="facop", headers=None, **overrides):
    body = dict(POST_OK)
    body.update(overrides)
    for key in [k for k, v in body.items() if v is Ellipsis]:
        del body[key]
    return R(who, "POST", L, body=body, headers=headers)


def put(body, who="facop", path=T, headers=None):
    return R(who, "PUT", path, body=body, headers=headers)


def delete(path, who="facop", headers=None):
    return R(who, "DELETE", path, headers=headers)


def raw(who, method, path, data, ctype="application/json", headers=None):
    return R(who, method, path, raw=data, content_type=ctype, headers=headers)


def key(k, **extra):
    h = {"Idempotency-Key": k}
    h.update(extra)
    return h


def set_status(k, status, extra=""):
    return SQL(
        "update fabric_operations set status = cast(:s as enumoperationstatus)"
        + extra
        + " where idempotency_key = :k",
        s=status,
        k=k,
    )


# (id, [steps], [expected legacy status per step], deviation)
# A drain or SQL step expects its fn's own marker ('drained' / 'sql').
WRITE_CASES = [
    # --- POST shapes (§5)
    ("post_normal", [post()], [200], None),
    ("post_int_limit_coerced", [post(quota_limit=100)], [200], None),
    ("post_limit_zero", [post(quota_limit=0)], [200], None),
    ("post_limit_negative", [post(quota_limit=-5.0)], [200], None),
    ("post_used_omitted", [post(quota_used=...)], [200], None),
    ("post_used_over_limit", [post(quota_used=99.0)], [200], None),
    ("post_type_upper", [post(resource_type="CORE")], [200], None),
    ("post_unit_by_value", [post(resource_unit="Hours")], [200], None),
    (
        "post_retired_project",
        [post(project_uuid=S3, resource_type="disk")],
        [200],
        None,
    ),
    (
        "post_extra_fields",
        [post(resource_type="storage_nas", bogus=1, uuid=Q_S1_CORE)],
        [200],
        None,
    ),
    ("post_duplicate_409", [post(project_uuid=S1)], [409], None),
    (
        "post_duplicate_case_flip_409",
        [post(project_uuid=S1, resource_type="CORE", resource_unit="HOURS")],
        [409],
        None,
    ),
    ("post_twice_200_409", [post(), post()], [200, 409], None),
    ("post_type_by_value_400", [post(resource_type="GPU A30")], [400], None),
    ("post_type_bogus_400", [post(resource_type="bogus")], [400], None),
    ("post_unit_bogus_400", [post(resource_unit="minutes")], [400], None),
    ("post_project_empty_400", [post(project_uuid="")], [400], None),
    ("post_project_missing_404", [post(project_uuid=MISSING_PRJ)], [404], None),
    ("post_project_upper_404", [post(project_uuid=P2.upper())], [404], None),
    (
        "post_missing_and_bogus_order_404",
        [post(project_uuid=MISSING_PRJ, resource_type="bogus", resource_unit="bogus")],
        [404],
        None,
    ),
    ("post_static_services", [post("static_services")], [200], None),
    ("post_managed_services", [post("managed_services")], [200], None),
    ("post_cm_operator", [post("cm_operator")], [200], None),
    ("post_services_and_member", [post("services_and_member")], [200], None),
    ("post_static_readonly_403", [post("static_readonly")], [403], None),
    ("post_managed_readonly_403", [post("managed_readonly")], [403], None),
    ("post_facview_403", [post("facview")], [403], None),
    ("post_member_403", [post("s1_member")], [403], None),
    ("post_cm_member_403", [post("cm_member")], [403], None),
    ("post_scoped_get_401", [post("managed_services_scoped_get")], [401], None),
    ("post_cm_revoked_401", [post("cm_revoked")], [401], None),
    ("post_anon_401", [post("anon")], [401], None),
    # validation before authentication (§2)
    ("post_no_body_400", [R("facop", "POST", L)], [400], None),
    ("post_empty_object_400", [R("anon", "POST", L, body={})], [400], None),
    (
        "post_missing_required_400",
        [R("anon", "POST", L, body={"project_uuid": P2})],
        [400],
        None,
    ),
    ("post_null_limit_400", [post("anon", quota_limit=None)], [400], None),
    (
        "post_object_rt_400",
        [R("anon", "POST", L, body=dict(POST_OK, **OBJ_RT))],
        [400],
        None,
    ),
    (
        "post_text_plain_415",
        [raw("facop", "POST", L, b"not json", "text/plain")],
        [415],
        None,
    ),
    ("post_bad_json_400", [raw("facop", "POST", L, b"{not json")], [400], None),
    # the +-1e15 bound (§12.7): inclusive, pre-auth
    ("post_bound_1e15_ok", [post(quota_limit=1e15)], [200], None),
    ("post_bound_neg_1e15_ok", [post(quota_limit=-1e15)], [200], None),
    ("post_bound_over_400", [post(quota_limit=1000000000000001)], [400], None),
    (
        "post_bound_next_float_400",
        [post(quota_limit=1000000000000000.125)],
        [400],
        None,
    ),
    ("post_bound_1e16_anon_400", [post("anon", quota_limit=1e16)], [400], None),
    (
        "post_bound_big_int_anon_400",
        [
            raw(
                "anon",
                "POST",
                L,
                (
                    '{"project_uuid": "%s", "quota_limit": %s, "resource_type": "core",'
                    ' "resource_unit": "hours"}' % (P2, BIG_INT)
                ).encode(),
            )
        ],
        [400],
        None,
    ),
    (
        "post_bound_infinity_400",
        [
            raw(
                "facop",
                "POST",
                L,
                (
                    '{"project_uuid": "%s", "quota_limit": Infinity, "resource_type":'
                    ' "core", "resource_unit": "hours"}' % P2
                ).encode(),
            )
        ],
        [400],
        None,
    ),
    (
        "post_nan_limit_500[NaN]",
        [
            raw(
                "facop",
                "POST",
                L,
                (
                    '{"project_uuid": "%s", "quota_limit": NaN, "resource_type":'
                    ' "core", "resource_unit": "hours"}' % P2
                ).encode(),
            )
        ],
        [500],
        "nan",
    ),
    (
        "post_nan_used_500[NaN]",
        [
            raw(
                "static_services",
                "POST",
                L,
                (
                    '{"project_uuid": "%s", "quota_limit": 1.0, "quota_used":'
                    ' NaN, "resource_type": "core", "resource_unit": "hours"}' % P2
                ).encode(),
            )
        ],
        [500],
        "nan",
    ),
    # --- PUT shapes (§5), on S2 p4 50.0/5.0
    ("put_used_float", [put({"quota_used": 6.5})], [200], None),
    ("put_used_int_applied_as_float", [put({"quota_used": 7})], [200], None),
    ("put_limit_int", [put({"quota_limit": 60})], [200], None),
    ("put_same_value_bumps", [put({"quota_used": 5.0})], [200], None),
    ("put_empty_object", [put({})], [200], None),
    ("put_type_empty_string", [put({"resource_type": ""})], [200], None),
    ("put_project_empty_string", [put({"project_uuid": ""})], [200], None),
    ("put_type_upper_same", [put({"resource_type": "P4"})], [200], None),
    ("put_used_negative", [put({"quota_used": -1.5})], [200], None),
    (
        "put_extra_fields",
        [put({"quota_used": 6.75, "uuid": Q_S1_CORE, "bogus": 1})],
        [200],
        None,
    ),
    (
        "put_project_move_and_back",
        [put({"project_uuid": S1}), put({"project_uuid": S2})],
        [200, 200],
        None,
    ),
    (
        "put_broker_echo_string_rt",
        [
            put(
                {
                    "project_uuid": S2,
                    "quota_limit": 50.0,
                    "quota_used": 8.25,
                    "resource_type": "p4",
                    "resource_unit": "hours",
                }
            )
        ],
        [200],
        None,
    ),
    (
        "put_broker_echo_value_unit",
        [put({"quota_used": 8.75, "resource_type": "p4", "resource_unit": "Hours"})],
        [200],
        None,
    ),
    # Q3: refused AFTER admission -> a failed operation row
    (
        "put_type_by_value_400_admitted",
        [put({"resource_type": "GPU A30"})],
        [400],
        None,
    ),
    (
        "put_type_bogus_plus_used_400",
        [put({"resource_type": "bogus", "quota_used": 9.5})],
        [400],
        None,
    ),
    ("put_unit_bogus_400", [put({"resource_unit": "minutes"})], [400], None),
    (
        "put_project_missing_404_admitted",
        [put({"project_uuid": MISSING_PRJ, "quota_used": 9.75})],
        [404],
        None,
    ),
    (
        "put_dup_type_409",
        [put({"resource_type": "core", "quota_used": 2.5}, path=U + Q_PUT_DUP)],
        [409],
        None,
    ),
    (
        "put_dup_project_move_409",
        [put({"project_uuid": P1, "resource_type": "gpu_a30"}, path=U + Q_PUT_DUP)],
        [409],
        None,
    ),
    (
        "put_409_then_writable",
        [
            put({"resource_type": "core"}, path=U + Q_PUT_DUP),
            put({"quota_used": 3.5}, path=U + Q_PUT_DUP),
        ],
        [409, 200],
        None,
    ),
    (
        "put_unknown_uuid_404",
        [put({"quota_used": 1.5}, path=U + Q_UNKNOWN)],
        [404],
        None,
    ),
    ("put_upper_uuid_404", [put({"quota_used": 1.5}, path=T.upper())], [404], None),
    ("put_orphan_row", [put({"quota_used": 1.5}, path=U + Q_ORPHAN)], [200], None),
    ("put_retired_row", [put({"quota_used": 9.5}, path=U + Q_S3_CORE)], [200], None),
    ("put_static_services", [put({"quota_used": 8.0}, "static_services")], [200], None),
    (
        "put_managed_services",
        [put({"quota_used": 8.0}, "managed_services")],
        [200],
        None,
    ),
    ("put_cm_operator", [put({"quota_used": 8.0}, "cm_operator")], [200], None),
    (
        "put_inactive_facop_is_not_inactive",
        [put({"quota_used": 8.0}, "facop")],
        [200],
        None,
    ),
    ("put_member_403", [put({"quota_used": 1.25}, "s1_member")], [403], None),
    ("put_readonly_403", [put({"quota_used": 1.25}, "managed_readonly")], [403], None),
    (
        "put_scoped_get_401",
        [put({"quota_used": 1.25}, "managed_services_scoped_get")],
        [401],
        None,
    ),
    ("put_anon_401", [put({"quota_used": 6.5}, "anon")], [401], None),
    # validation before authentication (§2)
    (
        "put_broker_208_object_rt_400",
        [
            put(
                {
                    "project_uuid": S2,
                    "quota_limit": 50.0,
                    "quota_used": 8.5,
                    "resource_type": {"name": "p4", "value": "P4"},
                    "resource_unit": "Hours",
                    "uuid": Q_PUT,
                    "created_at": fixture.FIXED_STAMP.isoformat(),
                    "updated_at": fixture.FIXED_STAMP.isoformat(),
                }
            )
        ],
        [400],
        None,
    ),
    (
        "put_object_rt_unknown_uuid_anon_400",
        [put(OBJ_RT, "anon", path=U + Q_UNKNOWN)],
        [400],
        None,
    ),
    ("put_string_number_400", [put({"quota_used": "6.5"}, "anon")], [400], None),
    ("put_null_number_400", [put({"quota_used": None}, "anon")], [400], None),
    ("put_bool_number_400", [put({"quota_used": True}, "anon")], [400], None),
    ("put_array_body_400", [put([1, 2], "anon")], [400], None),
    ("put_no_body_400", [R("facop", "PUT", T)], [400], None),
    (
        "put_text_plain_415",
        [raw("facop", "PUT", T, b"not json", "text/plain")],
        [415],
        None,
    ),
    ("put_bound_1e15_ok", [put({"quota_used": 1e15})], [200], None),
    ("put_bound_just_under_ok", [put({"quota_used": 999999999999999.9})], [200], None),
    ("put_bound_1e16_400", [put({"quota_used": 1e16}, "static_services")], [400], None),
    ("put_bound_neg_over_400", [put({"quota_limit": -1000000000000001})], [400], None),
    (
        "put_bound_big_int_anon_400",
        [raw("anon", "PUT", T, ('{"quota_used": %s}' % BIG_INT).encode())],
        [400],
        None,
    ),
    (
        "put_bound_neg_infinity_400",
        [raw("facop", "PUT", T, b'{"quota_limit": -Infinity}')],
        [400],
        None,
    ),
    (
        "put_nan_used_500[NaN]",
        [raw("facop", "PUT", T, b'{"quota_used": NaN}')],
        [500],
        "nan",
    ),
    (
        "put_nan_limit_500[NaN]",
        [raw("static_services", "PUT", T, b'{"quota_limit": NaN}')],
        [500],
        "nan",
    ),
    # --- DELETE (§5)
    (
        "delete_then_again_404",
        [delete(U + Q_DEL_FACOP), delete(U + Q_DEL_FACOP)],
        [200, 404],
        None,
    ),
    ("delete_unknown_404", [delete(U + Q_UNKNOWN)], [404], None),
    ("delete_upper_404", [delete(U + Q_S1_NAS.upper())], [404], None),
    ("delete_orphan_row", [delete(U + Q_ORPHAN)], [200], None),
    (
        "delete_with_body_ignored",
        [R("facop", "DELETE", U + Q_S1_NAS, body={"bogus": 1})],
        [200],
        None,
    ),
    (
        "delete_static_services",
        [delete(U + Q_DEL_STATIC, "static_services")],
        [200],
        None,
    ),
    (
        "delete_managed_services",
        [delete(U + Q_DEL_MANAGED, "managed_services")],
        [200],
        None,
    ),
    ("delete_cm_operator", [delete(U + Q_DEL_CM, "cm_operator")], [200], None),
    (
        "delete_services_and_member",
        [delete(U + Q_S1_GPU, "services_and_member")],
        [200],
        None,
    ),
    ("delete_readonly_403", [delete(U + Q_S1_NAS, "static_readonly")], [403], None),
    ("delete_facview_403", [delete(U + Q_S1_NAS, "facview")], [403], None),
    (
        "delete_scoped_get_401",
        [delete(U + Q_DEL_NORMAL, "managed_services_scoped_get")],
        [401],
        None,
    ),
    ("delete_anon_401", [delete(U + Q_UNKNOWN, "anon")], [401], None),
    # --- Idempotency-Key, sync (§6; A4(e) replays of every terminal status)
    (
        "idem_post_replay_succeeded",
        [
            post(headers=key("k-post"), project_uuid=S1, resource_type="p4"),
            post(headers=key("k-post"), project_uuid=S1, resource_type="p4"),
            post(
                headers=key("k-post"),
                project_uuid=S1,
                resource_type="ram",
                quota_limit=1.0,
            ),
            post(
                "static_services",
                headers=key("k-post"),
                project_uuid=S1,
                resource_type="ram",
            ),
            post(headers=key("k-post"), project_uuid=MISSING_PRJ),
        ],
        [200, 200, 200, 200, 404],
        None,
    ),
    (
        "idem_key_scoped_per_operation_type",
        [
            post(headers=key("k-scope"), project_uuid=S1, resource_type="p4"),
            put({"quota_used": 4.5}, headers=key("k-scope")),
            put({"quota_used": 4.75}, headers=key("k-scope")),
        ],
        [200, 200, 200],
        None,
    ),
    (
        "idem_post_409_consumes_key",
        [
            post(headers=key("k-409"), project_uuid=S1),
            SQL("delete from quotas where uuid = :u", u=Q_S1_CORE),
            post(headers=key("k-409"), project_uuid=S1),
            post(project_uuid=S1),
        ],
        [409, "sql", 409, 200],
        None,
    ),
    (
        "idem_put_400_consumes_key[Q3]",
        [
            put({"resource_type": "bogus"}, headers=key("k-400")),
            put({"quota_used": 4.25}, headers=key("k-400")),
        ],
        [400, 400],
        None,
    ),
    (
        "idem_delete_replay_before_404",
        [
            delete(U + Q_DEL_REPLAY, headers=key("k-del")),
            delete(U + Q_DEL_REPLAY, headers=key("k-del")),
            delete(U + Q_DEL_REPLAY, headers=key("k-del-other")),
        ],
        [200, 200, 404],
        None,
    ),
    (
        "idem_whitespace_key_is_no_key",
        [
            put({"quota_used": 4.0}, headers=key("   ")),
            put({"quota_used": 4.0}, headers=key("   ")),
        ],
        [200, 200],
        None,
    ),
    (
        "idem_key_255_admitted_and_replays",
        [
            put({"quota_used": 4.0}, headers=key(KEY255)),
            put({"quota_used": 9.0}, headers=key(KEY255)),
        ],
        [200, 200],
        None,
    ),
    (
        "idem_key_256_400_before_admission",
        [put({"quota_used": 4.0}, headers=key(KEY256))],
        [400],
        None,
    ),
    ("idem_key_256_post_400", [post(headers=key(KEY256))], [400], None),
    (
        "idem_key_256_async_400",
        [put({"quota_used": 4.0}, headers=key(KEY256, **ASYNC))],
        [400],
        None,
    ),
    (
        "idem_key_256_anon_401",
        [put({"quota_used": 4.0}, "anon", headers=key(KEY256))],
        [401],
        None,
    ),
    (
        "idem_replay_pending_202",
        [
            put({"quota_used": 1.5}, path=U + Q_LOCK, headers=key("k-pend", **ASYNC)),
            put({"quota_used": 1.5}, path=U + Q_LOCK, headers=key("k-pend", **ASYNC)),
            put({"quota_used": 1.5}, path=U + Q_LOCK, headers=key("k-pend")),
        ],
        [202, 202, 202],
        None,
    ),
    (
        "idem_replay_running_202",
        [
            put({"quota_used": 1.5}, path=U + Q_LOCK, headers=key("k-run", **ASYNC)),
            set_status(
                "k-run",
                "running",
                ", lock_owner = 'worker:elsewhere:1', lock_expires_at ="
                " now() + interval '300 seconds', updated_at = now()",
            ),
            put({"quota_used": 1.5}, path=U + Q_LOCK, headers=key("k-run")),
        ],
        [202, "sql", 202],
        None,
    ),
    (
        "idem_replay_cancelled_400",
        [
            put({"quota_used": 1.5}, path=U + Q_LOCK, headers=key("k-cxl", **ASYNC)),
            set_status("k-cxl", "cancelled", ", updated_at = now()"),
            put({"quota_used": 1.5}, path=U + Q_LOCK, headers=key("k-cxl")),
            put({"quota_used": 1.5}, path=U + Q_LOCK, headers=key("k-cxl", **ASYNC)),
        ],
        [202, "sql", 400, 400],
        None,
    ),
    (
        "idem_replay_needs_reconciliation_500",
        [
            put({"quota_used": 1.5}, path=U + Q_LOCK, headers=key("k-nr", **ASYNC)),
            set_status("k-nr", "needs_reconciliation", ", updated_at = now()"),
            put({"quota_used": 1.5}, path=U + Q_LOCK, headers=key("k-nr")),
        ],
        [202, "sql", 500],
        None,
    ),
    (
        "idem_replay_failed_sync_409",
        [
            post(headers=key("k-f409"), project_uuid=S1),
            post(headers=key("k-f409"), project_uuid=S1),
        ],
        [409, 409],
        None,
    ),
    (
        "idem_delete_replay_cancelled_400_after_gone",
        [
            delete(U + Q_DEL_NORMAL, headers=key("k-dc", **ASYNC)),
            set_status("k-dc", "cancelled", ", updated_at = now()"),
            SQL("delete from quotas where uuid = :u", u=Q_DEL_NORMAL),
            delete(U + Q_DEL_NORMAL, headers=key("k-dc")),
        ],
        [202, "sql", "sql", 400],
        None,
    ),
    # --- 423 (§6)
    (
        "async_put_202_then_423s_then_drain",
        [
            put({"quota_used": 1.5}, path=U + Q_LOCK, headers=ASYNC),
            put({"quota_used": 2.5}, path=U + Q_LOCK),
            put({"quota_used": 2.5}, path=U + Q_LOCK, headers=key("k-lock-other")),
            put({"quota_used": 2.5}, path=U + Q_LOCK, headers=ASYNC),
            delete(U + Q_LOCK),
            put({"quota_used": 2.5}, "static_services", path=U + Q_LOCK),
            DRAIN,
            put({"quota_used": 2.5}, path=U + Q_LOCK),
        ],
        [202, 423, 423, 423, 423, 423, "drained", 200],
        None,
    ),
    (
        "sql_active_op_423",
        [
            SQL(
                "insert into fabric_operations (uuid, operation_type, resource_type, resource_uuid, status,"
                " created_at, request_json) values ('f3f30000-0000-4000-8000-000000000001', 'quotas_update',"
                " 'quotas', :q, 'running', now(), cast('{}' as jsonb))",
                q=Q_PUT,
            ),
            put({"quota_used": 6.5}),
            delete(T),
        ],
        ["sql", 423, 423],
        None,
    ),
    # --- async (Prefer: respond-async), drained on the LEGACY worker (A4(c))
    (
        "async_put_drained",
        [put({"quota_used": 6.5}, headers=ASYNC), DRAIN, R("facop", "GET", T)],
        [202, "drained", 200],
        None,
    ),
    (
        "async_put_managed_services_drained",
        [put({"quota_used": 6.5}, "managed_services", headers=ASYNC), DRAIN],
        [202, "drained"],
        None,
    ),
    (
        "async_put_static_services_drained",
        [put({"quota_used": 6.5}, "static_services", headers=ASYNC), DRAIN],
        [202, "drained"],
        None,
    ),
    (
        "async_post_keyed_replays_then_drain",
        [
            post(
                headers=key("k-apost", **ASYNC),
                project_uuid=S2,
                resource_type="gpu_a30",
            ),
            post(
                headers=key("k-apost", **ASYNC),
                project_uuid=S2,
                resource_type="gpu_a30",
            ),
            post(headers=key("k-apost"), project_uuid=S2, resource_type="gpu_a30"),
            DRAIN,
            post(headers=key("k-apost"), project_uuid=S2, resource_type="gpu_a30"),
            DRAIN,
        ],
        [202, 202, 202, "drained", 200, "idle"],
        None,
    ),
    (
        "async_post_same_tuple_twice_second_fails_409",
        [post(headers=ASYNC), post(headers=ASYNC), DRAIN, DRAIN],
        [202, 202, "drained", "drained"],
        None,
    ),
    (
        "async_post_prevalidated_404",
        [post(headers=ASYNC, project_uuid=MISSING_PRJ), DRAIN],
        [404, "idle"],
        None,
    ),
    (
        "async_bad_put_202_worker_fails_400[Q3]",
        [
            put(
                {"resource_type": "bogus"},
                path=U + Q_ASYNC,
                headers=key("k-abad", **ASYNC),
            ),
            DRAIN,
            put({"quota_used": 1.5}, path=U + Q_ASYNC, headers=key("k-abad")),
        ],
        [202, "drained", 400],
        None,
    ),
    (
        "async_put_404_project_on_worker",
        [put({"project_uuid": MISSING_PRJ}, headers=ASYNC), DRAIN],
        [202, "drained"],
        None,
    ),
    (
        "async_delete_drained_then_replay",
        [
            delete(U + Q_ASYNC_DEL, headers=key("k-adel", **ASYNC)),
            R("facop", "GET", U + Q_ASYNC_DEL),
            DRAIN,
            delete(U + Q_ASYNC_DEL, headers=key("k-adel")),
            delete(U + Q_ASYNC_DEL),
        ],
        [202, 200, "drained", 200, 404],
        None,
    ),
    (
        "async_put_row_deleted_before_worker",
        [
            put({"quota_used": 3.5}, path=U + Q_LOCK, headers=ASYNC),
            SQL("delete from quotas where uuid = :u", u=Q_LOCK),
            DRAIN,
        ],
        [202, "sql", "drained"],
        None,
    ),
    (
        "async_prefer_wait_param",
        [
            put(
                {"quota_used": 2.25},
                path=U + Q_S2_RAM,
                headers={"Prefer": "respond-async, wait=10"},
            )
        ],
        [202],
        None,
    ),
    (
        "async_prefer_upper",
        [
            put(
                {"quota_used": 2.25},
                path=U + Q_S2_CORE,
                headers={"Prefer": "RESPOND-ASYNC"},
            )
        ],
        [202],
        None,
    ),
    (
        "async_prefer_semicolon_is_sync[Q10]",
        [
            put(
                {"quota_used": 2.25},
                path=U + Q_S1_RAM,
                headers={"Prefer": "respond-async;wait=5"},
            )
        ],
        [200],
        None,
    ),
    (
        "async_prefer_return_minimal_is_sync",
        [
            put(
                {"quota_used": 2.25},
                path=U + Q_S1_DISK,
                headers={"Prefer": "return=minimal"},
            )
        ],
        [200],
        None,
    ),
    (
        "async_denied_readonly_403",
        [put({"quota_used": 2.25}, "managed_readonly", headers=ASYNC)],
        [403],
        None,
    ),
]

# The commit structure legacy shows (parity-cases §3, §13.2) -- asserted on
# the legacy leg so the A/B equality cannot be vacuous. (step -> shape)
_OP = "fabric_operations"
ADMIT = [(_OP, "INSERT", "pending")]
LEASE = [(_OP, "UPDATE", "running")]
TOKEN = [("service_tokens", "UPDATE", None)]
EXPECTED_SHAPES = {
    ("put_used_float", 0): [
        ADMIT,
        LEASE,
        [("quotas", "UPDATE", None), (_OP, "UPDATE", "succeeded")],
    ],
    ("put_managed_services", 0): [
        TOKEN,
        ADMIT,
        LEASE,
        [("quotas", "UPDATE", None), (_OP, "UPDATE", "succeeded")],
    ],
    ("post_normal", 0): [
        ADMIT,
        LEASE,
        [("quotas", "INSERT", None), (_OP, "UPDATE", "succeeded")],
    ],
    ("delete_orphan_row", 0): [
        ADMIT,
        LEASE,
        [("quotas", "DELETE", None), (_OP, "UPDATE", "succeeded")],
    ],
    ("put_type_by_value_400_admitted", 0): [ADMIT, LEASE, [(_OP, "UPDATE", "failed")]],
    ("put_dup_type_409", 0): [ADMIT, LEASE, [(_OP, "UPDATE", "failed")]],
    ("async_put_drained", 0): [
        [(_OP, "INSERT", "pending"), ("job_queue", "INSERT", "queued")]
    ],
    ("async_put_managed_services_drained", 0): [
        TOKEN,
        [(_OP, "INSERT", "pending"), ("job_queue", "INSERT", "queued")],
    ],
    ("idem_key_256_400_before_admission", 0): [],
    ("post_type_bogus_400", 0): [],
    ("async_put_202_then_423s_then_drain", 1): [],
}


def _canon(shape):
    return [sorted(txn, key=repr) for txn in shape]


@pytest.mark.parametrize(
    "case_id, steps, expected, deviation", WRITE_CASES, ids=[c[0] for c in WRITE_CASES]
)
def test_quotas_write_cases_ab(ab, case_id, steps, expected, deviation):
    """Each write case on both stacks through the state oracle: status,
    masked body, header contract + Location, state diff, write journal
    (commit structure and every committed row image), the gap, stamp order
    and the metrics/console lines must agree, step by step -- except the
    NaN console line, the one named deviation a write case may show."""
    legacy, port = _run_ab(ab, steps)
    got = [
        o.status
        if o.status is not None
        else json.loads(o.body_bytes.decode().replace("'", '"'))
        for o, _out in legacy
    ]
    assert got == expected, (
        case_id,
        [(o.status, o.body_bytes[:300]) for o, _o in legacy],
    )
    for n, ((l_obs, _lo), (p_obs, _po)) in enumerate(zip(legacy, port)):
        if (case_id, n) in EXPECTED_SHAPES:
            assert _canon(journal_shape(l_obs)) == _canon(
                EXPECTED_SHAPES[(case_id, n)]
            ), (case_id, n, journal_shape(l_obs))
    failures = []
    COMPARED["write_cases"].add(case_id)
    for n, ((l_obs, _lo), (p_obs, _po)) in enumerate(zip(legacy, port)):
        differences = _compare(l_obs, p_obs)
        facets = oracle.facet_names(differences)
        if deviation == "nan" and l_obs.status == 500:
            # NaN: same 500 bytes, nothing committed on either stack; only
            # the console line (the driver's exception text) may differ
            assert l_obs.state_diff == {} and l_obs.journal == [], (
                case_id,
                l_obs.journal,
            )
            assert [line.split(" ", 1)[0] for line in l_obs.console_lines] == [
                "ERROR"
            ], l_obs.console_lines
            extra = [f for f in facets if f != "console_lines"]
            if extra:
                failures.append(
                    _diff_report(
                        case_id,
                        n,
                        l_obs,
                        p_obs,
                        [d for d in differences if not d.startswith("console_lines")],
                    )
                )
            continue
        if differences:
            failures.append(_diff_report(case_id, n, l_obs, p_obs, differences))
    assert not failures, "quotas write A/B divergence (indent %d): %s" % (
        ab.indent,
        json.dumps(failures, indent=1, default=str),
    )


def test_quotas_write_case_table_is_non_vacuous(ab):
    statuses = {
        s
        for _i, _st, expected, _d in WRITE_CASES
        for s in expected
        if isinstance(s, int)
    }
    assert statuses == {200, 202, 400, 401, 403, 404, 409, 415, 423, 500}
    ids = [c[0] for c in WRITE_CASES]
    assert len(ids) == len(set(ids))
    for case, step in EXPECTED_SHAPES:
        assert case in ids, case
    drained = [c for c in WRITE_CASES if DRAIN in c[1]]
    assert len(drained) >= 8


def test_quotas_async_contract_on_legacy(ab):
    """The 202's Location and details name the operation the journal shows
    born, and the drained job ends succeeded with attempts=1 even when its
    operation failed (§6) -- asserted on the legacy leg of the A/B cases, so
    the agreement above means the port leaves the same."""
    steps = [
        put({"resource_type": "bogus"}, path=U + Q_ASYNC, headers=key("k-x", **ASYNC)),
        DRAIN,
    ]
    legacy = _observe(ab, False, steps)
    accepted, drained = legacy[0][0], legacy[1][0]
    view = oracle.masked_view(accepted)
    assert (
        view["headers"]["location"] == ab.server_url + "/admin/operations/<new-op-1>"
    ), view["headers"]
    assert (
        "Quotas operation '<new-op-1>' accepted (status = 'pending')"
        in view["body"].decode()
    )
    ((op_uuid, op_row),) = drained.at_rest["fabric_operations"].items()
    (job_row,) = drained.at_rest["job_queue"].values()
    assert op_row["status"] == "failed" and job_row["status"] == "succeeded", (
        op_row,
        job_row,
    )
    assert job_row["attempts"] == 1 and job_row["resource_key"] == op_uuid
    assert len(journal_shape(drained)) == 4, journal_shape(drained)


def _put_target_row(ab):
    from sqlalchemy import text

    with ab.app.app_context():
        return ab.db.session.execute(
            text("select quota_limit, quota_used from quotas where uuid = :u"),
            {"u": Q_PUT},
        ).one()


@pytest.mark.parametrize("is_port", [False, True], ids=["legacy", "port"])
def test_a_commit_between_the_preload_and_the_executor_is_not_lost(ab, is_port, monkeypatch):
    """17f-3 review blocker: the PUT handler loads the quota before admission
    and the port's session does not expire on commit. Another request's
    terminal commit landing in that window (a concurrent PUT on the same uuid
    that finished just before this one's admission) must not leave the
    executor holding the pre-admission values: legacy's expired session reads
    the row afresh, so a PUT that sets a column back to the value it first
    read is written. Without the executor's populate_existing the unit of
    work saw "no change", wrote only updated_at and answered 200."""
    from fabric_api.services import quotas as port_service
    from swagger_server.response_code import quotas_controller as legacy_controller

    stale = _put_target_row(ab)[0]

    def concurrent_commit():
        _sql(ab, "update quotas set quota_limit = :v where uuid = :u", v=stale + 7.0, u=Q_PUT)

    if is_port:
        original = port_service.run_quota_operation

        async def wrapped(*args, **kwargs):
            concurrent_commit()
            return await original(*args, **kwargs)

        monkeypatch.setattr(port_service, "run_quota_operation", wrapped)
    else:
        original = legacy_controller.run_quota_operation

        def wrapped(*args, **kwargs):
            concurrent_commit()
            return original(*args, **kwargs)

        monkeypatch.setattr(legacy_controller, "run_quota_operation", wrapped)

    status, body, _headers = _call(ab, is_port, "facop", "PUT", T, body={"quota_limit": stale})
    assert status == 200, body[:300]
    assert _put_target_row(ab)[0] == stale, "PUT answered 200 but its quota_limit was not written"


def test_zz_auth_console_deviations_are_all_used(ab):
    """The AUTH_CONSOLE_DEVIATIONS table cannot go stale: after a FULL run
    every entry absorbed at least one step (legacy-vs-legacy: none may).
    Runs last (file order); skips when the run was a -k subset."""
    full = COMPARED["read_cells"] == len(IDENTITIES) * len(READ_SHAPES) and COMPARED[
        "write_cases"
    ] == {c[0] for c in WRITE_CASES}
    if not full:
        pytest.skip("not a full run: %r read cells, %d write cases" % (
            COMPARED["read_cells"], len(COMPARED["write_cases"])))
    print("AUTH_DEVIATION_STEPS indent=%d %s" % (ab.indent, json.dumps(AUTH_DEVIATION_STEPS)))
    if SELF_CHECK:
        assert all(v == 0 for v in AUTH_DEVIATION_STEPS.values()), AUTH_DEVIATION_STEPS
    else:
        unused = [k for k, v in AUTH_DEVIATION_STEPS.items() if v == 0]
        assert not unused, ("stale AUTH_CONSOLE_DEVIATIONS entries", AUTH_DEVIATION_STEPS)
