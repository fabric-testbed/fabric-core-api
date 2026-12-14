"""Live integration tests for step 8 (8a) advisory-lock leader election.

The unit tests in ``test_advisory_lock.py`` fake the DB connection, so they
cannot prove the property that actually delivers HA: that two *separate*
workers contend for one Postgres advisory lock and that the lock frees when the
leader releases OR when its backend dies. These tests assert exactly that
against a real Postgres.

Skips cleanly (like the golden-response / Schemathesis harnesses) unless a
reachable database DSN is provided. Use a throwaway, ephemeral password — the
container exists only for the duration of the test run::

    export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
    docker run --rm -d --name pg -e POSTGRES_PASSWORD="$PGPW" -p 5433:5432 postgres:17
    ADVISORY_LOCK_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
        uv run pytest server/swagger_server/test/test_advisory_lock_live.py -q

Advisory locks need no schema, so no migrations/seed are required.
"""

import os
import time

import pytest
from sqlalchemy import create_engine, text

from swagger_server.database.advisory_lock import AdvisoryLeaderLock, advisory_key

_DSN = os.getenv("ADVISORY_LOCK_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live advisory-lock test requires ADVISORY_LOCK_TEST_DSN "
    "(a reachable Postgres, e.g. a throwaway postgres:17 container)",
)


def _engine():
    # NullPool-free default pool is fine; each AdvisoryLeaderLock holds its own
    # checked-out connection for the lock's lifetime.
    return create_engine(_DSN)


def test_live_two_workers_mutual_exclusion_and_clean_failover():
    # Two engines == two independent workers, each with its own connection pool.
    key = advisory_key("test", "leader-clean-failover")
    e1, e2 = _engine(), _engine()
    leader = AdvisoryLeaderLock(e1, key)
    standby = AdvisoryLeaderLock(e2, key)
    try:
        assert leader.try_acquire() is True
        # A second worker cannot take the same key while the leader holds it.
        assert standby.try_acquire() is False
        # Re-acquire by the holder is idempotent and changes nothing.
        assert leader.try_acquire() is True
        assert standby.try_acquire() is False

        # Clean shutdown: the leader unlocks and the standby takes over.
        leader.release()
        assert standby.try_acquire() is True
    finally:
        leader.release()
        standby.release()
        e1.dispose()
        e2.dispose()


def test_live_failover_when_leader_backend_is_terminated():
    # The real "kill the leader" case: Postgres frees session-level advisory
    # locks when the holding backend dies, so a standby acquires WITHOUT the
    # leader ever running pg_advisory_unlock. This is the crash-failover path.
    key = advisory_key("test", "leader-crash-failover")
    e1, e2 = _engine(), _engine()
    leader = AdvisoryLeaderLock(e1, key)
    standby = AdvisoryLeaderLock(e2, key)
    try:
        assert leader.try_acquire() is True
        leader_pid = leader._conn.execute(text("SELECT pg_backend_pid()")).scalar()
        assert standby.try_acquire() is False

        # Simulate a crash by terminating the leader's backend from elsewhere.
        with e2.connect() as admin:
            admin.execute(
                text("SELECT pg_terminate_backend(:pid)"), {"pid": leader_pid}
            )

        # Backend teardown is asynchronous; poll briefly for the lock to free.
        acquired = False
        for _ in range(50):  # up to ~5s
            if standby.try_acquire():
                acquired = True
                break
            time.sleep(0.1)
        assert acquired is True, "standby never acquired after leader was killed"
    finally:
        standby.release()
        e1.dispose()
        e2.dispose()
