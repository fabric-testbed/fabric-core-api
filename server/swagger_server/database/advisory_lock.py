#!/usr/bin/env python3
"""Postgres advisory-lock primitives for the FABRIC Core API.

Two pieces live here, deliberately together so every advisory lock in the
codebase derives its key the **same** way:

  * ``advisory_key(namespace, resource)`` -- the single, shared key-derivation
    function. Postgres advisory locks are keyed by a 64-bit integer; if two
    code paths want to coordinate on "the same resource" they must compute the
    **identical** integer or mutual exclusion silently evaporates. We hash a
    namespaced string to a signed 64-bit (``bigint``) key.

    Use this helper everywhere -- do NOT call ``hashtext()`` (it is ``int4``,
    half the width, and collision-prone) and do NOT hand-roll a second
    derivation. This matters across the planned psycopg2 (sync) -> asyncpg
    (async) transition: both stacks interoperate at the Postgres level only if
    they derive the SAME key for a resource, so the derivation must be one
    function, not duplicated per driver.

  * ``AdvisoryLeaderLock`` -- session-scoped single-leader election used by the
    worker container so it can run more than one replica for HA without
    double-firing scheduled jobs (only the lock holder schedules).

Step-8 (worker/job model) uses ``AdvisoryLeaderLock`` for scheduler leadership;
the same ``advisory_key`` helper will key the job-queue singleton-enqueue lock
when that lands.
"""

import hashlib

from sqlalchemy import text

# Namespace for the worker's scheduler-leadership lock. Namespacing keeps this
# key from ever colliding with future advisory locks (e.g. job-queue singleton
# enqueue) derived from the same helper.
WORKER_LEADER_NAMESPACE = "fabric-core-api/worker-leader"
WORKER_LEADER_RESOURCE = "scheduler"

# Unit-separator between namespace and resource so that ("a/b", "c") and
# ("a", "b/c") cannot hash to the same key.
_KEY_SEPARATOR = "\x1f"

_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1


def advisory_key(namespace: str, resource: str) -> int:
    """Derive a stable, signed 64-bit Postgres advisory-lock key.

    Deterministic across processes, hosts, and (critically) DB drivers: the
    same ``(namespace, resource)`` always yields the same key. The value is a
    signed 64-bit integer, the exact domain of a Postgres ``bigint`` /
    ``pg_*_advisory_lock(bigint)`` argument.
    """
    blob = "{0}{1}{2}".format(namespace, _KEY_SEPARATOR, resource).encode("utf-8")
    digest = hashlib.sha256(blob).digest()
    key = int.from_bytes(digest[:8], byteorder="big", signed=True)
    assert _INT64_MIN <= key <= _INT64_MAX  # invariant; sha256 bytes can't break it
    return key


def worker_leader_key() -> int:
    """Advisory key for worker scheduler leadership (one per database)."""
    return advisory_key(WORKER_LEADER_NAMESPACE, WORKER_LEADER_RESOURCE)


class AdvisoryLeaderLock:
    """Session-scoped Postgres advisory lock for single-leader election.

    Holds a **dedicated** connection for the lock's lifetime. A session-level
    advisory lock (the ``pg_advisory_lock`` family, NOT the ``_xact_`` variant)
    lives on its backing DB connection until explicitly unlocked or the
    connection closes -- it is unaffected by transaction commit/rollback, so the
    connection runs in AUTOCOMMIT to avoid sitting idle-in-transaction for the
    worker's whole lifetime.

    Postgres auto-releasing the lock when the connection dies IS the failover
    mechanism: if the leader crashes (or its TCP connection drops), the backend
    exits and the lock frees, so a standby acquires it on its next poll. A clean
    shutdown should still call :meth:`release` so handoff is immediate rather
    than waiting on TCP keepalive/backend cleanup.
    """

    def __init__(self, engine, key: int):
        self._engine = engine
        self._key = int(key)
        self._conn = None
        self._held = False

    @property
    def key(self) -> int:
        return self._key

    @property
    def held(self) -> bool:
        return self._held

    def try_acquire(self) -> bool:
        """Attempt to acquire leadership without blocking. Idempotent.

        ``pg_try_advisory_lock`` is re-entrant on the same session (a second
        successful call stacks an extra unlock), so we never re-issue it while
        already holding the lock -- a repeated call just reports the held state.
        """
        if self._held:
            return True
        if self._conn is None:
            # AUTOCOMMIT: the session-level lock persists on the connection
            # regardless of transactions; this avoids holding one open the whole
            # time the worker is leader.
            self._conn = self._engine.connect().execution_options(
                isolation_level="AUTOCOMMIT"
            )
        acquired = bool(
            self._conn.execute(
                text("SELECT pg_try_advisory_lock(:key)"), {"key": self._key}
            ).scalar()
        )
        self._held = acquired
        return acquired

    def release(self) -> None:
        """Release the lock (if held) and close the dedicated connection."""
        if self._conn is None:
            return
        try:
            if self._held:
                self._conn.execute(
                    text("SELECT pg_advisory_unlock(:key)"), {"key": self._key}
                )
        finally:
            self._held = False
            try:
                self._conn.close()
            finally:
                self._conn = None
