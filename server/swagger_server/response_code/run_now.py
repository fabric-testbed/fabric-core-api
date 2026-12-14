"""Run-now execution contract for POST /admin/tasks/{name}/runs (step 8c-2).

The admin API enqueues a durable ``job_queue`` job of type ``RUN_NOW_JOB_TYPE``
whose payload carries the task's ``singleton_key``; any worker replica's
consumer may claim it, and ``run_now_handler`` dispatches to the executor
registered in ``TASK_EXECUTORS``. The enqueue is a singleton per task
(``resource_key=singleton_key``), so repeated run-now requests while a run is
already queued/claimed return the pending job instead of duplicating work.
The payload also carries a task-aware ``lease_seconds`` so stale-lease recovery
does not requeue a non-idempotent task while it is still expected to be running.

Run-now deliberately works even when the TaskDefinition is disabled: it is an
explicit admin one-off, and the only immediate-execution path (the leader-gated
scheduler reads ``enabled`` only at leadership start, so a re-enable needs a
worker restart to take effect).
"""

from swagger_server.response_code.task_monitor import (
    CAM_SINGLETON_KEY,
    EMAIL_OUTBOX_SINGLETON_KEY,
    PROJECT_LIFECYCLE_SINGLETON_KEY,
    PSK_SINGLETON_KEY,
    RECONCILER_SINGLETON_KEY,
    SKE_SINGLETON_KEY,
    SKM_SINGLETON_KEY,
    TRL_SINGLETON_KEY,
    run_cam_task,
    run_email_outbox_task,
    run_operation_reconciler_task,
    run_project_lifecycle_task,
    run_psk_task,
    run_ske_task,
    run_skm_task,
    run_trl_task,
)

# job_queue job_type produced by POST /admin/tasks/{name}/runs.
RUN_NOW_JOB_TYPE = "run_task"

# singleton_key -> executor(application). Executors MUST raise on failure so
# the consumer records it (retry/backoff/dead-letter), and SHOULD record their
# own TaskRun (all _run_recorded_task-based executors do; TRL and the email
# outbox record failures only) so run-now fires show up in /admin/task-runs.
# Run-now deliberately works even when a TaskDefinition is disabled; scheduled
# periodic fires use task_monitor.PERIODIC_TASK_EXECUTORS and honor enabled rows.
TASK_EXECUTORS = {
    SKE_SINGLETON_KEY: run_ske_task,
    CAM_SINGLETON_KEY: run_cam_task,
    SKM_SINGLETON_KEY: run_skm_task,
    PSK_SINGLETON_KEY: run_psk_task,
    TRL_SINGLETON_KEY: run_trl_task,
    EMAIL_OUTBOX_SINGLETON_KEY: run_email_outbox_task,
    RECONCILER_SINGLETON_KEY: run_operation_reconciler_task,
    PROJECT_LIFECYCLE_SINGLETON_KEY: run_project_lifecycle_task,
}


def run_now_handler(application, job) -> None:
    """job_queue handler for RUN_NOW_JOB_TYPE jobs (raises on failure)."""
    payload = job.payload_json or {}
    singleton_key = payload.get("singleton_key")
    executor = TASK_EXECUTORS.get(singleton_key)
    if executor is None:
        raise ValueError(
            "no run-now executor registered for singleton_key={0!r}".format(
                singleton_key
            )
        )
    executor(application)
