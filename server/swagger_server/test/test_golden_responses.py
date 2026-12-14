"""Golden-response capture/compare harness (agent G3, Deployment step 3;
extended for the step-14 FastAPI pilot A/B oracle).

Uses the live Connexion app as the oracle. The compare test degrades
gracefully: if no golden files exist, or the app / test-client / DB cannot be
constructed, it SKIPS rather than hard-failing -- so a DB-less CI run is clean.

Record format (v2, step 14a)
----------------------------
Each ``golden/<operationId>.json`` stores status_code, the CANONICALIZED body
(legacy field, whitelist-fallback comparisons only), the RAW body text, the
response-header contract subset, and the dataset marker + JSON indent it was
captured under. Raw-byte + header comparison is the primary oracle; the
canonical-JSON fallback applies ONLY to operationIds registered in
``golden_expected_diffs.yaml`` with a documented reason.

Dataset guard: DB-dependent goldens are only meaningful against the exact
dataset they were captured from. Records carry a ``dataset`` name; compare
runs skip records whose dataset does not match the ``GOLDEN_DATASET`` env var
(the step-14 live suite seeds the fixture dataset and sets it). Records
captured with no dataset ("" -- the legacy behavior) compare in any run.

Capture mode
------------
Capture goldens for operations the harness can drive ANONYMOUSLY: GETs with
no required path params, GETs whose path params the fixture maps below cover,
and the write ops registered in ``FIXTURE_OP_REQUEST`` (method + a
schema-VALID body). A write op's golden is its anonymous 401: the auth
decorator answers before any handler runs, so the capture leaves no row
(step 17e-2, and 17f-2 for quotas, which added PUT; the no-row pins live in
test_fastapi_pilot_live's re-capture and Connexion compare):

    docker compose up -d database            # bring the DB up
    source .env                              # load env (PYTHONPATH=./server, etc.)
    CAPTURE_GOLDEN=1 GOLDEN_BASE_URL=http://127.0.0.1:6000 PYTHONPATH=./server \\
        uv run python server/swagger_server/test/test_golden_responses.py

``GOLDEN_OPS`` (comma-separated operationIds) scopes capture; ``GOLDEN_DATASET``
stamps the records. Without GOLDEN_BASE_URL an in-process Connexion test client
is used (NOTE: it has no db.init_app, so DB-backed ops 500 -- prefer a base URL
or a driver from the live suite).

Run the compare test
--------------------
    uv run python -m pytest server/swagger_server/test/test_golden_responses.py
    # (skips cleanly with no goldens / no DB / no matching dataset)
"""

from __future__ import absolute_import

import json
import os

try:  # pytest is optional at import time (also runnable as a plain script)
    import pytest
except Exception:  # pragma: no cover
    pytest = None


# ---------------------------------------------------------------------------
# Resilient helper import (mirrors the drift suite; avoids hard dep on the
# package __init__ which pulls in flask_testing).
# ---------------------------------------------------------------------------


def _load_harness():
    try:
        from swagger_server.test import _harness_util as h  # noqa: WPS433

        return h
    except Exception:  # pragma: no cover - env-dependent fallback
        import importlib.util

        path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "_harness_util.py"
        )
        spec = importlib.util.spec_from_file_location("_g3_harness_util", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


def _load_fixture():
    """The pilot fixture module (DB-free at import): the D4 constants the
    storage goldens and the D5 constants the quotas goldens are built from
    live there, never retyped here."""
    try:
        from swagger_server.test import _pilot_fixture as fixture  # noqa: WPS433

        return fixture
    except Exception:  # pragma: no cover - env-dependent fallback
        import importlib.util

        path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "_pilot_fixture.py"
        )
        spec = importlib.util.spec_from_file_location("_g3_pilot_fixture", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


_h = _load_harness()
_fixture = _load_fixture()
GOLDEN_DIR = _h.GOLDEN_DIR
EXPECTED_DIFFS_PATH = os.path.join(_h._THIS_DIR, "golden_expected_diffs.yaml")

# Response headers that are part of the wire contract (cors_response.py sets
# these on every response). Names compare case-insensitively; values compare
# exactly after RFC 7230 OWS strip (werkzeug's test client preserves a
# trailing space in X-Error that any real HTTP hop strips).
HEADER_CONTRACT = (
    "Content-Type",
    "Access-Control-Allow-Origin",
    "Vary",
    "Access-Control-Allow-Credentials",
    "Access-Control-Allow-Methods",
    "Access-Control-Allow-Headers",
    "Access-Control-Expose-Headers",
    "X-Error",
)


# ---------------------------------------------------------------------------
# Which operations are safe to capture without authentication or a request body
# ---------------------------------------------------------------------------

# Documented fixture values for templated path params, applied to EVERY
# operation using that param name. Add entries here as realistic fixtures
# become available.
FIXTURE_PATH_PARAMS = {
    # "uuid": "00000000-0000-0000-0000-000000000000",
}

# Per-operation fixture path params (take precedence over the global map);
# lets a single {uuid} op join the goldens without dragging every other
# {uuid} op into capture scope. Values come from the step-14 pilot fixture
# dataset (test/_pilot_fixture.py).
FIXTURE_OP_PATH_PARAMS = {
    "announcements_uuid_get": {"uuid": "a0000000-0000-4000-8000-000000000002"},
    # anonymous-tier golden; authenticated tiers are A/B-compared live
    "projects_uuid_get": {"uuid": "e0000000-0000-4000-8000-0000000000a1"},
    # step 17 domain 1. capture_goldens drives anonymously, so these four pin
    # the anonymous 401 rather than a body -- the uuid is still needed to
    # build a concrete path.
    "core_api_metrics_people_details_uuid_get": {
        "uuid": "d0000000-0000-4000-8000-000000000001"
    },
    "core_api_metrics_projects_details_uuid_get": {
        "uuid": "e0000000-0000-4000-8000-0000000000a1"
    },
    "core_api_metrics_events_people_membership_uuid_get": {
        "uuid": "d0000000-0000-4000-8000-000000000001"
    },
    "core_api_metrics_events_projects_membership_uuid_get": {
        "uuid": "e0000000-0000-4000-8000-0000000000a1"
    },
    # step 17 domain 3 (17d-2): the anonymous 401 again; RICH is the target
    # the identity matrix drives, so the golden path and the A/B path agree.
    "people_uuid_get": {"uuid": "d3000000-0000-4000-8000-000000000001"},
    # step 17 domain 4 (17e-2): the anonymous 401 for the three {uuid} storage
    # ops. alpha-vol is the parity-cases §1.2 target; anonymous never reaches
    # the lookup, so the uuid only builds a concrete path. Imported, not
    # retyped: the fixture owns the D4 world.
    "storage_uuid_get": {"uuid": _fixture.D4_STG_ALPHA},
    "storage_uuid_patch": {"uuid": _fixture.D4_STG_ALPHA},
    "storage_uuid_delete": {"uuid": _fixture.D4_STG_ALPHA},
    # step 17 domain 5 (17f-2): the anonymous 401 for the three {uuid} quotas
    # ops. GET and PUT name the PUT target (S2 p4, 50/5). DELETE names the
    # plain-delete fodder row (S3 p4) and not the PUT target: anonymous never
    # reaches the lookup, but if the gate ever leaked, the delete would show
    # as one missing fodder row instead of also turning the GET and PUT
    # goldens into 404s.
    "quotas_uuid_get": {"uuid": _fixture.D5_PUT_TARGET_UUID},
    "quotas_uuid_put": {"uuid": _fixture.D5_PUT_TARGET_UUID},
    "quotas_uuid_delete": {"uuid": _fixture.D5_QTA_DEL_NORMAL},
}

# Per-operation request shape for the NON-GET ops in capture scope (17e-2).
# GET stays the default for everything else. Each write's golden is the
# anonymous 401 with a schema-VALID body: Connexion validates the body before
# the auth decorator runs (plan §1.5, parity-cases §2), so an invalid body
# would capture a 400 that says nothing about the gate. The bodies reference
# the D4 world (S1 + its member), with the date-time ``expires_on`` shape
# ``normalize_date_to_utc`` accepts (a date-only string is the parity-cases
# K 400), so the same request, authenticated, is the "normal" POST 200 --
# but capture_goldens never authenticates, and the decorator answers before
# any handler, so no row is ever written.
FIXTURE_OP_REQUEST = {
    "storage_post": {
        "method": "post",
        "json": {
            "expires_on": "2027-02-01T00:00:00+00:00",
            "project_uuid": _fixture.D4_PROJECT_S1_UUID,
            "requested_by_uuid": _fixture.D4_MEMBER_UUID,
            "site_list": ["RENC", "UKY"],
            "volume_name": "golden-anon-vol",
            "volume_size_gb": 1,
        },
    },
    "storage_uuid_patch": {"method": "patch", "json": {"volume_size_gb": 1}},
    "storage_uuid_delete": {"method": "delete"},
    # step 17 domain 5 (17f-2). Same rule, and the body must also sit inside
    # the +-1e15 bound on the two numbers (parity-cases 17f §12.7) or the
    # capture is the pre-auth 400. POST is the probe's valid body on P2, the
    # project that holds no quota row, so authenticated it would create one.
    # PUT is the first PUT in the harness: a FLOAT that differs from the
    # row's seeded quota_used (5.0), so authenticated it would change a
    # column -- a leak could not hide as a no-op update.
    "quotas_post": {
        "method": "post",
        "json": {
            "project_uuid": _fixture.D5_POST_PROJECT_UUID,
            "quota_limit": 10.0,
            "quota_used": 0.0,
            "resource_type": "core",
            "resource_unit": "hours",
        },
    },
    "quotas_uuid_put": {"method": "put", "json": {"quota_used": 6.5}},
    "quotas_uuid_delete": {"method": "delete"},
}


def _request_for(op_id):
    """``{"method": ..., "json": ...}`` for an op: FIXTURE_OP_REQUEST or GET."""
    spec = FIXTURE_OP_REQUEST.get(op_id) or {}
    return {"method": spec.get("method", "get"), "json": spec.get("json")}


def _fixture_value(op_id, param):
    per_op = FIXTURE_OP_PATH_PARAMS.get(op_id) or {}
    if param in per_op:
        return per_op[param]
    return FIXTURE_PATH_PARAMS.get(param)


def _ops_filter():
    """Return the set of operationIds to capture, or None for all."""
    raw = os.environ.get("GOLDEN_OPS", "").strip()
    if not raw:
        return None
    return {part.strip() for part in raw.split(",") if part.strip()}


def _capturable_operations():
    """Yield (operation_id, concrete_path, request) for ops we can drive
    anonymously; ``request`` is ``{"method": ..., "json": ...}``.

    Includes GETs with no required path params, GETs whose path params are
    all covered by the fixture maps, and the ops FIXTURE_OP_REQUEST registers
    under their declared method. GOLDEN_OPS (comma-separated) narrows the set
    when present.
    """
    only = _ops_filter()
    for op_id, path, method, _op in _h.iter_swagger_operations():
        request = _request_for(op_id)
        if method != request["method"]:
            continue
        if only is not None and op_id not in only:
            continue
        params = _h.required_path_params(path)
        if params and not all(_fixture_value(op_id, p) is not None for p in params):
            continue
        concrete = path
        for p in params:
            concrete = concrete.replace("{%s}" % p, str(_fixture_value(op_id, p)))
        yield op_id, concrete, request


def _canonicalize(raw_bytes):
    """Canonicalize a response body to a stable string for diffing.

    JSON bodies are re-serialized with sorted keys + fixed separators so key
    ordering and whitespace never cause spurious diffs. Non-JSON bodies are
    returned as decoded text.
    """
    text = raw_bytes.decode("utf-8") if isinstance(raw_bytes, bytes) else raw_bytes
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        return text
    return json.dumps(parsed, sort_keys=True, indent=2, ensure_ascii=False)


def contract_headers(headers):
    """Reduce a header mapping to the contract subset: {lower-name: value}."""
    lowered = {}
    for key in headers.keys():
        lowered[key.lower()] = headers[key]
    out = {}
    for name in HEADER_CONTRACT:
        value = lowered.get(name.lower())
        if value is not None:
            out[name.lower()] = value.strip() if isinstance(value, str) else value
    return out


def _load_expected_diffs():
    """Return {operationId: metadata} for intentionally changed goldens."""
    if not os.path.exists(EXPECTED_DIFFS_PATH):
        return {}
    import yaml

    with open(EXPECTED_DIFFS_PATH) as fh:
        data = yaml.safe_load(fh) or {}
    return data.get("expected_diffs") or {}


# ---------------------------------------------------------------------------
# Drivers: anything with .get(path, headers=None) -> (status, headers, bytes)
# and .request(method, path, headers=None, json=None) -> the same triple
# (``json=None`` sends no body and no Content-Type, on both adapters).
# ---------------------------------------------------------------------------


class WerkzeugDriver:
    """Adapt a Werkzeug/Flask test client (the in-process Connexion app)."""

    def __init__(self, client):
        self._client = client

    def get(self, path, headers=None):
        return self.request("get", path, headers=headers)

    def request(self, method, path, headers=None, json=None):
        # Anonymity is a property of the CLIENT as well as of the headers: a
        # werkzeug test client carries a cookie jar that set_cookie() -- or a
        # Set-Cookie on an earlier response -- fills and sends on every later
        # request. The jar must be empty going in (werkzeug 2.2.3 exposes it
        # as ``client.cookie_jar``; if a werkzeug upgrade renames it, move
        # this pin with it rather than drop it).
        jar = self._client.cookie_jar
        assert not list(jar), "test client carries cookies: %r" % sorted(
            cookie.name for cookie in jar
        )
        resp = self._client.open(
            path, method=method.upper(), headers=headers or {}, json=json
        )
        return resp.status_code, dict(resp.headers.items()), resp.get_data()


class HttpxLikeDriver:
    """Adapt an httpx-style client (fastapi.testclient.TestClient or a
    requests.Session bound to a base URL)."""

    def __init__(self, client, base_url=""):
        self._client = client
        self._base_url = base_url.rstrip("/")

    def get(self, path, headers=None):
        return self.request("get", path, headers=headers)

    def request(self, method, path, headers=None, json=None):
        resp = self._client.request(
            method.upper(), self._base_url + path, headers=headers or {}, json=json
        )
        return resp.status_code, dict(resp.headers.items()), resp.content


def _default_driver():
    """Driver from GOLDEN_BASE_URL when set, else the in-process app."""
    base_url = os.environ.get("GOLDEN_BASE_URL")
    if base_url:
        import requests  # transitive runtime dep (connexion requires it)

        return HttpxLikeDriver(requests.Session(), base_url)
    return WerkzeugDriver(_build_test_client())


def _build_test_client():
    """Construct a Connexion test client, or raise (caller converts to skip)."""
    import connexion

    from swagger_server.encoder import JSONEncoder

    spec_dir = os.path.join(_h._SWAGGER_SERVER_DIR, "swagger")
    app = connexion.App(__name__, specification_dir=spec_dir)
    app.app.json_encoder = JSONEncoder
    app.add_api("swagger.yaml")
    return app.app.test_client()


# ---------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------


def capture_goldens(driver=None, golden_dir=None):
    """Capture goldens for every capturable op. Returns list of written ids.

    Every request is ANONYMOUS by construction: no headers are passed, so no
    cookie and no bearer ever reaches the app, and a write op's capture is
    the decorator's 401 (``test_capture_drives_every_op_anonymously`` pins
    the driver side; the live re-capture pins the no-row side).
    """
    if driver is None:
        driver = _default_driver()
    if golden_dir is None:
        golden_dir = GOLDEN_DIR
    dataset = os.environ.get("GOLDEN_DATASET", "")
    indent = os.environ.get("CORE_API_JSON_RESPONSE_INDENT", "0")
    os.makedirs(golden_dir, exist_ok=True)
    written = []
    for op_id, concrete_path, request in _capturable_operations():
        status, headers, raw = driver.request(
            request["method"], concrete_path, json=request["json"]
        )
        record = {
            "operationId": op_id,
            "path": concrete_path,
            "status_code": status,
            "body": _canonicalize(raw),
            "raw_body": raw.decode("utf-8") if isinstance(raw, bytes) else raw,
            "headers": contract_headers(headers),
            "dataset": dataset,
            "indent": indent,
        }
        # Only a non-GET record carries its request shape, so the GET corpus
        # keeps its v2 record format byte-for-byte.
        if request["method"] != "get":
            record["method"] = request["method"]
        if request["json"] is not None:
            record["request_json"] = request["json"]
        out_path = os.path.join(golden_dir, "%s.json" % op_id)
        with open(out_path, "w") as fh:
            json.dump(record, fh, sort_keys=True, indent=2, ensure_ascii=False)
            fh.write("\n")
        written.append(op_id)
    return written


# ---------------------------------------------------------------------------
# Compare
# ---------------------------------------------------------------------------


def _existing_goldens():
    if not os.path.isdir(GOLDEN_DIR):
        return []
    return sorted(f[:-5] for f in os.listdir(GOLDEN_DIR) if f.endswith(".json"))


def load_golden(op_id):
    with open(os.path.join(GOLDEN_DIR, "%s.json" % op_id)) as fh:
        return json.load(fh)


def _dataset_active(stored):
    """A record compares only when its capture conditions hold now."""
    if stored.get("dataset", "") != os.environ.get("GOLDEN_DATASET", ""):
        return False
    stored_indent = stored.get("indent")
    if stored_indent is not None and stored_indent != os.environ.get(
        "CORE_API_JSON_RESPONSE_INDENT", "0"
    ):
        return False
    return True


def compare_golden_record(stored, status, headers, raw, expected_diffs):
    """Return a list of mismatch strings for one golden record.

    Primary oracle: status + RAW body bytes + header-contract subset.
    Canonical-JSON fallback applies only to whitelisted operationIds.
    """
    op_id = stored["operationId"]
    mismatches = []
    if status != stored["status_code"]:
        return ["%s: status %s != golden %s" % (op_id, status, stored["status_code"])]

    raw_text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    golden_raw = stored.get("raw_body")
    if golden_raw is not None:
        if raw_text != golden_raw:
            if op_id in expected_diffs:
                if _canonicalize(raw_text) != stored["body"]:
                    mismatches.append(
                        "%s: canonical body diff (whitelisted raw diff)" % op_id
                    )
            else:
                mismatches.append("%s: raw body diff" % op_id)
    else:  # legacy v1 record: canonical body only
        if _canonicalize(raw_text) != stored["body"] and op_id not in expected_diffs:
            mismatches.append("%s: canonical body diff" % op_id)

    golden_headers = stored.get("headers")
    if golden_headers is not None:
        current = contract_headers(headers)
        # expected_diffs is a BODY-only canonicalization fallback. Header
        # parity is an independent surface and must never be suppressed by a
        # body allowance.
        if current != golden_headers:
            mismatches.append(
                "%s: header contract diff: golden %s != current %s"
                % (op_id, golden_headers, current)
            )
    return mismatches


def test_expected_body_diff_does_not_suppress_header_mismatch():
    """A body-format allowance must leave the header oracle fully active."""
    stored = {
        "operationId": "version_get",
        "status_code": 200,
        "raw_body": '{"status": 200}',
        "body": _canonicalize('{"status": 200}'),
        "headers": {"content-type": "application/json"},
    }
    expected_diffs = {"version_get": {"reason": "intentional body formatting"}}
    mismatches = compare_golden_record(
        stored,
        200,
        {"Content-Type": "application/problem+json"},
        b'{ "status": 200 }',
        expected_diffs,
    )
    assert mismatches == [
        "version_get: header contract diff: golden "
        "{'content-type': 'application/json'} != current "
        "{'content-type': 'application/problem+json'}"
    ]


def compare_against_goldens(driver, golden_ids=None):
    """Drive every (dataset-active) golden through ``driver``; return mismatches."""
    expected_diffs = _load_expected_diffs()
    mismatches = []
    compared = []
    for op_id in golden_ids if golden_ids is not None else _existing_goldens():
        stored = load_golden(op_id)
        if not _dataset_active(stored):
            continue
        status, headers, raw = driver.request(
            stored.get("method", "get"), stored["path"], json=stored.get("request_json")
        )
        compared.append(op_id)
        mismatches.extend(
            compare_golden_record(stored, status, headers, raw, expected_diffs)
        )
    return compared, mismatches


def _skip(reason):
    if pytest is not None:
        pytest.skip(reason)
    else:  # nose / unittest path
        try:
            from unittest import SkipTest
        except Exception:  # pragma: no cover
            raise RuntimeError("SKIP: " + reason)
        raise SkipTest(reason)


def test_golden_responses_match():
    """Compare current responses against stored goldens, or skip cleanly.

    Skips when (a) no goldens have been captured, (b) the app/test-client/DB
    cannot be constructed in this environment, or (c) no stored record's
    dataset/indent capture conditions are active in this environment.
    """
    goldens = _existing_goldens()
    if not goldens:
        _skip(
            "golden oracle requires captured goldens; run with CAPTURE_GOLDEN=1 "
            "against the live app (see module docstring)"
        )

    expected_diffs = _load_expected_diffs()
    unused_expected_diffs = sorted(set(expected_diffs) - set(goldens))
    assert not unused_expected_diffs, (
        "expected golden diffs are registered for uncaptured operationIds: %s"
        % unused_expected_diffs
    )

    try:
        driver = _default_driver()
    except Exception as exc:  # noqa: BLE001
        _skip("golden oracle requires DB/app; could not build test client: %r" % exc)

    try:
        compared, mismatches = compare_against_goldens(driver)
    except Exception as exc:  # noqa: BLE001
        _skip("golden oracle requires DB/app; request failed: %r" % exc)

    if not compared:
        _skip(
            "no golden record matches the active GOLDEN_DATASET/"
            "CORE_API_JSON_RESPONSE_INDENT capture conditions"
        )
    assert not mismatches, (
        "golden mismatch (re-capture if the change is intentional, or "
        "pre-register it in golden_expected_diffs.yaml): %s" % mismatches
    )


def test_expected_golden_diffs_file_is_valid():
    """Intentional golden changes must be documented against real operationIds."""
    expected_diffs = _load_expected_diffs()
    valid_ops = _h.swagger_operation_ids()
    unknown = sorted(set(expected_diffs) - valid_ops)
    assert not unknown, (
        "golden_expected_diffs.yaml references unknown operationIds: %s" % unknown
    )
    missing_reason = [
        op_id
        for op_id, meta in expected_diffs.items()
        if not isinstance(meta, dict) or not meta.get("reason")
    ]
    assert not missing_reason, (
        "expected golden diffs must include a non-empty reason: %s" % missing_reason
    )


# Every operationId that must have a golden on disk. This is the only check
# in the suite that runs DB-free and cannot skip, which is the whole point:
# compare_against_goldens() skips -- never fails -- when no stored record
# matches the active GOLDEN_DATASET/CORE_API_JSON_RESPONSE_INDENT, so a domain
# whose goldens were never captured reports parity green having compared
# nothing. Declaring a domain ported without capturing its goldens fails here.
EXPECTED_GOLDEN_OPS = {
    "version_get",
    "announcements_get",
    "announcements_uuid_get",
    "projects_uuid_get",
    "core_api_metrics_overview_get",
    "core_api_metrics_events_get",
    "core_api_metrics_events_people_membership_uuid_get",
    "core_api_metrics_events_projects_membership_uuid_get",
    "core_api_metrics_people_get",
    "core_api_metrics_people_details_uuid_get",
    "core_api_metrics_projects_get",
    "core_api_metrics_projects_details_uuid_get",
    "journey_tracker_people_get",
    "people_get",
    "people_uuid_get",
    "people_preferences_get",
    "people_profile_otheridentity_types_get",
    "people_profile_personalpage_types_get",
    "people_profile_preferences_get",
    "people_services_auth_get",
    # step 17 domain 4 (17e-2): six anonymous goldens, captured BEFORE the
    # port (17e-3) -- see PRE_PORT_GOLDEN_OPS for how the pilot side is
    # kept honest until then.
    "storage_get",
    "storage_post",
    "storage_sites_get",
    "storage_uuid_get",
    "storage_uuid_patch",
    "storage_uuid_delete",
    # step 17 domain 5 (17f-2): five anonymous goldens, captured BEFORE the
    # port and held in PRE_PORT_GOLDEN_OPS until 17f-3 ported all five.
    "quotas_get",
    "quotas_post",
    "quotas_uuid_get",
    "quotas_uuid_put",
    "quotas_uuid_delete",
}

# Goldens that exist AHEAD of their port. 17c-2 and 17d-2 deferred the new
# domain's anonymous goldens to the port slice because the scoped re-capture
# (GOLDEN_OPS = the ported list) could not produce them and the pilot compare
# would silently skip them (step17-17c-parity-cases.md §7). 17e-2 lifted the
# mechanical half: the live module captures PORTED + PRE_PORT and compares
# the pilot against PORTED only. The honesty half is the pin below -- an op
# may not be in this set once fabric_api.main ports it. 17e-2 held the six
# storage goldens here; 17e-3 ported all six (the reads into
# PORTED_OPERATION_IDS, the writes into PORTED_WRITE_OPERATION_IDS) and
# moved them out. 17f-2 refilled it with the five quotas ops; 17f-3 ported
# them the same way (the two reads into PORTED_OPERATION_IDS; POST, DELETE
# and -- new to the write set -- PUT into PORTED_WRITE_OPERATION_IDS, all
# three also in PORTED_ENQUEUE_OPERATION_IDS) and moved them out, so the
# set is EMPTY again. The machinery stays: the next 17x-2 adds to it.
PRE_PORT_GOLDEN_OPS = set()

# The anonymous-401 envelope (parity-cases body A, 177 bytes at indent 0):
# the one body every gated op in the corpus answers an anonymous caller with.
ANONYMOUS_401_RAW_BODY = (
    '{"errors": [{"details": "Login or Valid Token required: Please Log in '
    '(or Sign up) on the FABRIC Portal", "message": "Unauthorized"}], '
    '"size": 1, "status": 401, "type": "error"}'
)


def test_golden_corpus_covers_expected_operations():
    """A declared-ported operation has a golden on disk, or this fails."""
    on_disk = set(_existing_goldens())
    assert on_disk == EXPECTED_GOLDEN_OPS, (
        "golden corpus drifted: missing=%s unexpected=%s"
        % (sorted(EXPECTED_GOLDEN_OPS - on_disk), sorted(on_disk - EXPECTED_GOLDEN_OPS))
    )


_MAIN_PY = os.path.join(_h._SWAGGER_SERVER_DIR, "..", "fabric_api", "main.py")
PORTED_READ_SET_NAME = "PORTED_OPERATION_IDS"
# A3 clause (d) (docs/step15-gate-decision.md): the write ports join a set of
# their own at 17e-3, beside the read set. It does not exist yet; every
# reader below tolerates its absence and reads it the moment it appears.
PORTED_WRITE_SET_NAME = "PORTED_WRITE_OPERATION_IDS"


def _main_py_source():
    with open(_MAIN_PY) as fh:
        return fh.read()


def _name_set_from_source(source, name):
    """The module-level ``name = {...}`` of ``source`` as a set, by AST (DB-free,
    pilot-group-free: nothing here imports fabric_api); the LAST assignment
    wins, so a mutated source may append one. None when there is none."""
    import ast

    found = None
    for node in ast.parse(source).body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == name
        ):
            found = set(ast.literal_eval(node.value))
    return found


def ported_write_operation_ids(source=None):
    """PORTED_WRITE_OPERATION_IDS from fabric_api/main.py; empty while the
    name does not exist (today)."""
    source = _main_py_source() if source is None else source
    return _name_set_from_source(source, PORTED_WRITE_SET_NAME) or set()


def all_ported_operation_ids(source=None):
    """Everything fabric_api/main.py routes, under either set name."""
    source = _main_py_source() if source is None else source
    reads = _name_set_from_source(source, PORTED_READ_SET_NAME)
    assert reads is not None, "fabric_api/main.py lost PORTED_OPERATION_IDS"
    return reads | ported_write_operation_ids(source)


def _pre_port_overlap(source=None, pre_port=None):
    """The pre-port goldens that ``source`` already ports: the pin's subject."""
    pre_port = PRE_PORT_GOLDEN_OPS if pre_port is None else pre_port
    return set(pre_port) & all_ported_operation_ids(source)


def test_pre_port_goldens_are_declared_and_not_yet_ported():
    """PRE_PORT_GOLDEN_OPS is a subset of the corpus and disjoint from the
    app's ported sets -- PORTED_OPERATION_IDS and, once 17e-3 creates it (A3
    clause (d)), PORTED_WRITE_OPERATION_IDS -- both read by AST, DB-free. The
    disjointness is what makes 'pre-port' temporary: the moment 17e-3 routes
    an op under EITHER name, this fails until the op leaves
    PRE_PORT_GOLDEN_OPS and the pilot compare picks it up through its ported
    scope (test_fastapi_pilot_live reads the write set the same way)."""
    from swagger_server.test.test_fastapi_pilot import _ported_operation_ids

    assert PRE_PORT_GOLDEN_OPS <= EXPECTED_GOLDEN_OPS, sorted(
        PRE_PORT_GOLDEN_OPS - EXPECTED_GOLDEN_OPS
    )
    # the two AST readers of the read set agree
    assert all_ported_operation_ids() >= _ported_operation_ids()
    overlap = _pre_port_overlap()
    assert not overlap, (
        "ported ops still listed as pre-port goldens (move them to the ported "
        "lists): %s" % sorted(overlap)
    )
    # every non-GET op in capture scope is a pre-port golden or a ported
    # write (17e-3 moved the three storage writes from the first to the
    # second); a write captured under neither would compare nowhere
    assert set(FIXTURE_OP_REQUEST) <= PRE_PORT_GOLDEN_OPS | ported_write_operation_ids()


def test_pre_port_pin_reds_when_the_write_set_ports_a_storage_op():
    """The pin consults the write set, not the read set alone. Since 17e-3
    the real main.py carries ``PORTED_WRITE_OPERATION_IDS`` with
    ``storage_post`` -- and ONLY the write set names it -- so a pre-port set
    holding storage_post reds against the real source; the minimal sources
    below show the same from scratch. Nothing on disk changes."""
    pre_port = {"storage_post"}
    real = _main_py_source()
    assert "storage_post" in ported_write_operation_ids(real)
    assert "storage_post" not in _name_set_from_source(real, PORTED_READ_SET_NAME)
    assert _pre_port_overlap(real, pre_port) == {"storage_post"}
    assert _pre_port_overlap(real, {"version_get"}) == {"version_get"}
    assert _pre_port_overlap(real, {"whoami_get"}) == set()

    minimal = 'PORTED_OPERATION_IDS = {"version_get"}\n'
    assert ported_write_operation_ids(minimal) == set()
    assert _pre_port_overlap(minimal, pre_port) == set()
    assert _pre_port_overlap(
        minimal + 'PORTED_WRITE_OPERATION_IDS = {"storage_post"}\n', pre_port
    ) == {"storage_post"}
    # and the read set reds it just the same
    assert _pre_port_overlap(
        'PORTED_OPERATION_IDS = {"version_get", "storage_post"}\n', pre_port
    ) == {"storage_post"}


def test_pre_port_pin_reds_when_either_set_ports_a_quotas_op():
    """17f-3's deliberate red, now resolved, held as the new truth (the
    17e-3 rewrite of the storage pin): the real main.py ports all five
    quotas ops -- the two reads in the read set, the three writes (PUT
    among them) in the write set only -- so a pre-port set still holding
    any of them reds against the real source, op by op, and the emptied
    PRE_PORT_GOLDEN_OPS is clean. Nothing on disk changes."""
    quotas_reads = {"quotas_get", "quotas_uuid_get"}
    quotas_writes = {"quotas_post", "quotas_uuid_put", "quotas_uuid_delete"}
    quotas = quotas_reads | quotas_writes
    assert not quotas & PRE_PORT_GOLDEN_OPS
    assert quotas <= EXPECTED_GOLDEN_OPS
    real = _main_py_source()
    reads = _name_set_from_source(real, PORTED_READ_SET_NAME)
    writes = ported_write_operation_ids(real)
    assert quotas_reads <= reads and not quotas_reads & writes, sorted(reads & quotas)
    assert quotas_writes <= writes and not quotas_writes & reads, sorted(writes & quotas)
    assert _pre_port_overlap(real) == set()
    for op_id in sorted(quotas):
        assert _pre_port_overlap(real, {op_id}) == {op_id}, op_id
    assert _pre_port_overlap(real, quotas) == quotas
    # the source as it stood at 17f-2 (none of the five ported) is clean
    # against the 17f-2 pre-port set: the pin was green then and reds only
    # because the port landed
    unported = "%s\n%s = %r\n%s = %r\n" % (
        real,
        PORTED_READ_SET_NAME,
        reads - quotas,
        PORTED_WRITE_SET_NAME,
        writes - quotas,
    )
    assert _pre_port_overlap(unported, quotas) == set()


def _request_body_schema(spec, op_id):
    """The resolved application/json request-body schema of ``op_id``."""
    op = _h.swagger_operation_map(spec)[op_id]
    ref = op["requestBody"]["$ref"].split("/")[-1]
    body = spec["components"]["requestBodies"][ref]
    schema = body["content"]["application/json"]["schema"]
    if "$ref" in schema:
        schema = spec["components"]["schemas"][schema["$ref"].split("/")[-1]]
    return schema


def test_write_capture_bodies_are_schema_valid():
    """Each FIXTURE_OP_REQUEST body validates against the op's swagger
    request-body schema and names the op's own method. An invalid body would
    capture Connexion's 400 (validation runs before the decorator) and the
    golden would stop describing the gate."""
    import jsonschema

    swagger = _h.load_swagger()
    methods = {op_id: m for op_id, _p, m, _op in _h.iter_swagger_operations(swagger)}
    for op_id, spec in FIXTURE_OP_REQUEST.items():
        op = _h.swagger_operation_map(swagger)[op_id]
        method = methods[op_id]
        assert spec["method"] == method, (op_id, spec["method"], method)
        if "requestBody" in op:
            assert "json" in spec, "%s declares a request body" % op_id
            jsonschema.validate(spec["json"], _request_body_schema(swagger, op_id))
        else:
            assert "json" not in spec, "%s has no request body" % op_id


def test_write_goldens_are_the_anonymous_401_with_their_valid_body():
    """The write goldens on disk are the 401 A envelope, recorded under the
    FIXTURE_OP_REQUEST method and body -- never a 400, never a 200."""
    for op_id, spec in FIXTURE_OP_REQUEST.items():
        stored = load_golden(op_id)
        assert stored["status_code"] == 401, (op_id, stored["status_code"])
        assert stored["raw_body"] == ANONYMOUS_401_RAW_BODY, op_id
        assert stored["method"] == spec["method"], op_id
        assert stored.get("request_json") == spec.get("json"), op_id
        assert stored["headers"]["x-error"].startswith("Login or Valid Token"), op_id
        assert stored["path"] == _concrete_paths()[op_id], op_id
    # 17f-2: PUT is in the corpus, with a float body that survived the file
    put = load_golden("quotas_uuid_put")
    assert put["method"] == "put"
    assert put["path"] == "/quotas/%s" % _fixture.D5_PUT_TARGET_UUID
    assert put["request_json"] == {"quota_used": 6.5}
    assert isinstance(put["request_json"]["quota_used"], float)
    # the GET corpus never grew the new keys
    for op_id in sorted(EXPECTED_GOLDEN_OPS - set(FIXTURE_OP_REQUEST)):
        stored = load_golden(op_id)
        assert "method" not in stored and "request_json" not in stored, op_id
    # every pre-port golden, reads included, is the anonymous 401 A -- and so
    # are the five quotas goldens after their port (17f-3)
    for op_id in sorted(PRE_PORT_GOLDEN_OPS | {
        "quotas_get",
        "quotas_post",
        "quotas_uuid_get",
        "quotas_uuid_put",
        "quotas_uuid_delete",
    }):
        stored = load_golden(op_id)
        assert stored["status_code"] == 401, (op_id, stored["status_code"])
        assert stored["raw_body"] == ANONYMOUS_401_RAW_BODY, op_id
        assert stored["path"] == _concrete_paths()[op_id], op_id


def _concrete_paths():
    """{operationId: concrete path} for everything capture would drive with
    no GOLDEN_OPS scope."""
    previous = os.environ.pop("GOLDEN_OPS", None)
    try:
        return {op_id: path for op_id, path, _req in _capturable_operations()}
    finally:
        if previous is not None:
            os.environ["GOLDEN_OPS"] = previous


class _RecordingDriver:
    """A driver that answers 401 and remembers every call it was handed."""

    def __init__(self):
        self.calls = []

    def get(self, path, headers=None):
        return self.request("get", path, headers=headers)

    def request(self, method, path, headers=None, json=None):
        self.calls.append((method, path, dict(headers or {}), json))
        return 401, {"Content-Type": "application/json"}, b'{"status": 401}'


def test_capture_drives_every_op_anonymously(tmp_path, monkeypatch):
    """capture_goldens never authenticates: no header of any kind reaches
    the driver, writes go out under their registered method + body, GETs
    with no body -- and the record carries the shape only for the writes."""
    monkeypatch.delenv("GOLDEN_OPS", raising=False)
    monkeypatch.setenv("GOLDEN_DATASET", "unit")
    driver = _RecordingDriver()
    written = capture_goldens(driver, golden_dir=str(tmp_path))

    assert set(written) >= EXPECTED_GOLDEN_OPS
    by_path = {}
    for method, path, headers, json_body in driver.calls:
        assert headers == {}, (method, path, headers)
        # named, so a future "harmless" header does not slip past == {}
        assert not {k.lower() for k in headers} & {"cookie", "authorization"}
        by_path.setdefault(method, []).append((path, json_body))
    concrete_paths = {op_id: path for op_id, path, _req in _capturable_operations()}
    for op_id, spec in FIXTURE_OP_REQUEST.items():
        assert (concrete_paths[op_id], spec.get("json")) in by_path[spec["method"]], op_id
    for path, json_body in by_path["get"]:
        assert json_body is None, path
    assert set(by_path) == {"get"} | {s["method"] for s in FIXTURE_OP_REQUEST.values()}

    with open(os.path.join(str(tmp_path), "storage_post.json")) as fh:
        post = json.load(fh)
    assert post["method"] == "post"
    assert post["request_json"] == FIXTURE_OP_REQUEST["storage_post"]["json"]
    with open(os.path.join(str(tmp_path), "storage_uuid_delete.json")) as fh:
        delete = json.load(fh)
    assert delete["method"] == "delete" and "request_json" not in delete
    with open(os.path.join(str(tmp_path), "version_get.json")) as fh:
        version = json.load(fh)
    assert "method" not in version and "request_json" not in version
    # 17f-2: PUT goes out as PUT, once, with its float body
    assert by_path["put"] == [
        (
            "/quotas/%s" % _fixture.D5_PUT_TARGET_UUID,
            FIXTURE_OP_REQUEST["quotas_uuid_put"]["json"],
        )
    ]
    with open(os.path.join(str(tmp_path), "quotas_uuid_put.json")) as fh:
        put = json.load(fh)
    assert put["method"] == "put" and put["request_json"] == {"quota_used": 6.5}
    with open(os.path.join(str(tmp_path), "quotas_uuid_get.json")) as fh:
        quota = json.load(fh)
    assert "method" not in quota and "request_json" not in quota
    # one request per capturable op, no more
    assert len(driver.calls) == len(written) == len(set(written))


def test_werkzeug_driver_refuses_a_client_that_carries_cookies():
    """Headers are only half of anonymity: the werkzeug test client sends its
    cookie jar on every request. WerkzeugDriver.request asserts the jar is
    empty BEFORE the request, so a set_cookie() left behind (or a Set-Cookie
    an earlier response planted) cannot turn a capture into an authenticated
    one -- the app never sees the request."""
    from werkzeug.test import Client
    from werkzeug.wrappers import Response

    seen = []

    def app(environ, start_response):
        seen.append(environ.get("HTTP_COOKIE"))
        start_response("200 OK", [("Content-Type", "application/json")])
        return [b"{}"]

    client = Client(app, Response)
    driver = WerkzeugDriver(client)
    assert driver.get("/version")[0] == 200
    assert seen == [None]

    client.set_cookie("localhost", "PilotVouchCookie", "minted")
    with pytest.raises(AssertionError, match="PilotVouchCookie"):
        driver.request("post", "/storage", json={"volume_name": "x"})
    assert seen == [None], "a request reached the app with a cookie in the jar"

    client.delete_cookie("localhost", "PilotVouchCookie")
    assert driver.get("/version")[0] == 200
    assert seen == [None, None]


def test_version_golden_tracks_api_version():
    """The version_get golden must carry the CURRENT __API_VERSION__.

    Mechanizes the one pin that goes stale on every release absorb. The golden
    holds a literal version string, and the compare test that would catch it
    skips whenever the capture conditions miss (no DB, no matching
    GOLDEN_DATASET, or the INDENT=2 default) -- so a stale pin reads as green
    and has escaped into three separate PRs. This check needs no DB, no app,
    and no dataset: it is a file read plus an import, so it fails the moment
    __init__.py is bumped without a re-capture.

    Failing here means: re-capture the golden (do NOT hand-edit the version).
        CORE_API_JSON_RESPONSE_INDENT=0 CAPTURE_GOLDEN=1 GOLDEN_OPS=version_get \\
        FASTAPI_PILOT_TEST_DSN=... uv run pytest \\
        server/swagger_server/test/test_fastapi_pilot_live.py -k recapture_goldens
    """
    from swagger_server import __API_VERSION__

    stored = load_golden("version_get")
    if stored is None:
        if pytest is not None:
            pytest.skip("no version_get golden captured")
        return
    body = json.loads(stored["body"])
    captured = body["results"][0]["version"]
    assert captured == __API_VERSION__, (
        "version_get golden pins version %r but __API_VERSION__ is %r -- "
        "re-capture the golden as part of the release bump (see docstring)"
        % (captured, __API_VERSION__)
    )


if __name__ == "__main__":
    if os.environ.get("CAPTURE_GOLDEN"):
        ids = capture_goldens()
        print("captured %d goldens into %s:" % (len(ids), GOLDEN_DIR))
        for op_id in ids:
            print("  " + op_id)
    else:
        print("Set CAPTURE_GOLDEN=1 to capture. Capturable operations:")
        for op_id, concrete, request in _capturable_operations():
            print("  %-55s %-6s %s" % (op_id, request["method"].upper(), concrete))
