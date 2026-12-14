"""Live integration tests for W5a: worker heartbeats and the container probe
against a real Postgres.

These prove what the DB-free tests cannot, because they need a real engine and
the real DB clock:

  * the per-beat UPSERT keeps ONE row per worker_id, advances last_seen,
    preserves started_at within a process, and resets it on a process restart;
  * freshness is evaluated on the DB clock, not the caller's;
  * container_is_healthy's full truth table — standby healthy only when the
    cluster has a leader, bounded scheduler-start grace, dead scheduler/dead
    consumer/stale beat unhealthy — and its exact hostname-prefix match;
  * purge_stale_heartbeats collects exactly the rows past the window;
  * ``worker_probe.probe()`` end to end: real DSN, real query, real exit codes,
    including the unreachable-database case.

Skips cleanly unless a reachable DSN is provided. Creates ONLY the
worker_heartbeats table on the target DB and drops it on teardown::

    export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
    docker run --rm -d --name pg -e POSTGRES_PASSWORD="$PGPW" -p 5433:5432 postgres:14
    WORKER_HEARTBEAT_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
        uv run pytest server/swagger_server/test/test_worker_heartbeats_live.py -q
"""

import os

import pytest
from sqlalchemy import select, text

from swagger_server.database.models.worker_heartbeats import WorkerHeartbeat
from swagger_server.database.worker_heartbeat_ops import (
    container_is_healthy,
    delete_heartbeat,
    live_heartbeats,
    purge_stale_heartbeats,
    record_heartbeat,
)

_DSN = os.getenv("WORKER_HEARTBEAT_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason=(
        "live worker heartbeat test requires WORKER_HEARTBEAT_TEST_DSN "
        "(a reachable Postgres)"
    ),
)


@pytest.fixture(scope="module")
def app_db():
    import importlib
    import pkgutil

    from flask import Flask

    from swagger_server.database.db import db
    import swagger_server.database.models as _models_pkg

    # Import EVERY model module so SQLAlchemy can resolve all string-based
    # relationships when configure_mappers() runs on the first flush.
    for _m in pkgutil.iter_modules(_models_pkg.__path__):
        importlib.import_module("swagger_server.database.models.{0}".format(_m.name))

    app = Flask("worker_heartbeat_live_test")
    app.config["SQLALCHEMY_DATABASE_URI"] = _DSN
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    db.init_app(app)

    def _drop():
        WorkerHeartbeat.__table__.drop(bind=db.engine, checkfirst=True)
        db.session.commit()

    with app.app_context():
        _drop()  # clean slate in case a prior run aborted mid-way
        WorkerHeartbeat.__table__.create(bind=db.engine)
    yield app, db
    with app.app_context():
        _drop()


def _clear(db):
    db.session.query(WorkerHeartbeat).delete()
    db.session.commit()


def _row(db, worker_id):
    return db.session.execute(
        select(WorkerHeartbeat).where(WorkerHeartbeat.worker_id == worker_id)
    ).scalar_one()


def _backdate_column(db, worker_id, column, seconds):
    """Push a heartbeat clock column into the past using the DB's clock."""
    assert column in {"last_seen", "leader_since"}
    db.session.execute(
        text(
            "UPDATE worker_heartbeats SET {0} = now() - make_interval(secs => :s) "
            "WHERE worker_id = :w".format(column)
        ),
        {"s": seconds, "w": worker_id},
    )
    db.session.commit()


def _backdate(db, worker_id, seconds):
    _backdate_column(db, worker_id, "last_seen", seconds)


def _beat(
    worker_id,
    is_leader=False,
    consumer_alive=True,
    scheduler_alive=False,
    reset_started_at=False,
):
    record_heartbeat(
        worker_id,
        is_leader=is_leader,
        consumer_alive=consumer_alive,
        scheduler_alive=scheduler_alive,
        reset_started_at=reset_started_at,
    )


# ---------------------------------------------------------------------------
# Upsert semantics
# ---------------------------------------------------------------------------


def test_repeated_beats_keep_one_row_and_advance_last_seen(app_db):
    app, db = app_db
    with app.app_context():
        _clear(db)
        _beat("host-a:1")
        first = _row(db, "host-a:1")
        first_seen, started, process_uuid = first.last_seen, first.started_at, first.uuid

        _beat("host-a:1", is_leader=True, scheduler_alive=True)
        db.session.expire_all()
        second = _row(db, "host-a:1")

        assert db.session.query(WorkerHeartbeat).count() == 1
        assert second.last_seen > first_seen
        # started_at survives the upsert: a moved start time is how a restart
        # becomes visible, so the beat must not re-stamp it.
        assert second.started_at == started
        assert second.uuid == process_uuid
        assert (second.is_leader, second.scheduler_alive) == (True, True)


def test_first_beat_of_restarted_pid_resets_started_at_and_uuid(app_db):
    # docker-entrypoint.sh execs the worker as PID 1, so an ordinary Docker
    # restart reuses host:1. The first successful beat must still identify a
    # new process lifetime rather than preserving the crashed process's start.
    app, db = app_db
    with app.app_context():
        _clear(db)
        _beat("host-a:1", reset_started_at=True)
        first = _row(db, "host-a:1")
        started, process_uuid = first.started_at, first.uuid

        db.session.execute(text("SELECT pg_sleep(0.01)"))
        _beat("host-a:1", reset_started_at=True)
        db.session.expire_all()
        restarted = _row(db, "host-a:1")

        assert restarted.started_at > started
        assert restarted.uuid != process_uuid


def test_leader_since_tracks_the_current_lock_tenure(app_db):
    app, db = app_db
    with app.app_context():
        _clear(db)
        _beat("host-a:1", is_leader=False)
        assert _row(db, "host-a:1").leader_since is None

        _beat("host-a:1", is_leader=True, scheduler_alive=False)
        db.session.expire_all()
        acquired = _row(db, "host-a:1").leader_since
        assert acquired is not None

        _beat("host-a:1", is_leader=True, scheduler_alive=True)
        db.session.expire_all()
        assert _row(db, "host-a:1").leader_since == acquired

        _beat("host-a:1", is_leader=False)
        db.session.expire_all()
        assert _row(db, "host-a:1").leader_since is None


def test_distinct_workers_get_distinct_rows(app_db):
    app, db = app_db
    with app.app_context():
        _clear(db)
        _beat("host-a:1")
        _beat("host-a:2")
        _beat("host-b:1")
        assert db.session.query(WorkerHeartbeat).count() == 3


def test_delete_heartbeat_removes_only_that_replica(app_db):
    app, db = app_db
    with app.app_context():
        _clear(db)
        _beat("host-a:1")
        _beat("host-a:2")
        assert delete_heartbeat("host-a:1") == 1
        remaining = [h.worker_id for h in live_heartbeats()]
        assert remaining == ["host-a:2"]


# ---------------------------------------------------------------------------
# Freshness runs on the DB clock
# ---------------------------------------------------------------------------


def test_stale_rows_drop_out_of_live_heartbeats(app_db):
    app, db = app_db
    with app.app_context():
        _clear(db)
        _beat("host-a:1")
        _beat("host-b:1")
        _backdate(db, "host-b:1", 3600)
        assert [h.worker_id for h in live_heartbeats()] == ["host-a:1"]


def test_freshness_window_is_configurable(app_db):
    app, db = app_db
    with app.app_context():
        _clear(db)
        _beat("host-a:1")
        _backdate(db, "host-a:1", 120)
        assert live_heartbeats(stale_seconds=60) == []
        assert [h.worker_id for h in live_heartbeats(stale_seconds=300)] == ["host-a:1"]


# ---------------------------------------------------------------------------
# container_is_healthy truth table
# ---------------------------------------------------------------------------


def test_standby_is_healthy_without_a_scheduler_when_cluster_has_leader(app_db):
    # A standby runs no scheduler BY DESIGN. Treating scheduler_alive=False as
    # unhealthy would flag every healthy standby.
    app, db = app_db
    with app.app_context():
        _clear(db)
        _beat("host-a:1", is_leader=False, consumer_alive=True, scheduler_alive=False)
        _beat("host-b:1", is_leader=True, consumer_alive=True, scheduler_alive=True)
        assert container_is_healthy("host-a") is True


def test_all_standby_cluster_is_unhealthy(app_db):
    app, db = app_db
    with app.app_context():
        _clear(db)
        _beat("host-a:1", is_leader=False, consumer_alive=True)
        _beat("host-b:1", is_leader=False, consumer_alive=True)
        assert container_is_healthy("host-a") is False
        assert container_is_healthy("host-b") is False


def test_leader_with_a_running_scheduler_is_healthy(app_db):
    app, db = app_db
    with app.app_context():
        _clear(db)
        _beat("host-a:1", is_leader=True, consumer_alive=True, scheduler_alive=True)
        assert container_is_healthy("host-a") is True


def test_new_lock_holder_is_healthy_during_scheduler_start_grace(app_db):
    app, db = app_db
    with app.app_context():
        _clear(db)
        _beat("host-a:1", is_leader=True, consumer_alive=True, scheduler_alive=False)
        assert container_is_healthy("host-a", scheduler_grace_seconds=60) is True


def test_leader_with_a_dead_scheduler_is_unhealthy(app_db):
    # Holds the advisory lock while nothing is scheduled, so no standby takes
    # over -- invisible without this check.
    app, db = app_db
    with app.app_context():
        _clear(db)
        _beat("host-a:1", is_leader=True, consumer_alive=True, scheduler_alive=False)
        _backdate_column(db, "host-a:1", "leader_since", 120)
        assert container_is_healthy("host-a", scheduler_grace_seconds=60) is False


def test_standby_is_unhealthy_when_only_leader_stalled_during_start(app_db):
    app, db = app_db
    with app.app_context():
        _clear(db)
        _beat("host-a:1", is_leader=False, consumer_alive=True)
        _beat("host-b:1", is_leader=True, consumer_alive=True, scheduler_alive=False)
        _backdate_column(db, "host-b:1", "leader_since", 120)
        assert container_is_healthy("host-a", scheduler_grace_seconds=60) is False


def test_dead_consumer_is_unhealthy_even_while_leading(app_db):
    app, db = app_db
    with app.app_context():
        _clear(db)
        _beat("host-a:1", is_leader=True, consumer_alive=False, scheduler_alive=True)
        assert container_is_healthy("host-a") is False


def test_stale_beat_is_unhealthy(app_db):
    app, db = app_db
    with app.app_context():
        _clear(db)
        _beat("host-a:1", is_leader=True, consumer_alive=True, scheduler_alive=True)
        _backdate(db, "host-a:1", 3600)
        assert container_is_healthy("host-a") is False


def test_no_row_at_all_is_unhealthy(app_db):
    app, db = app_db
    with app.app_context():
        _clear(db)
        assert container_is_healthy("host-a") is False


def test_another_containers_worker_does_not_make_this_one_healthy(app_db):
    app, db = app_db
    with app.app_context():
        _clear(db)
        _beat("host-b:1", is_leader=True, consumer_alive=True, scheduler_alive=True)
        assert container_is_healthy("host-a") is False


def test_hostname_prefix_does_not_match_a_longer_hostname(app_db):
    # "host-a" must not be satisfied by "host-a2:1" -- the separator is part of
    # the match, or a probe could be answered by a different container.
    app, db = app_db
    with app.app_context():
        _clear(db)
        _beat("leader:1", is_leader=True, scheduler_alive=True)
        _beat("host-a2:1", consumer_alive=True)
        assert container_is_healthy("host-a") is False


def test_like_wildcards_in_a_hostname_are_not_wildcards(app_db):
    # Docker container names may contain '_', which LIKE treats as "any single
    # character" -- so a LIKE-based match would let host_a's probe be answered
    # by hostXa's heartbeat. The match is exact, not a pattern.
    app, db = app_db
    with app.app_context():
        _clear(db)
        _beat("leader:1", is_leader=True, scheduler_alive=True)
        _beat("hostXa:1", consumer_alive=True)
        assert container_is_healthy("host_a") is False
        _beat("host%:1", consumer_alive=True)
        assert container_is_healthy("host-anything") is False


def test_an_exact_hostname_still_matches(app_db):
    app, db = app_db
    with app.app_context():
        _clear(db)
        _beat("leader:1", is_leader=True, scheduler_alive=True)
        _beat("host_a:1", consumer_alive=True)
        assert container_is_healthy("host_a") is True


def test_restarted_worker_is_healthy_despite_its_dead_previous_row(app_db):
    # Same container, new pid. The old row lingers until retention; the check
    # is "EXISTS a FRESH row", so the dead one neither passes nor blocks.
    app, db = app_db
    with app.app_context():
        _clear(db)
        _beat("host-a:1", consumer_alive=True)
        _backdate(db, "host-a:1", 3600)
        _beat("host-a:2", consumer_alive=True)
        _beat("leader:1", is_leader=True, scheduler_alive=True)
        assert container_is_healthy("host-a") is True


def test_a_stale_row_alone_does_not_pass_on_its_prefix(app_db):
    app, db = app_db
    with app.app_context():
        _clear(db)
        _beat("host-a:1", consumer_alive=True)
        _backdate(db, "host-a:1", 3600)
        _beat("leader:1", is_leader=True, scheduler_alive=True)
        assert container_is_healthy("host-a") is False


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------


def test_purge_collects_only_stale_rows(app_db):
    app, db = app_db
    with app.app_context():
        _clear(db)
        _beat("host-a:1")
        _beat("host-b:1")
        _backdate(db, "host-b:1", 3600)
        assert purge_stale_heartbeats() == 1
        assert [h.worker_id for h in live_heartbeats()] == ["host-a:1"]


def test_purge_is_idempotent(app_db):
    app, db = app_db
    with app.app_context():
        _clear(db)
        _beat("host-a:1")
        assert purge_stale_heartbeats() == 0
        assert purge_stale_heartbeats() == 0
        assert db.session.query(WorkerHeartbeat).count() == 1


# ---------------------------------------------------------------------------
# The probe, end to end
# ---------------------------------------------------------------------------


def _point_probe_at_test_db(monkeypatch):
    """Make database_uri() resolve to the live test DSN for the probe."""
    from swagger_server import worker_probe

    monkeypatch.setattr(worker_probe, "database_uri", lambda: _DSN)
    return worker_probe


def test_probe_exits_zero_for_a_healthy_container(app_db, monkeypatch):
    app, db = app_db
    with app.app_context():
        _clear(db)
        _beat("probe-host:1", is_leader=True, consumer_alive=True, scheduler_alive=True)
    worker_probe = _point_probe_at_test_db(monkeypatch)
    assert worker_probe.probe(hostname="probe-host") == worker_probe.EXIT_HEALTHY


def test_probe_exits_nonzero_when_the_consumer_died(app_db, monkeypatch):
    app, db = app_db
    with app.app_context():
        _clear(db)
        _beat(
            "probe-host:1", is_leader=True, consumer_alive=False, scheduler_alive=True
        )
    worker_probe = _point_probe_at_test_db(monkeypatch)
    assert worker_probe.probe(hostname="probe-host") == worker_probe.EXIT_UNHEALTHY


def test_probe_exits_nonzero_with_no_worker(app_db, monkeypatch):
    app, db = app_db
    with app.app_context():
        _clear(db)
    worker_probe = _point_probe_at_test_db(monkeypatch)
    assert worker_probe.probe(hostname="probe-host") == worker_probe.EXIT_UNHEALTHY


def test_probe_exits_nonzero_when_every_replica_is_standby(app_db, monkeypatch):
    app, db = app_db
    with app.app_context():
        _clear(db)
        _beat("probe-host:1", is_leader=False, consumer_alive=True)
        _beat("other-host:1", is_leader=False, consumer_alive=True)
    worker_probe = _point_probe_at_test_db(monkeypatch)
    assert worker_probe.probe(hostname="probe-host") == worker_probe.EXIT_UNHEALTHY


def test_probe_reports_unhealthy_when_the_database_is_unreachable(monkeypatch):
    # A worker that cannot reach the DB can do none of its work, so an
    # unreachable database is a genuine unhealthy result -- never an
    # inconclusive one reported as healthy.
    from swagger_server import worker_probe

    monkeypatch.setattr(
        worker_probe,
        "database_uri",
        lambda: "postgresql://nobody:nobody@127.0.0.1:1/nowhere",
    )
    assert worker_probe.probe(hostname="probe-host") == worker_probe.EXIT_UNHEALTHY
