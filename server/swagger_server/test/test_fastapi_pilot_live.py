"""Step-14a live A/B parity suite: Connexion vs the FastAPI pilot.

Boots BOTH apps in-process against ONE throwaway Postgres seeded with the
deterministic pilot fixture (_pilot_fixture.py), drives the request-shape
matrix through each, and asserts the three parity surfaces per case:

  * response status;
  * RAW body bytes (not canonicalized JSON — serialization drift counts);
  * the response-header contract subset (names case-insensitive, values
    exact after RFC 7230 OWS strip).

It also pins both apps against the committed goldens (captured from the
Connexion app on this same fixture dataset) whenever the capture conditions
— GOLDEN_DATASET + CORE_API_JSON_RESPONSE_INDENT — are active.

Two independent gates so the default `uv run pytest` env stays green:

  * pytest.importorskip("fastapi"): the pilot deps live in the opt-in
    `pilot` dependency group (uv sync --group dev --group pilot);
  * FASTAPI_PILOT_TEST_DSN: a reachable throwaway Postgres::

        export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
        docker run --rm -d --name pg -e POSTGRES_PASSWORD="$PGPW" -p 5433:5432 postgres:14
        FASTAPI_PILOT_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \\
            uv run pytest server/swagger_server/test/test_fastapi_pilot_live.py -q

The A/B comparison holds under EITHER serialization mode; rerun with
CORE_API_JSON_RESPONSE_INDENT=2 to exercise the indent fork (golden pinning
then skips — goldens are captured at indent 0).
"""

import os
import shlex
from urllib.parse import urlencode

import pytest

_DSN = os.getenv("FASTAPI_PILOT_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live pilot parity test requires FASTAPI_PILOT_TEST_DSN (a reachable Postgres)",
)

# MUST precede any fabric_api / fastapi-dependent import: the pilot deps are
# an opt-in dependency group and the default dev env skips cleanly here.
fastapi = pytest.importorskip("fastapi")

import schemathesis  # noqa: E402

from swagger_server.test import _pilot_fixture as fixture  # noqa: E402
from swagger_server.test import test_golden_responses as golden  # noqa: E402

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_THIS_DIR)))

_PORTED_OPERATION_IDS = [
    "version_get",
    "announcements_get",
    "announcements_uuid_get",
    "projects_uuid_get",
    # step 17 domain 1. Seven of the eight are gated, and capture_goldens
    # drives every request ANONYMOUSLY, so their goldens pin the anonymous
    # 401 -- a real wire contract, and distinct from the authenticated-but-
    # unprivileged 401 (213 vs 219 bytes on alpha-6). Authenticated parity is
    # the A/B identity matrix's job, not the golden harness's.
    "core_api_metrics_overview_get",
    "core_api_metrics_events_get",
    "core_api_metrics_events_people_membership_uuid_get",
    "core_api_metrics_events_projects_membership_uuid_get",
    "core_api_metrics_people_get",
    "core_api_metrics_people_details_uuid_get",
    "core_api_metrics_projects_get",
    "core_api_metrics_projects_details_uuid_get",
    # step 17 domain 2. Gated, so its golden is the anonymous 401 as well.
    "journey_tracker_people_get",
    # step 17 domain 3. The lists' goldens are the cookie gate's 162-byte
    # "Login required" 401 (E); people_get / people_uuid_get the 177-byte A;
    # people_services_auth_get's is the 400 V6 -- `sub` is required and
    # Connexion validates before the decorator, so anonymous gets the 400.
    "people_get",
    "people_uuid_get",
    "people_preferences_get",
    "people_profile_otheridentity_types_get",
    "people_profile_personalpage_types_get",
    "people_profile_preferences_get",
    "people_services_auth_get",
    # step 17 domain 4 (17e-3): the three storage reads; their goldens are
    # the anonymous 401 A (captured at 17e-2, ahead of the port).
    "storage_get",
    "storage_sites_get",
    "storage_uuid_get",
    # step 17 domain 5 (17f-3): the two quotas reads; their goldens are the
    # anonymous 401 A (captured at 17f-2, ahead of the port).
    "quotas_get",
    "quotas_uuid_get",
]
# A3 clause (d): the write ports live in PORTED_WRITE_OPERATION_IDS, a second
# set in fabric_api.main beside PORTED_OPERATION_IDS (the three storage
# writes since 17e-3, the three quotas writes -- PUT among them -- since
# 17f-3). Read by AST (golden.ported_write_operation_ids), never
# retyped here, so the pilot's golden scope grows with it.
_PORTED_WRITE_OPERATION_IDS = sorted(golden.ported_write_operation_ids())
# everything the pilot routes, reads and writes: its golden compare scope
_PILOT_GOLDEN_OPERATION_IDS = _PORTED_OPERATION_IDS + _PORTED_WRITE_OPERATION_IDS
# step 17 domain 4 (17e-2): goldens captured AHEAD of the port (17e-3). The
# re-capture is scoped to PORTED (reads + writes) + PRE_PORT so it can produce
# them; the pilot compare stays scoped to PORTED so it never claims parity on
# an op the pilot does not route.
# golden.test_pre_port_goldens_are_declared_and_not_yet_ported (DB-free)
# fails the moment fabric_api.main ports one of these under either set name
# without moving it out of PRE_PORT_GOLDEN_OPS -- the 17c-2/17d-2 reason for
# deferring the goldens to the port slice, mechanized instead of deferred.
# step 17 domain 5 (17f-2): the five quotas ops were pre-port, PUT among
# them; 17f-3 moved them to the ported lists, so the set is empty again.
_PRE_PORT_GOLDEN_OPERATION_IDS = sorted(golden.PRE_PORT_GOLDEN_OPS)
_GOLDEN_OPERATION_IDS = _PILOT_GOLDEN_OPERATION_IDS + _PRE_PORT_GOLDEN_OPERATION_IDS
_SCHEMATHESIS_SCHEMA = schemathesis.openapi.from_path(
    os.path.join(_THIS_DIR, "..", "swagger", "swagger.yaml")
).include(operation_id=_PORTED_OPERATION_IDS)
# This is an A/B parity gate, not a claim that the legacy API conforms to every
# response schema. In particular, NULL announcement dates intentionally render
# as the bug-compatible string "None", which violates format:date on BOTH apps.
# Generate 25 deterministic positive cases per operation (4 ops = 100 requests
# per stack); exclude coverage probes that intentionally mutate GET into other
# methods because HEAD/OPTIONS are resolved by nginx routing, not pilot porting.
_SCHEMATHESIS_SCHEMA.config.phases.update(phases=["fuzzing"])
_SCHEMATHESIS_SCHEMA.config.generation.update(
    modes=[schemathesis.GenerationMode.POSITIVE],
    max_examples=25,
    deterministic=True,
    with_security_parameters=False,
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
    # deterministic credentialed-CORS allowlist for the origin-echo cases
    # (read at call time by BOTH stacks)
    os.environ["NGINX_ACCESS_CONTROL_ALLOW_ORIGIN"] = "https://127.0.0.1:8443"
    os.environ["CORS_ALLOWED_ORIGINS"] = fixture.EXTRA_ALLOWED_ORIGIN


@pytest.fixture(scope="module")
def ab_clients(request):
    """(connexion_driver, pilot_driver) over one seeded throwaway PG."""
    _configure_environment()

    from swagger_server.__main__ import app as flask_app
    from swagger_server.database.db import db
    from swagger_server.response_code import announcements_controller, cors_response

    # Registered before anything is seeded, so the database is handed back
    # empty however this module exits -- including a setup failure part-way
    # through seeding (#253). pytest runs it after the yield's own teardown,
    # i.e. once the pilot TestClient has exited and its engine is disposed.
    request.addfinalizer(lambda: fixture.reset_schema(db, flask_app))

    # The legacy modules freeze some env at import time; align the
    # environment to their EFFECTIVE values so the pilot (call-time reads)
    # and the golden dataset guard compare under identical conditions.
    os.environ["CORE_API_JSON_RESPONSE_INDENT"] = str(cors_response._INDENT)
    os.environ["CORE_API_SERVER_URL"] = announcements_controller._SERVER_URL
    os.environ["GOLDEN_DATASET"] = fixture.DATASET

    fixture.seed_announcements(db, flask_app)
    fixture.seed_projects_world(db, flask_app)
    fixture.seed_metrics_world(db, flask_app)
    fixture.seed_identity_world(db, flask_app)
    fixture.seed_people_world(db, flask_app)
    fixture.seed_storage_world(db, flask_app)
    fixture.seed_quotas_world(db, flask_app)

    from fastapi.testclient import TestClient

    from fabric_api.main import create_app

    os.environ["FASTAPI_PILOT_DATABASE_URI"] = _DSN
    connexion_driver = golden.WerkzeugDriver(flask_app.test_client())
    with TestClient(create_app()) as pilot_client:
        pilot_driver = golden.HttpxLikeDriver(pilot_client)
        yield connexion_driver, pilot_driver

    os.environ.pop("GOLDEN_DATASET", None)


# The three tables a quotas write touches (parity-cases 17f §3): the row, the
# operation the control plane records for it, and the job an async request
# enqueues. Read whole, not filtered to quotas rows: nothing in this module
# may write to any of them outside a case that says so.
_QUOTAS_WRITE_TABLES = ("quotas", "fabric_operations", "job_queue")


def _quotas_write_state(db, flask_app):
    """Every row of the three tables as ``(row text, xmin)`` in id order,
    plus each table's id-sequence position. xmin moves on any rewrite of a
    row, an UPDATE that sets a column to the value it already has included;
    the sequence moves on an INSERT even when its transaction rolls back.
    Equal before and after means the requests in between wrote nothing --
    committed or not. Plain SQL in a fresh app context, ended by rollback
    (the reason is in _storage_oracle.snapshot_storage_state)."""
    from sqlalchemy import text

    state = {}
    with flask_app.app_context():
        try:
            for table in _QUOTAS_WRITE_TABLES:
                rows = db.session.execute(
                    text("select t::text, xmin::text from %s t order by id" % table)
                ).all()
                sequence = db.session.execute(
                    text(
                        "select last_value, is_called from %s"
                        % db.session.execute(
                            text("select pg_get_serial_sequence(:t, 'id')"),
                            {"t": table},
                        ).scalar()
                    )
                ).one()
                state[table] = {
                    "rows": [tuple(row) for row in rows],
                    "sequence": tuple(sequence),
                }
        finally:
            db.session.rollback()
    return state


def _normalize(status, headers, raw):
    body = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    return status, golden.contract_headers(headers), body


def test_request_shape_matrix_ab(ab_clients):
    """Every matrix case: status, raw bytes, and header contract match A/B."""
    connexion_driver, pilot_driver = ab_clients
    failures = []
    for name, path, headers in fixture.REQUEST_MATRIX:
        a = _normalize(*connexion_driver.get(path, headers=headers))
        b = _normalize(*pilot_driver.get(path, headers=headers))
        if a != b:
            failures.append((name, a, b))
    assert not failures, "A/B divergence: %s" % (
        [(n, "connexion=%r" % (a,), "pilot=%r" % (b,)) for n, a, b in failures]
    )


def test_internal_errors_are_sanitized_ab(ab_clients, monkeypatch):
    """Neither stack may echo driver diagnostics in a 500 body or header."""
    from fabric_api.services import announcements as pilot_service
    from swagger_server.response_code import announcements_controller as legacy

    private_detail = "SELECT secret FROM tokens\n[parameters: ('ā',)]"

    class ExplodingQuery:
        def filter(self, *_args):
            raise RuntimeError(private_detail)

    class ExplodingAnnouncements:
        query = ExplodingQuery()

    async def explode(*_args, **_kwargs):
        raise RuntimeError(private_detail)

    monkeypatch.setattr(legacy, "FabricAnnouncements", ExplodingAnnouncements)
    monkeypatch.setattr(pilot_service, "list_announcements", explode)

    connexion_driver, pilot_driver = ab_clients
    connexion = _normalize(*connexion_driver.get("/announcements"))
    pilot = _normalize(*pilot_driver.get("/announcements"))

    assert connexion == pilot
    status, headers, body = connexion
    assert status == 500
    assert headers["x-error"] == "An internal server error occurred."
    assert "An internal server error occurred." in body
    assert private_detail not in body


@_SCHEMATHESIS_SCHEMA.parametrize()
def test_schemathesis_generated_request_parity(case, ab_clients):
    """Canonical-spec-generated positive requests have identical A/B wires.

    Schemathesis supplies the operation-aware path/query values; the same case
    is then driven through both apps. Contract conformance remains a separate
    concern because the pilot deliberately preserves documented legacy schema
    violations until clients explicitly renegotiate them.
    """
    assert case.method == "GET"
    # The canonical spec describes these parameters as UUIDs but still types
    # them as unconstrained strings. Use seeded, semantically valid UUIDs so
    # this parity gate exercises application behavior rather than WSGI/ASGI
    # response-header encoding differences for arbitrary Unicode path text.
    operation_id = case.operation.definition.raw["operationId"]
    fixed_path_uuid = {
        "announcements_uuid_get": fixture.DETAILS_UUID,
        "projects_uuid_get": fixture.PROJECT_P1_UUID,
        "core_api_metrics_people_details_uuid_get": fixture.LEAD_UUID,
        "core_api_metrics_projects_details_uuid_get": fixture.PROJECT_P1_UUID,
        "core_api_metrics_events_people_membership_uuid_get": fixture.LEAD_UUID,
        "core_api_metrics_events_projects_membership_uuid_get": fixture.PROJECT_P1_UUID,
        # 17d-2: inert until people_uuid_get joins _PORTED_OPERATION_IDS (17d-3)
        "people_uuid_get": fixture.D3_RICH_UUID,
        # 17e-2: inert until storage_uuid_get joins _PORTED_OPERATION_IDS (17e-3)
        "storage_uuid_get": fixture.D4_STG_ALPHA,
        # 17f-2 wrote it ahead; live since quotas_uuid_get joined
        # _PORTED_OPERATION_IDS (17f-3)
        "quotas_uuid_get": fixture.D5_PUT_TARGET_UUID,
    }.get(operation_id)
    if fixed_path_uuid is not None:
        case.path_parameters["uuid"] = fixed_path_uuid
    # `format: int32` is an OpenAPI transport constraint, but JSON Schema and
    # Schemathesis do not treat it as a numeric bound. Keep generated offsets
    # inside the declared int32 domain; otherwise a nominally positive case can
    # exceed PostgreSQL's bigint OFFSET after legacy page-number arithmetic.
    if case.query and "offset" in case.query:
        case.query["offset"] = str(min(int(case.query["offset"]), 2_147_483_647))
    path = case.formatted_path
    if case.query:
        path = "%s?%s" % (path, urlencode(case.query, doseq=True))
    headers = dict(case.headers or {})

    connexion_driver, pilot_driver = ab_clients
    connexion = _normalize(*connexion_driver.get(path, headers=headers))
    pilot = _normalize(*pilot_driver.get(path, headers=headers))
    assert connexion == pilot, "%s %s diverged:\nconnexion=%r\npilot=%r" % (
        case.method,
        path,
        connexion,
        pilot,
    )


def test_matrix_covers_negative_cases(ab_clients):
    """The invalid-parameter cases really exercise the 400 contract (guards
    against a matrix edit silently turning them into 200s)."""
    connexion_driver, _ = ab_clients
    negative = [
        "invalid_bool",
        "invalid_bool_numeric",
        "invalid_enum",
        "short_search",
        "nul_search",
        "negative_offset",
        "limit_high",
        "limit_low",
        "offset_not_int",
        "limit_not_int",
        "limit_float",
        "limit_blank",
    ]
    cases = {name: (path, headers) for name, path, headers in fixture.REQUEST_MATRIX}
    for name in negative:
        path, headers = cases[name]
        status, _hdrs, raw = connexion_driver.get(path, headers=headers)
        assert status == 400, "%s: expected 400 from connexion, got %s" % (name, status)
        body = raw.decode("utf-8")
        assert "Validation error or other malformed request type" in body, name


def test_recapture_goldens(ab_clients):
    """Re-capture the committed goldens from the Connexion oracle.

    Opt-in (CAPTURE_GOLDEN=1) because it WRITES to golden/. This exists
    because the recipe in test_golden_responses' docstring — capture against
    a running server — cannot produce projects_uuid_get: that golden needs
    the projects world seeded, which only this module's ab_clients fixture
    does. Run it, then review the diff; never commit a re-capture you have
    not read.

        CORE_API_JSON_RESPONSE_INDENT=0 CAPTURE_GOLDEN=1 \\
        FASTAPI_PILOT_TEST_DSN=... uv run pytest \\
            server/swagger_server/test/test_fastapi_pilot_live.py \\
            -k recapture_goldens
    """
    if not os.environ.get("CAPTURE_GOLDEN"):
        pytest.skip("set CAPTURE_GOLDEN=1 to re-capture (writes to golden/)")
    from swagger_server.__main__ import app as flask_app
    from swagger_server.database.db import db
    from swagger_server.test import _storage_oracle as oracle

    connexion_driver, _ = ab_clients
    # Scoped to the ported + pre-port operations BY CONSTRUCTION. An unscoped
    # capture writes a golden for every capturable op, and the pilot serves
    # only the ported ones — so the extra files would fail
    # test_golden_corpus_covers_expected_operations and, for a ported-looking
    # stray, test_pilot_matches_goldens with 404-vs-golden.
    previous_ops = os.environ.get("GOLDEN_OPS")
    os.environ["GOLDEN_OPS"] = ",".join(_GOLDEN_OPERATION_IDS)
    # The three storage writes are captured anonymously with a VALID body:
    # the decorator's 401 must be the whole story, so the storage world
    # (rows, sites, links) is the same before and after the capture.
    # The same holds for the three quotas writes (17f-2, pre-port): quotas,
    # fabric_operations and job_queue are untouched, sequences included.
    before = oracle.snapshot_storage_state(db, flask_app)
    quotas_before = _quotas_write_state(db, flask_app)
    assert len(quotas_before["quotas"]["rows"]) == len(fixture.D5_SEEDED_QUOTAS)
    try:
        captured = golden.capture_goldens(connexion_driver)
    finally:
        if previous_ops is None:
            os.environ.pop("GOLDEN_OPS", None)
        else:
            os.environ["GOLDEN_OPS"] = previous_ops
    after = oracle.snapshot_storage_state(db, flask_app)
    assert oracle.diff_state(before, after) == {}, "a golden capture wrote a row"
    assert _quotas_write_state(db, flask_app) == quotas_before, (
        "a golden capture wrote to quotas / fabric_operations / job_queue"
    )
    assert set(captured) == set(_GOLDEN_OPERATION_IDS)
    for op_id in _PRE_PORT_GOLDEN_OPERATION_IDS:
        assert golden.load_golden(op_id)["status_code"] == 401, op_id


def test_connexion_matches_goldens(ab_clients):
    """The committed goldens still describe the Connexion oracle."""
    from swagger_server.__main__ import app as flask_app
    from swagger_server.database.db import db

    connexion_driver, _ = ab_clients
    # The compare replays the anonymous quotas writes (17f-2); like the
    # capture, it must leave the three tables exactly as it found them.
    quotas_before = _quotas_write_state(db, flask_app)
    assert len(quotas_before["quotas"]["rows"]) == len(fixture.D5_SEEDED_QUOTAS)
    compared, mismatches = golden.compare_against_goldens(connexion_driver)
    assert _quotas_write_state(db, flask_app) == quotas_before, (
        "the golden compare wrote to quotas / fabric_operations / job_queue"
    )
    if not compared:
        # This module's fixture sets GOLDEN_DATASET and
        # CORE_API_JSON_RESPONSE_INDENT itself, so a miss here is a defect --
        # almost always a DATASET bump whose goldens were never re-captured --
        # and not an environment. Skipping would report parity green having
        # compared nothing. The one legitimate miss is the deliberate
        # indent!=0 fork described in the module docstring.
        if os.environ.get("CORE_API_JSON_RESPONSE_INDENT") != "0":
            pytest.skip("indent!=0 fork: goldens are captured at indent 0")
        pytest.fail(
            "this fixture set the capture conditions and no golden matched "
            "them -- re-capture with CAPTURE_GOLDEN=1"
        )
    assert not mismatches, mismatches
    # The whole corpus compares on the oracle, pre-port goldens included:
    # the fixture sets the capture conditions, so a golden that did not
    # compare here was captured under a stale dataset/indent stamp.
    assert set(compared) == golden.EXPECTED_GOLDEN_OPS, sorted(
        set(compared) ^ golden.EXPECTED_GOLDEN_OPS
    )
    # counted, so the pre-port goldens cannot skip on a stale stamp unseen
    assert set(_PRE_PORT_GOLDEN_OPERATION_IDS) <= set(compared)
    assert len(compared) == len(golden.EXPECTED_GOLDEN_OPS) == 31


def test_pilot_matches_goldens(ab_clients):
    """The pilot reproduces the goldens byte-for-byte (headers included).

    Scoped to _PILOT_GOLDEN_OPERATION_IDS (reads + writes), so the pre-port
    goldens are not compared here by construction
    (test_pre_port_goldens_are_unrouted_on_the_pilot pins that the skip is
    honest)."""
    from swagger_server.__main__ import app as flask_app
    from swagger_server.database.db import db

    _, pilot_driver = ab_clients
    # 17f-3: the pilot now replays the three anonymous quotas writes too; an
    # anonymous 401 must leave quotas / fabric_operations / job_queue
    # exactly as the Connexion compare does
    quotas_before = _quotas_write_state(db, flask_app)
    compared, mismatches = golden.compare_against_goldens(
        pilot_driver, golden_ids=_PILOT_GOLDEN_OPERATION_IDS
    )
    assert _quotas_write_state(db, flask_app) == quotas_before, (
        "the pilot golden compare wrote to quotas / fabric_operations / job_queue"
    )
    if not compared:
        # This module's fixture sets GOLDEN_DATASET and
        # CORE_API_JSON_RESPONSE_INDENT itself, so a miss here is a defect --
        # almost always a DATASET bump whose goldens were never re-captured --
        # and not an environment. Skipping would report parity green having
        # compared nothing. The one legitimate miss is the deliberate
        # indent!=0 fork described in the module docstring.
        if os.environ.get("CORE_API_JSON_RESPONSE_INDENT") != "0":
            pytest.skip("indent!=0 fork: goldens are captured at indent 0")
        pytest.fail(
            "this fixture set the capture conditions and no golden matched "
            "them -- re-capture with CAPTURE_GOLDEN=1"
        )
    assert not mismatches, mismatches
    assert set(compared) == set(_PILOT_GOLDEN_OPERATION_IDS)
    if not _PRE_PORT_GOLDEN_OPERATION_IDS:
        # nothing pre-port (17f-3): the pilot compares the whole corpus
        assert set(compared) == golden.EXPECTED_GOLDEN_OPS, sorted(
            set(compared) ^ golden.EXPECTED_GOLDEN_OPS
        )


def test_pre_port_goldens_are_unrouted_on_the_pilot(ab_clients):
    """Every pre-port golden names an op the pilot does not serve yet: the
    pilot answers its concrete request with 404 (no route), so excluding it
    from test_pilot_matches_goldens is a skip of a real gap, not a hidden
    mismatch. Goes red at the port slice (17e-3 for storage, 17f-3 for the
    five quotas ops) together with the DB-free disjointness pin, and both
    are resolved the same way -- the op moves to the ported lists."""
    _, pilot_driver = ab_clients
    if not _PRE_PORT_GOLDEN_OPERATION_IDS:
        # 17e-3 ported the six storage ops, 17f-3 the five quotas ops; the
        # set refills at the next domain's -2 slice and this pin picks it up
        # again. Its 17f-3 truth is held by test_pilot_matches_goldens, which
        # now compares the five on the pilot (and so cannot see a 404).
        pytest.skip("nothing is pre-port right now (every golden is ported)")
    assert not set(_PRE_PORT_GOLDEN_OPERATION_IDS) & set(_PILOT_GOLDEN_OPERATION_IDS)
    for op_id in _PRE_PORT_GOLDEN_OPERATION_IDS:
        stored = golden.load_golden(op_id)
        status, _headers, _raw = pilot_driver.request(
            stored.get("method", "get"), stored["path"], json=stored.get("request_json")
        )
        assert status == 404, "%s: the pilot routes it (%s); port it properly" % (
            op_id,
            status,
        )


def test_ported_operation_lists_agree():
    """This module's ported list must equal the app's, or golden scope lies.

    test_pilot_matches_goldens compares golden_ids=_PORTED_OPERATION_IDS and
    then asserts it compared exactly that set -- self-referential. Land a
    domain in fabric_api.main but forget this list and the golden tests keep
    passing, comparing the old operations and asserting they compared the old
    operations, while the new domain is never driven at all.
    """
    from fabric_api import main

    assert set(_PORTED_OPERATION_IDS) == main.PORTED_OPERATION_IDS, (
        "ported-operation lists disagree: only in this module=%s, only in "
        "fabric_api.main=%s"
        % (
            sorted(set(_PORTED_OPERATION_IDS) - main.PORTED_OPERATION_IDS),
            sorted(main.PORTED_OPERATION_IDS - set(_PORTED_OPERATION_IDS)),
        )
    )
    # the AST-read write set is the imported one (empty while it does not exist)
    assert set(_PORTED_WRITE_OPERATION_IDS) == set(
        getattr(main, "PORTED_WRITE_OPERATION_IDS", set())
    )


def test_pilot_openapi_preserves_operation_ids(ab_clients):
    """Spec-from-code export exposes exactly the ported operationIds."""
    from fabric_api.openapi.export import export

    spec = export()
    ops = {
        op.get("operationId")
        for path_item in spec["paths"].values()
        for op in path_item.values()
        if isinstance(op, dict)
    }
    from fabric_api.main import PORTED_OPERATION_IDS, PORTED_WRITE_OPERATION_IDS

    assert ops == PORTED_OPERATION_IDS | PORTED_WRITE_OPERATION_IDS
