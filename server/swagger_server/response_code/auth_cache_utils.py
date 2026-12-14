"""Worker-owned auth caches (step 9c): CM public signing key (PSK) and token
revocation list (TRL).

Both caches live in ``task_timeout_tracker`` rows (``value`` + ``last_updated``)
read per request under READ COMMITTED, so a refresh committed by the worker
container propagates immediately to every uWSGI worker. Until 9c the refresh
ran lazily inside the request path (three copies: two PSK, one TRL) with no
single-flight, and a failed CM fetch could commit garbage over good state --
e.g. a TRL response without ``data`` committed ``"null"``, poisoning every
cached read with an uncaught TypeError until the row was fixed by hand.

Now the leader-elected worker owns the cadence (``task_monitor.run_psk_task`` /
``run_trl_task``); the request path only READS the stored value, with a bounded
lazy fallback: it attempts its own refresh only when the stored state is
missing or older than ``FALLBACK_STALENESS_MULTIPLE`` x the row's refresh
interval (i.e. the worker looks dead), single-flighted across processes via a
non-blocking advisory lock. Failure semantics are preserved deliberately:

  * PSK fails CLOSED -- no usable stored key means token validation raises and
    the caller 401s.
  * TRL fails OPEN -- no usable stored list means revoked tokens are accepted
    (as today), but the exposure is now bounded by the worker cadence (300s)
    plus the 3x fallback instead of being unbounded.

This module deliberately imports only the DB layer (the metrics_utils pattern):
``decorators``/``vouch_utils`` pull in chains that cannot be imported without
full deployment env, and the worker/test import path must stay clean of them.
"""

import json
import os
from datetime import datetime, timezone

import jwt
import requests
from sqlalchemy import text

from swagger_server.api_logger import consoleLogger
from swagger_server.database.advisory_lock import advisory_key
from swagger_server.database.db import db
from swagger_server.database.models.tasktracker import TaskTimeoutTracker

# Stored state older than this multiple of the row's refresh interval triggers
# the request-path fallback refresh (the worker has missed >= 3 fires).
FALLBACK_STALENESS_MULTIPLE = 3

# Seconds an in-request/in-worker CM fetch may take before it is abandoned (the
# legacy lazy refresh had no timeout, so a hung CM could pin request threads).
CM_FETCH_TIMEOUT_SECONDS = 30

# Single-flight locks for the fallback refresh path. Non-blocking and held on
# a DEDICATED autocommit connection (the SKM pattern): the CM fetch is network
# I/O and must never run inside a DB transaction, and a request thread that
# loses the race must proceed with the stored value, not block.
PSK_REFRESH_LOCK_KEY = advisory_key("fabric-core-api/auth-cache", "public-signing-key")
TRL_REFRESH_LOCK_KEY = advisory_key(
    "fabric-core-api/auth-cache", "token-revocation-list"
)


def _tracker(name_env):
    return TaskTimeoutTracker.query.filter_by(name=os.getenv(name_env)).one_or_none()


def _fetch_signing_jwks() -> dict:
    """Fetch and validate the CM signing key JWKS entry. Raises on any failure."""
    response = requests.get(
        url=os.getenv("FABRIC_CREDENTIAL_MANAGER") + "/credmgr/certs",
        timeout=CM_FETCH_TIMEOUT_SECONDS,
    )
    keys = response.json().get("keys")
    # Select the RSA key by TYPE, not position: Credential Manager may publish a
    # post-quantum (kty "AKP") key, and PyJWT cannot load one (W19 / #375). The
    # row stays a single RSA JWK; verifying other key types is W15 (#376).
    jwks = next(
        (
            key
            for key in (keys if isinstance(keys, list) else [])
            if isinstance(key, dict) and key.get("kty") == "RSA"
        ),
        None,
    )
    if jwks is None:
        raise ValueError("CM /certs lists no RSA signing key")
    jwt.PyJWK(jwks)  # must parse as a JWK BEFORE anything is stored
    return jwks


def _fetch_revocation_list() -> list:
    """Fetch and validate the CM token revocation list. Raises on any failure."""
    response = requests.get(
        url=os.getenv("FABRIC_CREDENTIAL_MANAGER") + "/credmgr/tokens/revoke_list",
        timeout=CM_FETCH_TIMEOUT_SECONDS,
    )
    data = response.json().get("data")
    if not isinstance(data, list):
        # the legacy lazy refresh committed whatever came back (e.g. "null")
        raise ValueError(
            "CM revocation list response 'data' is {0!r}, not a list".format(
                type(data).__name__
            )
        )
    return [str(token_hash) for token_hash in data]


def _store(name_env, label, value: str) -> None:
    tracker = _tracker(name_env)
    if tracker is None:
        raise RuntimeError(
            "{0} tracker row missing (run init_task_tracker)".format(label)
        )
    tracker.value = value
    tracker.last_updated = datetime.now(timezone.utc)
    db.session.commit()


def refresh_public_signing_key() -> None:
    """Fetch the CM public signing key into the PSK tracker row.

    Fetch-and-validate happens strictly BEFORE the row is touched: a failed or
    invalid fetch raises and never overwrites the stored (still usable) key.
    """
    jwks = _fetch_signing_jwks()
    _store("PSK_NAME", "PSK", json.dumps(jwks))


def refresh_token_revocation_list() -> None:
    """Fetch the CM token revocation list into the TRL tracker row.

    Fetch-and-validate happens strictly BEFORE the row is touched: a failed or
    invalid fetch raises and never overwrites the stored (still usable) list.
    """
    revocation_list = _fetch_revocation_list()
    _store("TRL_NAME", "TRL", json.dumps(revocation_list))


def _run_blocking_refresh(lock_key, refresh_fn, label) -> None:
    """Run a worker/run-now refresh while holding the per-cache advisory lock.

    The same lock key is used by request-path fallback refreshes. Workers block
    so scheduled fires and admin run-now jobs serialize; request fallbacks use a
    non-blocking try-lock so user requests still serve stored values instead of
    waiting behind Credential Manager I/O.
    """
    connection = db.engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    try:
        connection.execute(
            text("SELECT pg_advisory_lock(:key)"), {"key": lock_key}
        )
        try:
            refresh_fn()
        finally:
            connection.execute(
                text("SELECT pg_advisory_unlock(:key)"), {"key": lock_key}
            )
    finally:
        connection.close()


def refresh_public_signing_key_locked() -> None:
    """Worker/run-now PSK refresh serialized with fallback refreshes."""
    _run_blocking_refresh(
        PSK_REFRESH_LOCK_KEY, refresh_public_signing_key, "PSK"
    )


def refresh_token_revocation_list_locked() -> None:
    """Worker/run-now TRL refresh serialized with fallback refreshes."""
    _run_blocking_refresh(
        TRL_REFRESH_LOCK_KEY, refresh_token_revocation_list, "TRL"
    )


def _try_single_flight_refresh(lock_key, refresh_fn, label) -> None:
    """Run ``refresh_fn`` unless another process already is (then skip).

    Any refresh failure is logged, not raised: the caller re-reads the tracker
    and serves whatever is stored, so a broken CM never masks a usable value.
    """
    connection = db.engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    try:
        acquired = bool(
            connection.execute(
                text("SELECT pg_try_advisory_lock(:key)"), {"key": lock_key}
            ).scalar()
        )
        if not acquired:
            consoleLogger.info(
                "%s fallback refresh already in flight elsewhere; using stored value",
                label,
            )
            return
        try:
            refresh_fn()
        except Exception as exc:
            db.session.rollback()
            consoleLogger.error("%s fallback refresh failed: %r", label, exc)
        finally:
            connection.execute(
                text("SELECT pg_advisory_unlock(:key)"), {"key": lock_key}
            )
    finally:
        connection.close()


def _fallback_due(tracker) -> bool:
    if tracker.value is None:
        return True
    age = (datetime.now(timezone.utc) - tracker.last_updated).total_seconds()
    return age > FALLBACK_STALENESS_MULTIPLE * int(tracker.timeout_in_seconds)


def _read_tracker_value(name_env, lock_key, refresh_fn, label):
    """Return the stored cache value (JSON string) for a tracker row.

    Pure read on the happy path. Logs a staleness warning once the stored value
    is older than the refresh interval (the worker is behind), and attempts the
    single-flighted fallback refresh only when the value is missing or past the
    fallback bound. Returns None when no usable value exists.
    """
    tracker = _tracker(name_env)
    if tracker is None:
        consoleLogger.error("%s tracker row missing (run init_task_tracker)", label)
        return None
    if tracker.value is not None:
        age = (datetime.now(timezone.utc) - tracker.last_updated).total_seconds()
        interval = int(tracker.timeout_in_seconds)
        if age > interval:
            consoleLogger.warning(
                "%s stored value is %.0fs old (refresh interval %ss) -- "
                "worker refresh appears behind or dead",
                label,
                age,
                interval,
            )
    if _fallback_due(tracker):
        consoleLogger.warning(
            "%s stored value missing or stale past %sx interval; "
            "attempting request-path fallback refresh",
            label,
            FALLBACK_STALENESS_MULTIPLE,
        )
        _try_single_flight_refresh(lock_key, refresh_fn, label)
        tracker = _tracker(name_env)  # re-read whatever is stored now
    return tracker.value if tracker is not None else None


def get_cached_public_signing_key():
    """Return the CM public signing key for JWT validation. Fails CLOSED.

    Raises when no usable stored key exists (callers catch and 401). A stale
    stored key is still served after a failed fallback -- key rotations are
    rare, and a stale-but-valid key keeps verifying correctly signed tokens.
    """
    value = _read_tracker_value(
        "PSK_NAME", PSK_REFRESH_LOCK_KEY, refresh_public_signing_key, "PSK"
    )
    if value is None:
        raise RuntimeError("no usable public signing key available (failing closed)")
    return jwt.PyJWK(json.loads(value)).key


def get_cached_token_revocation_list() -> list:
    """Return the token revocation list (sha256 hex digests). Fails OPEN.

    Never raises: with no usable stored list, revoked tokens are accepted (the
    pre-9c behavior), but the exposure is bounded by the worker cadence plus
    the fallback instead of being unbounded. A stored non-list value (the
    legacy poisoned-cache shape, e.g. ``"null"``) is treated as unusable
    instead of raising an uncaught TypeError into token validation.
    """
    try:
        value = _read_tracker_value(
            "TRL_NAME", TRL_REFRESH_LOCK_KEY, refresh_token_revocation_list, "TRL"
        )
        if value is None:
            consoleLogger.error(
                "TRL: no usable stored revocation list; failing OPEN (empty list)"
            )
            return []
        revocation_list = json.loads(value)
        if not isinstance(revocation_list, list):
            consoleLogger.error(
                "TRL stored value is %r, not a list (legacy poisoned cache); "
                "failing OPEN until the next refresh overwrites it",
                type(revocation_list).__name__,
            )
            return []
        return [str(token_hash) for token_hash in revocation_list]
    except Exception as exc:
        consoleLogger.error("TRL read failed: %r; failing OPEN (empty list)", exc)
        return []
