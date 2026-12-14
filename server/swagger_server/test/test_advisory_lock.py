"""Tests for step 8 (8a): Postgres advisory-lock leader election.

Two surfaces, both DB-free:

  * ``advisory_key`` / ``worker_leader_key`` -- the single shared key-derivation
    function. Keys MUST be stable across processes/hosts/drivers (the whole
    point is that two code paths compute the *same* integer), so determinism and
    a pinned regression value are asserted here. A change to the value below is a
    breaking change to mutual exclusion and must be deliberate.
  * ``AdvisoryLeaderLock`` -- exercised against a fake engine/connection so we
    assert the SQL issued, the re-entrancy guard, and clean release without a
    live database.

Pure-stdlib, so these run in the default ``uv run pytest`` invocation.
"""

from swagger_server.database.advisory_lock import (
    AdvisoryLeaderLock,
    WORKER_LEADER_NAMESPACE,
    WORKER_LEADER_RESOURCE,
    advisory_key,
    worker_leader_key,
)

_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1


# ---------------------------------------------------------------------------
# Key derivation
# ---------------------------------------------------------------------------


def test_advisory_key_is_deterministic():
    assert advisory_key("ns", "res") == advisory_key("ns", "res")


def test_advisory_key_fits_signed_int64():
    for ns, res in [("ns", "res"), ("", ""), ("x" * 200, "y" * 200), ("🔑", "λ")]:
        key = advisory_key(ns, res)
        assert _INT64_MIN <= key <= _INT64_MAX


def test_advisory_key_distinguishes_namespace_and_resource():
    assert advisory_key("a", "b") != advisory_key("b", "a")
    assert advisory_key("a", "b") != advisory_key("a", "c")
    assert advisory_key("a", "b") != advisory_key("c", "b")


def test_advisory_key_separator_prevents_boundary_collision():
    # Without a separator, ("a/b","c") and ("a","b/c") would concatenate
    # identically; the unit-separator must keep them distinct.
    assert advisory_key("a/b", "c") != advisory_key("a", "b/c")


def test_worker_leader_key_matches_namespaced_derivation():
    assert worker_leader_key() == advisory_key(
        WORKER_LEADER_NAMESPACE, WORKER_LEADER_RESOURCE
    )


def test_worker_leader_key_is_pinned():
    # Regression pin: changing this breaks coordination with any worker still
    # running the old key during a rolling deploy. Change only on purpose.
    assert worker_leader_key() == 6619283003120604949


# ---------------------------------------------------------------------------
# AdvisoryLeaderLock — fakes, no DB
# ---------------------------------------------------------------------------


class _FakeResult:
    def __init__(self, value):
        self._value = value

    def scalar(self):
        return self._value


class _FakeConnection:
    def __init__(self, scalars):
        self._scalars = list(scalars)
        self.calls = []  # (sql_text, params)
        self.exec_options = None
        self.closed = False

    def execution_options(self, **kwargs):
        self.exec_options = kwargs
        return self

    def execute(self, clause, params=None):
        self.calls.append((str(clause), params))
        value = self._scalars.pop(0) if self._scalars else 1
        return _FakeResult(value)

    def close(self):
        self.closed = True


class _FakeEngine:
    def __init__(self, conn):
        self._conn = conn
        self.connect_count = 0

    def connect(self):
        self.connect_count += 1
        return self._conn


def test_try_acquire_success_issues_try_lock_and_holds():
    conn = _FakeConnection([1])
    engine = _FakeEngine(conn)
    lock = AdvisoryLeaderLock(engine, 123)

    assert lock.try_acquire() is True
    assert lock.held is True
    assert engine.connect_count == 1
    # AUTOCOMMIT so the lock-holding connection never sits idle-in-transaction.
    assert conn.exec_options == {"isolation_level": "AUTOCOMMIT"}
    sql, params = conn.calls[0]
    assert "pg_try_advisory_lock" in sql
    assert params == {"key": 123}


def test_try_acquire_is_idempotent_while_held():
    conn = _FakeConnection([1])
    engine = _FakeEngine(conn)
    lock = AdvisoryLeaderLock(engine, 7)

    assert lock.try_acquire() is True
    # Re-acquiring while held must NOT re-issue pg_try_advisory_lock (it is
    # re-entrant on the same session and would stack an extra unlock).
    assert lock.try_acquire() is True
    assert len(conn.calls) == 1
    assert engine.connect_count == 1


def test_try_acquire_failure_does_not_hold_and_reuses_connection():
    conn = _FakeConnection([0, 1])  # first attempt loses, second wins
    engine = _FakeEngine(conn)
    lock = AdvisoryLeaderLock(engine, 9)

    assert lock.try_acquire() is False
    assert lock.held is False
    # A losing attempt keeps the dedicated connection for the retry.
    assert lock.try_acquire() is True
    assert lock.held is True
    assert engine.connect_count == 1
    assert len(conn.calls) == 2


def test_release_unlocks_and_closes_when_held():
    conn = _FakeConnection([1])
    engine = _FakeEngine(conn)
    lock = AdvisoryLeaderLock(engine, 55)
    lock.try_acquire()

    lock.release()
    assert lock.held is False
    assert conn.closed is True
    unlock_sql, unlock_params = conn.calls[-1]
    assert "pg_advisory_unlock" in unlock_sql
    assert unlock_params == {"key": 55}


def test_release_without_acquire_is_noop():
    conn = _FakeConnection([1])
    engine = _FakeEngine(conn)
    lock = AdvisoryLeaderLock(engine, 1)

    lock.release()  # never acquired
    assert engine.connect_count == 0
    assert conn.closed is False


def test_release_after_failed_acquire_closes_without_unlock():
    conn = _FakeConnection([0])
    engine = _FakeEngine(conn)
    lock = AdvisoryLeaderLock(engine, 2)
    assert lock.try_acquire() is False

    lock.release()
    assert conn.closed is True
    # Only the failed pg_try_advisory_lock ran -- never an unlock we don't hold.
    assert len(conn.calls) == 1
    assert "pg_try_advisory_lock" in conn.calls[0][0]
