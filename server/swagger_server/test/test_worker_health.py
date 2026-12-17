"""DB-free tests for W5b: the worker/queue health collector's contracts and the
gauge line, plus the wiring that schedules it.

The DB-touching queries are proved in test_worker_health_live.py; what is
pinned here is the shape the consumers depend on:
  * zero-filled status maps — a gauge that vanishes when its count reaches zero
    disappears exactly when it becomes good news;
  * the gauge line's flat, greppable format (the log half of the W5 "expose and
    log, no alerting" decision);
  * the leader schedules the gauge on its own interval, not on a sweep whose
    cadence was chosen for something else.
"""

import ast
import json
import re
from pathlib import Path

from swagger_server import worker as worker_module
from swagger_server.database.models.events import EnumEmailOutboxStatus
from swagger_server.database.models.job_queue import EnumJobStatus
from swagger_server.database.worker_health_ops import (
    EMAIL_OUTBOX_BACKLOG_STATUSES,
    JOB_QUEUE_BACKLOG_STATUSES,
    gauge_line,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_WORKER = _REPO_ROOT / "server" / "swagger_server" / "worker.py"


def _health(**overrides):
    health = {
        "replicas": [],
        "replica_count": 2,
        "leader": "host-a:1",
        "job_queue": {
            "queued": 3,
            "claimed": 1,
            "succeeded": 90,
            "failed": 2,
            "dead_letter": 0,
            "oldest_queued_age_seconds": 42.7,
        },
        "email_outbox": {
            "pending": 0,
            "sending": 0,
            "sent": 12,
            "failed": 1,
            "dead": 0,
            "suppressed": 0,
            "oldest_pending_age_seconds": None,
        },
        "domain_events": {
            "undispatched": 0,
            "oldest_undispatched_age_seconds": None,
        },
        "service_tokens": {
            "expiring_within_30_days": 0,
            "expiring_within_60_days": 0,
            "expired_unrevoked": 0,
        },
    }
    health.update(overrides)
    return health


# ---------------------------------------------------------------------------
# Backlog vocabulary
# ---------------------------------------------------------------------------


def test_job_queue_backlog_is_the_unfinished_statuses():
    # succeeded/failed/dead_letter are terminal: counting them as backlog would
    # make the age metric grow forever after one bad job.
    assert JOB_QUEUE_BACKLOG_STATUSES == (EnumJobStatus.queued, EnumJobStatus.claimed)


def test_outbox_backlog_is_the_undelivered_statuses():
    assert EMAIL_OUTBOX_BACKLOG_STATUSES == (
        EnumEmailOutboxStatus.pending,
        EnumEmailOutboxStatus.sending,
        EnumEmailOutboxStatus.failed,
    )


def test_dead_letter_is_not_backlog():
    # Dead-lettered work is not waiting to run; it is waiting for a human. It
    # is reported as its own count, never folded into the queue age.
    assert EnumJobStatus.dead_letter not in JOB_QUEUE_BACKLOG_STATUSES
    assert EnumEmailOutboxStatus.dead not in EMAIL_OUTBOX_BACKLOG_STATUSES


# ---------------------------------------------------------------------------
# Gauge line
# ---------------------------------------------------------------------------


def test_gauge_line_is_flat_key_values():
    line = gauge_line(_health())
    for token in (
        "replicas=2",
        "leader=host-a:1",
        "job_queue.queued=3",
        "job_queue.claimed=1",
        "job_queue.dead_letter=0",
        "job_queue.oldest_queued_age_s=43",
        "outbox.pending=0",
        "outbox.failed=1",
        "outbox.dead=0",
        "domain_events.undispatched=0",
    ):
        assert token in line, token


def test_gauge_line_renders_a_missing_age_as_none_not_zero():
    # An empty queue has NO oldest age; rendering it as 0 would read as "work
    # is waiting and perfectly fresh", the opposite of the truth.
    line = gauge_line(_health())
    assert "outbox.oldest_pending_age_s=none" in line
    assert "domain_events.oldest_age_s=none" in line


def test_gauge_line_names_a_leaderless_cluster():
    line = gauge_line(_health(leader=None))
    assert "leader=none" in line


def test_gauge_line_is_single_line():
    assert "\n" not in gauge_line(_health())


def test_compact_worker_health_response_preserves_load_bearing_nulls(monkeypatch):
    from flask import Flask

    from swagger_server.models.admin_worker_health import AdminWorkerHealth
    from swagger_server.models.admin_worker_health_domain_events import (
        AdminWorkerHealthDomainEvents,
    )
    from swagger_server.models.admin_worker_health_job_queue import (
        AdminWorkerHealthJobQueue,
    )
    from swagger_server.models.admin_worker_health_one import AdminWorkerHealthOne
    from swagger_server.models.admin_worker_health_outbox import (
        AdminWorkerHealthOutbox,
    )
    from swagger_server.response_code import cors_response as cors_module

    one = AdminWorkerHealthOne(
        leader=None,
        replica_count=0,
        replicas=[],
        job_queue=AdminWorkerHealthJobQueue(oldest_queued_age_seconds=None),
        email_outbox=AdminWorkerHealthOutbox(oldest_pending_age_seconds=None),
        domain_events=AdminWorkerHealthDomainEvents(
            oldest_undispatched_age_seconds=None
        ),
    )
    response_model = AdminWorkerHealth(
        results=[one], size=1, status=200, type="admin_worker_health"
    )
    monkeypatch.setattr(cors_module, "_INDENT", 0)

    app = Flask(__name__)
    with app.test_request_context("/admin/worker/health"):
        response = cors_module.cors_200(response_model, preserve_none=True)

    result = json.loads(response.data)["results"][0]
    assert "leader" in result
    assert result["leader"] is None
    assert result["job_queue"]["oldest_queued_age_seconds"] is None
    assert result["email_outbox"]["oldest_pending_age_seconds"] is None
    assert result["domain_events"]["oldest_undispatched_age_seconds"] is None


# ---------------------------------------------------------------------------
# Managed service-token expiry (step 18-1). The counts themselves are proved
# against Postgres in test_worker_health_live.py; these pin what can be pinned
# without one.
# ---------------------------------------------------------------------------


def test_token_expiry_is_compared_on_the_database_clock():
    """now() in the SQL, and no datetime handed over from this process.

    A Python ``datetime.now()`` bound into the query would compare the rows
    against the caller's clock; the only binds allowed are the two horizons,
    which are intervals and carry no clock.
    """
    from datetime import datetime, timedelta

    from sqlalchemy.dialects import postgresql

    from swagger_server.database.worker_health_ops import service_token_expiry_stmt

    compiled = service_token_expiry_stmt().compile(dialect=postgresql.dialect())
    sql = str(compiled)

    # Each horizon (live test + bound) twice, and the expired test once.
    assert sql.count("now()") == 5
    binds = list(compiled.params.values())
    assert sorted(binds) == [timedelta(days=30), timedelta(days=60)]
    assert not any(isinstance(value, datetime) for value in binds)


def test_token_expiry_counts_only_live_tokens():
    from sqlalchemy.dialects import postgresql

    from swagger_server.database.worker_health_ops import service_token_expiry_stmt

    sql = str(service_token_expiry_stmt().compile(dialect=postgresql.dialect()))
    where = sql.rsplit("WHERE", 1)[1]
    horizon_30, horizon_60, _expired = re.findall(r"FILTER \(WHERE (.*?)\) AS", sql)

    # Revoked tokens are in no count at all.
    assert where.strip() == "service_tokens.revoked_at IS NULL"
    # Strictly later than now(): the verifier rejects expires_on <= now, and a
    # NULL expires_on fails this comparison, so it is in neither horizon.
    for horizon in (horizon_30, horizon_60):
        assert horizon.startswith("service_tokens.expires_on > now() AND ")
    assert "token_hash" not in sql and "token_id" not in sql


def test_expired_unrevoked_is_the_complement_of_live_and_its_own_count():
    from sqlalchemy.dialects import postgresql

    from swagger_server.database.worker_health_ops import service_token_expiry_stmt

    sql = str(service_token_expiry_stmt().compile(dialect=postgresql.dialect()))
    filters = re.findall(r"FILTER \(WHERE (.*?)\) AS", sql)

    # No gap and no overlap at now(): > in the horizons, <= here. A NULL
    # expires_on fails this comparison too, so a token with no expiry is never
    # counted as expired.
    assert len(filters) == 3
    assert filters[2] == "service_tokens.expires_on <= now()"


def test_token_expiry_horizons_are_30_and_60_days():
    from swagger_server.database import worker_health_ops

    assert worker_health_ops.SERVICE_TOKEN_EXPIRY_FINDING_DAYS == 30
    assert worker_health_ops.SERVICE_TOKEN_EXPIRY_NOTE_DAYS == 60


def test_collector_carries_the_token_expiry_counts(monkeypatch):
    from swagger_server.database import worker_health_ops

    for name in ("job_queue_health", "email_outbox_health", "domain_events_health"):
        monkeypatch.setattr(worker_health_ops, name, lambda session=None: {})
    monkeypatch.setattr(
        worker_health_ops,
        "replica_health",
        lambda stale_seconds=None, session=None: {
            "replicas": [],
            "leader": None,
            "replica_count": 0,
        },
    )
    counts = {
        "expiring_within_30_days": 1,
        "expiring_within_60_days": 2,
        "expired_unrevoked": 3,
    }
    monkeypatch.setattr(
        worker_health_ops, "service_tokens_health", lambda session=None: counts
    )

    health = worker_health_ops.collect_worker_health(session=object())

    assert health["service_tokens"] == counts


def _call_health_controller(monkeypatch, health, indent=0):
    """Run the real ``admin_worker_health_get`` body, DB-free.

    Only the collector and the caller's identity are stubbed: the model
    filling, the ``preserve_none`` choice and the serializer are the
    controller's own, so a line deleted from it shows up here.
    """
    from types import SimpleNamespace

    from flask import Flask

    from swagger_server.response_code import admin_worker_controller as controller
    from swagger_server.response_code import cors_response as cors_module

    monkeypatch.setattr(controller, "collect_worker_health", lambda: health)
    monkeypatch.setattr(
        controller,
        "get_person_by_login_claims",
        lambda: (SimpleNamespace(is_facility_operator=lambda: True), "cookie"),
    )
    monkeypatch.setattr(cors_module, "_INDENT", indent)

    with Flask(__name__).test_request_context("/admin/worker/health"):
        response = controller.admin_worker_health_get.__wrapped__()
    assert response.status_code == 200, response.data
    return json.loads(response.data)["results"][0]


def test_controller_puts_the_token_counts_on_the_wire(monkeypatch):
    counts = {
        "expiring_within_30_days": 1,
        "expiring_within_60_days": 2,
        "expired_unrevoked": 3,
    }

    result = _call_health_controller(monkeypatch, _health(service_tokens=counts))

    assert result["service_tokens"] == counts


def test_controller_sends_zero_token_counts_as_zeros(monkeypatch):
    """0 is the healthy reading: it must reach the wire as 0 in compact
    (INDENT=0) JSON, not as a missing key or a missing block."""
    result = _call_health_controller(monkeypatch, _health())

    assert result["service_tokens"] == {
        "expiring_within_30_days": 0,
        "expiring_within_60_days": 0,
        "expired_unrevoked": 0,
    }


def test_controller_keeps_load_bearing_nulls_in_compact_json(monkeypatch):
    """The controller's own ``preserve_none=True``, not a copy of it.

    test_compact_worker_health_response_preserves_load_bearing_nulls proves
    what ``cors_200`` does when asked; this proves the controller asks.
    """
    result = _call_health_controller(monkeypatch, _health(leader=None))

    assert "leader" in result and result["leader"] is None
    assert result["email_outbox"]["oldest_pending_age_seconds"] is None
    assert result["domain_events"]["oldest_undispatched_age_seconds"] is None


def test_spec_declares_the_token_expiry_counts():
    import yaml

    spec = yaml.safe_load(
        (
            _REPO_ROOT / "server" / "swagger_server" / "swagger" / "swagger.yaml"
        ).read_text()
    )
    schemas = spec["components"]["schemas"]

    assert schemas["admin_worker_health_one"]["properties"]["service_tokens"] == {
        "$ref": "#/components/schemas/admin_worker_health_service_tokens"
    }
    assert schemas["admin_worker_health_service_tokens"]["properties"] == {
        "expiring_within_30_days": {"type": "integer"},
        "expiring_within_60_days": {"type": "integer"},
        "expired_unrevoked": {"type": "integer"},
    }


# ---------------------------------------------------------------------------
# Worker wiring (structural)
# ---------------------------------------------------------------------------


def _function(name):
    tree = ast.parse(_WORKER.read_text())
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError("function {0} not found in worker.py".format(name))


def _calls_in(node):
    return {
        getattr(call.func, "id", getattr(call.func, "attr", None))
        for call in ast.walk(node)
        if isinstance(call, ast.Call)
    }


def test_leader_schedules_the_gauge():
    assert "add_health_gauge_job" in _calls_in(_function("run_scheduler_as_leader"))


def test_gauge_has_its_own_interval():
    # Not folded into the retention sweep (daily) or the stale-lease sweep
    # (every minute) -- neither cadence was chosen for observability.
    source = ast.get_source_segment(
        _WORKER.read_text(), _function("add_health_gauge_job")
    )
    assert "health_gauge_seconds()" in source
    assert worker_module._DEFAULT_HEALTH_GAUGE_SECONDS == 300


def test_gauge_interval_is_env_tunable(monkeypatch):
    monkeypatch.setenv("WORKER_HEALTH_GAUGE_SECONDS", "77")
    assert worker_module.health_gauge_seconds() == 77


def test_gauge_failure_does_not_propagate(monkeypatch):
    # The gauge reports on the scheduler; it must never be the reason the
    # scheduler stops.
    def _boom():
        raise RuntimeError("collector exploded")

    monkeypatch.setattr(worker_module, "collect_worker_health", _boom)

    class _NullContext:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    class _FakeApp:
        def app_context(self):
            return _NullContext()

    worker_module.run_health_gauge(_FakeApp())  # must not raise
