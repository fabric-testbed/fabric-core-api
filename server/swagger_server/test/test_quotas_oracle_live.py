"""17f-2: the quotas state oracle, proved on the LEGACY stack -- and
mutation-tested, so it is not a decoration (A4 box (b); W7 condition 3).

No port exists yet (17f-3), so every request here goes through Connexion and
every async job is drained by the legacy worker's own ``process_one_job``
with a fixed worker id (never a sleep). What this module pins is the ORACLE:

(a) what a quotas write leaves in ``quotas`` / ``fabric_operations`` /
    ``job_queue``, in the write journal and in the logs, as the oracle
    renders it -- the sync PUT and its three transactions, the same-value
    and empty PUTs (Q11), the post-admission refusals that leave a
    ``failed`` row and consume their key (Q3), the refusals that write
    nothing, the 202 / 423 / drain sequence, POST / replay / DELETE with
    the born uuid followed across tables, body and headers, and two states
    left at rest on purpose (a lease, a retry backoff);
(b) **parity with itself**: every scenario run twice compares equal under
    the mask rule, although every uuid, id, stamp and transaction differs;
(c) **the defect table** (``DEFECTS``): for each named port defect the same
    scenario is run clean, then with the defect, and
    ``compare_observations`` must name exactly the listed facets and paths.
    A defect is produced, in order of preference, by legacy itself (two
    requests that organically differ), by changing how legacy commits or
    leases (``patch``: the real handler, really restructured), by changing
    the database inside the observed step (``tamper``: the rows a defective
    port would have left), or -- only for facets no database change reaches
    -- by rewriting the observation. A ``tamper`` is itself a write, so the
    journal names it too: its entry lists the facets the DEFECT must turn
    red and the test adds ``journal``;
(d) the journal is removed by ``uninstall_journal`` and the module hands
    back the world it was given.

Every scenario restores the world AFTER its last observation, so a restore
can never hide a row a step left behind.

Run (the DSN is the pilot modules' throwaway database; this module drops
and recreates every table in it, and installs and removes the journal)::

    FASTAPI_PILOT_TEST_DSN=postgresql+psycopg2://... CORE_API_JSON_RESPONSE_INDENT=0 \\
        uv run --group dev --group pilot pytest -q \\
        server/swagger_server/test/test_quotas_oracle_live.py -rs

Run it at indent 0 and at indent 2. Skips cleanly without
FASTAPI_PILOT_TEST_DSN.
"""

import json
import os
import shlex
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

_DSN = os.getenv("FASTAPI_PILOT_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="quotas oracle live test requires FASTAPI_PILOT_TEST_DSN (a reachable Postgres)",
)

from swagger_server.test import _pilot_fixture as fixture  # noqa: E402
from swagger_server.test import _quotas_oracle as oracle  # noqa: E402

Ignore = oracle.Ignore

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_THIS_DIR)))

# ==========================================================================
# FIXTURE TOUCH POINTS -- everything this module takes from the D5 quota
# world (``_pilot_fixture``: ``seed_quotas_world`` / ``restore_quotas_world``
# / ``D5_*``). Re-point here and nowhere else.
# ==========================================================================

# The quota every PUT / async case writes to, and what the seed gave it.
TARGET_QUOTA = fixture.D5_PUT_TARGET_UUID
TARGET_SEEDED = {"resource_type": "p4", "quota_limit": 50.0, "quota_used": 5.0}
# A quota no case ever requests: any change to it is a stray write.
BYSTANDER_QUOTA = fixture.D5_QTA_S1_CORE
# Quotas a DELETE case consumes (sync, async).
DELETE_QUOTA = fixture.D5_QTA_DEL_NORMAL
ASYNC_DELETE_QUOTA = fixture.D5_ASYNC_DELETE_UUID
# A project holding no quota: POST cases create (and delete) here.
CREATE_PROJECT = fixture.D5_POST_PROJECT_UUID
# Another project (neither the target's nor the POSTs') and a resource type
# it does not hold, for the stray-row and duplicate-uuid cases. It must be
# one of D5_QUOTA_PROJECT_UUIDS, or restore_quotas_world() leaves the stray.
OTHER_PROJECT = fixture.D4_PROJECT_S1_UUID
STRAY_TYPE = "nvme_p4510"
# The resource type of another quota on the target's project: a PUT of the
# target onto it is the 409.
CONFLICT_TYPE = "fpga_xilinx_u280"  # fixture.D5_PUT_DUP_UUID


def _seed_world(db, flask_app):
    """The eight pilot worlds, in the order every pilot module seeds them."""
    fixture.seed_announcements(db, flask_app)
    fixture.seed_projects_world(db, flask_app)
    fixture.seed_metrics_world(db, flask_app)
    fixture.seed_identity_world(db, flask_app)
    fixture.seed_people_world(db, flask_app)
    fixture.seed_service_tokens(db, flask_app)
    fixture.seed_storage_world(db, flask_app)
    fixture.seed_quotas_world(db, flask_app)


def _restore_world(world):
    """The quotas table as seeded, no quotas operation or job left (a case
    reuses its Idempotency-Keys, and a pending operation would 423 the next
    one) -- and no token stamped: ``last_used_at`` is written at most once
    per throttle window (``static_tokens.record_managed_token_use``), so a
    token left stamped makes the NEXT case's request write nothing, and a
    port that never stamps would look the same. ``restore_quotas_world``
    does the last part too (17f-2 review S6)."""
    fixture.restore_quotas_world(world.db, world.app)
    # anything a tamper left in the tripwire table
    _sql(
        world,
        "delete from domain_events where uuid in (:u, :v)",
        u=STRAY_EVENT,
        v=STRAY_EVENT_2,
    )


# ==========================================================================

TARGET_PATH = "/quotas/" + TARGET_QUOTA
FACOP_SUB = fixture.SUBS[fixture.FACILITY_UUID]
(SERVICES_TOKEN_UUID,) = [
    uuid
    for _cls, token, uuid in fixture.SERVICE_TOKENS
    if token == fixture.SERVICES_TOKEN
]
WORKER_ID = "worker:quotas-oracle:1"
ASYNC = {"Prefer": "respond-async"}

STRAY_QUOTA = "f2b00000-0000-4000-8000-000000000001"
STRAY_OP = "f2b00000-0000-4000-8000-000000000002"
STRAY_JOB = "f2b00000-0000-4000-8000-000000000003"
STRAY_EVENT = "f2b00000-0000-4000-8000-000000000004"
STRAY_EVENT_2 = "f2b00000-0000-4000-8000-000000000005"
WRONG_UUID = "f2b00000-0000-4000-8000-0000000000ff"

OP1, JOB1, QUOTA1 = "<new-op-1>", "<new-job-1>", "<new-quota-1>"
ID, TXN = oracle.ID, oracle.TXN
API = "api:<host>:<pid>"
WORKER = "worker:<host>:<pid>"


def _t(table, key, column, clock="app", n=1):
    return oracle.stamp_token(table, key, column, clock, n)


def _x(table, key):
    return oracle.txn_token(table, key)


def _brief(write):
    """(table, op, row, the status the write left) of a masked journal line."""
    status = None
    if "image" in write:
        status = write["image"].get("status")
    elif "status" in write.get("changed", {}):
        status = write["changed"]["status"][1]
    return (write["table"], write["op"], write.get("row"), status)


def _shape(obs, facet="journal"):
    """The journal's commit structure: one list per transaction of
    ``_brief`` lines, in the oracle's canonical order."""
    view = oracle.masked_view(obs)
    journal = view["gap"]["journal"] if facet == "gap" else view["journal"]
    return [[_brief(write) for write in txn] for txn in journal]


def _lines(obs):
    """Every masked journal line of the step, transaction by transaction."""
    return oracle.masked_view(obs)["journal"]


def _op(op, row=OP1, status=None):
    return ("fabric_operations", op, row, status)


def _job(op, status, row=JOB1):
    return ("job_queue", op, row, status)


def _quota(op, row):
    return ("quotas", op, row, None)


# a write to the target: its stamp, and the transaction that carried it
T_QUOTA = _t("quotas", TARGET_QUOTA, "updated_at")
X_QUOTA = _x("quotas", TARGET_QUOTA)
# an operation's stamps: admitted (the database's now()), started (the
# lease), ended (the second value updated_at holds)
OP_CREATED = _t("fabric_operations", OP1, "created_at", "db")
OP_STARTED = _t("fabric_operations", OP1, "updated_at")
OP_ENDED = _t("fabric_operations", OP1, "updated_at", n=2)
LEASE_300 = OP_STARTED[:-1] + "+300.0s>"

# The three transactions of every admitted sync write (parity-cases §3):
# admit, take the lease, then the mutation WITH the terminal transition.
ADMIT = [_op("INSERT", status="pending")]
LEASE = [_op("UPDATE", status="running")]
SUCCEED = _op("UPDATE", status="succeeded")
FAIL = _op("UPDATE", status="failed")
TOKEN_STAMPED = [("service_tokens", "UPDATE", SERVICES_TOKEN_UUID, None)]


def _configure_environment():
    """The storage oracle's recipe: env.template defaults, then the DSN's
    parts as the POSTGRES_* the app reads, then test-controlled vouch creds."""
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
    os.environ["VOUCH_JWT_SECRET"] = "pilot-quotas-oracle-vouch-secret-32b"


@pytest.fixture(scope="module")
def world(request):
    """(client, db, app, seeded snapshot, drain) over one seeded PG, legacy only."""
    _configure_environment()

    from swagger_server.__main__ import app as flask_app
    from swagger_server.database.db import db
    from swagger_server.response_code import announcements_controller, cors_response
    from swagger_server.worker import process_one_job

    # Registered before anything is seeded so the database is handed back
    # empty however this module exits (#253).
    request.addfinalizer(lambda: fixture.reset_schema(db, flask_app))
    # ... and, before that reset (finalizers run last-in first-out), without
    # the journal: reset_schema drops the model tables and so the triggers,
    # but neither the journal table nor its function.
    request.addfinalizer(lambda: oracle.uninstall_journal(db, flask_app))

    os.environ["CORE_API_JSON_RESPONSE_INDENT"] = str(cors_response._INDENT)
    os.environ["CORE_API_SERVER_URL"] = announcements_controller._SERVER_URL

    _seed_world(db, flask_app)
    journaled = oracle.install_journal(db, flask_app)
    for table in oracle.TABLES + ("service_tokens", "domain_events", "email_outbox"):
        assert table in journaled, table

    seeded = oracle.snapshot_quotas_state(db, flask_app)
    for uuid in (TARGET_QUOTA, BYSTANDER_QUOTA, DELETE_QUOTA, ASYNC_DELETE_QUOTA):
        assert uuid in seeded["quotas"], "re-point the fixture touch points"
    target = seeded["quotas"][TARGET_QUOTA]
    assert {k: target[k] for k in TARGET_SEEDED} == TARGET_SEEDED
    held = {
        (row["project_uuid"], row["resource_type"]) for row in seeded["quotas"].values()
    }
    assert CREATE_PROJECT not in {project for project, _type in held}
    assert (OTHER_PROJECT, STRAY_TYPE) not in held
    assert OTHER_PROJECT in fixture.D5_QUOTA_PROJECT_UUIDS
    assert OTHER_PROJECT not in (
        CREATE_PROJECT,
        seeded["quotas"][TARGET_QUOTA]["project_uuid"],
    )
    assert seeded["fabric_operations"] == {} and seeded["job_queue"] == {}
    return SimpleNamespace(
        client=flask_app.test_client(),
        db=db,
        app=flask_app,
        seeded=seeded,
        drain=lambda: process_one_job(flask_app, WORKER_ID),
        indent=cors_response._INDENT,
        server_url=announcements_controller._SERVER_URL,
    )


@pytest.fixture(autouse=True)
def _independent_cases(world):
    """Each test starts from, and hands back, the seeded world -- also when
    an assertion fails mid-scenario."""
    yield
    _restore_world(world)


def _sql(world, statement, **params):
    from sqlalchemy import text

    with world.app.app_context():
        try:
            world.db.session.execute(text(statement), params)
            world.db.session.commit()
        finally:
            world.db.session.rollback()


def _request(world, who, method, path, body=None, headers=None):
    """One request through the Connexion test client as ``who``: ``facop``
    (the facility operator's vouch cookie), ``token`` (the managed services
    token), ``readonly`` (the managed readonly token) or ``anon``."""
    headers = dict(headers or {})
    cookie_name = os.environ["VOUCH_COOKIE_NAME"]
    if who == "token":
        headers["Authorization"] = "Bearer " + fixture.SERVICES_TOKEN
    elif who == "readonly":
        headers["Authorization"] = "Bearer " + fixture.READONLY_TOKEN
    elif who == "facop":
        world.client.set_cookie(
            "localhost", cookie_name, fixture.mint_vouch_cookie(FACOP_SUB)
        )
    else:
        assert who == "anon", who
    try:
        return world.client.open(path, method=method, json=body, headers=headers)
    finally:
        world.client.delete_cookie("localhost", cookie_name)


def _step(world, fn, carry=None, tamper=None):
    """Observe one step. ``tamper`` runs inside the observed step, after
    ``fn`` and before the after-snapshot: it leaves the database as a
    defective port would have."""

    def run():
        result = fn()
        if tamper is not None:
            tamper(world)
        return result

    return oracle.observe(world.db, run, flask_app=world.app, carry=carry)


# --------------------------------------------------------------------------
# scenarios: each returns its observations in step order and restores the
# world after the last one. ``tamper`` maps a step name to a callable.
# --------------------------------------------------------------------------


def one(world, method, path, body=None, who="facop", headers=None, tamper=None):
    """steps: request"""
    tamper = tamper or {}
    try:
        obs = _step(
            world,
            lambda: _request(world, who, method, path, body, headers),
            tamper=tamper.get("request"),
        )
    finally:
        _restore_world(world)
    return [obs]


def put(world, body, **kwargs):
    """steps: request"""
    return one(world, "PUT", TARGET_PATH, body, **kwargs)


def put_twice(world, body, first_headers=None, second_headers=None, tamper=None):
    """steps: first, second"""
    tamper = tamper or {}
    try:
        first = _step(
            world,
            lambda: _request(world, "facop", "PUT", TARGET_PATH, body, first_headers),
            tamper=tamper.get("first"),
        )
        second = _step(
            world,
            lambda: _request(world, "facop", "PUT", TARGET_PATH, body, second_headers),
            carry=first,
            tamper=tamper.get("second"),
        )
    finally:
        _restore_world(world)
    return [first, second]


def async_write(world, method, path, body, tamper=None):
    """steps: accepted (202), blocked (a sync PUT of the same row while the
    operation is pending: 423), drained (the legacy worker runs the job).
    ``tamper["between"]`` runs after the 202 was observed and before the
    next step begins: what a port writes after it has answered."""
    tamper = tamper or {}
    try:
        accepted = _step(
            world,
            lambda: _request(world, "facop", method, path, body, ASYNC),
            tamper=tamper.get("accepted"),
        )
        if "between" in tamper:  # outside every step: the gap
            tamper["between"](world)
        blocked = _step(
            world,
            lambda: _request(world, "facop", "PUT", path, {"quota_used": 1.25}),
            carry=accepted,
            tamper=tamper.get("blocked"),
        )
        drained = _step(world, world.drain, carry=blocked, tamper=tamper.get("drained"))
    finally:
        _restore_world(world)
    return [accepted, blocked, drained]


def async_put(world, body, tamper=None):
    return async_write(world, "PUT", TARGET_PATH, body, tamper)


CREATE_BODY = {
    "project_uuid": CREATE_PROJECT,
    "quota_limit": 10.0,
    "quota_used": 0.30000000000000004,
    "resource_type": "core",
    "resource_unit": "hours",
}
REPLAY_BODY = dict(CREATE_BODY, quota_limit=11.0, resource_type="ram")
CREATE_KEY = {"Idempotency-Key": "quotas-oracle-create"}


def post_replay_delete(world, tamper=None):
    """steps: post (200, keyed), replay (the same key with another body, as
    the services token: Q7), delete (the born quota)"""
    tamper = tamper or {}
    try:
        post = _step(
            world,
            lambda: _request(
                world, "facop", "POST", "/quotas", CREATE_BODY, CREATE_KEY
            ),
            tamper=tamper.get("post"),
        )
        replay = _step(
            world,
            lambda: _request(
                world, "token", "POST", "/quotas", REPLAY_BODY, CREATE_KEY
            ),
            carry=post,
            tamper=tamper.get("replay"),
        )
        (born,) = post.ledger.born["quotas"] or (WRONG_UUID,)
        delete = _step(
            world,
            lambda: _request(world, "facop", "DELETE", "/quotas/" + born),
            carry=replay,
            tamper=tamper.get("delete"),
        )
    finally:
        _restore_world(world)
    return [post, replay, delete]


def _updated_result_json(uuid=None):
    """``result_json`` of a succeeded PUT on the target, as the mask renders it."""
    return json.dumps(
        {
            "http_status": 200,
            "response_body": {
                "results": [
                    {
                        "details": "Quotas: '{0}' has been successfully updated".format(
                            uuid or TARGET_QUOTA
                        )
                    }
                ],
                "size": 1,
                "status": 200,
                "type": "no_content",
            },
        },
        sort_keys=True,
    )


def _compare(legacy, port, ignore=()):
    assert len(legacy) == len(port)
    return [oracle.compare_observations(a, b, ignore) for a, b in zip(legacy, port)]


def _assert_parity(legacy, port, ignore=()):
    differences = _compare(legacy, port, ignore)
    assert differences == [[] for _ in legacy], differences


def _paths(obs_legacy, obs_port, facet):
    left, right = oracle.masked_view(obs_legacy), oracle.masked_view(obs_port)
    return {path for path, _l, _p in oracle.differing_paths(left[facet], right[facet])}


# --------------------------------------------------------------------------
# (a) what a quotas write leaves behind, as the oracle renders it
# --------------------------------------------------------------------------


def test_sync_put_is_one_quota_change_one_succeeded_operation_one_line(world):
    (obs,) = put(world, {"quota_used": 7.5})
    assert obs.status == 200, obs.body_bytes

    view = oracle.masked_view(obs)
    updated = "Quotas: '{0}' has been successfully updated".format(TARGET_QUOTA)
    assert view["state_diff"] == {
        "quotas": {
            "changed": {
                TARGET_QUOTA: {
                    "quota_used": (TARGET_SEEDED["quota_used"], 7.5),
                    "updated_at": (oracle.OLD_STAMP, T_QUOTA),
                    TXN: (oracle.OLD_TXN, X_QUOTA),
                }
            }
        },
        "fabric_operations": {
            "added": {
                OP1: {
                    "operation_type": "quotas_update",
                    "resource_type": "quotas",
                    "resource_uuid": TARGET_QUOTA,
                    "requested_by_uuid": fixture.FACILITY_UUID,
                    "idempotency_key": None,
                    "status": "succeeded",
                    "current_step": None,
                    # the codegen model's to_dict(): all five keys, floats
                    "request_json": json.dumps(
                        {
                            "project_uuid": None,
                            "quota_limit": None,
                            "quota_used": 7.5,
                            "resource_type": None,
                            "resource_unit": None,
                        },
                        sort_keys=True,
                    ),
                    "result_json": _updated_result_json(),
                    # SQL NULL, not a JSON null
                    "error_json": None,
                    # the lease is cleared on the terminal state (A4(b))
                    "lock_owner": None,
                    "lock_expires_at": None,
                    # the admission transaction's now(): the DATABASE clock
                    "created_at": OP_CREATED,
                    # Python now(): the second stamp the column held (the
                    # first was the lease's)
                    "updated_at": OP_ENDED,
                    ID: "<id:<new-op-1>>",
                    # ONE commit lands the mutation and the terminal
                    # transition: the quota row's transaction
                    TXN: X_QUOTA,
                }
            }
        },
    }
    # three transactions ...
    assert _shape(obs) == [
        ADMIT,
        LEASE,
        [_quota("UPDATE", TARGET_QUOTA), SUCCEED],
    ]
    # ... and what each committed. The admitted row, whole:
    admit, lease, terminal = view["journal"]
    added = dict(view["state_diff"]["fabric_operations"]["added"][OP1])
    del added[TXN]
    assert admit[0]["image"] == dict(
        added, status="pending", result_json=None, updated_at=None
    )
    assert set(admit[0]["image"]) == set(oracle.IMAGE_COLUMNS["fabric_operations"])
    # the lease: owner, and an expiry that is THIS line's updated_at + 300 s,
    # updated_at being a stamp of the step
    assert lease[0]["changed"] == {
        "status": ("pending", "running"),
        "lock_owner": (None, API),
        "lock_expires_at": (None, LEASE_300),
        "updated_at": (None, OP_STARTED),
    }
    assert terminal[0]["changed"] == {
        "quota_used": (TARGET_SEEDED["quota_used"], 7.5),
        "updated_at": (oracle.OLD_STAMP, T_QUOTA),
    }
    assert terminal[1]["changed"] == {
        "status": ("running", "succeeded"),
        "result_json": (None, _updated_result_json()),
        "lock_owner": (API, None),
        "lock_expires_at": (LEASE_300, None),
        "updated_at": (OP_STARTED, OP_ENDED),
    }
    assert view["gap"] == {"state_diff": {}, "journal": []}
    # the stamps in the order they were taken, per clock
    assert view["stamp_order"] == {
        "app": [OP_STARTED, T_QUOTA, OP_ENDED],
        "db": [OP_CREATED],
    }
    assert view["metrics_lines"] == [
        "INFO Quotas operation opn:<new-op-1> quotas_update succeeded by usr:"
        + fixture.FACILITY_UUID
    ]
    assert view["console_lines"] == []
    assert view["headers"]["content-type"] == "application/json"
    assert json.loads(obs.body_bytes)["results"][0]["details"] == updated
    assert obs.ledger.born == {
        "quotas": (),
        "fabric_operations": tuple(obs.state_diff["fabric_operations"]["added"]),
        "job_queue": (),
    }


def test_observed_headers_are_the_golden_contract_plus_location(world):
    from swagger_server.test.test_golden_responses import HEADER_CONTRACT

    (ok,) = put(world, {"quota_used": 7.5})
    (refused,) = put(world, {"resource_type": "bogus"})
    accepted = async_put(world, {"quota_used": 7.5})[0]
    contract = {name.lower() for name in HEADER_CONTRACT}
    assert set(ok.headers) == contract - {"x-error"}
    assert set(refused.headers) == contract
    assert set(accepted.headers) == (contract - {"x-error"}) | {"location"}
    # what a browser client needs to read the poll link at all
    assert "Location" in accepted.headers["access-control-expose-headers"]


def test_token_put_records_no_requester_logs_the_authn_line_and_stamps_the_token(
    world,
):
    """Q9: a services-token write leaves ``requested_by_uuid`` NULL and
    ``usr:token``; the ``AUTHN`` line is part of what the request logged,
    and the token's ``last_used_at`` is stamped in a transaction of its own
    before the handler's three."""
    (obs,) = put(world, {"quota_used": 7.5}, who="token")
    assert obs.status == 200, obs.body_bytes
    view = oracle.masked_view(obs)
    (op,) = view["state_diff"]["fabric_operations"]["added"].values()
    assert op["requested_by_uuid"] is None
    assert op["status"] == "succeeded"
    assert view["metrics_lines"] == [
        "INFO AUTHN managed-token accepted: class=services uuid={0} ip=127.0.0.1"
        " path={1}".format(SERVICES_TOKEN_UUID, TARGET_PATH),
        "INFO Quotas operation opn:<new-op-1> quotas_update succeeded by usr:token",
    ]
    assert _shape(obs) == [
        TOKEN_STAMPED,
        ADMIT,
        LEASE,
        [_quota("UPDATE", TARGET_QUOTA), SUCCEED],
    ]
    # the stamp written: a stamp of the step (so not hours ahead), by the
    # app clock, and nothing else on the token row
    stamped = _t("service_tokens", SERVICES_TOKEN_UUID, "last_used_at")
    assert view["journal"][0][0]["changed"] == {"last_used_at": (None, stamped)}
    assert view["stamp_order"]["app"][0] == stamped


def test_a_duplicate_quota_uuid_is_a_second_row_in_the_snapshot(world):
    """Q6: ``quotas.uuid`` has no unique constraint, so the insert below
    succeeds; the snapshot keeps both rows and the first is untouched."""
    before = oracle.snapshot_quotas_state(world.db, world.app)
    _sql(
        world,
        "insert into quotas (uuid, project_uuid, resource_type, resource_unit,"
        " quota_limit, quota_used, created_at, updated_at) values"
        " (:u, :p, :t, 'hours', 1.0, 0.0, now(), now())",
        u=TARGET_QUOTA,
        p=OTHER_PROJECT,
        t=STRAY_TYPE,
    )
    after = oracle.snapshot_quotas_state(world.db, world.app)
    diff = oracle.diff_state(before, after)
    assert set(diff) == {"quotas"} and set(diff["quotas"]) == {"added"}, diff
    assert set(diff["quotas"]["added"]) == {TARGET_QUOTA + "#2"}
    assert diff["quotas"]["added"][TARGET_QUOTA + "#2"]["project_uuid"] == OTHER_PROJECT
    assert after["quotas"][TARGET_QUOTA] == before["quotas"][TARGET_QUOTA]
    assert list(after["quotas"])[-1] == TARGET_QUOTA + "#2"  # id order


def test_journal_image_tells_a_json_null_from_sql_null_on_insert_and_update(world):
    """``to_jsonb(row)`` renders both as ``null``; the trigger records which
    JSONB columns of the row it journals were SQL NULL -- of the NEW row for
    an INSERT and an UPDATE, of the OLD one beside it."""

    def writes():
        _sql(
            world,
            "insert into fabric_operations (uuid, operation_type, resource_type,"
            " status, request_json, result_json, error_json) values (:u,"
            " 'quotas_update', 'quotas', 'failed', cast('{}' as jsonb), null,"
            " cast('null' as jsonb))",
            u=STRAY_OP,
        )
        _sql(
            world,
            "update fabric_operations set result_json = cast('null' as jsonb),"
            " error_json = null where uuid = :u",
            u=STRAY_OP,
        )

    obs = oracle.observe(world.db, writes, flask_app=world.app)
    (inserted,), (updated,) = obs.journal
    assert inserted["new"]["result_json"] is None
    assert inserted["new"]["error_json"] == oracle.JSON_NULL
    assert inserted["new"]["request_json"] == {}
    assert (updated["old"]["result_json"], updated["old"]["error_json"]) == (
        None,
        oracle.JSON_NULL,
    )
    assert (updated["new"]["result_json"], updated["new"]["error_json"]) == (
        oracle.JSON_NULL,
        None,
    )
    assert oracle.changed_columns(updated) == ["result_json", "error_json"]
    assert oracle.masked_view(obs)["journal"][1][0]["changed"] == {
        "result_json": (None, "null"),
        "error_json": ("null", None),
    }
    # the row at rest agrees with its last image
    (row,) = obs.state_diff["fabric_operations"]["added"].values()
    assert (row["result_json"], row["error_json"]) == (oracle.JSON_NULL, None)


def test_a_write_in_flight_at_the_snapshot_is_read_when_it_commits(world):
    """Review of #356, finding 1. ``seq`` is allocated at INSERT, not at
    COMMIT: T1 inserts (low seq) and stays open, T2 inserts (higher seq) and
    commits inside the step, and the after-snapshot's ``max(seq)`` is T2's.
    T1 commits after that snapshot. A ``seq > max`` cursor never reads T1's
    line -- not in the step, not in the next step's gap -- and both sides
    look clean. The cursor carries the snapshot's in-flight txids, so T1's
    line arrives in the gap of the next step."""
    from sqlalchemy import text

    insert = (
        "insert into domain_events (uuid, event_type, subject_type)"
        " values (:u, 'quota.updated', 'quotas')"
    )
    with world.app.app_context():
        held = world.db.engine.connect()
    t1 = held.begin()
    try:

        def interleave():
            held.execute(text(insert), {"u": STRAY_EVENT})  # T1: seq, no commit
            _sql(world, insert, u=STRAY_EVENT_2)  # T2: later seq, committed
            return None

        first = _step(world, interleave)
        t1.commit()  # T1 lands after the step's after-snapshot
        second = _step(world, lambda: None, carry=first)
    finally:
        if t1.is_active:
            t1.rollback()
        held.close()

    tripwire = [("domain_events", "INSERT", None, None)]
    assert _shape(first) == [tripwire]  # T2 only: T1 was not committed yet
    assert _shape(second, "gap") == [tripwire]  # T1, read once it committed
    assert _shape(second) == []


def test_same_value_put_bumps_updated_at_and_an_empty_put_does_not(world):
    """Q11: both answer 200 and write a ``succeeded`` operation; only the
    same-value PUT touches the quota row, and what it touches is the stamp."""
    (same,) = put(world, {"quota_used": TARGET_SEEDED["quota_used"]})
    (empty,) = put(world, {})
    assert (same.status, empty.status) == (200, 200)

    same_view = oracle.masked_view(same)
    assert same_view["state_diff"]["quotas"] == {
        "changed": {
            TARGET_QUOTA: {
                "updated_at": (oracle.OLD_STAMP, T_QUOTA),
                TXN: (oracle.OLD_TXN, X_QUOTA),
            }
        }
    }
    empty_view = oracle.masked_view(empty)
    assert set(empty_view["state_diff"]) == {"fabric_operations"}
    for view in (same_view, empty_view):
        (op,) = view["state_diff"]["fabric_operations"]["added"].values()
        assert op["status"] == "succeeded"
    assert _shape(same)[-1] == [_quota("UPDATE", TARGET_QUOTA), SUCCEED]
    assert same_view["journal"][-1][0]["changed"] == {
        "updated_at": (oracle.OLD_STAMP, T_QUOTA)
    }
    assert _shape(empty) == [ADMIT, LEASE, [SUCCEED]]
    # the two cases differ on the wire in nothing; state and journal name them
    differences = oracle.compare_observations(same, empty)
    assert oracle.facet_names(differences) == [
        "state_diff",
        "journal",
        "stamp_order",
    ], differences
    assert "quotas: legacy" in differences[0]
    assert "request_json" in differences[0]


def test_post_admission_refusal_leaves_a_failed_row_and_consumes_its_key(world):
    """Q3: the PUT is admitted before its body checks, so the 400 leaves a
    ``failed`` operation, and the same key with a VALID body replays the 400
    and writes nothing."""
    key = {"Idempotency-Key": "quotas-oracle-bad-put"}
    try:
        refused = _step(
            world,
            lambda: _request(
                world, "facop", "PUT", TARGET_PATH, {"resource_type": "bogus"}, key
            ),
        )
        replay = _step(
            world,
            lambda: _request(
                world, "facop", "PUT", TARGET_PATH, {"quota_used": 7.5}, key
            ),
            carry=refused,
        )
    finally:
        _restore_world(world)
    assert (refused.status, replay.status) == (400, 400)
    assert replay.body_bytes == refused.body_bytes

    view = oracle.masked_view(refused)
    assert set(view["state_diff"]) == {"fabric_operations"}, view["state_diff"]
    (op,) = view["state_diff"]["fabric_operations"]["added"].values()
    assert op["status"] == "failed"
    assert op["idempotency_key"] == "quotas-oracle-bad-put"
    assert op["result_json"] is None
    assert op["error_json"] == json.dumps(
        {"details": "Quotas: provide a valid resource_type", "http_status": 400},
        sort_keys=True,
    )
    assert (op["lock_owner"], op["lock_expires_at"]) == (None, None)
    assert _shape(refused) == [ADMIT, LEASE, [FAIL]]
    assert view["journal"][0][0]["image"]["idempotency_key"] == "quotas-oracle-bad-put"
    assert view["metrics_lines"] == []
    assert view["console_lines"] == [
        "ERROR Quotas operation opn:<new-op-1> quotas_update failed (400): "
        "Quotas: provide a valid resource_type"
    ]
    assert view["headers"]["x-error"] == "Quotas: provide a valid resource_type"
    assert replay.state_diff == {} and replay.journal == []


@pytest.mark.parametrize(
    "body, status, details",
    [
        pytest.param(
            {"resource_type": "bogus", "quota_used": 9.5},
            400,
            "Quotas: provide a valid resource_type",
            id="invalid_type_400",
        ),
        pytest.param(
            {"project_uuid": fixture.PROJECT_MISSING_UUID, "quota_used": 9.75},
            404,
            "No match for Project with uuid = '{0}'".format(
                fixture.PROJECT_MISSING_UUID
            ),
            id="missing_project_404",
        ),
        pytest.param(
            {"resource_type": CONFLICT_TYPE, "quota_used": 2.5},
            409,
            None,
            id="duplicate_type_409",
        ),
    ],
)
def test_every_post_admission_refusal_leaves_one_failed_row_and_no_quota_change(
    world, body, status, details
):
    """Q3 again, for each status the executor raises: the staged change is
    rolled back whole (``quota_used`` rides in every body and never lands),
    and the rolled-back quota write is not in the journal."""
    (obs,) = put(world, body)
    assert obs.status == status, obs.body_bytes
    assert set(obs.state_diff) == {"fabric_operations"}, obs.state_diff
    assert set(obs.state_diff["fabric_operations"]) == {"added"}
    (op,) = obs.state_diff["fabric_operations"]["added"].values()
    assert op["status"] == "failed"
    assert op["error_json"]["http_status"] == status
    if details is not None:
        assert op["error_json"]["details"] == details
    assert op["error_json"]["details"] == obs.headers["x-error"]
    assert (op["result_json"], op["lock_owner"], op["lock_expires_at"]) == (
        None,
        None,
        None,
    )
    assert _shape(obs) == [ADMIT, LEASE, [FAIL]]
    assert obs.metrics_lines == []


_LONG_KEY = {"Idempotency-Key": "0123456789abcdef" * 16}
_BOGUS_POST = dict(CREATE_BODY, resource_type="bogus")


@pytest.mark.parametrize(
    "who, method, path, body, headers, status",
    [
        pytest.param(
            "anon",
            "PUT",
            TARGET_PATH,
            {"quota_used": 7.5},
            None,
            401,
            id="anonymous_401",
        ),
        # Connexion validates before auth: the +-1e15 bound refuses everyone
        pytest.param(
            "anon",
            "PUT",
            TARGET_PATH,
            {"quota_used": 1e16},
            None,
            400,
            id="over_bound_anonymous_400",
        ),
        pytest.param(
            "facop",
            "PUT",
            TARGET_PATH,
            {"quota_used": 1e16},
            None,
            400,
            id="over_bound_operator_400",
        ),
        # the Idempotency-Key cap is NOT pre-auth: it sits in
        # run_quota_operation, behind authn and authz, before admission
        pytest.param(
            "anon",
            "PUT",
            TARGET_PATH,
            {"quota_used": 7.5},
            _LONG_KEY,
            401,
            id="long_key_anonymous_401",
        ),
        pytest.param(
            "facop",
            "PUT",
            TARGET_PATH,
            {"quota_used": 7.5},
            _LONG_KEY,
            400,
            id="long_key_operator_400",
        ),
        pytest.param(
            "facop",
            "PUT",
            "/quotas/" + WRONG_UUID,
            {"quota_used": 7.5},
            None,
            404,
            id="unknown_uuid_404",
        ),
        pytest.param(
            "facop",
            "DELETE",
            "/quotas/" + WRONG_UUID,
            None,
            None,
            404,
            id="delete_unknown_uuid_404",
        ),
        # POST is validated before it is admitted (unlike PUT)
        pytest.param(
            "facop", "POST", "/quotas", _BOGUS_POST, None, 400, id="post_bogus_type_400"
        ),
    ],
)
def test_refusal_before_admission_writes_nothing_anywhere(
    world, who, method, path, body, headers, status
):
    (obs,) = one(world, method, path, body, who=who, headers=headers)
    assert obs.status == status, obs.body_bytes
    assert obs.state_diff == {}  # raw: not a row, not a column, not a stamp
    assert obs.journal == []  # not a write, on any table
    assert obs.ledger.born == {t: () for t in oracle.TABLES}
    assert [line for line in obs.metrics_lines if "Quotas operation" in line] == []


def test_a_denied_token_request_writes_nothing_but_the_tokens_stamp(world):
    """The readonly token authenticates (so it is stamped) and is refused."""
    (obs,) = put(world, {"quota_used": 7.5}, who="readonly")
    assert obs.status == 403, obs.body_bytes
    assert obs.state_diff == {}
    (txn,) = obs.journal
    (write,) = txn
    assert (write["table"], write["op"]) == ("service_tokens", "UPDATE")
    assert oracle.changed_columns(write) == ["last_used_at"]
    assert write["old"]["last_used_at"] is None
    assert oracle.in_window(write["new"]["last_used_at"], obs.ledger.window)
    assert write["row"] != SERVICES_TOKEN_UUID


def test_async_put_202_then_423_then_the_worker_drain(world):
    accepted, blocked, drained = async_put(world, {"quota_used": 9.5})

    # 202: the operation is pending, its job queued, the quota untouched
    assert accepted.status == 202, accepted.body_bytes
    view = oracle.masked_view(accepted)
    assert set(view["state_diff"]) == {"fabric_operations", "job_queue"}
    (op,) = view["state_diff"]["fabric_operations"]["added"].values()
    ((job_key, job),) = view["state_diff"]["job_queue"]["added"].items()
    assert job_key == JOB1
    assert (op["status"], op["updated_at"], op["result_json"]) == (
        "pending",
        None,
        None,
    )
    assert job == {
        "job_type": "quotas_operation",
        "status": "queued",
        # the job points at its operation three ways, all one token
        "resource_key": OP1,
        "payload_json": '{"operation_uuid": "<new-op-1>"}',
        "attempts": 0,
        "max_attempts": 5,
        "priority": 0,
        "locked_by": None,
        "locked_until": None,
        "last_error_json": None,
        # the operation's now(): one transaction (A4(d))
        "enqueued_at": op["created_at"],
        # the app clock, not the database's (job_queue_ops.enqueue_job)
        "run_after": _t("job_queue", JOB1, "run_after"),
        "finished_at": None,
        ID: "<id:<new-job-1>>",
        TXN: op[TXN],
    }
    assert (op["created_at"], op[TXN]) == (
        _t("fabric_operations", OP1, "created_at", "db"),
        _x("fabric_operations", OP1),
    )
    # ONE transaction admits the operation and enqueues its job
    assert _shape(accepted) == [
        [_op("INSERT", status="pending"), _job("INSERT", "queued")]
    ]
    journaled = dict(job)
    del journaled[TXN]
    assert view["journal"][0][1]["image"] == journaled
    location = world.server_url + "/admin/operations/<new-op-1>"
    assert view["headers"]["location"] == location
    assert location.encode() in view["body"]
    assert view["metrics_lines"] == []

    # 423: names the blocking operation, writes nothing
    assert blocked.status == 423, blocked.body_bytes
    assert blocked.state_diff == {} and blocked.journal == []
    assert (
        "active operation '<new-op-1>'"
        in oracle.masked_view(blocked)["headers"]["x-error"]
    )

    # drain: claim, lease (the WORKER's), then the mutation with the
    # terminal transition, then the job's own end
    assert drained.status is None and drained.body_bytes == b"True"
    view = oracle.masked_view(drained)
    assert view["state_diff"] == {
        "quotas": {
            "changed": {
                TARGET_QUOTA: {
                    "quota_used": (TARGET_SEEDED["quota_used"], 9.5),
                    "updated_at": (oracle.OLD_STAMP, T_QUOTA),
                    TXN: (oracle.OLD_TXN, X_QUOTA),
                }
            }
        },
        "fabric_operations": {
            "changed": {
                OP1: {
                    "status": ("pending", "succeeded"),
                    "result_json": (None, _updated_result_json()),
                    "updated_at": (None, OP_ENDED),
                    TXN: (_x("fabric_operations", OP1), X_QUOTA),
                }
            }
        },
        "job_queue": {
            "changed": {
                JOB1: {
                    "status": ("queued", "succeeded"),
                    "attempts": (0, 1),
                    "finished_at": (None, _t("job_queue", JOB1, "finished_at")),
                    TXN: (_x("fabric_operations", OP1), _x("job_queue", JOB1)),
                }
            }
        },
    }
    assert _shape(drained) == [
        [_job("UPDATE", "claimed")],
        [_op("UPDATE", status="running")],
        [_quota("UPDATE", TARGET_QUOTA), SUCCEED],
        [_job("UPDATE", "succeeded")],
    ]
    claim, lease, _terminal, done = view["journal"]
    # the claim's lease: a whole number of seconds after the step's clock
    # (no column holds the claim's now), the job's default 300
    assert claim[0]["changed"] == {
        "status": ("queued", "claimed"),
        "attempts": (0, 1),
        "locked_by": (None, WORKER),
        "locked_until": (None, "<step+300s>"),
    }
    assert lease[0]["changed"] == {
        "status": ("pending", "running"),
        "lock_owner": (None, WORKER),
        "lock_expires_at": (None, LEASE_300),
        "updated_at": (None, OP_STARTED),
    }
    assert done[0]["changed"] == {
        "status": ("claimed", "succeeded"),
        "locked_by": (WORKER, None),
        "locked_until": ("<step+300s>", None),
        "finished_at": (None, _t("job_queue", JOB1, "finished_at")),
    }
    # nothing was written between the 423 and the drain
    assert view["gap"] == {"state_diff": {}, "journal": []}
    assert view["metrics_lines"] == [
        "INFO Quotas operation opn:<new-op-1> quotas_update succeeded by usr:"
        + fixture.FACILITY_UUID
    ]
    assert view["console_lines"] == [
        "INFO Core API job_queue: job id=<id:<new-job-1>> type=quotas_operation succeeded"
    ]


def test_post_replay_delete_follow_the_born_quota_everywhere(world):
    post, replay, delete = post_replay_delete(world)
    assert (post.status, replay.status, delete.status) == (200, 200, 200)

    (born,) = post.ledger.born["quotas"]
    result = json.loads(post.body_bytes)["results"][0]
    assert result["uuid"] == born
    # floats are exact, in the row and in the stored request
    row = post.state_diff["quotas"]["added"][born]
    assert repr(row["quota_used"]) == "0.30000000000000004"
    (op_raw,) = post.state_diff["fabric_operations"]["added"].values()
    assert repr(op_raw["request_json"]["quota_used"]) == "0.30000000000000004"

    view = oracle.masked_view(post)
    created = _t("quotas", QUOTA1, "created_at")
    assert view["state_diff"]["quotas"]["added"] == {
        QUOTA1: {
            "project_uuid": CREATE_PROJECT,
            "resource_type": "core",
            "resource_unit": "hours",
            "quota_limit": 10.0,
            "quota_used": 0.30000000000000004,
            # one Python now() for both
            "created_at": created,
            "updated_at": created,
            ID: "<id:<new-quota-1>>",
            TXN: _x("quotas", QUOTA1),
        }
    }
    (op,) = view["state_diff"]["fabric_operations"]["added"].values()
    assert op["resource_uuid"] is None  # a create has no resource yet
    assert op["idempotency_key"] == CREATE_KEY["Idempotency-Key"]
    assert op[TXN] == _x("quotas", QUOTA1)
    # the quota INSERT rides with the terminal transition
    assert _shape(post) == [
        ADMIT,
        LEASE,
        [_quota("INSERT", QUOTA1), SUCCEED],
    ]
    inserted = dict(view["state_diff"]["quotas"]["added"][QUOTA1])
    del inserted[TXN]
    assert view["journal"][2][0]["image"] == inserted
    stored = json.loads(op["result_json"])["response_body"]["results"][0]
    shaped = created[:-1] + "|NNNN-NN-NNTNN:NN:NN.NNNNNN+NN:NN>"
    assert (stored["uuid"], stored["created_at"], stored["updated_at"]) == (
        QUOTA1,
        shaped,
        shaped,
    )
    body = json.loads(view["body"])["results"][0]
    assert (body["uuid"], body["created_at"], body["updated_at"]) == (
        QUOTA1,
        shaped,
        shaped,
    )

    # Q7: another body, another caller, the same bytes, nothing written but
    # the replaying token's own stamp
    assert replay.body_bytes == post.body_bytes
    assert replay.state_diff == {}
    assert oracle.masked_view(replay)["body"] == view["body"]
    assert _shape(replay) == [TOKEN_STAMPED]

    view = oracle.masked_view(delete)
    assert set(view["state_diff"]["quotas"]) == {"removed"}
    assert set(view["state_diff"]["quotas"]["removed"]) == {QUOTA1}
    (op,) = view["state_diff"]["fabric_operations"]["added"].values()
    assert (op["operation_type"], op["resource_uuid"], op["request_json"]) == (
        "quotas_delete",
        QUOTA1,
        "{}",
    )
    # the deleted row leaves no xmin behind; the journal still says which
    # transaction took it
    op2 = "<new-op-2>"
    assert _shape(delete) == [
        [_op("INSERT", row=op2, status="pending")],
        [_op("UPDATE", row=op2, status="running")],
        [_quota("DELETE", QUOTA1), _op("UPDATE", row=op2, status="succeeded")],
    ]
    # the row that left, whole, as it was found
    gone = view["journal"][2][0]["image"]
    assert gone["quota_used"] == 0.30000000000000004
    assert gone["created_at"] == created and gone[ID] == "<id:<new-quota-1>>"
    assert view["metrics_lines"] == [
        "INFO Quotas operation opn:<new-op-2> quotas_delete succeeded by usr:"
        + fixture.FACILITY_UUID
    ]


@contextmanager
def _terminal_transition_lost(monkeypatch):
    """Fault injection: the executor finds its lease gone when it records
    the outcome (``complete_operation`` answers None)."""
    from swagger_server.response_code import quotas_operations

    with monkeypatch.context() as patch:
        patch.setattr(quotas_operations, "complete_operation", lambda *a, **k: None)
        yield


def test_lost_terminal_transition_rolls_the_quota_back_and_leaves_the_lease(
    world, monkeypatch
):
    """The staged mutation must not survive an outcome that was not
    recorded: 500, the quota untouched, the operation still ``running``
    under its lease. That lease is at rest, ``updated_at`` + 300 s exactly,
    and two runs of it are parity -- the length is compared, not the date."""
    with _terminal_transition_lost(monkeypatch):
        (first,) = put(world, {"quota_used": 7.5})
        (second,) = put(world, {"quota_used": 7.5})
    assert first.status == 500, first.body_bytes
    # the wire says only "internal server error"; the reason is logged
    assert any("lost its execution lease" in line for line in first.console_lines)
    view = oracle.masked_view(first)
    assert set(view["state_diff"]) == {"fabric_operations"}, view["state_diff"]
    op = view["state_diff"]["fabric_operations"]["added"][OP1]
    started = _t("fabric_operations", OP1, "updated_at")
    assert (op["status"], op["lock_owner"], op["updated_at"]) == (
        "running",
        API,
        started,
    )
    assert op["lock_expires_at"] == started[:-1] + "+300.0s>"
    assert _shape(first) == [ADMIT, LEASE]  # the quota UPDATE was rolled back
    assert first.state_diff != second.state_diff
    assert oracle.compare_observations(first, second) == []


_UNRUNNABLE = {
    "blocked": lambda world: _sql(
        world,
        "update job_queue set payload_json ="
        " jsonb_build_object('operation', payload_json->>'operation_uuid')",
    )
}


def test_a_failed_job_at_rest_is_parity_and_its_backoff_is_a_length(world):
    """A job the worker cannot run goes back to ``queued`` with its error
    (which names the job by id) and a backoff: ``run_after`` is ``now`` +
    backoff with no column holding that ``now``, so it is masked as a whole
    number of seconds after the step. Two legacy runs are parity."""
    first = async_put(world, {"quota_used": 7.0}, tamper=_UNRUNNABLE)
    second = async_put(world, {"quota_used": 7.0}, tamper=_UNRUNNABLE)
    job = oracle.masked_view(first[2])["state_diff"]["job_queue"]["changed"][JOB1]
    assert job["attempts"] == (0, 1)
    assert "status" not in job  # queued again
    assert "job id=<id:<new-job-1>> has no operation_uuid" in job["last_error_json"][1]
    assert (
        "job id=<id:<new-job-1>>" in oracle.masked_view(first[2])["console_lines"][-1]
    )
    backoff = job["run_after"][1]
    assert backoff.startswith("<step+") and backoff.endswith("s>"), backoff
    assert first[2].state_diff != second[2].state_diff
    _assert_parity(first, second)


@contextmanager
def _terminal_statements_swapped(monkeypatch):
    """Legacy made to write the operation's terminal UPDATE BEFORE the quota
    UPDATE, in the same transaction: the executor's flush is held back and
    its staged change put aside, the terminal transition is flushed, then
    the quota change."""
    from swagger_server.database.db import db
    from swagger_server.database.models.quotas import FabricQuotas
    from swagger_server.response_code import quotas_operations

    update = quotas_operations.OPERATION_TYPE_UPDATE
    execute = quotas_operations._EXECUTORS[update]
    complete = quotas_operations.complete_operation
    staged = {}

    def executed(resource_uuid, payload):
        with monkeypatch.context() as held:
            held.setattr(db.session, "flush", lambda *args, **kwargs: None)
            body = execute(resource_uuid, payload)
        with db.session.no_autoflush:
            row = db.session.query(FabricQuotas).filter_by(uuid=resource_uuid).one()
            staged[resource_uuid] = (row.quota_used, row.updated_at)
            db.session.expire(row)
        return body

    def completed(operation_id, lock_owner, **kwargs):
        done = complete(operation_id, lock_owner, **kwargs)  # the op UPDATE
        for uuid, (used, stamp) in staged.items():
            row = db.session.query(FabricQuotas).filter_by(uuid=uuid).one()
            row.quota_used, row.updated_at = used, stamp
        db.session.flush()  # then the quota UPDATE
        return done

    with monkeypatch.context() as patch:
        patch.setitem(quotas_operations._EXECUTORS, update, executed)
        patch.setattr(quotas_operations, "complete_operation", completed)
        yield


def test_statement_order_inside_the_terminal_transaction_is_not_a_difference(
    world, monkeypatch
):
    """Review 2, S3. Legacy writes the quota row and then the operation row
    in its terminal transaction because that is the order the ORM flushes
    them in. A port that writes them the other way round, in ONE
    transaction, is faithful: parity, with nothing ignored."""
    (legacy,) = put(world, {"quota_used": 7.5})
    with _terminal_statements_swapped(monkeypatch):
        (port,) = put(world, {"quota_used": 7.5})
    assert [w["table"] for w in legacy.journal[2]] == ["quotas", "fabric_operations"]
    assert [w["table"] for w in port.journal[2]] == ["fabric_operations", "quotas"]
    assert oracle.compare_observations(legacy, port) == []
    # the order of the TRANSACTIONS is not free
    reordered = port.with_facets(
        journal=[port.journal[1], port.journal[0], port.journal[2]]
    )
    assert oracle.facet_names(oracle.compare_observations(legacy, reordered)) == [
        "journal"
    ]


# --------------------------------------------------------------------------
# (b) parity with itself
# --------------------------------------------------------------------------

SCENARIOS = {
    "put": lambda world, **kw: put(world, {"quota_used": 7.5}, **kw),
    "put_token": lambda world, **kw: put(world, {"quota_used": 7.5}, who="token", **kw),
    "put_same_value": lambda world, **kw: put(
        world, {"quota_used": TARGET_SEEDED["quota_used"]}, **kw
    ),
    "put_fraction": lambda world, **kw: put(
        world, {"quota_used": 0.30000000000000004}, **kw
    ),
    "put_keyed": lambda world, **kw: put(
        world,
        {"quota_used": 7.5},
        headers={"Idempotency-Key": "quotas-oracle-put"},
        **kw,
    ),
    "put_refused": lambda world, **kw: put(world, {"resource_type": "bogus"}, **kw),
    "post_refused": lambda world, **kw: one(
        world, "POST", "/quotas", _BOGUS_POST, **kw
    ),
    "put_replayed": lambda world, **kw: put_twice(
        world,
        {"quota_used": 7.5},
        {"Idempotency-Key": "quotas-oracle-twice"},
        {"Idempotency-Key": "quotas-oracle-twice"},
        **kw,
    ),
    "delete": lambda world, **kw: one(world, "DELETE", "/quotas/" + DELETE_QUOTA, **kw),
    "async_put": lambda world, **kw: async_put(world, {"quota_used": 7.0}, **kw),
    "async_delete": lambda world, **kw: async_write(
        world, "DELETE", "/quotas/" + ASYNC_DELETE_QUOTA, None, **kw
    ),
    "post_replay_delete": post_replay_delete,
}


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_a_scenario_run_twice_is_parity_although_every_stamp_differs(world, name):
    first, second = SCENARIOS[name](world), SCENARIOS[name](world)
    _assert_parity(first, second)
    # ... and not because nothing was generated: wherever a row was born
    # the raw state differs
    if any(any(o.ledger.born.values()) for o in first):
        assert [o.state_diff for o in first] != [o.state_diff for o in second]


# --------------------------------------------------------------------------
# (c) the defect table
# --------------------------------------------------------------------------


def _exec(statement, **params):
    return lambda world: _sql(world, statement, **params)


@contextmanager
def _job_committed_apart(monkeypatch):
    """Legacy made to commit the operation BEFORE the enqueue: admission with
    ``commit=True`` in the async branch, so the job lands in a second
    transaction (the orphaned-pending window A4(d) forbids)."""
    from swagger_server.response_code import quotas_operations

    real = quotas_operations.begin_operation
    with monkeypatch.context() as patch:
        patch.setattr(
            quotas_operations,
            "begin_operation",
            lambda **kwargs: real(**dict(kwargs, commit=True)),
        )
        yield


def _mutation_committed_apart(operation_type):
    """Legacy made to commit the staged quota change BEFORE the operation's
    terminal transition: two commits where the contract is one. For the
    create, update or delete executor -- on the request path and on the
    worker's, which share ``_EXECUTORS``."""

    @contextmanager
    def patcher(monkeypatch):
        from swagger_server.database.db import db
        from swagger_server.response_code import quotas_operations

        real = quotas_operations._EXECUTORS[operation_type]

        def split(resource_uuid, payload):
            body = real(resource_uuid, payload)
            db.session.commit()
            return body

        with monkeypatch.context() as patch:
            patch.setitem(quotas_operations._EXECUTORS, operation_type, split)
            yield

    return patcher


@contextmanager
def _one_transaction_for_everything(monkeypatch):
    """The 17f-2 review's "port": admission, the lease and the terminal
    transition in ONE transaction (``commit=False`` on both). No ``running``
    state is ever committed, so a concurrent PUT would not see 423 -- and
    at rest nothing differs."""
    from swagger_server.response_code import quotas_operations

    begin, start = quotas_operations.begin_operation, quotas_operations.start_operation
    with monkeypatch.context() as patch:
        patch.setattr(
            quotas_operations,
            "begin_operation",
            lambda **kwargs: begin(**dict(kwargs, commit=False)),
        )
        patch.setattr(
            quotas_operations,
            "start_operation",
            lambda *args, **kwargs: start(*args, **dict(kwargs, commit=False)),
        )
        yield


@contextmanager
def _one_second_lease(monkeypatch):
    from swagger_server.response_code import quotas_operations

    start = quotas_operations.start_operation
    with monkeypatch.context() as patch:
        patch.setattr(
            quotas_operations,
            "start_operation",
            lambda *args, **kwargs: start(*args, **dict(kwargs, lease_seconds=1)),
        )
        yield


@contextmanager
def _bogus_lease_owner(monkeypatch):
    from swagger_server.response_code import quotas_operations

    with monkeypatch.context() as patch:
        patch.setattr(quotas_operations, "_api_lock_owner", lambda: "bogus-owner")
        yield


@contextmanager
def _token_never_stamped(monkeypatch):
    """A port that authenticates the token and never records its use."""
    from swagger_server.response_code import decorators, static_tokens, vouch_utils

    with monkeypatch.context() as patch:
        for module in (static_tokens, decorators, vouch_utils):
            patch.setattr(module, "record_managed_token_use", lambda record: None)
        yield


def _lease_anchored(delta):
    """17f-2 review 2, M1: the lease taken at ``now + delta`` -- an hour ago
    (committed already expired) or a year ahead. It is 300 s long either
    way, and the terminal transition overwrites it."""

    @contextmanager
    def patcher(monkeypatch):
        from swagger_server.response_code import quotas_operations

        start = quotas_operations.start_operation
        with monkeypatch.context() as patch:
            patch.setattr(
                quotas_operations,
                "start_operation",
                lambda *args, **kwargs: start(
                    *args, **dict(kwargs, now=datetime.now(timezone.utc) + delta)
                ),
            )
            yield

    return patcher


def _wrong_until_terminal(**wrong):
    """17f-2 review 2, M2: the operation is ADMITTED with ``wrong`` content
    (and runs ``running`` with it); the terminal UPDATE -- one statement,
    as in legacy -- writes what legacy admits with. The mutation itself is
    the right one, so at rest nothing differs."""

    @contextmanager
    def patcher(monkeypatch):
        from swagger_server.database.db import db
        from swagger_server.database.models.operations import FabricOperation
        from swagger_server.response_code import quotas_operations

        begin = quotas_operations.begin_operation
        complete = quotas_operations.complete_operation
        update = quotas_operations.OPERATION_TYPE_UPDATE
        execute = quotas_operations._EXECUTORS[update]
        truth = {}

        def admitted(**kwargs):
            truth.update({name: kwargs[name] for name in wrong})
            return begin(**dict(kwargs, **wrong))

        def executed(resource_uuid, payload):
            return execute(
                truth.get("resource_uuid", resource_uuid),
                truth.get("request_json", payload),
            )

        def completed(operation_id, lock_owner, **kwargs):
            # no autoflush: the repair must ride the terminal UPDATE itself,
            # not a statement of its own before complete_operation's SELECT
            with db.session.no_autoflush:
                operation = db.session.get(FabricOperation, operation_id)
                for name, value in truth.items():
                    setattr(operation, name, value)
                return complete(operation_id, lock_owner, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(quotas_operations, "begin_operation", admitted)
            patch.setattr(quotas_operations, "complete_operation", completed)
            patch.setitem(quotas_operations._EXECUTORS, update, executed)
            yield

    return patcher


@contextmanager
def _token_stamped_five_hours_ahead(monkeypatch):
    """17f-2 review 2, S2: ``last_used_at`` written as now + 5 h, which
    also switches the throttle off for five hours."""
    from swagger_server.response_code import static_tokens

    write = static_tokens._write_last_used_if_stale
    with monkeypatch.context() as patch:
        patch.setattr(
            static_tokens,
            "_write_last_used_if_stale",
            lambda session, **kwargs: write(
                session, **dict(kwargs, now=kwargs["now"] + timedelta(hours=5))
            ),
        )
        yield


@contextmanager
def _job_claimed_for_one_second(monkeypatch):
    """17f-2 review 2: the worker's claim with a 1-second ``locked_until``."""
    from swagger_server import worker

    claim = worker.claim_job
    with monkeypatch.context() as patch:
        patch.setattr(
            worker,
            "claim_job",
            lambda worker_id, **kwargs: claim(
                worker_id, **dict(kwargs, lease_seconds=1)
            ),
        )
        yield


def _write_between_the_steps(world):
    """17f-2 review 2, S1: what a port writes after it has answered."""
    _sql(
        world,
        "insert into domain_events (uuid, event_type, subject_type)"
        " values (:u, 'quota.updated', 'quotas')",
        u=STRAY_EVENT,
    )
    _sql(
        world,
        "update quotas set quota_used = quota_used + 0.5 where uuid = :u",
        u=BYSTANDER_QUOTA,
    )


def _rewrite(step, **facets):
    """A defect no database change reaches: rewrite facets of one observed
    step. Each value is a callable taking the observed facet."""

    def apply(steps):
        steps = list(steps)
        obs = steps[step]
        steps[step] = obs.with_facets(
            **{name: fn(getattr(obs, name)) for name, fn in facets.items()}
        )
        return steps

    return apply


def _bump_microsecond(body_bytes):
    """The body's ``created_at`` one digit off the row's."""
    doc = json.loads(body_bytes)
    stamp = datetime.fromisoformat(doc["results"][0]["created_at"])
    moved = (stamp + timedelta(microseconds=1)).isoformat()
    assert moved != doc["results"][0]["created_at"]
    return body_bytes.replace(
        doc["results"][0]["created_at"].encode(), moved.encode(), 1
    )


def _without(name):
    def drop(headers):
        assert name in headers
        return {k: v for k, v in headers.items() if k != name}

    return drop


_T = "quotas.changed." + TARGET_QUOTA
_OP = "fabric_operations.added.<new-op-1>"
_JOB = "job_queue.added.<new-job-1>"
_STALE = datetime(2026, 6, 1, tzinfo=timezone.utc)
_INT_PAYLOAD = (
    "update fabric_operations set request_json ="
    " jsonb_set(request_json, '{quota_used}', '7')"
)
_INSERT_QUOTA = (
    "insert into quotas (uuid, project_uuid, resource_type, resource_unit,"
    " quota_limit, quota_used, created_at, updated_at) values"
    " (:u, :p, :t, 'hours', 1.0, 0.0, now(), now())"
)

# name -> dict(scenario, step, facets, paths, + ONE of: tamper / patch /
# rewrite / other). ``facets`` is the exact list compare_observations must
# name at ``step`` (every earlier step must be parity) -- for a ``tamper``,
# the list WITHOUT ``journal``, which the tamper's own write always adds;
# ``paths`` are (facet, path) pairs that must be among the differing paths;
# ``only`` pins the complete set of differing state paths and ``journal``
# the complete set of differing journal paths.
DEFECTS = {
    # (1) the quota row changed but no operation row records it
    "quota_changed_without_an_operation_row": dict(
        scenario="put",
        tamper={"request": _exec("delete from fabric_operations")},
        step=0,
        # (the journal shows the row born and gone, so the audit line's
        # operation is still the case's <new-op-1>)
        facets=["state_diff"],
        only={"fabric_operations"},
    ),
    # (2) the operation says succeeded, the quota row did not change (Q20:
    # the executor reads the payload back from JSONB)
    "operation_succeeded_but_quota_values_unchanged": dict(
        scenario="put",
        tamper={
            "request": _exec(
                "update quotas set quota_used = :used, updated_at = :at where uuid = :u",
                used=TARGET_SEEDED["quota_used"],
                at=fixture.FIXED_STAMP,
                u=TARGET_QUOTA,
            )
        },
        step=0,
        facets=["state_diff"],
        paths=[("state_diff", _T + ".quota_used"), ("state_diff", _T + ".updated_at")],
    ),
    # (2, organic) a port that stores the raw JSON integer: the 202 already
    # differs (7 is not 7.0) ...
    "async_request_json_holds_an_integer": dict(
        scenario="async_put",
        tamper={"accepted": _exec(_INT_PAYLOAD)},
        step=0,
        facets=["state_diff"],
        paths=[("state_diff", _OP + ".request_json")],
    ),
    # ... and the LEGACY worker then succeeds the operation and applies
    # nothing, by itself (the isinstance(float) test): Q20, organically
    "async_integer_payload_is_a_silent_noop_on_the_legacy_worker": dict(
        scenario="async_put",
        tamper={"blocked": _exec(_INT_PAYLOAD)},
        step=2,
        skip_steps=(1,),
        organic_step=True,
        facets=["state_diff", "journal", "stamp_order"],
        paths=[("state_diff", "quotas")],
    ),
    # (3) a post-admission refusal that leaves no failed row ...
    "refusal_after_admission_leaves_no_failed_row": dict(
        scenario="put_refused",
        tamper={"request": _exec("delete from fabric_operations")},
        step=0,
        facets=["state_diff"],
        only={"fabric_operations"},
    ),
    # ... and the converse: a pre-admission refusal that leaves one
    "refusal_before_admission_leaves_a_failed_row": dict(
        scenario="post_refused",
        tamper={
            "request": _exec(
                "insert into fabric_operations (uuid, operation_type, resource_type,"
                " status, request_json, error_json) values (:u, 'quotas_create',"
                " 'quotas', 'failed', cast('{}' as jsonb), cast(:e as jsonb))",
                u=STRAY_OP,
                e='{"http_status": 400, "details": "Quotas POST: provide a valid resource_type"}',
            )
        },
        step=0,
        facets=["state_diff", "stamp_order"],
        only={"fabric_operations"},
    ),
    # (4) async: the job row is missing while the operation is pending
    "async_job_row_missing_while_operation_pending": dict(
        scenario="async_put",
        tamper={"accepted": _exec("delete from job_queue")},
        step=0,
        facets=["state_diff"],
        only={"job_queue"},
    ),
    # (4, A4(b)) the job is committed apart from its operation: every value
    # is the same, only the transaction (and its now()) is not
    "async_job_committed_apart_from_its_operation": dict(
        scenario="async_put",
        patch=_job_committed_apart,
        step=0,
        facets=["state_diff", "journal", "stamp_order"],
        only={_JOB + "._txn", _JOB + ".enqueued_at"},
    ),
    # (4, A4(b)) the sync mutation is committed apart from the terminal
    # transition -- update, create and delete. At rest the update and the
    # create differ only in the transaction; the DELETE differs in NOTHING
    # (a deleted row has no xmin): the journal is the only witness
    "sync_put_commit_split_from_the_terminal_transition": dict(
        scenario="put",
        patch=_mutation_committed_apart("quotas_update"),
        step=0,
        facets=["state_diff", "journal"],
        only={_OP + "._txn"},
    ),
    "sync_post_commit_split_from_the_terminal_transition": dict(
        scenario="post_replay_delete",
        patch=_mutation_committed_apart("quotas_create"),
        step=0,
        facets=["state_diff", "journal"],
        only={_OP + "._txn"},
    ),
    "sync_delete_commit_split_from_the_terminal_transition": dict(
        scenario="delete",
        patch=_mutation_committed_apart("quotas_delete"),
        step=0,
        facets=["journal"],
    ),
    "async_delete_commit_split_from_the_terminal_transition": dict(
        scenario="async_delete",
        patch=_mutation_committed_apart("quotas_delete"),
        step=2,
        facets=["journal"],
    ),
    # (review S1) commit structure and lease: at rest, nothing differs
    "admission_lease_and_outcome_in_one_transaction": dict(
        scenario="put",
        patch=_one_transaction_for_everything,
        step=0,
        facets=["journal"],
    ),
    "lease_of_one_second": dict(
        scenario="put",
        patch=_one_second_lease,
        step=0,
        facets=["journal"],
        journal={
            "[1][0].changed.lock_expires_at[1]",
            "[2][1].changed.lock_expires_at[0]",
        },
    ),
    "lease_owner_is_not_the_api_process": dict(
        scenario="put",
        patch=_bogus_lease_owner,
        step=0,
        facets=["journal"],
        journal={"[1][0].changed.lock_owner[1]", "[2][1].changed.lock_owner[0]"},
    ),
    # (4, A4(c)) a job the legacy worker cannot run: after the drain the
    # operation is still pending while the job has burned an attempt
    "async_job_the_legacy_worker_cannot_run": dict(
        scenario="async_put",
        tamper=_UNRUNNABLE,
        step=2,
        skip_steps=(1,),
        organic_step=True,
        facets=[
            "state_diff",
            "journal",
            "stamp_order",
            "metrics_lines",
            "console_lines",
        ],
        paths=[
            ("state_diff", "quotas"),
            ("state_diff", "fabric_operations"),
            ("state_diff", "job_queue.changed.<new-job-1>.status"),
            ("state_diff", "job_queue.changed.<new-job-1>.last_error_json"),
        ],
    ),
    # (4) after the drain the job is left claimed although its operation
    # reached a terminal state
    "drained_job_left_claimed_beside_a_terminal_operation": dict(
        scenario="async_put",
        tamper={
            "drained": _exec(
                "update job_queue set status = 'claimed', finished_at = null,"
                " locked_by = :w",
                w=WORKER_ID,
            )
        },
        step=2,
        facets=["state_diff"],
        paths=[
            ("state_diff", "job_queue.changed.<new-job-1>.status[1]"),
            ("state_diff", "job_queue.changed.<new-job-1>.locked_by"),
            ("state_diff", "job_queue.changed.<new-job-1>.finished_at"),
        ],
    ),
    # (5) Q9, organic: a token write attributed like a person's (legacy's
    # own cookie write is the "port"): the wire says nothing. The journal
    # differs too -- a person's request stamps no token
    "token_write_attributed_to_a_person": dict(
        scenario="put_token",
        other="put",
        step=0,
        facets=["state_diff", "journal", "stamp_order", "metrics_lines"],
        only={_OP + ".requested_by_uuid"},
    ),
    # (5) ... or to the token row (the W1b-style attribution Q9 freezes out)
    "token_write_attributed_to_the_token_row": dict(
        scenario="put_token",
        tamper={
            "request": _exec(
                "update fabric_operations set requested_by_uuid = :u",
                u=SERVICES_TOKEN_UUID,
            )
        },
        step=0,
        facets=["state_diff"],
        paths=[("state_diff", _OP + ".requested_by_uuid")],
    ),
    # (review S5/S6) the token's last_used_at: never stamped, or nulled
    "token_use_never_stamped": dict(
        scenario="put_token",
        patch=_token_never_stamped,
        step=0,
        facets=["journal", "stamp_order"],
    ),
    "token_last_used_at_nulled_inside_the_step": dict(
        scenario="put_token",
        tamper={"request": _exec("update service_tokens set last_used_at = null")},
        step=0,
        facets=[],
    ),
    # (review S5) a write to a table the quotas closure never touches
    "stray_row_in_domain_events": dict(
        scenario="put",
        tamper={
            "request": _exec(
                "insert into domain_events (uuid, event_type, subject_type)"
                " values (:u, 'quota.updated', 'quotas')",
                u=STRAY_EVENT,
            )
        },
        step=0,
        facets=[],
        journal={"[3]"},
    ),
    # (6) Q11: a same-value PUT that does not bump updated_at
    "same_value_put_does_not_bump_updated_at": dict(
        scenario="put_same_value",
        tamper={
            "request": _exec(
                "update quotas set updated_at = :at where uuid = :u",
                at=fixture.FIXED_STAMP,
                u=TARGET_QUOTA,
            )
        },
        step=0,
        facets=["state_diff"],
        paths=[("state_diff", _T + ".updated_at")],
    ),
    # (7) the audit line: missing, extra, changed, at another level
    "audit_line_missing": dict(
        scenario="put",
        rewrite=_rewrite(0, metrics_lines=lambda lines: []),
        step=0,
        facets=["metrics_lines"],
    ),
    "audit_line_extra": dict(
        scenario="put",
        rewrite=_rewrite(0, metrics_lines=lambda lines: lines + lines),
        step=0,
        facets=["metrics_lines"],
    ),
    "audit_line_names_another_requester": dict(
        scenario="put",
        rewrite=_rewrite(
            0,
            metrics_lines=lambda lines: [
                line.replace("usr:" + fixture.FACILITY_UUID, "usr:token")
                for line in lines
            ],
        ),
        step=0,
        facets=["metrics_lines"],
    ),
    "audit_line_names_another_operation": dict(
        scenario="put",
        rewrite=_rewrite(
            0,
            metrics_lines=lambda lines: [
                oracle._UUID4_RE.sub(STRAY_OP, line, count=1) for line in lines
            ],
        ),
        step=0,
        facets=["metrics_lines"],
    ),
    "failure_logged_at_debug_not_error": dict(
        scenario="put_refused",
        rewrite=_rewrite(
            0,
            console_lines=lambda lines: [
                line.replace("ERROR ", "DEBUG ", 1) for line in lines
            ],
        ),
        step=0,
        facets=["console_lines"],
    ),
    # (8) a stray row, in each of the three tables, for another project
    "stray_quota_row_on_another_project": dict(
        scenario="put",
        tamper={
            "request": _exec(
                _INSERT_QUOTA, u=STRAY_QUOTA, p=OTHER_PROJECT, t=STRAY_TYPE
            )
        },
        step=0,
        facets=["state_diff", "stamp_order"],
        only={"quotas.added"},
    ),
    "stray_operation_row_on_another_quota": dict(
        scenario="put",
        tamper={
            "request": _exec(
                "insert into fabric_operations (uuid, operation_type, resource_type,"
                " resource_uuid, status, request_json) values (:u, 'quotas_update',"
                " 'quotas', :r, 'succeeded', cast('{}' as jsonb))",
                u=STRAY_OP,
                r=STRAY_QUOTA,
            )
        },
        step=0,
        facets=["state_diff", "stamp_order"],
        only={"fabric_operations.added.<new-op-2>"},
    ),
    "stray_job_row_for_another_operation": dict(
        scenario="put",
        tamper={
            "request": _exec(
                "insert into job_queue (uuid, job_type, status, resource_key,"
                " payload_json) values (:u, 'quotas_operation', 'queued', :r,"
                " cast(:p as jsonb))",
                u=STRAY_JOB,
                r=STRAY_OP,
                p='{"operation_uuid": "%s"}' % STRAY_OP,
            )
        },
        step=0,
        facets=["state_diff", "stamp_order"],
        only={"job_queue"},
    ),
    "bystander_quota_row_changed": dict(
        scenario="put",
        tamper={
            "request": _exec(
                "update quotas set quota_used = quota_used + 0.5 where uuid = :u",
                u=BYSTANDER_QUOTA,
            )
        },
        step=0,
        facets=["state_diff"],
        only={"quotas.changed." + BYSTANDER_QUOTA},
    ),
    # (review S4) the row re-made under its uuid: every value the same, the
    # id (which quotas_get orders by) not
    "put_done_as_insert_copy_and_delete_old": dict(
        scenario="put",
        tamper={
            "request": _exec(
                "with old as (delete from quotas where uuid = :u returning *)"
                " insert into quotas (uuid, project_uuid, resource_type,"
                " resource_unit, quota_limit, quota_used, created_at, updated_at)"
                " select uuid, project_uuid, resource_type, resource_unit,"
                " quota_limit, quota_used, created_at, updated_at from old",
                u=TARGET_QUOTA,
            )
        },
        step=0,
        facets=["state_diff"],
        only={_T + "._id", _OP + "._txn"},
    ),
    # (9) float precision: the row, and the stored request
    "quota_used_rounded_in_the_row": dict(
        scenario="put_fraction",
        tamper={
            "request": _exec(
                "update quotas set quota_used = 0.3 where uuid = :u", u=TARGET_QUOTA
            )
        },
        step=0,
        facets=["state_diff"],
        paths=[("state_diff", _T + ".quota_used[1]")],
    ),
    "quota_used_rounded_in_request_json": dict(
        scenario="put_fraction",
        tamper={
            "request": _exec(
                "update fabric_operations set request_json ="
                " jsonb_set(request_json, '{quota_used}', '0.3')"
            )
        },
        step=0,
        facets=["state_diff"],
        paths=[("state_diff", _OP + ".request_json")],
    ),
    "request_json_holds_an_integer": dict(
        scenario="async_put",  # quota_used 7.0: 7 == 7.0 in Python
        tamper={"drained": _exec(_INT_PAYLOAD)},
        step=2,
        facets=["state_diff"],
        paths=[("state_diff", "fabric_operations.changed.<new-op-1>.request_json")],
    ),
    # (review S3) a JSON null where legacy leaves SQL NULL
    "error_json_is_a_json_null_not_sql_null": dict(
        scenario="put",
        tamper={
            "request": _exec(
                "update fabric_operations set error_json = cast('null' as jsonb)"
            )
        },
        step=0,
        facets=["state_diff"],
        only={_OP + ".error_json", _OP + "._txn"},
    ),
    # references the born-uuid mask must not hide
    "create_result_names_another_quota": dict(
        scenario="post_replay_delete",
        tamper={
            "post": _exec(
                "update fabric_operations set result_json = jsonb_set(result_json,"
                " '{response_body,results,0,uuid}', cast(:u as jsonb))",
                u='"%s"' % WRONG_UUID,
            )
        },
        step=0,
        facets=["state_diff"],
        paths=[("state_diff", _OP + ".result_json")],
    ),
    "job_resource_key_is_not_the_operation_uuid": dict(
        scenario="async_put",
        tamper={
            "accepted": _exec("update job_queue set resource_key = :u", u=WRONG_UUID)
        },
        step=0,
        facets=["state_diff"],
        paths=[("state_diff", _JOB + ".resource_key")],
    ),
    "location_names_another_operation": dict(
        scenario="async_put",
        rewrite=_rewrite(
            0,
            headers=lambda headers: dict(
                headers,
                location=oracle._UUID4_RE.sub(WRONG_UUID, headers["location"]),
            ),
        ),
        step=0,
        facets=["headers"],
    ),
    # (review N3) the 202 no longer exposes Location to a browser client
    "accepted_response_loses_access_control_expose_headers": dict(
        scenario="async_put",
        rewrite=_rewrite(0, headers=_without("access-control-expose-headers")),
        step=0,
        facets=["headers"],
    ),
    "created_body_stamp_is_not_the_row_stamp": dict(
        scenario="post_replay_delete",
        rewrite=_rewrite(0, body_bytes=_bump_microsecond),
        step=0,
        facets=["body"],
    ),
    # A4(b): lease fields cleared on a terminal state
    "lease_not_cleared_on_the_terminal_state": dict(
        scenario="put",
        tamper={
            "request": _exec(
                "update fabric_operations set lock_owner = 'api:porthost:4242',"
                " lock_expires_at = now() + interval '300 seconds'"
            )
        },
        step=0,
        facets=["state_diff"],
        paths=[
            ("state_diff", _OP + ".lock_owner"),
            ("state_diff", _OP + ".lock_expires_at"),
        ],
    ),
    # stamps the mask must not hide
    "updated_at_frozen_at_an_import_time_constant": dict(
        scenario="put",
        tamper={
            "request": _exec(
                "update quotas set updated_at = :at where uuid = :u",
                at=_STALE,
                u=TARGET_QUOTA,
            )
        },
        step=0,
        facets=["state_diff"],
        paths=[("state_diff", _T + ".updated_at[1]")],
    ),
    "updated_at_five_hours_off": dict(
        scenario="put",
        tamper={
            "request": _exec(
                "update quotas set updated_at = updated_at - interval '5 hours'"
                " where uuid = :u",
                u=TARGET_QUOTA,
            )
        },
        step=0,
        facets=["state_diff"],
        paths=[("state_diff", _T + ".updated_at[1]")],
    ),
    # (review N1) A4(e): "stamped by Python now()" -- not the database's
    "updated_at_from_the_database_clock": dict(
        scenario="put",
        tamper={
            "request": _exec(
                "update quotas set updated_at = now() where uuid = :u", u=TARGET_QUOTA
            )
        },
        step=0,
        facets=["state_diff", "stamp_order"],
        only={_T + ".updated_at[1]", _OP + "._txn"},
    ),
    "operation_updated_at_left_null_on_the_terminal_state": dict(
        scenario="put",
        tamper={"request": _exec("update fabric_operations set updated_at = null")},
        step=0,
        facets=["state_diff"],
        paths=[("state_diff", _OP + ".updated_at")],
    ),
    # idempotency
    "idempotency_key_not_recorded": dict(
        scenario="put_keyed",
        tamper={
            "request": _exec("update fabric_operations set idempotency_key = null")
        },
        step=0,
        facets=["state_diff"],
        paths=[("state_diff", _OP + ".idempotency_key")],
    ),
    # (review 2, M1) a lease anchored to another instant: 300 s long either
    # way, overwritten at rest by the terminal transition
    "lease_anchored_an_hour_back": dict(
        scenario="put",
        patch=_lease_anchored(timedelta(hours=-1)),
        step=0,
        # at rest: only that the terminal stamp is then the first stamp
        # updated_at held, the lease's not being one of the step
        facets=["state_diff", "journal", "stamp_order"],
        only={_OP + ".updated_at"},
        journal={
            "[1][0].changed.lock_expires_at[1]",
            "[1][0].changed.updated_at[1]",
            "[2][1].changed.lock_expires_at[0]",
            "[2][1].changed.updated_at[0]",
            "[2][1].changed.updated_at[1]",
        },
    ),
    "lease_anchored_a_year_ahead": dict(
        scenario="delete",
        patch=_lease_anchored(timedelta(days=365)),
        step=0,
        facets=["state_diff", "journal", "stamp_order"],
        only={_OP + ".updated_at"},
    ),
    "worker_lease_anchored_an_hour_back": dict(
        scenario="async_put",
        patch=_lease_anchored(timedelta(hours=-1)),
        step=2,
        facets=["state_diff", "journal", "stamp_order"],
        only={"fabric_operations.changed.<new-op-1>.updated_at[1]"},
    ),
    # (review 2, M2) a committed pending / running row with wrong content,
    # repaired by the terminal UPDATE: (a) nothing to lock on or replay by
    # while it runs; (b) another payload and no requester
    "admitted_without_its_resource_or_its_key": dict(
        scenario="put_keyed",
        patch=_wrong_until_terminal(resource_uuid=None, idempotency_key=None),
        step=0,
        facets=["journal"],
        journal={
            "[0][0].image.resource_uuid",
            "[0][0].image.idempotency_key",
            "[2][1].changed.resource_uuid",
            "[2][1].changed.idempotency_key",
        },
    ),
    "admitted_with_another_payload_and_no_requester": dict(
        scenario="put",
        patch=_wrong_until_terminal(
            request_json={"quota_used": 999.0}, requested_by_uuid=None
        ),
        step=0,
        facets=["journal"],
        journal={
            "[0][0].image.request_json",
            "[0][0].image.requested_by_uuid",
            "[2][1].changed.request_json",
            "[2][1].changed.requested_by_uuid",
        },
    ),
    # (review 2, S2) the token stamped five hours ahead
    "token_stamped_five_hours_ahead": dict(
        scenario="put_token",
        patch=_token_stamped_five_hours_ahead,
        step=0,
        facets=["journal", "stamp_order"],
        journal={"[0][0].changed.last_used_at[1]"},
    ),
    # (review 2) the worker's claim held for one second
    "job_claimed_for_one_second": dict(
        scenario="async_put",
        patch=_job_claimed_for_one_second,
        step=2,
        facets=["journal"],
        journal={
            "[0][0].changed.locked_until[1]",
            "[3][0].changed.locked_until[0]",
        },
    ),
    # (review 2, S1) a write made between two steps of a case: neither
    # step's own diff or journal holds it, the second step's gap does
    "write_after_the_response_between_two_steps": dict(
        scenario="async_put",
        tamper={"between": _write_between_the_steps},
        gap=True,
        step=1,
        facets=["gap"],
    ),
    # (review 2) a TRUNCATE fires no row trigger; the statement trigger
    # journals it
    "another_table_truncated": dict(
        scenario="put",
        tamper={"request": _exec("truncate table email_outbox")},
        step=0,
        facets=[],
        journal={"[3]"},
    ),
    # Q7, organic: a "replay" that executes again (legacy's own un-keyed
    # second PUT is the port): same status, same bytes
    "replay_executes_again": dict(
        scenario="put_replayed",
        other=lambda world: put_twice(
            world, {"quota_used": 7.5}, {"Idempotency-Key": "quotas-oracle-twice"}, None
        ),
        step=1,
        facets=["state_diff", "journal", "stamp_order", "metrics_lines"],
        paths=[("state_diff", "quotas"), ("state_diff", "fabric_operations")],
    ),
}


def _run_defect(world, monkeypatch, spec):
    scenario = SCENARIOS[spec["scenario"]]
    if "other" in spec:
        other = spec["other"]
        return other(world) if callable(other) else SCENARIOS[other](world)
    if "patch" in spec:
        with spec["patch"](monkeypatch):
            return scenario(world)
    if "rewrite" in spec:
        return spec["rewrite"](scenario(world))
    return scenario(world, tamper=spec["tamper"])


# The oracle's facets, in its order -- written out here, not read from the
# oracle: a facet the oracle stopped comparing must not drop out of what
# this module expects.
FACET_ORDER = (
    "status",
    "body",
    "headers",
    "state_diff",
    "journal",
    "gap",
    "stamp_order",
    "metrics_lines",
    "console_lines",
)


def _expected_facets(spec):
    facets = set(spec["facets"])
    assert facets <= set(FACET_ORDER), facets
    if "tamper" in spec and not spec.get("organic_step") and not spec.get("gap"):
        facets.add("journal")  # the tamper's own write, in the tampered step
    return [facet for facet in FACET_ORDER if facet in facets]


@pytest.mark.parametrize("name", list(DEFECTS))
def test_oracle_goes_red_for_a_port_defect(world, monkeypatch, name):
    spec = DEFECTS[name]
    assert sum(k in spec for k in ("tamper", "patch", "rewrite", "other")) == 1

    legacy = SCENARIOS[spec["scenario"]](world)
    assert legacy[0].status in (200, 202, 400), legacy[0].body_bytes
    defect = _run_defect(world, monkeypatch, spec)

    differences = _compare(legacy, defect)
    step = spec["step"]
    for n in range(step):
        if n in spec.get("skip_steps", ()):
            continue  # the defect was planted inside this step
        assert differences[n] == [], (n, differences[n])
    assert oracle.facet_names(differences[step]) == _expected_facets(spec), differences[
        step
    ]

    # a status + md5 oracle would have called the step consistent whenever
    # the wire facets are not among the named ones
    if not {"status", "body"} & set(spec["facets"]):
        assert legacy[step].status == defect[step].status
        assert oracle.masked_md5(legacy[step]) == oracle.masked_md5(defect[step])

    for facet, path in spec.get("paths", ()):
        found = _paths(legacy[step], defect[step], facet)
        assert any(p == path or p.startswith(path) for p in found), (path, found)
    if "only" in spec:
        assert _paths(legacy[step], defect[step], "state_diff") == spec["only"]
    if "journal" in spec:
        assert _paths(legacy[step], defect[step], "journal") == spec["journal"]
    if spec.get("gap"):
        # attributable: the step's own facets are untouched, and the gap
        # says what was written and where
        gap = oracle.masked_view(defect[step])["gap"]
        assert oracle.masked_view(legacy[step])["gap"] == {
            "state_diff": {},
            "journal": [],
        }
        assert gap["state_diff"] == {
            "quotas": {
                "changed": {
                    BYSTANDER_QUOTA: {
                        "quota_used": (10.0, 10.5),
                        TXN: (oracle.OLD_TXN, oracle.OLD_TXN),
                    }
                }
            }
        }
        assert _shape(defect[step], "gap") == [
            [("domain_events", "INSERT", None, None)],
            [("quotas", "UPDATE", BYSTANDER_QUOTA, None)],
        ]
        for later in range(step + 1, len(legacy)):
            assert "gap" not in oracle.facet_names(differences[later])


# --------------------------------------------------------------------------
# (d) the journal goes, and the module hands back the world it was given
# --------------------------------------------------------------------------


def test_observe_refuses_to_run_without_the_journal_unless_told_to(world):
    oracle.uninstall_journal(world.db, world.app)
    try:
        assert oracle.journal_leftovers(world.db, world.app) == []
        with pytest.raises(RuntimeError, match="install_journal"):
            oracle.observe(world.db, lambda: None, flask_app=world.app)
        obs = oracle.observe(
            world.db,
            lambda: _request(world, "facop", "PUT", TARGET_PATH, {"quota_used": 7.5}),
            flask_app=world.app,
            journal=False,
        )
        assert obs.status == 200 and obs.journal is None
        # no journal: every stamp reads as the app clock's
        op = oracle.masked_view(obs)["state_diff"]["fabric_operations"]["added"][OP1]
        assert op["created_at"] == _t("fabric_operations", OP1, "created_at")
    finally:
        tables = oracle.install_journal(world.db, world.app)
    leftovers = oracle.journal_leftovers(world.db, world.app)
    # a row trigger and a TRUNCATE trigger on every table
    assert len([x for x in leftovers if x.startswith("trigger ")]) == 2 * len(tables)
    assert "function " + oracle.JOURNAL_FUNCTION in leftovers
    assert "table " + oracle.JOURNAL_TABLE in leftovers


def test_journal_ddl_gives_up_on_a_held_lock_and_installs_over_leftovers(world):
    """Review 2, S6 and notes. Removing the journal needs ACCESS EXCLUSIVE
    on every table: a connection idle in a transaction that read one of
    them makes it wait -- for ``lock_timeout_ms``, then it fails naming
    that cause, and nothing is half-removed. And a killed run leaves the
    journal's table and function behind (``reset_schema`` drops only the
    model tables): ``install_journal`` starts from them without complaint.
    """
    from sqlalchemy import text

    whole = oracle.journal_leftovers(world.db, world.app)
    with world.app.app_context():
        idle = world.db.engine.connect()
    held = idle.begin()
    try:
        # the holder ends itself after three seconds: if the journal's DDL
        # ever waits without a timeout, this test fails instead of hanging
        idle.execute(text("set local idle_in_transaction_session_timeout = '3s'"))
        idle.execute(text("select 1 from quotas limit 1")).all()
        for call in (oracle.uninstall_journal, oracle.install_journal):
            with pytest.raises(RuntimeError, match="idle in a transaction"):
                call(world.db, world.app, lock_timeout_ms=200)
            assert oracle.journal_leftovers(world.db, world.app) == whole
    finally:
        try:
            held.rollback()
            idle.close()
        except Exception:  # the holder was ended by its own timeout
            idle.invalidate()

    oracle.uninstall_journal(world.db, world.app)
    assert oracle.journal_leftovers(world.db, world.app) == []
    for statement in oracle._JOURNAL_DDL:  # what a killed run leaves
        _sql(world, statement)
    assert oracle.journal_leftovers(world.db, world.app) == [
        "function " + oracle.JOURNAL_FUNCTION,
        "table " + oracle.JOURNAL_TABLE,
    ]
    tables = oracle.install_journal(world.db, world.app)
    assert oracle.journal_leftovers(world.db, world.app) == whole
    assert len(whole) == 2 * len(tables) + 2
    # and it journals: one more case, observed whole
    (obs,) = put(world, {"quota_used": 7.5})
    assert _shape(obs) == [ADMIT, LEASE, [_quota("UPDATE", TARGET_QUOTA), SUCCEED]]


def test_module_hands_back_the_seeded_world(world):
    now = oracle.snapshot_quotas_state(world.db, world.app)
    raw = oracle.diff_state(world.seeded, now)
    # restore_quotas_world() re-inserts the seeded quota rows: only their id
    # and transaction may differ, and no operation or job survives a case
    assert set(raw) <= {"quotas"}, raw
    assert set(raw.get("quotas", {})) <= {"changed"}, raw
    assert oracle.without_columns(raw) == {}, raw
    assert now["fabric_operations"] == {} and now["job_queue"] == {}
