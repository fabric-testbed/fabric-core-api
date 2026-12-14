"""DB-free tests for step 9a: the worker-owned Core API metrics overview task
and the generic task_definitions scheduling loop.

The metrics CONTROLLER module cannot be imported without full deployment env
(its import chain instantiates the COmanage client), so the pure-read pin on
the GET handler is an AST check, mirroring test_backup_wiring.py. The task
executor itself lives on a lean import path (metrics_utils/task_monitor) and
is imported directly. The end-to-end recompute is proven against real Postgres
by test_metrics_task_live.py.
"""

import ast
from pathlib import Path

from apscheduler.schedulers.blocking import BlockingScheduler

from swagger_server import worker
from swagger_server.database.models.tasks import EnumTaskScheduleKind
from swagger_server.response_code import metrics_utils, run_now, task_monitor

_CONTROLLER = (
    Path(__file__).resolve().parents[1]
    / "response_code"
    / "core_api_metrics_controller.py"
)


# ---------------------------------------------------------------------------
# Executor registries
# ---------------------------------------------------------------------------


def test_cam_registered_for_run_now_and_periodic_scheduling():
    assert run_now.TASK_EXECUTORS[task_monitor.CAM_SINGLETON_KEY] is (
        task_monitor.run_cam_task
    )
    # exhaustive pin: only idempotent, fire-at-boot-safe tasks may appear here
    assert task_monitor.PERIODIC_TASK_EXECUTORS == {
        task_monitor.SKE_SINGLETON_KEY: task_monitor.run_ske_task,
        task_monitor.CAM_SINGLETON_KEY: task_monitor.run_cam_task,
        task_monitor.SKM_SINGLETON_KEY: task_monitor.run_skm_task,
        task_monitor.PSK_SINGLETON_KEY: task_monitor.run_psk_task,
        task_monitor.TRL_SINGLETON_KEY: task_monitor.run_trl_task,
        task_monitor.EMAIL_OUTBOX_SINGLETON_KEY: task_monitor.run_email_outbox_task,
        # 12c reconciler: report-only, idempotent, fire-at-boot-safe
        task_monitor.RECONCILER_SINGLETON_KEY: task_monitor.run_operation_reconciler_task,
        # 13b lifecycle sweep: set-based, idempotent, fire-at-boot-safe
        task_monitor.PROJECT_LIFECYCLE_SINGLETON_KEY: task_monitor.run_project_lifecycle_task,
    }


def test_ske_is_generically_scheduled_since_outbox_conversion():
    # INVERTED in step 10b: ssh_key_expiry_check became idempotent when its
    # direct SMTP sends moved to dedupe-keyed outbox events, so SKE joined the
    # generic fire-shortly-after-leadership registry and the tracker-anchored
    # special case retired.
    assert task_monitor.SKE_SINGLETON_KEY in run_now.TASK_EXECUTORS
    assert task_monitor.PERIODIC_TASK_EXECUTORS[task_monitor.SKE_SINGLETON_KEY] is (
        task_monitor.run_ske_task
    )


def test_run_cam_task_dispatches_recorded_metrics_recompute(monkeypatch):
    calls = []
    monkeypatch.setattr(
        task_monitor,
        "_run_recorded_task",
        lambda app, singleton_key, task_fn, task_label: calls.append(
            (app, singleton_key, task_fn, task_label)
        ),
    )
    sentinel_app = object()
    task_monitor.run_cam_task(sentinel_app)
    assert calls == [
        (
            sentinel_app,
            task_monitor.CAM_SINGLETON_KEY,
            task_monitor.get_core_api_metrics_overview,
            "CAM",
        )
    ]


def test_metrics_recompute_uses_transaction_advisory_lock(monkeypatch):
    calls = []
    monkeypatch.setattr(
        metrics_utils.db.session,
        "execute",
        lambda statement, params: calls.append((str(statement), params)),
    )

    metrics_utils._lock_core_api_metrics_overview_refresh()

    assert calls == [
        (
            "SELECT pg_advisory_xact_lock(:key)",
            {"key": metrics_utils.CAM_OVERVIEW_REFRESH_LOCK_KEY},
        )
    ]


# ---------------------------------------------------------------------------
# Generic task_definitions scheduling (worker.add_periodic_definition_jobs)
# ---------------------------------------------------------------------------


def _row(
    singleton_key="core_api_metrics",
    enabled=True,
    schedule_kind=EnumTaskScheduleKind.interval,
    schedule_expr="3600",
    name="core_api_metrics",
):
    return (singleton_key, enabled, schedule_kind, schedule_expr, name)


def _schedule(monkeypatch, rows):
    monkeypatch.setattr(worker, "_periodic_definition_rows", lambda application: rows)
    scheduler = BlockingScheduler(timezone="UTC")
    worker.add_periodic_definition_jobs(scheduler, application=object())
    return scheduler.get_jobs()


def test_enabled_interval_definition_is_scheduled(monkeypatch):
    jobs = _schedule(monkeypatch, [_row()])
    assert len(jobs) == 1
    job = jobs[0]
    assert job.id == "task_definition:core_api_metrics"
    assert job.func is task_monitor.run_cam_task
    assert job.trigger.interval.total_seconds() == 3600
    assert job.max_instances == 1
    assert job.coalesce is True
    assert job.misfire_grace_time is None
    assert job.next_run_time is not None  # first fire shortly after leadership


def test_disabled_definition_is_not_scheduled(monkeypatch):
    assert _schedule(monkeypatch, [_row(enabled=False)]) == []


def test_cron_definition_is_skipped_not_fatal(monkeypatch):
    assert _schedule(monkeypatch, [_row(schedule_kind=EnumTaskScheduleKind.cron)]) == []


def test_bad_schedule_expr_is_skipped_not_fatal(monkeypatch):
    assert _schedule(monkeypatch, [_row(schedule_expr="every hour")]) == []
    assert _schedule(monkeypatch, [_row(schedule_expr=None)]) == []
    assert _schedule(monkeypatch, [_row(schedule_expr="0")]) == []
    assert _schedule(monkeypatch, [_row(schedule_expr="-1")]) == []


def test_unseeded_catalog_schedules_nothing(monkeypatch):
    assert _schedule(monkeypatch, []) == []


# ---------------------------------------------------------------------------
# Pure-read pin on the overview GET handler (AST: module is not importable
# without full deployment env)
# ---------------------------------------------------------------------------


def _handler_node():
    tree = ast.parse(_CONTROLLER.read_text())
    for node in tree.body:
        if (
            isinstance(node, ast.FunctionDef)
            and node.name == "core_api_metrics_overview_get"
        ):
            return node
    raise AssertionError("core_api_metrics_overview_get not found")


def test_overview_get_is_a_pure_read():
    node = _handler_node()
    names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
    attrs = {n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)}
    # the retired lazy-refresh machinery must not come back
    assert "TaskTimeoutTracker" not in names
    assert "get_core_api_metrics_overview" not in names
    assert "timed_out" not in attrs
    assert "commit" not in attrs
    assert "delete" not in attrs
    # and it must still read the cached overview row
    assert "CoreApiMetricsModel" in names


def test_metrics_recompute_no_longer_defined_in_controller():
    # get_core_api_metrics_overview moved to metrics_utils (lean import path
    # for the worker); a reintroduced copy in the controller would drift.
    tree = ast.parse(_CONTROLLER.read_text())
    defined = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
    assert "get_core_api_metrics_overview" not in defined
