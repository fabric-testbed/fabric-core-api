"""DB-free tests for step 9c: the worker-owned auth caches (CM public signing
key + token revocation list) and the bounded, single-flighted request-path
fallback in ``response_code/auth_cache_utils.py``.

``decorators``/``vouch_utils`` cannot be imported without full deployment env
(vouch_utils instantiates the COmanage client at import), so the pins that the
lazy request-path refresh stays gone are AST checks, mirroring
test_sshkey_maintenance_task.py. The cache module itself lives on a lean
import path and is imported directly. End-to-end refresh against real
Postgres is proven by test_auth_cache_live.py.
"""

import ast
import contextlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from swagger_server.database.advisory_lock import advisory_key
from swagger_server.response_code import auth_cache_utils, run_now, task_monitor

_RESPONSE_CODE = Path(__file__).resolve().parents[1] / "response_code"
_UTC = timezone.utc


# ---------------------------------------------------------------------------
# Executor registries + lock keys
# ---------------------------------------------------------------------------


def test_psk_trl_registered_for_run_now_and_periodic_scheduling():
    for key, executor in (
        (task_monitor.PSK_SINGLETON_KEY, task_monitor.run_psk_task),
        (task_monitor.TRL_SINGLETON_KEY, task_monitor.run_trl_task),
    ):
        assert run_now.TASK_EXECUTORS[key] is executor
        assert task_monitor.PERIODIC_TASK_EXECUTORS[key] is executor


def test_auth_cache_lock_key_derivations_are_pinned():
    # Regression pins: every path single-flighting a cache refresh must derive
    # these exact bigints or mutual exclusion silently evaporates.
    assert auth_cache_utils.PSK_REFRESH_LOCK_KEY == advisory_key(
        "fabric-core-api/auth-cache", "public-signing-key"
    )
    assert auth_cache_utils.PSK_REFRESH_LOCK_KEY == 7001215035918895929
    assert auth_cache_utils.TRL_REFRESH_LOCK_KEY == advisory_key(
        "fabric-core-api/auth-cache", "token-revocation-list"
    )
    assert auth_cache_utils.TRL_REFRESH_LOCK_KEY == -1981120019015856771


def test_run_psk_task_dispatches_full_recording(monkeypatch):
    calls = []
    monkeypatch.setattr(
        task_monitor,
        "_run_recorded_task",
        lambda app, singleton_key, task_fn, task_label: calls.append(
            (app, singleton_key, task_fn, task_label)
        ),
    )
    sentinel_app = object()
    task_monitor.run_psk_task(sentinel_app)
    assert calls == [
        (
            sentinel_app,
            task_monitor.PSK_SINGLETON_KEY,
            task_monitor.refresh_public_signing_key_locked,
            "PSK",
        )
    ]


def test_run_trl_task_dispatches_failures_only_recording(monkeypatch):
    calls = []
    monkeypatch.setattr(
        task_monitor,
        "_run_task_recording_failures",
        lambda app, singleton_key, task_fn, task_label: calls.append(
            (app, singleton_key, task_fn, task_label)
        ),
    )
    sentinel_app = object()
    task_monitor.run_trl_task(sentinel_app)
    assert calls == [
        (
            sentinel_app,
            task_monitor.TRL_SINGLETON_KEY,
            task_monitor.refresh_token_revocation_list_locked,
            "TRL",
        )
    ]


# ---------------------------------------------------------------------------
# _run_task_recording_failures contract (DB faked out)
# ---------------------------------------------------------------------------


class _FakeApp:
    def app_context(self):
        return contextlib.nullcontext()


class _FakeTaskRun:
    # instantiating the real mapped TaskRun configures every SQLAlchemy mapper,
    # which needs models this DB-free test deliberately does not import
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)
        self.id = 99


def _wire_recording(monkeypatch, definition):
    added, committed = [], []
    session = SimpleNamespace(
        add=added.append,
        commit=lambda: committed.append(True),
        rollback=lambda: None,
        get=lambda model, definition_id: definition,
    )
    monkeypatch.setattr(task_monitor, "db", SimpleNamespace(session=session))
    monkeypatch.setattr(task_monitor, "TaskRun", _FakeTaskRun)
    monkeypatch.setattr(
        task_monitor,
        "TaskDefinition",
        SimpleNamespace(
            query=SimpleNamespace(
                filter_by=lambda **kwargs: SimpleNamespace(
                    one_or_none=lambda: definition
                )
            )
        ),
    )
    return added


def test_failures_only_recording_success_adds_no_run(monkeypatch):
    definition = SimpleNamespace(id=7, last_run_at=None)
    added = _wire_recording(monkeypatch, definition)

    task_monitor._run_task_recording_failures(
        _FakeApp(), "token_revocation_list", lambda: None, "TRL"
    )

    assert added == []  # no TaskRun churn on success (288 fires/day)
    assert definition.last_run_at is not None  # staleness stays observable


def test_failures_only_recording_failure_adds_failed_run_and_raises(monkeypatch):
    definition = SimpleNamespace(id=7, last_run_at=None)
    added = _wire_recording(monkeypatch, definition)

    def _boom():
        raise ValueError("CM exploded")

    with pytest.raises(ValueError, match="CM exploded"):
        task_monitor._run_task_recording_failures(
            _FakeApp(), "token_revocation_list", _boom, "TRL"
        )

    assert len(added) == 1
    run = added[0]
    assert run.status == task_monitor.EnumTaskRunStatus.failed
    assert run.task_definition_id == 7
    assert "CM exploded" in run.error_json["error"]
    assert definition.last_run_at is None  # failure must not advance it


# ---------------------------------------------------------------------------
# Refresh: validate-before-write, never overwrite on failure
# ---------------------------------------------------------------------------


def test_fetch_revocation_list_rejects_non_list_payload(monkeypatch):
    # the legacy lazy refresh committed whatever came back (e.g. "null")
    monkeypatch.setenv("FABRIC_CREDENTIAL_MANAGER", "https://cm.example")
    monkeypatch.setattr(
        auth_cache_utils,
        "requests",
        SimpleNamespace(
            get=lambda url, timeout: SimpleNamespace(json=lambda: {"data": None})
        ),
    )
    with pytest.raises(ValueError, match="not a list"):
        auth_cache_utils._fetch_revocation_list()


def test_refresh_never_stores_on_failed_fetch(monkeypatch):
    stored = []
    monkeypatch.setattr(auth_cache_utils, "_store", lambda *args: stored.append(args))

    def _boom():
        raise RuntimeError("CM unreachable")

    monkeypatch.setattr(auth_cache_utils, "_fetch_signing_jwks", _boom)
    with pytest.raises(RuntimeError):
        auth_cache_utils.refresh_public_signing_key()

    monkeypatch.setattr(auth_cache_utils, "_fetch_revocation_list", _boom)
    with pytest.raises(RuntimeError):
        auth_cache_utils.refresh_token_revocation_list()

    assert stored == []  # a failed fetch must never touch the stored value


# --- W19 / #375: the RSA key is chosen by type, not position ---------------
#
# A Credential Manager that publishes a post-quantum key lists an "AKP" JWK in
# /certs. PyJWT cannot load one, so taking keys[0] made a first-listed AKP key
# fail every refresh. Both stacks' fetchers must pick the first kty == "RSA"
# entry, store the SAME single-JWK shape as before, and never write on a set
# with no RSA key. The two fetchers are separate code (import fence), so every
# test runs against both.

import jwt  # noqa: E402


@pytest.fixture(params=["legacy", "fastapi"])
def fetcher(request, monkeypatch):
    if request.param == "legacy":
        module = auth_cache_utils
    else:
        pytest.importorskip("fastapi")
        from fabric_api.security import auth_cache as module
    monkeypatch.setenv("FABRIC_CREDENTIAL_MANAGER", "https://cm.example")

    def serve(keys_payload):
        monkeypatch.setattr(
            module,
            "requests",
            SimpleNamespace(
                get=lambda url, timeout: SimpleNamespace(json=lambda: keys_payload)
            ),
        )
        return module

    return serve


def _rsa_pair(kid="rsa-1"):
    from cryptography.hazmat.primitives.asymmetric import rsa

    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
    public_jwk["kid"] = kid
    return private, public_jwk


# Shape of a CredentialManager#128 / draft-ietf-cose-dilithium public key.
_AKP = {
    "kty": "AKP",
    "alg": "ML-DSA-65",
    "kid": "akp-1",
    "pub": "A" * 2603,
}


def test_akp_key_is_not_loadable_by_pyjwt():
    # why keys[0] was a hazard: documents the failure this change avoids.
    # DELIBERATE TRIPWIRE: if a future PyJWT gains AKP support this fails; then
    # revisit the selector (and W15/#376) rather than just deleting the test.
    with pytest.raises(jwt.PyJWKError):
        jwt.PyJWK(_AKP)


@pytest.mark.parametrize("order", ["akp_first", "rsa_first"])
def test_fetch_stores_rsa_jwk_whatever_the_order(fetcher, order):
    private, rsa_jwk = _rsa_pair()
    keys = [_AKP, rsa_jwk] if order == "akp_first" else [rsa_jwk, _AKP]
    module = fetcher({"keys": keys})

    stored = module._fetch_signing_jwks()

    assert stored == rsa_jwk  # shape unchanged: one RSA JWK, not a key set
    # ...and it is what the (unchanged) RS256 verifier consumes
    token = jwt.encode({"sub": "u"}, private, algorithm="RS256", headers={"kid": "rsa-1"})
    claims = jwt.decode(
        token, jwt.PyJWK(json.loads(json.dumps(stored))).key, algorithms=["RS256"]
    )
    assert claims == {"sub": "u"}


def test_fetch_rsa_only_set_is_unchanged_from_keys0(fetcher):
    _, rsa_jwk = _rsa_pair()
    assert fetcher({"keys": [rsa_jwk]})._fetch_signing_jwks() == rsa_jwk


def test_fetch_skips_malformed_leading_entries(fetcher):
    _, rsa_jwk = _rsa_pair()
    module = fetcher({"keys": [None, "junk", {}, {"kty": 7}, _AKP, rsa_jwk]})
    assert module._fetch_signing_jwks() == rsa_jwk


def test_fetch_first_rsa_wins_when_two_are_listed(fetcher):
    _, first = _rsa_pair("one")
    _, second = _rsa_pair("two")
    assert fetcher({"keys": [_AKP, first, second]})._fetch_signing_jwks() == first


@pytest.mark.parametrize(
    "payload",
    [
        {"keys": [_AKP]},
        {"keys": []},
        {"keys": None},
        {},
        {"keys": "nope"},
    ],
)
def test_fetch_without_rsa_key_raises(fetcher, payload):
    with pytest.raises(ValueError, match="no RSA signing key"):
        fetcher(payload)._fetch_signing_jwks()


def test_fetch_unparsable_rsa_entry_still_raises_before_storing(fetcher):
    # the parse-before-store guard survives: an RSA-typed entry that is not a JWK
    with pytest.raises(jwt.InvalidKeyError):
        fetcher({"keys": [{"kty": "RSA", "kid": "broken"}]})._fetch_signing_jwks()


def test_no_rsa_key_never_overwrites_the_stored_key(fetcher, monkeypatch):
    module = fetcher({"keys": [_AKP]})
    stored = []
    if hasattr(module, "refresh_public_signing_key"):
        monkeypatch.setattr(module, "_store", lambda *args: stored.append(args))
        with pytest.raises(ValueError):
            module.refresh_public_signing_key()
    else:
        import asyncio

        async def _store(*args):
            stored.append(args)

        monkeypatch.setattr(module, "_store", _store)
        with pytest.raises(ValueError):
            asyncio.run(module._refresh_public_signing_key(object()))
    assert stored == []


def test_store_raises_when_tracker_row_missing(monkeypatch):
    monkeypatch.setattr(auth_cache_utils, "_tracker", lambda name_env: None)
    with pytest.raises(RuntimeError, match="tracker row missing"):
        auth_cache_utils._store("PSK_NAME", "PSK", "{}")


# ---------------------------------------------------------------------------
# Read path: stored-read, staleness warning, bounded fallback
# ---------------------------------------------------------------------------


def _tracker_row(value, age_seconds, interval=300):
    return SimpleNamespace(
        value=value,
        last_updated=datetime.now(_UTC) - timedelta(seconds=age_seconds),
        timeout_in_seconds=interval,
    )


def _wire_read(monkeypatch, tracker, refresh_allowed=False):
    refreshes = []
    monkeypatch.setattr(auth_cache_utils, "_tracker", lambda name_env: tracker)

    def _fallback(lock_key, refresh_fn, label):
        if not refresh_allowed:
            raise AssertionError("fallback refresh must not run here")
        refreshes.append(label)

    monkeypatch.setattr(auth_cache_utils, "_try_single_flight_refresh", _fallback)
    return refreshes


def test_fresh_stored_value_is_served_without_refresh(monkeypatch):
    tracker = _tracker_row(json.dumps(["aa", "bb"]), age_seconds=10)
    _wire_read(monkeypatch, tracker, refresh_allowed=False)
    assert auth_cache_utils.get_cached_token_revocation_list() == ["aa", "bb"]


def test_stale_within_fallback_bound_serves_stored_and_warns(monkeypatch):
    # older than the interval (worker behind -> WARNING) but within 3x: the
    # request path must NOT refresh, just serve the stored value
    tracker = _tracker_row(json.dumps(["aa"]), age_seconds=600, interval=300)
    _wire_read(monkeypatch, tracker, refresh_allowed=False)
    warnings = []
    monkeypatch.setattr(
        auth_cache_utils.consoleLogger,
        "warning",
        lambda msg, *args: warnings.append(msg % args if args else msg),
    )
    assert auth_cache_utils.get_cached_token_revocation_list() == ["aa"]
    assert any("worker refresh appears behind" in w for w in warnings)


def test_fallback_refresh_runs_past_3x_interval(monkeypatch):
    tracker = _tracker_row(json.dumps(["aa"]), age_seconds=1000, interval=300)
    refreshes = _wire_read(monkeypatch, tracker, refresh_allowed=True)
    assert auth_cache_utils.get_cached_token_revocation_list() == ["aa"]
    assert refreshes == ["TRL"]


def test_fallback_refresh_runs_on_missing_value(monkeypatch):
    tracker = _tracker_row(None, age_seconds=0)
    refreshes = _wire_read(monkeypatch, tracker, refresh_allowed=True)
    assert auth_cache_utils.get_cached_token_revocation_list() == []
    assert refreshes == ["TRL"]


def test_failed_fallback_still_serves_stale_stored_value(monkeypatch):
    # _try_single_flight_refresh swallows refresh failures; the reader must
    # then serve whatever is stored rather than masking a usable value
    tracker = _tracker_row(json.dumps(["aa"]), age_seconds=1000, interval=300)
    monkeypatch.setattr(auth_cache_utils, "_tracker", lambda name_env: tracker)
    monkeypatch.setattr(
        auth_cache_utils,
        "_try_single_flight_refresh",
        lambda lock_key, refresh_fn, label: None,
    )
    assert auth_cache_utils.get_cached_token_revocation_list() == ["aa"]


# ---------------------------------------------------------------------------
# Failure semantics: PSK fails CLOSED, TRL fails OPEN
# ---------------------------------------------------------------------------


def test_psk_fails_closed_without_usable_value(monkeypatch):
    monkeypatch.setattr(auth_cache_utils, "_read_tracker_value", lambda *args: None)
    with pytest.raises(RuntimeError, match="failing closed"):
        auth_cache_utils.get_cached_public_signing_key()


def test_psk_fails_closed_when_tracker_row_missing(monkeypatch):
    monkeypatch.setattr(auth_cache_utils, "_tracker", lambda name_env: None)
    with pytest.raises(RuntimeError, match="failing closed"):
        auth_cache_utils.get_cached_public_signing_key()


def test_trl_fails_open_without_usable_value(monkeypatch):
    monkeypatch.setattr(auth_cache_utils, "_read_tracker_value", lambda *args: None)
    assert auth_cache_utils.get_cached_token_revocation_list() == []


def test_trl_fails_open_when_tracker_row_missing(monkeypatch):
    monkeypatch.setattr(auth_cache_utils, "_tracker", lambda name_env: None)
    assert auth_cache_utils.get_cached_token_revocation_list() == []


def test_trl_poisoned_null_cache_fails_open_not_typeerror(monkeypatch):
    # regression: the legacy lazy refresh could commit "null"; every cached
    # read then raised list(None) TypeError INTO token validation until the
    # row was fixed by hand. A stored non-list must fail open instead.
    tracker = _tracker_row("null", age_seconds=10)
    _wire_read(monkeypatch, tracker, refresh_allowed=False)
    assert auth_cache_utils.get_cached_token_revocation_list() == []


# ---------------------------------------------------------------------------
# Single-flight lock lifecycle
# ---------------------------------------------------------------------------


class _FakeConnection:
    def __init__(self, events, acquired=True):
        self._events = events
        self._acquired = acquired

    def execution_options(self, **kwargs):
        assert kwargs == {"isolation_level": "AUTOCOMMIT"}
        return self

    def execute(self, statement, params):
        self._events.append((str(statement), params))
        return SimpleNamespace(scalar=lambda: self._acquired)

    def close(self):
        self._events.append("close")


def _wire_single_flight(monkeypatch, events, acquired):
    connection = _FakeConnection(events, acquired=acquired)
    monkeypatch.setattr(
        auth_cache_utils,
        "db",
        SimpleNamespace(
            engine=SimpleNamespace(connect=lambda: connection),
            session=SimpleNamespace(rollback=lambda: None),
        ),
    )


def test_single_flight_locks_refreshes_and_unlocks(monkeypatch):
    events = []
    _wire_single_flight(monkeypatch, events, acquired=True)
    auth_cache_utils._try_single_flight_refresh(
        123, lambda: events.append("refresh"), "PSK"
    )
    key = {"key": 123}
    assert events == [
        ("SELECT pg_try_advisory_lock(:key)", key),
        "refresh",
        ("SELECT pg_advisory_unlock(:key)", key),
        "close",
    ]


def test_single_flight_skips_when_lock_held_elsewhere(monkeypatch):
    events = []
    _wire_single_flight(monkeypatch, events, acquired=False)
    auth_cache_utils._try_single_flight_refresh(
        123, lambda: events.append("refresh"), "PSK"
    )
    # no refresh, no unlock (we never held the lock), connection closed
    assert events == [("SELECT pg_try_advisory_lock(:key)", {"key": 123}), "close"]


def test_single_flight_swallows_refresh_failure_and_unlocks(monkeypatch):
    events = []
    _wire_single_flight(monkeypatch, events, acquired=True)

    def _boom():
        raise RuntimeError("CM unreachable")

    auth_cache_utils._try_single_flight_refresh(123, _boom, "PSK")  # must not raise
    key = {"key": 123}
    assert events == [
        ("SELECT pg_try_advisory_lock(:key)", key),
        ("SELECT pg_advisory_unlock(:key)", key),
        "close",
    ]


def test_worker_refresh_locks_refreshes_and_unlocks(monkeypatch):
    events = []
    _wire_single_flight(monkeypatch, events, acquired=True)

    auth_cache_utils._run_blocking_refresh(
        123, lambda: events.append("refresh"), "PSK"
    )

    key = {"key": 123}
    assert events == [
        ("SELECT pg_advisory_lock(:key)", key),
        "refresh",
        ("SELECT pg_advisory_unlock(:key)", key),
        "close",
    ]


def test_worker_refresh_failure_propagates_and_unlocks(monkeypatch):
    events = []
    _wire_single_flight(monkeypatch, events, acquired=True)

    def _boom():
        raise RuntimeError("CM unreachable")

    with pytest.raises(RuntimeError, match="CM unreachable"):
        auth_cache_utils._run_blocking_refresh(123, _boom, "PSK")

    key = {"key": 123}
    assert events == [
        ("SELECT pg_advisory_lock(:key)", key),
        ("SELECT pg_advisory_unlock(:key)", key),
        "close",
    ]


# ---------------------------------------------------------------------------
# AST pins: the lazy request-path refresh stays gone (modules not importable
# without full deployment env)
# ---------------------------------------------------------------------------


def _module_facts(filename):
    tree = ast.parse((_RESPONSE_CODE / filename).read_text())
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    constants = {
        n.value
        for n in ast.walk(tree)
        if isinstance(n, ast.Constant)
        if isinstance(n.value, str)
    }
    return names, attrs, constants


@pytest.mark.parametrize("filename", ["decorators.py", "vouch_utils.py"])
def test_lazy_auth_cache_refresh_stays_out_of_request_path(filename):
    names, attrs, constants = _module_facts(filename)
    # the retired lazy-refresh machinery must not come back
    assert "TaskTimeoutTracker" not in names
    assert "timed_out" not in attrs
    assert "/credmgr/certs" not in constants
    assert "/credmgr/tokens/revoke_list" not in constants
    # and the worker-owned cache read must be what replaced it
    assert "get_cached_public_signing_key" in names


def test_decorators_trl_read_delegates_to_cache_helper():
    names, _, _ = _module_facts("decorators.py")
    assert "get_cached_token_revocation_list" in names
