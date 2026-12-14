import os
import socket
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import text

from swagger_server.api_logger import consoleLogger
from swagger_server.database.advisory_lock import advisory_key
from swagger_server.database.db import db
from swagger_server.database.models.tasks import (
    EnumTaskRunStatus,
    TaskDefinition,
    TaskRun,
)
from swagger_server.response_code.auth_cache_utils import (
    refresh_public_signing_key_locked,
    refresh_token_revocation_list_locked,
)
from swagger_server.response_code.email_outbox_utils import process_email_outbox
from swagger_server.response_code.metrics_utils import get_core_api_metrics_overview
from swagger_server.response_code.sshkeys_utils import (
    deactivate_expired_keys,
    garbage_collect_expired_keys,
    ssh_key_expiry_check,
)

# Stable keys used to find TaskDefinitions independent of their display names.
SKE_SINGLETON_KEY = "ssh_key_expiry"
CAM_SINGLETON_KEY = "core_api_metrics"
SKM_SINGLETON_KEY = "ssh_key_maintenance"
PSK_SINGLETON_KEY = "public_signing_key"
TRL_SINGLETON_KEY = "token_revocation_list"
EMAIL_OUTBOX_SINGLETON_KEY = "email_outbox"
RECONCILER_SINGLETON_KEY = "operation_reconciler"
PROJECT_LIFECYCLE_SINGLETON_KEY = "project_lifecycle"

# Serializes SSH-key maintenance across the leader's scheduled fire and admin
# run-now jobs (which execute on ANY replica's consumer thread). The legacy
# maintenance functions commit per key, so the transaction-scoped
# pg_advisory_xact_lock CAM uses would be released at the first commit; a
# session-level lock on a dedicated connection is held for the whole run
# instead, and Postgres frees it if the holder dies mid-run.
SKM_MAINTENANCE_LOCK_KEY = advisory_key(
    "fabric-core-api/ssh-key-maintenance", "deactivate-gc"
)


def _worker_id() -> str:
    """Identify the worker process that ran a task (host:pid)."""
    return "{0}:{1}".format(socket.gethostname(), os.getpid())


def _run_recorded_task(app, singleton_key, task_fn, task_label):
    """Run ``task_fn`` inside an app context, recording a TaskRun around it.

    Shared persisted-run template for all worker task executors: insert a
    ``running`` row and commit BEFORE the work so the record survives a crash,
    roll back whatever a failing task left behind, then finalize the run to
    succeeded/failed and advance the definition's last_run_at on success. A
    missing TaskDefinition row is tolerated (the run is recorded with
    task_definition_id=None) so deploys that have not seeded the catalog keep
    working exactly as before.
    """
    worker_id = _worker_id()
    with app.app_context():
        definition = TaskDefinition.query.filter_by(
            singleton_key=singleton_key
        ).one_or_none()
        definition_id = definition.id if definition is not None else None

        run = TaskRun(
            uuid=str(uuid4()),
            task_definition_id=definition_id,
            status=EnumTaskRunStatus.running,
            worker_id=worker_id,
            started_at=datetime.now(timezone.utc),
        )
        db.session.add(run)
        db.session.commit()  # commit BEFORE the work so the row survives a failure
        run_id = run.id

        try:
            result = task_fn()
        except Exception as exc:
            # the task may leave a failed transaction; clear it before recording
            # the failure (the running-row was already committed above).
            db.session.rollback()
            _finalize_run(
                run_id, EnumTaskRunStatus.failed, error_json={"error": repr(exc)}
            )
            consoleLogger.error("%s task run id=%s failed: %s", task_label, run_id, exc)
            raise

        # a task returning a dict publishes it as the run's result_json
        # (step 12c: the reconciler's drift report); None keeps legacy behavior
        _finalize_run(
            run_id,
            EnumTaskRunStatus.succeeded,
            definition_id=definition_id,
            result_json=result if isinstance(result, dict) else None,
        )


def _run_task_recording_failures(app, singleton_key, task_fn, task_label):
    """Run ``task_fn`` inside an app context, recording a TaskRun ONLY on failure.

    Variant of ``_run_recorded_task`` for high-frequency tasks where success
    rows would swamp task_runs (TRL fires every 300s = 288 rows/day). Success
    still advances the definition's last_run_at (cheap single-column update,
    keeps /admin/tasks staleness observable); failures insert a complete
    ``failed`` TaskRun and re-raise, so they surface in /admin/task-runs and
    the scheduler/consumer exactly like fully recorded tasks.
    """
    worker_id = _worker_id()
    with app.app_context():
        definition = TaskDefinition.query.filter_by(
            singleton_key=singleton_key
        ).one_or_none()
        definition_id = definition.id if definition is not None else None
        started = datetime.now(timezone.utc)

        try:
            task_fn()
        except Exception as exc:
            # the task may leave a failed transaction; clear it before recording
            db.session.rollback()
            run = TaskRun(
                uuid=str(uuid4()),
                task_definition_id=definition_id,
                status=EnumTaskRunStatus.failed,
                worker_id=worker_id,
                started_at=started,
                finished_at=datetime.now(timezone.utc),
                error_json={"error": repr(exc)},
            )
            db.session.add(run)
            db.session.commit()
            consoleLogger.error("%s task run id=%s failed: %s", task_label, run.id, exc)
            raise

        if definition_id is not None:
            definition = db.session.get(TaskDefinition, definition_id)
            if definition is not None:
                definition.last_run_at = datetime.now(timezone.utc)
                db.session.commit()


def run_ske_task(app):
    """Emit SSH-key-expiry warning events, recording a TaskRun (step 10b).

    ``ssh_key_expiry_check`` became IDEMPOTENT when its direct SMTP sends moved
    to dedupe-keyed domain events (ON CONFLICT DO NOTHING on the idempotency
    key; the email outbox delivers each warning exactly once per window), so
    SKE finally joins PERIODIC_TASK_EXECUTORS: fire-at-boot safe, no more
    tracker-anchored first fire, and the last special-cased schedule in
    worker.py retires. Daily cadence (task_definitions schedule_expr, seeded
    from SKE_TIMEOUT_IN_SECONDS) -> full TaskRun recording.
    """
    _run_recorded_task(app, SKE_SINGLETON_KEY, ssh_key_expiry_check, "SKE")


def run_cam_task(app):
    """Recompute the Core API metrics overview, recording a TaskRun (step 9a).

    Worker-owned replacement for the retired lazy refresh inside the anonymous
    ``GET /core-api-metrics/overview`` (which raced concurrent requests into
    duplicate overview rows). Idempotent (full delete-and-recompute), so unlike
    SKE it needs no anchoring and is safe to fire at boot, on any cadence, or
    via admin run-now.
    """
    _run_recorded_task(app, CAM_SINGLETON_KEY, get_core_api_metrics_overview, "CAM")


def _ssh_key_maintenance():
    """Deactivate expired SSH keys, then garbage-collect deactivated ones.

    Order matters: deactivation first freshens the ``status`` field the bastion
    trusts, then GC removes keys whose deactivation is older than the
    ``SSH_GARBAGE_COLLECT_AFTER_DAYS`` window. Both steps are DB-only and
    idempotent. GC reads ``SSH_GARBAGE_COLLECT_AFTER_DAYS`` unguarded and
    raises if it is unset -- deliberately let that propagate so the fire is
    recorded as a failed TaskRun (deactivation has already run and committed
    by then, so the security-relevant half still happened).
    """
    connection = db.engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    try:
        connection.execute(
            text("SELECT pg_advisory_lock(:key)"), {"key": SKM_MAINTENANCE_LOCK_KEY}
        )
        try:
            deactivate_expired_keys()
            garbage_collect_expired_keys()
        finally:
            connection.execute(
                text("SELECT pg_advisory_unlock(:key)"),
                {"key": SKM_MAINTENANCE_LOCK_KEY},
            )
    finally:
        connection.close()


def run_skm_task(app):
    """Run SSH-key maintenance (deactivate + GC), recording a TaskRun (step 9b).

    Worker-owned replacement for the inline cleanup the bastion's
    ``GET /bastionkeys`` used to trigger on every poll (a side-effecting GET
    whose cleanup cadence was unbounded between bastion polls). Idempotent, so
    unlike SKE it needs no anchoring and is safe to fire at boot, on any
    cadence, or via admin run-now.
    """
    _run_recorded_task(app, SKM_SINGLETON_KEY, _ssh_key_maintenance, "SKM")


def run_psk_task(app):
    """Refresh the CM public-signing-key cache, recording a TaskRun (step 9c).

    Worker-owned replacement for the lazy refresh that ran inside token
    validation (two copies: decorators + vouch_utils, no single-flight). The
    refresh validates before it writes and never overwrites the stored key on
    a failed CM fetch (see auth_cache_utils). Idempotent -> fire-at-boot safe.
    Daily cadence (PSK_TIMEOUT_IN_SECONDS) -> full TaskRun recording.
    """
    _run_recorded_task(app, PSK_SINGLETON_KEY, refresh_public_signing_key_locked, "PSK")


def run_trl_task(app):
    """Refresh the token-revocation-list cache (step 9c), recording failures only.

    Worker-owned replacement for the lazy refresh inside is_token_revoked().
    TRL staleness is the fail-OPEN exposure window (revoked tokens accepted),
    so the cadence is tight (TRL_TIMEOUT_IN_SECONDS=300); at 288 fires/day,
    success TaskRuns would swamp task_runs -- only failures are recorded.
    Idempotent -> fire-at-boot safe.
    """
    _run_task_recording_failures(
        app, TRL_SINGLETON_KEY, refresh_token_revocation_list_locked, "TRL"
    )


def run_email_outbox_task(app):
    """Process the email outbox (step 10a), recording failures only.

    Dispatches committed domain events into rendered email_outbox rows, then
    drains due rows over SMTP with retry/backoff (see email_outbox_utils).
    Every phase claims rows FOR UPDATE SKIP LOCKED, so concurrent fires (the
    leader's schedule vs admin run-now on another replica) are safe without an
    advisory lock. Idempotent -> fire-at-boot safe. High frequency
    (EMAIL_OUTBOX_POLL_SECONDS) -> failures-only TaskRun recording; individual
    send failures are per-row outbox state, NOT task failures.
    """
    _run_task_recording_failures(
        app, EMAIL_OUTBOX_SINGLETON_KEY, process_email_outbox, "EMAIL_OUTBOX"
    )


# singleton_key -> executor for tasks the leader schedules GENERICALLY from
# enabled task_definitions rows (worker.add_periodic_definition_jobs). Only
# idempotent, fire-at-boot-safe tasks belong here -- which, as of step 10b
# (SKE's sends became dedupe-keyed outbox events), is EVERY worker task.
def run_operation_reconciler_task(app) -> None:
    """Report-only reconciler (RECONCILER_TIMEOUT_IN_SECONDS): full TaskRun
    recording - the returned drift report becomes the run's result_json."""
    from swagger_server.response_code.operation_reconciler import reconcile_operations

    _run_recorded_task(app, RECONCILER_SINGLETON_KEY, reconcile_operations, "RECONCILER")


def run_project_lifecycle_task(app) -> None:
    """Project lifecycle sweep (PROJECT_LIFECYCLE_TIMEOUT_IN_SECONDS): full
    TaskRun recording - the returned sweep counts become the run's result_json."""
    from swagger_server.response_code.project_lifecycle import project_lifecycle_sweep

    _run_recorded_task(app, PROJECT_LIFECYCLE_SINGLETON_KEY, project_lifecycle_sweep, "PROJECT_LIFECYCLE")


PERIODIC_TASK_EXECUTORS = {
    SKE_SINGLETON_KEY: run_ske_task,
    CAM_SINGLETON_KEY: run_cam_task,
    SKM_SINGLETON_KEY: run_skm_task,
    PSK_SINGLETON_KEY: run_psk_task,
    TRL_SINGLETON_KEY: run_trl_task,
    EMAIL_OUTBOX_SINGLETON_KEY: run_email_outbox_task,
    RECONCILER_SINGLETON_KEY: run_operation_reconciler_task,
    PROJECT_LIFECYCLE_SINGLETON_KEY: run_project_lifecycle_task,
}


def _finalize_run(run_id, status, error_json=None, definition_id=None, result_json=None):
    """Mark a run finished; on success, advance the definition's last_run_at."""
    finished = datetime.now(timezone.utc)
    run = db.session.get(TaskRun, run_id)
    if run is not None:
        run.status = status
        run.finished_at = finished
        if error_json is not None:
            run.error_json = error_json
        if result_json is not None:
            run.result_json = result_json
        db.session.commit()
    if definition_id is not None and status == EnumTaskRunStatus.succeeded:
        definition = db.session.get(TaskDefinition, definition_id)
        if definition is not None:
            definition.last_run_at = finished
            db.session.commit()
