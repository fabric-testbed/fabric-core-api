"""Async PSK/TRL cache reads (step 16a) — port of the read-plus-bounded-
fallback contract from response_code/auth_cache_utils.py.

The leader-elected worker still owns the refresh cadence; this module only
READS the task_timeout_tracker rows, with the same bounded lazy fallback:
attempt a refresh only when the stored state is missing or older than
FALLBACK_STALENESS_MULTIPLE x the row's interval (the worker looks dead),
single-flighted across processes AND stacks via the same advisory-lock keys
the sync module derives — advisory_key() is imported, never re-derived, so
mutual exclusion holds across the psycopg2/asyncpg split by construction.

Failure semantics preserved deliberately:
  * PSK fails CLOSED — no usable stored key raises; callers 401.
  * TRL fails OPEN — no usable stored list returns [] (revoked tokens
    accepted, exposure bounded by worker cadence + fallback bound).

The CM fetch is blocking requests I/O; it runs in asyncio.to_thread on the
rare fallback path only, never inside a DB transaction (the advisory lock
lives on a dedicated AUTOCOMMIT connection).
"""

import asyncio
import json
import os
from datetime import datetime, timezone

import jwt
import requests
from sqlalchemy import select, text

from swagger_server.api_logger import consoleLogger
from swagger_server.database.advisory_lock import advisory_key
from swagger_server.database.models.tasktracker import TaskTimeoutTracker

FALLBACK_STALENESS_MULTIPLE = 3
CM_FETCH_TIMEOUT_SECONDS = 30

# Same derivation, same namespace, same resource names as the sync stack:
# the ints must be identical or cross-stack single-flight silently evaporates
# (pinned by test_fastapi_auth_unit.py).
PSK_REFRESH_LOCK_KEY = advisory_key("fabric-core-api/auth-cache", "public-signing-key")
TRL_REFRESH_LOCK_KEY = advisory_key(
    "fabric-core-api/auth-cache", "token-revocation-list"
)


async def _tracker(session, name_env):
    return (
        await session.execute(
            select(TaskTimeoutTracker).where(
                TaskTimeoutTracker.name == os.getenv(name_env)
            )
        )
    ).scalar_one_or_none()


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
        raise ValueError(
            "CM revocation list response 'data' is {0!r}, not a list".format(
                type(data).__name__
            )
        )
    return [str(token_hash) for token_hash in data]


async def _store(session_factory, name_env, label, value: str) -> None:
    async with session_factory() as session:
        tracker = await _tracker(session, name_env)
        if tracker is None:
            raise RuntimeError(
                "{0} tracker row missing (run init_task_tracker)".format(label)
            )
        tracker.value = value
        tracker.last_updated = datetime.now(timezone.utc)
        await session.commit()


async def _refresh_public_signing_key(session_factory) -> None:
    """Fetch-and-validate strictly BEFORE the row is touched (as legacy)."""
    jwks = await asyncio.to_thread(_fetch_signing_jwks)
    await _store(session_factory, "PSK_NAME", "PSK", json.dumps(jwks))


async def _refresh_token_revocation_list(session_factory) -> None:
    """Fetch-and-validate strictly BEFORE the row is touched (as legacy)."""
    revocation_list = await asyncio.to_thread(_fetch_revocation_list)
    await _store(session_factory, "TRL_NAME", "TRL", json.dumps(revocation_list))


async def _try_single_flight_refresh(engine, lock_key, refresh_coro, label) -> None:
    """Run the refresh unless another process/stack already is (then skip).

    Any refresh failure is logged, not raised: the caller re-reads the
    tracker and serves whatever is stored.
    """
    async with engine.connect() as connection:
        await connection.execution_options(isolation_level="AUTOCOMMIT")
        acquired = bool(
            (
                await connection.execute(
                    text("SELECT pg_try_advisory_lock(:key)"), {"key": lock_key}
                )
            ).scalar()
        )
        if not acquired:
            consoleLogger.info(
                "%s fallback refresh already in flight elsewhere; using stored value",
                label,
            )
            return
        try:
            await refresh_coro()
        except Exception as exc:
            consoleLogger.error("%s fallback refresh failed: %r", label, exc)
        finally:
            await connection.execute(
                text("SELECT pg_advisory_unlock(:key)"), {"key": lock_key}
            )


def _fallback_due(tracker) -> bool:
    if tracker.value is None:
        return True
    age = (datetime.now(timezone.utc) - tracker.last_updated).total_seconds()
    return age > FALLBACK_STALENESS_MULTIPLE * int(tracker.timeout_in_seconds)


async def _read_tracker_value(
    engine, session_factory, name_env, lock_key, refresh_coro_factory, label
):
    """Return the stored cache value (JSON string) for a tracker row.

    Pure read on the happy path; staleness warning past 1x interval; the
    single-flighted fallback only when missing or past the fallback bound.
    """
    async with session_factory() as session:
        tracker = await _tracker(session, name_env)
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
        await _try_single_flight_refresh(engine, lock_key, refresh_coro_factory, label)
        async with session_factory() as session:
            tracker = await _tracker(session, name_env)  # re-read stored state
    return tracker.value if tracker is not None else None


async def get_cached_public_signing_key(engine, session_factory):
    """Return the CM public signing key for JWT validation. Fails CLOSED."""
    value = await _read_tracker_value(
        engine,
        session_factory,
        "PSK_NAME",
        PSK_REFRESH_LOCK_KEY,
        lambda: _refresh_public_signing_key(session_factory),
        "PSK",
    )
    if value is None:
        raise RuntimeError("no usable public signing key available (failing closed)")
    return jwt.PyJWK(json.loads(value)).key


async def get_cached_token_revocation_list(engine, session_factory) -> list:
    """Return the token revocation list (sha256 hex digests). Fails OPEN."""
    try:
        value = await _read_tracker_value(
            engine,
            session_factory,
            "TRL_NAME",
            TRL_REFRESH_LOCK_KEY,
            lambda: _refresh_token_revocation_list(session_factory),
            "TRL",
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
