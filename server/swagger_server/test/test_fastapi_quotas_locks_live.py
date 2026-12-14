"""17f-4: the quotas identity x op matrix as evidence, and the A4(d) lock and
lease pins, observed on both stacks.

Builds on the 17f-3 proof (``test_fastapi_quotas_port_live``): its world
(the module-scoped ``ab`` fixture is imported, so this module seeds and
tears down its own copy), its 26 identities, its request helper, the state
oracle and its ratified ``AUTH_CONSOLE_DEVIATIONS`` rewrite (imported, not
copied: ``q3._compare``). What 17f-3 does not prove and this module does
(parity-cases §14.5):

* **The identity x op matrix** (plan §3 17f-4). 17f-3 runs all 26 identities
  over the two READ ops, each with ``last_used_at`` reset before each leg,
  and a hand-picked subset of identities over the three writes. Here every
  identity meets all five ops, TWICE in a row on each stack without a reset:
  the first use and the throttle-suppressed second use
  (``SERVICE_TOKENS_LAST_USED_THROTTLE_SECONDS``, plan §2). Each step goes
  through the full oracle comparison (status, bytes, state, journal,
  metrics and console lines after the AUTH rewrite), and per cell the
  status, the transaction that stamped ``last_used_at`` (if any) and the
  AUTHN class are recorded and pinned. ``test_zz_matrix_table`` prints the
  table (``QUOTAS_MATRIX_OUT=<path>`` also writes it as Markdown).
* **Locks** (A4(d)). The oracle cannot see an advisory lock. Here a probe
  trigger on ``fabric_operations`` and ``job_queue`` records, at every row
  write, the advisory locks the writing backend holds and its txid; a
  second connection holds the admission key while a request runs; and an
  executor hook runs a second connection (and a second request) between a
  sync write's lease commit and its terminal commit. Pins (a)-(g) below.

    DSN="$(cat .pgdsn)p17f3_ab"
    for i in 0 2; do
      CORE_API_JSON_RESPONSE_INDENT=$i FASTAPI_PILOT_TEST_DSN="$DSN" \\
        uv run --group dev --group pilot pytest -q \\
        server/swagger_server/test/test_fastapi_quotas_locks_live.py -rs
    done

Like the 17f-3 module it DROPS AND RECREATES every table at that DSN.
"""

import json
import os
import re
import socket
import threading
import time
from concurrent.futures import Future
from contextlib import contextmanager
from datetime import timedelta

import pytest

_DSN = os.getenv("FASTAPI_PILOT_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live quotas lock test requires FASTAPI_PILOT_TEST_DSN (a reachable Postgres)",
)

fastapi = pytest.importorskip("fastapi")

from swagger_server.test import _pilot_fixture as fixture  # noqa: E402
from swagger_server.test import _quotas_oracle as oracle  # noqa: E402
from swagger_server.test import test_fastapi_quotas_port_live as q3  # noqa: E402
from swagger_server.test.test_fastapi_quotas_port_live import ab  # noqa: E402,F401

R, U, L, T = q3.R, q3.U, q3.L, q3.T
Q_PUT, Q_DEL = q3.Q_PUT, q3.Q_DEL_NORMAL
PUT_BODY = {"quota_used": 8.0}
JOB_TYPE = "quotas_operation"


@pytest.fixture(scope="module", autouse=True)
def _own_auth_deviation_counters():
    """This module's steps go through q3._compare, which credits
    q3.AUTH_DEVIATION_STEPS. Restore it on exit so q3's own
    test_zz_auth_console_deviations_are_all_used counts only q3's steps
    when both modules run in one session (in either order)."""
    saved = dict(q3.AUTH_DEVIATION_STEPS)
    yield
    q3.AUTH_DEVIATION_STEPS.clear()
    q3.AUTH_DEVIATION_STEPS.update(saved)


@pytest.fixture(autouse=True)
def _restored(ab):
    yield
    fixture.restore_quotas_world(ab.db, ab.app)


# =============================================================================
# 1. identity x op matrix
# =============================================================================

MATRIX_OPS = [
    ("quotas_get", "GET", L + "?limit=5", None),
    ("quotas_uuid_get", "GET", U + q3.Q_S1_CORE, None),
    ("quotas_post", "POST", L, q3.POST_OK),
    ("quotas_uuid_put", "PUT", T, PUT_BODY),
    ("quotas_uuid_delete", "DELETE", U + Q_DEL, None),
]
OP_IDS = [op for op, _m, _p, _b in MATRIX_OPS]
MANAGED_VALID = (
    "managed_readonly",
    "managed_services",
    "managed_services_scoped_get",
    "managed_storage_operator",
)
MATRIX = {}  # (who, op) -> {"legacy": cell, "port": cell}


def spawn(fn, *args):
    """``fn(*args)`` on a DAEMON thread, as a Future: a worker deadlocked on
    a lock a broken stack leaked can neither hang a test past its bounded
    ``result(timeout=...)`` nor block interpreter exit (a ThreadPoolExecutor
    worker would do both)."""
    fut = Future()

    def run():
        try:
            fut.set_result(fn(*args))
        except BaseException as exc:
            fut.set_exception(exc)

    threading.Thread(target=run, daemon=True).start()
    return fut


def _bounded(fn, *args, seconds=60):
    """Run one leg (or pair of legs) on a daemon thread, failing after
    ``seconds`` instead of hanging."""
    return spawn(fn, *args).result(timeout=seconds)


def _expected_status(who, op):
    """parity-cases §1, first use."""
    if who in q3._ADMITTED:
        return 200
    if who in q3._AUTHN_401:
        return 401
    if who == "managed_services_scoped_get":
        return 200 if op == "quotas_get" else 401
    assert who in q3._DENIED, who
    return 401 if op == "quotas_get" else 403  # Q8


def _expected_second_status(who, op):
    first = _expected_status(who, op)
    if first != 200:
        return first
    # the first POST made the (P2, core, hours) row; the first DELETE removed
    # the fodder row
    return {"quotas_post": 409, "quotas_uuid_delete": 404}.get(op, 200)


def _stamp(obs):
    """Where ``last_used_at`` was written: ``T<i>/<n>`` (1-based txn of the
    step's n), or ``-``. Asserts the write changes only that column."""
    journal = obs.journal or []
    hits = []
    for i, txn in enumerate(journal):
        for write in txn:
            if write["table"] == "service_tokens":
                assert write["op"] == "UPDATE", write
                assert oracle.changed_columns(write) == ["last_used_at"], write
                hits.append(i)
    assert len(hits) <= 1, ("more than one stamp in one request", hits)
    return "T%d/%d" % (hits[0] + 1, len(journal)) if hits else "-"


_AUTHN = re.compile(r"^INFO AUTHN (static|managed)-token (accepted|rejected): (.*)$")


def _authn(lines):
    """The step's AUTHN lines (metrics), raw, and their class summary."""
    raw = [line for line in lines if " AUTHN " in line or line.startswith("INFO AUTHN")]
    classes = []
    for line in raw:
        m = _AUTHN.match(line)
        assert m, ("unparsed AUTHN line", line)
        fields = dict(f.split("=", 1) for f in m.group(3).split() if "=" in f)
        if m.group(2) == "accepted":
            classes.append("%s:%s" % (m.group(1), fields["class"]))
        else:
            classes.append("%s-rej:%s" % (m.group(1), fields["reason"]))
    return raw, "+".join(classes) or "-"


def _cell(obs):
    raw, cls = _authn(obs.metrics_lines)
    return {"status": obs.status, "stamp": _stamp(obs), "authn": cls, "authn_raw": raw}


@pytest.mark.parametrize("who", [w for w, _s, _t in q3.IDENTITIES])
def test_quotas_identity_matrix(ab, who):
    """One identity x the five ops, two uses in a row per stack (no reset in
    between): every oracle facet equal per step after the ratified AUTH
    rewrite; the AUTHN lines byte-equal; the stamp rule pinned:

    * a valid managed token stamps ``last_used_at`` on its FIRST use only,
      in its own transaction, the request's first (``T1/n``) -- also when
      the op is then refused by authorization (readonly/storage_operator
      403s) -- but NOT when the scoped token is refused at authentication
      (op-not-allowed 401: the scope check precedes the stamp on both);
    * the second use inside the throttle window stamps nothing;
    * nothing else ever stamps (static tokens, CM JWTs, cookies, refusals
      at authentication).
    """
    failures = []
    for op, method, path, body in MATRIX_OPS:
        kwargs = {} if body is None else {"body": body}
        steps = [R(who, method, path, **kwargs), R(who, method, path, **kwargs)]
        legacy, port = _bounded(q3._run_ab, ab, steps)
        cells = {"legacy": [], "port": []}
        for n, ((l_obs, _lo), (p_obs, _po)) in enumerate(zip(legacy, port)):
            differences = q3._compare(l_obs, p_obs)
            if differences:
                failures.append(q3._diff_report("%s/%s" % (who, op), n, l_obs, p_obs, differences))
            lc, pc = _cell(l_obs), _cell(p_obs)
            # AUTHN lines raw and byte-equal (after the ratified rewrite,
            # which touches console INFO prefixes only)
            la, pa, _used = q3._auth_normalised(lc["authn_raw"], pc["authn_raw"])
            if la != pa:
                failures.append({"case": "%s/%s" % (who, op), "step": n, "authn": (la, pa)})
            cells["legacy"].append(lc)
            cells["port"].append(pc)
        MATRIX[(who, op)] = cells
        strip = lambda cs: [{k: v for k, v in c.items() if k != "authn_raw"} for c in cs]  # noqa: E731
        if strip(cells["legacy"]) != strip(cells["port"]):
            failures.append({"case": "%s/%s" % (who, op), "cells": cells})
        first, second = cells["legacy"]
        want = (_expected_status(who, op), _expected_second_status(who, op))
        if (first["status"], second["status"]) != want:
            failures.append({"case": "%s/%s" % (who, op), "status": (first["status"], second["status"]), "want": want})
        stamps = who in MANAGED_VALID and not (who == "managed_services_scoped_get" and op != "quotas_get")
        if stamps:
            if not (first["stamp"].startswith("T1/") and second["stamp"] == "-"):
                failures.append({"case": "%s/%s" % (who, op), "stamp": (first["stamp"], second["stamp"])})
        elif first["stamp"] != "-" or second["stamp"] != "-":
            failures.append({"case": "%s/%s" % (who, op), "unexpected stamp": (first["stamp"], second["stamp"])})
    assert not failures, "identity matrix divergence (indent %d): %s" % (
        ab.indent,
        json.dumps(failures, indent=1, default=str),
    )


@pytest.mark.parametrize("is_port", [False, True], ids=["legacy", "port"])
@pytest.mark.parametrize("age, stamps", [(3700, True), (3500, False)], ids=["past_window", "inside_window"])
def test_last_used_throttle_window(ab, is_port, age, stamps):
    """The throttle is the window, not "first use": a managed token last used
    longer ago than SERVICE_TOKENS_LAST_USED_THROTTLE_SECONDS (3600, the
    env.template value) is stamped again; one used inside it is not. Same on
    both stacks, for a sync PUT."""
    assert os.environ["SERVICE_TOKENS_LAST_USED_THROTTLE_SECONDS"] == "3600"
    q3._sql(
        ab,
        "update service_tokens set last_used_at = now() - make_interval(secs => :a)"
        " where token_id = :t",
        a=age,
        t=fixture.SERVICES_TOKEN.split("_")[1],
    )
    ((obs, _out),) = _bounded(q3._observe, ab, is_port, [R("managed_services", "PUT", T, body=PUT_BODY)])
    assert obs.status == 200, obs.body_bytes[:300]
    assert _stamp(obs) == ("T1/4" if stamps else "-")


# =============================================================================
# 2. locks and lease (A4(d))
# =============================================================================

PROBE_TABLE = "_lockpin_probe"
PROBE_FN = "_lockpin_probe_fn"
PROBE_TRG = "_lockpin_probe_trg"


def admission_key(uuid):
    from fabric_api.services.operations import active_operation_advisory_key as port_key
    from swagger_server.response_code.operations_utils import (
        active_operation_advisory_key as legacy_key,
    )

    assert port_key("quotas", uuid) == legacy_key("quotas", uuid)
    return port_key("quotas", uuid)


def singleton_key(resource_key):
    from swagger_server.database.job_queue_ops import singleton_advisory_key

    return singleton_advisory_key(JOB_TYPE, resource_key)


def split(key):
    """pg_locks' (classid, objid) for a one-bigint advisory key."""
    u = key & 0xFFFFFFFFFFFFFFFF
    return "%d:%d" % (u >> 32, u & 0xFFFFFFFF)


@pytest.fixture(scope="module")
def pg(ab):
    """A plain engine for holder / observer connections, and the probe
    triggers, table and function -- all three dropped by this fixture's
    teardown (before the world's reset)."""
    from sqlalchemy import text

    from sqlalchemy import create_engine

    with ab.app.app_context():
        url = ab.db.engine.url
    # its own pool, every lock wait bounded: a holder or observer meeting a
    # lock a broken stack leaked fails instead of hanging the run
    engine = create_engine(url, connect_args={"options": "-c lock_timeout=%d" % (HANG_SECONDS * 500)})
    with engine.begin() as conn:
        conn.execute(text("drop table if exists %s" % PROBE_TABLE))
        conn.execute(
            text(
                "create table %s (id bigserial primary key, tbl text, op text,"
                " status text, txid bigint, locks text[])" % PROBE_TABLE
            )
        )
        conn.execute(
            text(
                """
                create or replace function %s() returns trigger language plpgsql as $f$
                begin
                  insert into %s (tbl, op, status, txid, locks)
                  values (TG_TABLE_NAME, TG_OP, NEW.status::text, txid_current(),
                          coalesce((select array_agg(classid::text || ':' || objid::text
                                                     order by classid, objid)
                                      from pg_locks
                                     where locktype = 'advisory' and granted
                                       and pid = pg_backend_pid()), '{}'));
                  return NEW;
                end $f$
                """
                % (PROBE_FN, PROBE_TABLE)
            )
        )
        for table in ("fabric_operations", "job_queue"):
            conn.execute(
                text(
                    "create trigger %s after insert or update on %s for each row"
                    " execute function %s()" % (PROBE_TRG, table, PROBE_FN)
                )
            )
    yield engine
    with engine.begin() as conn:
        for table in ("fabric_operations", "job_queue"):
            conn.execute(text("drop trigger if exists %s on %s" % (PROBE_TRG, table)))
        conn.execute(text("drop table if exists %s" % PROBE_TABLE))
        conn.execute(text("drop function if exists %s()" % PROBE_FN))
    engine.dispose()


def _q(pg, sql, **params):
    from sqlalchemy import text

    with pg.connect() as conn:
        return conn.execute(text(sql), params).all()


@pytest.fixture
def probe(pg):
    from sqlalchemy import text

    with pg.begin() as conn:
        conn.execute(text("truncate %s" % PROBE_TABLE))

    def read():
        rows = _q(pg, "select tbl, op, status, txid, locks from %s order by id" % PROBE_TABLE)
        txids = []
        out = []
        for tbl, op, status, txid, locks in rows:
            if txid not in txids:
                txids.append(txid)
            out.append((tbl, op, status, "t%d" % (txids.index(txid) + 1), tuple(locks)))
        return out

    return read


@contextmanager
def holding(pg, *keys):
    """Hold advisory xact locks on ``keys`` from another connection, in an
    open transaction, until the block exits (then commit: release)."""
    from sqlalchemy import text

    conn = pg.connect()
    trans = conn.begin()
    try:
        for k in keys:
            conn.execute(text("select pg_advisory_xact_lock(:k)"), {"k": k})
        yield conn
    finally:
        trans.commit()
        conn.close()


def waiters(pg, key):
    """Backends waiting (not granted) on the advisory key, with their
    pg_stat_activity wait event."""
    cls, obj = split(key).split(":")
    return _q(
        pg,
        "select l.pid, a.wait_event_type, a.wait_event, a.state from pg_locks l"
        " join pg_stat_activity a on a.pid = l.pid where l.locktype = 'advisory'"
        " and l.classid::bigint = :c and l.objid::bigint = :o and l.objsubid = 1"
        " and not l.granted",
        c=int(cls),
        o=int(obj),
    )


def _until(fn, timeout=10.0, every=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        got = fn()
        if got:
            return got
        time.sleep(every)
    return fn()


def req(ab, is_port, method, path, body=None, headers=None, token=None):
    """One request with a bearer (the static services token by default), safe
    from any thread: the port through the TestClient's portal, legacy
    through a fresh Flask test client."""
    hdrs = dict(q3.REAL_IP)
    hdrs.update(headers or {})
    hdrs["Authorization"] = "Bearer " + (token or q3.ENV_SERVICES)
    data = None if body is None else json.dumps(body).encode("utf-8")
    if is_port:
        if data is not None:
            hdrs["Content-Type"] = "application/json"
        resp = ab.pilot.request(method, path, headers=hdrs, content=data)
        return resp.status_code, resp.content, dict(resp.headers.items())
    kwargs = {"headers": hdrs}
    if data is not None:
        kwargs["data"] = data
        kwargs["content_type"] = "application/json"
    resp = ab.app.test_client().open(path, method=method, **kwargs)
    return resp.status_code, resp.get_data(), dict(resp.headers.items())


HANG_SECONDS = 60


def held(pg, *keys):
    """Granted advisory locks on ``keys``, by any backend."""
    pairs = [tuple(int(x) for x in split(k).split(":")) for k in keys]
    rows = _q(
        pg,
        "select classid::bigint, objid::bigint, pid from pg_locks"
        " where locktype = 'advisory' and granted and objsubid = 1",
    )
    return [r for r in rows if (r[0], r[1]) in pairs]


def writes_fabric_operations(pg, pid):
    """Does backend ``pid`` hold a row-writing lock on fabric_operations
    (an uncommitted INSERT/UPDATE is invisible to every reader, its lock
    is not)?"""
    return _q(
        pg,
        "select mode from pg_locks where pid = :p and locktype = 'relation'"
        " and relation = 'fabric_operations'::regclass and mode = 'RowExclusiveLock'",
        p=pid,
    )


STACKS = pytest.mark.parametrize("is_port", [False, True], ids=["legacy", "port"])
OBSERVED = {}  # pin -> {stack: facts}, for the report


def _record(pin, is_port, facts):
    OBSERVED.setdefault(pin, {})["port" if is_port else "legacy"] = facts


def _ops_rows(pg, uuid=None):
    sql = (
        "select uuid, status::text, lock_owner, lock_expires_at, updated_at, now()"
        " from fabric_operations where resource_type = 'quotas'"
    )
    if uuid is not None:
        return _q(pg, sql + " and resource_uuid = :u order by id", u=uuid)
    return _q(pg, sql + " order by id")


# --- (a) PUT / DELETE block on the admission key until it is released -------

BLOCK_CASES = [
    ("put_sync", "PUT", T, PUT_BODY, None, Q_PUT, 200),
    ("put_async", "PUT", T, PUT_BODY, q3.ASYNC, Q_PUT, 202),
    ("delete_sync", "DELETE", U + Q_DEL, None, None, Q_DEL, 200),
]


@STACKS
@pytest.mark.parametrize(
    "case, method, path, body, headers, uuid, want", BLOCK_CASES, ids=[c[0] for c in BLOCK_CASES]
)
def test_a_admission_lock_blocks_until_released(ab, pg, is_port, case, method, path, body, headers, uuid, want):
    """(a) A PUT or DELETE takes the admission key BLOCKING: with the key
    held by another connection the request waits on it (pg_locks: not
    granted, pg_stat_activity: Lock/advisory) -- no 423, no error, nothing
    admitted -- and proceeds to its normal answer the moment it is
    released."""
    key = admission_key(uuid)
    with holding(pg, key):
        fut = spawn(req, ab, is_port, method, path, body, headers)
        waiting = _until(lambda: waiters(pg, key))
        assert waiting, "the request never waited on the admission key"
        assert not fut.done(), fut.result()
        ((pid, wait_type, wait_event, state),) = waiting
        assert (wait_type, wait_event, state) == ("Lock", "advisory", "active")
        time.sleep(0.5)
        assert not fut.done(), ("stopped waiting while the key is held", fut.result())
        assert writes_fabric_operations(pg, pid) == [], "wrote fabric_operations before the lock"
    status, resp_body, _h = fut.result(timeout=HANG_SECONDS)
    assert status == want, resp_body[:400]
    (row,) = _ops_rows(pg, uuid)
    _record("a:" + case, is_port, {"waited": (wait_type, wait_event), "then": status, "op": row[1]})


# --- (b) POST takes no admission lock ---------------------------------------


@STACKS
@pytest.mark.parametrize("headers, want", [(None, 200), (q3.ASYNC, 202)], ids=["sync", "async"])
def test_b_post_takes_no_admission_lock(ab, pg, probe, is_port, headers, want):
    """(b) POST is never serialized on an admission key: with every key a POST
    could plausibly derive held (no resource uuid -- ``None`` formatted --
    the empty string, its project) it answers at once. The probe shows the
    POST holds no advisory lock at its admission INSERT (async: only the
    singleton lock at the job INSERT)."""
    keys = [admission_key(None), admission_key(""), admission_key(q3.P2)]
    with holding(pg, *keys):
        fut = spawn(req, ab, is_port, "POST", L, q3.POST_OK, headers)
        status, resp_body, _h = fut.result(timeout=10)
        for k in keys:
            assert waiters(pg, k) == []
    assert status == want, resp_body[:400]
    rows = probe()
    assert rows[0][:2] == ("fabric_operations", "INSERT") and rows[0][4] == (), rows
    _record("b:post_" + ("async" if headers else "sync"), is_port, rows)


# --- (d') the enqueue singleton lock is BLOCKING too ------------------------


def _hold_singleton_when_derived(monkeypatch, pg, is_port, box):
    """The singleton key is derived from the operation uuid, born inside the
    request. Wrap the stack's key derivation: the first time it is computed
    for a quotas job, another connection takes that key (it is free, so at
    once) in an open transaction, before the request's enqueue asks for it."""
    from sqlalchemy import text

    if is_port:
        from fabric_api.services import operations as module
    else:
        from swagger_server.database import job_queue_ops as module
    original = module.singleton_advisory_key

    def derive(job_type, resource_key):
        key = original(job_type, resource_key)
        if job_type == JOB_TYPE and "key" not in box:  # arm once
            conn = pg.connect()
            box["trans"] = conn.begin()
            box["conn"] = conn
            conn.execute(text("select pg_advisory_xact_lock(:k)"), {"k": key})
            box["key"] = key
        return key

    monkeypatch.setattr(module, "singleton_advisory_key", derive)


def _release(box):
    conn = box.pop("conn", None)
    if conn is not None:
        box.pop("trans").commit()
        conn.close()


@STACKS
@pytest.mark.parametrize(
    "method, path, body", [("POST", L, q3.POST_OK), ("PUT", T, PUT_BODY)], ids=["post_async", "put_async"]
)
def test_d_enqueue_singleton_lock_blocks_until_released(ab, pg, monkeypatch, is_port, method, path, body):
    """(d') enqueue_job's singleton lock is a BLOCKING xact lock on
    singleton_advisory_key(job_type, operation uuid): with that key held by
    another connection the async request waits on it (Lock/advisory) and
    has written nothing it could have committed, then answers 202 when it
    is released, and no lock outlives it."""
    box = {}
    _hold_singleton_when_derived(monkeypatch, pg, is_port, box)
    try:
        fut = spawn(req, ab, is_port, method, path, body, q3.ASYNC)
        assert _until(lambda: "key" in box or fut.done()) and "key" in box, (
            "the singleton key was never derived",
            fut.result() if fut.done() else None,
        )
        waiting = _until(lambda: waiters(pg, box["key"]) or fut.done())
        assert not fut.done(), ("did not wait on the singleton key", fut.result())
        ((_pid, wait_type, wait_event, state),) = waiters(pg, box["key"])
        assert waiting and (wait_type, wait_event, state) == ("Lock", "advisory", "active")
        time.sleep(0.5)
        assert not fut.done(), ("stopped waiting while the key is held", fut.result())
        _release(box)
        status, resp_body, _h = fut.result(timeout=HANG_SECONDS)
    finally:
        _release(box)
    assert status == 202, resp_body[:400]
    ((op_uuid, op_status, *_r),) = _ops_rows(pg)
    assert op_status == "pending" and singleton_key(op_uuid) == box["key"]
    keys = [box["key"]] + ([admission_key(Q_PUT)] if method == "PUT" else [])
    assert held(pg, *keys) == []
    _record("d_singleton:" + method.lower(), is_port, {"waited": (wait_type, wait_event), "then": status})


# --- (c)/(d) what is held at each row write: the probe -----------------------

PROBE_CASES = [
    ("put_sync", "PUT", T, PUT_BODY, None, Q_PUT),
    ("put_async", "PUT", T, PUT_BODY, q3.ASYNC, Q_PUT),
    ("delete_sync", "DELETE", U + Q_DEL, None, None, Q_DEL),
    ("delete_async", "DELETE", U + Q_DEL, None, q3.ASYNC, Q_DEL),
    ("post_sync", "POST", L, q3.POST_OK, None, None),
    ("post_async", "POST", L, q3.POST_OK, q3.ASYNC, None),
]
PROBE_SEEN = {}


def _expected_probe(case, op_uuid, uuid):
    held = (split(admission_key(uuid)),) if uuid is not None else ()
    if case.endswith("_sync"):
        return [
            ("fabric_operations", "INSERT", "pending", "t1", held),
            ("fabric_operations", "UPDATE", "running", "t2", ()),
            ("fabric_operations", "UPDATE", "succeeded", "t3", ()),
        ]
    both = tuple(sorted(held + (split(singleton_key(op_uuid)),), key=lambda s: tuple(map(int, s.split(":")))))
    return [
        ("fabric_operations", "INSERT", "pending", "t1", held),
        ("job_queue", "INSERT", "queued", "t1", both),
    ]


@STACKS
@pytest.mark.parametrize(
    "case, method, path, body, headers, uuid", PROBE_CASES, ids=[c[0] for c in PROBE_CASES]
)
def test_cd_locks_held_at_each_row_write(ab, pg, probe, is_port, case, method, path, body, headers, uuid):
    """(c) sync: the admission key is held at the pending INSERT and by
    NOTHING at the lease UPDATE or the terminal UPDATE (released at the
    admission commit; three transactions). (d) async: the admission key is
    held at the pending INSERT and still at the job INSERT, where the
    enqueue singleton key is held too, all in ONE transaction (the lock
    lives until the single enqueue commit; the singleton lock is taken under
    it). POST: no admission key anywhere. Legacy and port must produce the
    identical sequence."""
    status, resp_body, _h = req(ab, is_port, method, path, body, headers)
    assert status == (202 if headers else 200), resp_body[:400]
    ((op_uuid, *_rest),) = _ops_rows(pg)
    rows = probe()
    assert rows == _expected_probe(case, op_uuid, uuid), rows
    # nothing outlives the request: a session-level admission or singleton
    # lock would still be granted to a pooled connection here
    keys = [singleton_key(op_uuid)] + ([admission_key(uuid)] if uuid is not None else [])
    assert held(pg, *keys) == [], "an advisory lock outlived the request"
    PROBE_SEEN.setdefault(case, {})["port" if is_port else "legacy"] = [r[:4] + (len(r[4]),) for r in rows]
    if len(PROBE_SEEN[case]) == 2:
        assert PROBE_SEEN[case]["legacy"] == PROBE_SEEN[case]["port"], PROBE_SEEN[case]
    _record("cd:" + case, is_port, [r[:4] + (len(r[4]),) for r in rows])


# --- (c), (e), (f): inside a running sync PUT ------------------------------


def _hook_executor(monkeypatch, is_port, inside):
    """Run ``inside()`` (blocking, may make requests) between the sync PUT's
    lease commit and its terminal commit, on the given stack."""
    if is_port:
        import anyio

        from fabric_api.services import quotas as port_service

        original = port_service._EXECUTORS[port_service.OPERATION_TYPE_UPDATE]

        async def hooked(session, resource_uuid, payload):
            with anyio.fail_after(HANG_SECONDS):
                await anyio.to_thread.run_sync(inside, abandon_on_cancel=True)
            return await original(session, resource_uuid, payload)

        monkeypatch.setitem(port_service._EXECUTORS, port_service.OPERATION_TYPE_UPDATE, hooked)
    else:
        from swagger_server.response_code import quotas_operations as legacy_ops

        original = legacy_ops._EXECUTORS[legacy_ops.OPERATION_TYPE_UPDATE]

        def hooked(resource_uuid, payload):
            box = {}

            def run():
                try:
                    box["ok"] = inside()
                except BaseException as exc:  # surfaced below
                    box["exc"] = exc

            worker = threading.Thread(target=run, daemon=True)
            worker.start()
            worker.join(HANG_SECONDS)
            if worker.is_alive():
                raise TimeoutError("executor hook did not return in %ds" % HANG_SECONDS)
            if "exc" in box:
                raise box["exc"]
            return original(resource_uuid, payload)

        monkeypatch.setitem(legacy_ops._EXECUTORS, legacy_ops.OPERATION_TYPE_UPDATE, hooked)


IN_FLIGHT = {}


@STACKS
def test_cef_inside_a_running_sync_put(ab, pg, is_port, monkeypatch):
    """Between a sync PUT's lease commit and its terminal commit:

    (c) another connection takes the admission key at once
        (``pg_try_advisory_xact_lock`` true; nobody holds it);
    (f) the operation is ``running`` with owner ``api:<host>:<pid>`` and
        ``lock_expires_at - updated_at`` = DEFAULT_OPERATION_LEASE_SECONDS
        exactly, ``lock_expires_at - now()`` within a few seconds of it;
    (e) a second PUT on the same uuid answers 423 at once, naming the
        running operation, and admits nothing -- the broker's 20 r/s case.

    The 423 bytes (the blocking op's uuid masked), the lease and the owner
    are compared across stacks."""
    from sqlalchemy import text

    from fabric_api.services.operations import DEFAULT_OPERATION_LEASE_SECONDS as PORT_LEASE
    from swagger_server.response_code.operations_utils import (
        DEFAULT_OPERATION_LEASE_SECONDS as LEGACY_LEASE,
    )

    assert PORT_LEASE == LEGACY_LEASE == 300
    key = admission_key(Q_PUT)
    seen = {}

    def inside():
        with pg.connect() as conn:
            with conn.begin():
                seen["try_lock"] = conn.execute(
                    text("select pg_try_advisory_xact_lock(:k)"), {"k": key}
                ).scalar()
        seen["holders"] = _q(
            pg,
            "select pid from pg_locks where locktype = 'advisory' and granted"
            " and classid::bigint = :c and objid::bigint = :o",
            c=int(split(key).split(":")[0]),
            o=int(split(key).split(":")[1]),
        )
        seen["ops"] = _ops_rows(pg, Q_PUT)
        if not seen["try_lock"]:
            # the key is still held: a second PUT would block on it for
            # ever (no lock_timeout on this path), so fail (c) instead
            return False
        t0 = time.monotonic()
        seen["second"] = spawn(req, ab, is_port, "PUT", T, {"quota_used": 9.0}).result(
            timeout=HANG_SECONDS / 2
        )
        seen["second_secs"] = time.monotonic() - t0
        seen["ops_after_second"] = _ops_rows(pg, Q_PUT)
        return True

    _hook_executor(monkeypatch, is_port, inside)
    status, body, _h = spawn(req, ab, is_port, "PUT", T, PUT_BODY).result(timeout=HANG_SECONDS)
    assert status == 200, body[:400]

    # (c)
    assert seen["try_lock"] is True, "the admission key was still held during execution"
    assert seen["holders"] == []
    # (f)
    ((op_uuid, op_status, owner, expires, updated, now),) = seen["ops"]
    assert op_status == "running"
    assert owner == "api:{0}:{1}".format(socket.gethostname(), os.getpid())
    assert expires - updated == timedelta(seconds=300), expires - updated
    remaining = (expires - now).total_seconds()
    # the lease is stamped on the APP clock, now() is the DB's: a few
    # seconds either way is clock skew, not a lease difference
    assert 290 < remaining < 310, remaining
    # (e)
    s_status, s_body, s_headers = seen["second"]
    assert s_status == 423, s_body[:400]
    assert seen["second_secs"] < 5, seen["second_secs"]
    assert [r[0] for r in seen["ops_after_second"]] == [op_uuid], "the 423 admitted a row"
    masked = s_body.replace(op_uuid.encode(), b"<running-op>")
    assert b"<running-op>" in masked and b"status = 'running'" in masked, masked
    assert {k.lower(): v for k, v in s_headers.items()}["content-type"] == "application/json"
    # after: the first PUT completed, the second never ran
    ((_u, final_status, final_owner, final_expires, _upd, _n),) = _ops_rows(pg, Q_PUT)
    assert (final_status, final_owner, final_expires) == ("succeeded", None, None)
    assert q3._put_target_row(ab)[1] == PUT_BODY["quota_used"]

    facts = {
        "try_lock": seen["try_lock"],
        "owner_is_api_host_pid": True,
        "lease": str(expires - updated),
        "423_bytes": masked,
        "423_content_type": {k.lower(): v for k, v in s_headers.items()}.get("content-type"),
    }
    IN_FLIGHT["port" if is_port else "legacy"] = facts
    _record("cef", is_port, {k: (v.decode() if isinstance(v, bytes) else v) for k, v in facts.items()})
    if len(IN_FLIGHT) == 2:
        assert IN_FLIGHT["legacy"] == IN_FLIGHT["port"], IN_FLIGHT


# --- (g) a burst of parallel PUTs on one uuid ---------------------------------

BURST = 12
BURST_SEEN = {}


@STACKS
def test_g_parallel_put_burst(ab, pg, is_port, monkeypatch):
    """(g) BURST parallel sync PUTs on one uuid, released together: every
    answer is 200 or 423 (no 5xx, no hang), at least one 200, one
    operation row per 200 and none per 423, every row terminal
    (``succeeded``), and the final quota_used is one a 200 sent. Run on
    both stacks; the distributions are compared loosely (both serialize)."""
    values = [float(100 + i) for i in range(BURST)]
    barrier = threading.Barrier(BURST)
    # widen the contention window: each execution holds its lease 0.3 s, so a
    # burst released together MUST meet a running operation
    _hook_executor(monkeypatch, is_port, lambda: time.sleep(0.3))

    def one(value):
        barrier.wait(10)
        status, body, _h = req(ab, is_port, "PUT", T, {"quota_used": value})
        return value, status, body

    futures = [spawn(one, v) for v in values]
    deadline = time.monotonic() + HANG_SECONDS
    results = [f.result(timeout=max(0.1, deadline - time.monotonic())) for f in futures]
    statuses = sorted(s for _v, s, _b in results)
    assert set(statuses) <= {200, 423}, [(s, b[:200]) for _v, s, b in results if s not in (200, 423)]
    assert 423 in statuses, ("the burst never met a running operation", statuses)
    ok = [v for v, s, _b in results if s == 200]
    assert ok, statuses
    rows = _ops_rows(pg, Q_PUT)
    assert len(rows) == len(ok), (len(rows), len(ok))
    assert {r[1] for r in rows} == {"succeeded"}, rows
    assert all(r[2] is None and r[3] is None for r in rows), rows
    final = q3._put_target_row(ab)[1]
    assert final in ok, (final, ok)
    for _v, s, b in results:
        if s == 423:
            assert b"has an active operation" in b, b[:300]
    BURST_SEEN["port" if is_port else "legacy"] = {"200": len(ok), "423": BURST - len(ok)}
    _record("g", is_port, BURST_SEEN["port" if is_port else "legacy"])


# =============================================================================
# the printable evidence
# =============================================================================


def test_zz_matrix_table(ab):
    """Prints the identity x op table (legacy == port, asserted above) and
    the lock observations; ``QUOTAS_MATRIX_OUT`` also writes the table."""
    full = len(MATRIX) == len(q3.IDENTITIES) * len(MATRIX_OPS)
    if not full:
        pytest.skip("not a full matrix run: %d cells" % len(MATRIX))

    def fmt(c1, c2):
        stamp = c1["stamp"] if c2["stamp"] == "-" else "%s/%s" % (c1["stamp"], c2["stamp"])
        return "%d·%d · %s · %s" % (c1["status"], c2["status"], stamp, c1["authn"])

    lines = [
        "indent=%d. Cell: first·second status · last_used_at stamp (txn/of n, first use;"
        " second use stamps nothing) · AUTHN class. Legacy == port in every cell." % ab.indent,
        "",
        "| identity | " + " | ".join(OP_IDS) + " |",
        "|---" * (len(OP_IDS) + 1) + "|",
    ]
    for who, _s, _t in q3.IDENTITIES:
        row = []
        for op in OP_IDS:
            c = MATRIX[(who, op)]
            assert c["legacy"] == c["port"] or [
                {k: v for k, v in x.items() if k != "authn_raw"} for x in c["legacy"]
            ] == [{k: v for k, v in x.items() if k != "authn_raw"} for x in c["port"]]
            row.append(fmt(*c["legacy"]))
        lines.append("| %s | %s |" % (who, " | ".join(row)))
    table = "\n".join(lines)
    print("\n" + table)
    print("\nLOCK OBSERVATIONS " + json.dumps(OBSERVED, default=str, indent=1))
    out = os.getenv("QUOTAS_MATRIX_OUT")
    if out:
        with open(out, "w") as fh:
            fh.write(table + "\n\n" + json.dumps(OBSERVED, default=str, indent=1) + "\n")
