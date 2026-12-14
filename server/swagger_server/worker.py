#!/usr/bin/env python3
"""Background task worker for the FABRIC Core API.

Runs the periodic worker tasks in a dedicated, leader-elected worker process
whose lifecycle is the worker container's -- NOT inside a uWSGI request
worker. This replaces the legacy unauthenticated ``GET /start`` route, which
spawned a daemon thread on a random 1-of-8 uWSGI worker and was silently
killed by ``max-requests`` recycling (leaving the ``value='running'`` flag set
so it never restarted until a manual DB reset).

Every periodic task is scheduled GENERICALLY from its enabled
``task_definitions`` row (step 9a's loop). All registered tasks are idempotent
and fire-at-boot safe -- including, as of step 10b, the SSH-key-expiry check:
its direct SMTP sends became dedupe-keyed domain events delivered exactly once
per warning window by the email outbox, which retired the last special case
(the tracker-anchored SKE first fire that steps 7-9 carried to avoid re-sent
mail on every restart).

HA via single-leader election (step 8): the worker may run more than one
replica, but only the one holding the ``pg_try_advisory_lock`` leadership lock
runs the scheduler -- standbys wait and take over when the leader's DB
connection drops (crash) or releases (clean shutdown). The advisory lock also
remains a safety net against an accidentally-scaled deployment
double-scheduling.

Two responsibilities split by leadership (step 8c):

  * Leader-gated scheduler -- every enabled ``task_definitions`` row with a
    registered periodic executor (step 9a), plus the ``job_queue`` stale-lease
    recovery sweep and the retention GC (step 8c-3). Exactly one replica runs
    these.
  * job_queue *consumer* -- runs on EVERY replica in a background thread, NOT
    gated by leadership. Multiple replicas claim work concurrently via
    ``FOR UPDATE SKIP LOCKED`` without double-claiming (that is the whole point
    of the queue), so scaling out adds throughput. Only the periodic *enqueue*
    (the scheduler) needs to be a singleton, not the *consumption*.
"""

import os
import signal
import socket
import threading
from datetime import datetime, timedelta, timezone

from apscheduler.events import EVENT_SCHEDULER_STARTED
from apscheduler.schedulers.blocking import BlockingScheduler

from swagger_server.api_logger import consoleLogger
from swagger_server.database.advisory_lock import AdvisoryLeaderLock, worker_leader_key
from swagger_server.database.db import db
from swagger_server.database.job_queue_ops import (
    claim_job,
    TransientJobError,
    defer_job,
    fail_job,
    recover_stale_leases,
    succeed_job,
)
from swagger_server.database.models.tasks import EnumTaskScheduleKind, TaskDefinition
from swagger_server.database.retention import (
    purge_expired_domain_events,
    purge_expired_jobs,
    purge_expired_operations,
    purge_expired_outbox_rows,
    purge_expired_task_runs,
)
from swagger_server.database.worker_health_ops import (
    collect_worker_health,
    gauge_line,
)
from swagger_server.database.worker_heartbeat_ops import (
    delete_heartbeat,
    heartbeat_seconds,
    purge_stale_heartbeats,
    record_heartbeat,
)
from swagger_server.response_code.operations_utils import recover_expired_operations
from swagger_server.response_code.task_monitor import PERIODIC_TASK_EXECUTORS
from swagger_server.response_code.run_now import RUN_NOW_JOB_TYPE, run_now_handler
from swagger_server.response_code.quotas_operations import (
    QUOTAS_JOB_TYPE,
    quotas_job_handler,
)
from swagger_server.response_code.project_create_saga import (
    PROJECT_CREATE_JOB_TYPE,
    project_create_job_handler,
)
from swagger_server.response_code.project_mutations import (
    PROJECT_MUTATION_JOB_TYPE,
    project_mutation_job_handler,
)
from swagger_server.response_code.person_refresh import (
    PERSON_REFRESH_JOB_TYPE,
    person_refresh_job_handler,
)

STALE_LEASE_JOB_ID = "job_queue_stale_lease_recovery"
RETENTION_SWEEP_JOB_ID = "retention_gc"
HEALTH_GAUGE_JOB_ID = "worker_health_gauge"
# First fires land this long after leadership is won rather than immediately --
# avoids hammering the task fleet on a crash-looping worker.
_OVERDUE_START_DELAY_SECONDS = 300
# How often a standby (non-leader) replica re-attempts to acquire leadership.
_DEFAULT_STANDBY_POLL_SECONDS = 30
# How often the job_queue consumer polls for claimable work when the queue is
# empty (it drains back-to-back while work is available).
_DEFAULT_CONSUMER_POLL_SECONDS = 5
# How often the leader sweeps job_queue for expired leases to recover.
_DEFAULT_STALE_LEASE_SWEEP_SECONDS = 60
# How often the leader runs the retention GC that deletes expired task_runs
# history and terminal job_queue rows (see database/retention.py).
_DEFAULT_RETENTION_SWEEP_SECONDS = 86400
# How often the leader logs a worker/queue health gauge line (W5b). Five
# minutes: frequent enough to see a queue wedge inside one shift, sparse
# enough that the line stays readable in a tailed log.
_DEFAULT_HEALTH_GAUGE_SECONDS = 300
# The gauge's first fire; short, because an empty first reading is the
# baseline everything after it is read against.
_GAUGE_START_DELAY_SECONDS = 60
# Grace period for the consumer thread to stop when the worker is shutting down.
_CONSUMER_JOIN_TIMEOUT_SECONDS = 30
# Same, for the heartbeat thread. Shorter: it only ever waits on the shutdown
# event or a single-row write.
_HEARTBEAT_JOIN_TIMEOUT_SECONDS = 10

# job_type -> handler(application, job) callable. Handlers run inside an active
# Flask app context; they may use db.session and MUST raise on failure (the
# consumer records success/failure and applies retry/backoff/dead-letter). The
# run-now dispatcher (step 8c-2) is registered below; POST /admin/tasks/{name}/runs
# is the producer.
JOB_HANDLERS: dict = {}


def register_job_handler(job_type, handler) -> None:
    """Register the callable that runs ``job_queue`` jobs of ``job_type``."""
    JOB_HANDLERS[job_type] = handler


# POST /admin/tasks/{name}/runs enqueues RUN_NOW_JOB_TYPE jobs; dispatch them to
# the executor registered for the task's singleton_key (see run_now.py).
register_job_handler(RUN_NOW_JOB_TYPE, run_now_handler)
register_job_handler(QUOTAS_JOB_TYPE, quotas_job_handler)
register_job_handler(PROJECT_CREATE_JOB_TYPE, project_create_job_handler)
register_job_handler(PROJECT_MUTATION_JOB_TYPE, project_mutation_job_handler)
register_job_handler(PERSON_REFRESH_JOB_TYPE, person_refresh_job_handler)


def stale_lease_sweep_seconds() -> int:
    """Seconds between leader sweeps that recover expired job_queue leases."""
    return int(
        os.getenv(
            "WORKER_STALE_LEASE_SWEEP_SECONDS", _DEFAULT_STALE_LEASE_SWEEP_SECONDS
        )
    )


def run_stale_lease_sweep(application) -> None:
    """Recover job_queue leases and fabric_operations whose holder died
    mid-run (leader-gated)."""
    with application.app_context():
        recovered = recover_stale_leases()
        operations = recover_expired_operations()
    if recovered:
        consoleLogger.info(
            "Core API job_queue stale-lease sweep recovered %d lease(s)",
            len(recovered),
        )
    if any(operations.values()):
        consoleLogger.info(
            "Core API operations sweep moved %d running row(s) to "
            "needs_reconciliation and failed %d expired pending row(s)",
            operations["reconciliation"],
            operations["expired_pending"],
        )


def add_stale_lease_job(scheduler, application) -> None:
    """Add the leader-gated job_queue stale-lease recovery sweep to a scheduler."""
    scheduler.add_job(
        func=run_stale_lease_sweep,
        trigger="interval",
        seconds=stale_lease_sweep_seconds(),
        args=(application,),
        id=STALE_LEASE_JOB_ID,
        name="job_queue stale-lease recovery",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=None,
    )


def retention_sweep_seconds() -> int:
    """Seconds between leader retention-GC sweeps (task_runs + job_queue)."""
    return int(
        os.getenv("WORKER_RETENTION_SWEEP_SECONDS", _DEFAULT_RETENTION_SWEEP_SECONDS)
    )


def run_retention_sweep(application) -> None:
    """Delete expired task_runs / job_queue / outbox / event rows (leader-gated).

    Order matters for the last two: outbox rows purge first so domain_events
    whose final row was just collected become eligible in the same sweep.
    """
    with application.app_context():
        purged_runs = purge_expired_task_runs()
        purged_jobs = purge_expired_jobs()
        purged_outbox = purge_expired_outbox_rows()
        purged_events = purge_expired_domain_events()
        purged_operations = purge_expired_operations()
        # Heartbeats of replicas that stopped beating (crashed, or scaled
        # down without a clean exit). Uses the same staleness window readers
        # use, so a row is never collected while anything would still have
        # trusted it.
        purged_heartbeats = purge_stale_heartbeats()
    if (
        purged_runs
        or purged_jobs
        or purged_outbox
        or purged_events
        or purged_operations
        or purged_heartbeats
    ):
        consoleLogger.info(
            "Core API retention sweep purged %d task_run row(s), %d "
            "job_queue row(s), %d email_outbox row(s), %d "
            "domain_event row(s), %d fabric_operations row(s), and %d "
            "worker_heartbeat row(s)",
            purged_runs,
            purged_jobs,
            purged_outbox,
            purged_events,
            purged_operations,
            purged_heartbeats,
        )


def add_retention_job(scheduler, application) -> None:
    """Add the leader-gated task_runs/job_queue retention GC to a scheduler.

    The first fire lands shortly after leadership is won rather than one full
    (default: daily) interval later, so workers restarted more often than the
    interval still collect garbage; the sweep is cheap and idempotent.
    """
    scheduler.add_job(
        func=run_retention_sweep,
        trigger="interval",
        seconds=retention_sweep_seconds(),
        next_run_time=datetime.now(timezone.utc)
        + timedelta(seconds=_OVERDUE_START_DELAY_SECONDS),
        args=(application,),
        id=RETENTION_SWEEP_JOB_ID,
        name="task_runs/job_queue retention GC",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=None,
    )


def health_gauge_seconds() -> int:
    """Seconds between leader-gated worker/queue gauge log lines."""
    return int(os.getenv("WORKER_HEALTH_GAUGE_SECONDS", _DEFAULT_HEALTH_GAUGE_SECONDS))


def run_health_gauge(application) -> None:
    """Log one flat gauge line of worker/queue health (leader-gated, W5b).

    The log half of the W5 decision (expose and log; no alerting). Its own
    interval rather than a ride on an existing sweep: the retention GC runs
    daily and the stale-lease sweep every minute, and neither cadence was
    chosen for observability.

    Defensive: a gauge that raises must not take down the scheduler it is
    reporting on.
    """
    try:
        with application.app_context():
            health = collect_worker_health()
        consoleLogger.info("Core API worker health %s", gauge_line(health))
    except Exception as exc:
        consoleLogger.error("Core API worker health gauge failed: %s", exc)


def add_health_gauge_job(scheduler, application) -> None:
    """Add the leader-gated health gauge to a scheduler."""
    scheduler.add_job(
        func=run_health_gauge,
        trigger="interval",
        seconds=health_gauge_seconds(),
        next_run_time=datetime.now(timezone.utc)
        + timedelta(seconds=_GAUGE_START_DELAY_SECONDS),
        args=(application,),
        id=HEALTH_GAUGE_JOB_ID,
        name="worker/queue health gauge",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=None,
    )


def _periodic_definition_rows(application):
    """Fetch (singleton_key, enabled, schedule_kind, schedule_expr, name) rows
    for every task_definition with a registered periodic executor."""
    with application.app_context():
        definitions = (
            TaskDefinition.query.filter(
                TaskDefinition.singleton_key.in_(PERIODIC_TASK_EXECUTORS.keys())
            )
            .order_by(TaskDefinition.id.asc())
            .all()
        )
        return [
            (d.singleton_key, bool(d.enabled), d.schedule_kind, d.schedule_expr, d.name)
            for d in definitions
        ]


def add_periodic_definition_jobs(scheduler, application) -> None:
    """Schedule every enabled task_definition with a registered executor (9a).

    The generic leader-scheduled path for idempotent interval tasks: the
    catalog row supplies enabled/schedule_expr, PERIODIC_TASK_EXECUTORS
    supplies the callable. As of step 10b, SKE is in this same registry because
    its direct SMTP sends moved to dedupe-keyed outbox events. Rows that are
    disabled, non-interval, or carry an unparsable schedule_expr are skipped
    with a log line rather than failing leadership; an unseeded catalog
    schedules nothing (the seed is part of the deploy runbook). Like the
    maintenance sweeps, the first fire lands shortly after leadership is won --
    safe because only idempotent tasks belong in the registry.
    """
    for (
        singleton_key,
        enabled,
        schedule_kind,
        schedule_expr,
        name,
    ) in _periodic_definition_rows(application):
        if not enabled:
            consoleLogger.info(
                "Core API task worker: task_definition %s disabled; not scheduling",
                singleton_key,
            )
            continue
        if schedule_kind is not EnumTaskScheduleKind.interval:
            consoleLogger.error(
                "Core API task worker: task_definition %s has unsupported "
                "schedule_kind=%s; not scheduling",
                singleton_key,
                getattr(schedule_kind, "name", schedule_kind),
            )
            continue
        try:
            interval_seconds = int(schedule_expr)
        except (TypeError, ValueError):
            consoleLogger.error(
                "Core API task worker: task_definition %s has non-integer "
                "schedule_expr=%r; not scheduling",
                singleton_key,
                schedule_expr,
            )
            continue
        if interval_seconds <= 0:
            consoleLogger.error(
                "Core API task worker: task_definition %s has non-positive "
                "schedule_expr=%r; not scheduling",
                singleton_key,
                schedule_expr,
            )
            continue
        scheduler.add_job(
            func=PERIODIC_TASK_EXECUTORS[singleton_key],
            trigger="interval",
            seconds=interval_seconds,
            next_run_time=datetime.now(timezone.utc)
            + timedelta(seconds=_OVERDUE_START_DELAY_SECONDS),
            args=(application,),
            id="task_definition:{0}".format(singleton_key),
            name=name or singleton_key,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=None,
        )
        consoleLogger.info(
            "Core API task worker scheduled task_definition %s every %ss",
            singleton_key,
            interval_seconds,
        )


class WorkerLiveness:
    """Shared, thread-safe view of what this replica is actually doing (W5a).

    The heartbeat needs three facts that live in three different places: the
    consumer thread object, the leader-gated scheduler, and the leadership flag
    the main loop owns. It cannot be written from the main thread, because the
    main thread BLOCKS inside ``scheduler.start()` for the whole time it leads
    -- a beat written there would stop exactly when leadership begins. So a
    third thread reads this object instead.
    """

    def __init__(self, consumer=None):
        self._lock = threading.Lock()
        self._consumer = consumer
        self._scheduler = None
        self._is_leader = False

    def set_consumer(self, consumer) -> None:
        with self._lock:
            self._consumer = consumer

    def set_scheduler_running(self, scheduler) -> None:
        """Record APScheduler's transition to RUNNING for this leader."""
        with self._lock:
            self._scheduler = scheduler
            self._is_leader = True

    def set_leader_starting(self) -> None:
        """Record lock ownership while APScheduler is still being constructed."""
        with self._lock:
            self._scheduler = None
            self._is_leader = True

    def clear_leader(self) -> None:
        with self._lock:
            self._scheduler = None
            self._is_leader = False

    def snapshot(self) -> tuple:
        """Return ``(is_leader, consumer_alive, scheduler_alive)`` right now."""
        with self._lock:
            consumer, scheduler, is_leader = (
                self._consumer,
                self._scheduler,
                self._is_leader,
            )
        consumer_alive = bool(consumer is not None and consumer.is_alive())
        scheduler_alive = bool(scheduler is not None and scheduler.running)
        return is_leader, consumer_alive, scheduler_alive


def run_heartbeat(application, liveness, shutdown, worker_id, poll=None) -> None:
    """Beat this replica's liveness row until ``shutdown`` is set.

    Runs on EVERY replica, leader and standby alike -- a standby that stopped
    beating is a replica that will never take over, which is worth seeing
    before the leader dies rather than after.

    Defensive like the consumer loop: a heartbeat write that raises must not
    kill the thread, or the failure to report becomes the failure it was
    supposed to report.
    """
    poll = heartbeat_seconds() if poll is None else poll
    consoleLogger.info(
        "Core API worker heartbeat started (worker_id=%s, every %ss)", worker_id, poll
    )
    first_successful_beat = True
    while not shutdown.is_set():
        is_leader, consumer_alive, scheduler_alive = liveness.snapshot()
        try:
            with application.app_context():
                record_heartbeat(
                    worker_id,
                    is_leader=is_leader,
                    consumer_alive=consumer_alive,
                    scheduler_alive=scheduler_alive,
                    reset_started_at=first_successful_beat,
                )
            first_successful_beat = False
        except Exception as exc:
            consoleLogger.error("Core API worker heartbeat write failed: %s", exc)
        shutdown.wait(poll)
    consoleLogger.info("Core API worker heartbeat stopped")


def standby_poll_seconds() -> int:
    """Seconds a standby waits between leadership-acquisition attempts."""
    return int(os.getenv("WORKER_STANDBY_POLL_SECONDS", _DEFAULT_STANDBY_POLL_SECONDS))


def consumer_poll_seconds() -> int:
    """Seconds the job_queue consumer waits when it finds no claimable work."""
    return int(
        os.getenv("WORKER_CONSUMER_POLL_SECONDS", _DEFAULT_CONSUMER_POLL_SECONDS)
    )


def _worker_identity() -> str:
    """Identify this worker process as ``host:pid`` for job_queue leases."""
    return "{0}:{1}".format(socket.gethostname(), os.getpid())


def _engine_for(application):
    """Return the SQLAlchemy engine (db.engine needs an app context in FSA 3)."""
    with application.app_context():
        return db.engine


def process_one_job(application, worker_id) -> bool:
    """Claim and run at most one job_queue job. Return True if one was processed.

    Runs the whole claim -> dispatch -> finalize cycle in one app context.
    claim_job commits before the handler runs, so the row is protected by its
    lease (not a held row lock) while the handler works; a handler exception is
    rolled back and recorded via fail_job (retry/backoff, then dead-letter). A
    TransientJobError is rolled back the same way but deferred instead, leaving
    the job's attempt budget untouched.
    """
    with application.app_context():
        job = claim_job(worker_id)
        if job is None:
            return False
        job_id, job_type = job.id, job.job_type
        handler = JOB_HANDLERS.get(job_type)
        if handler is None:
            fail_job(
                job_id,
                error_json={"error": "no handler for job_type={0!r}".format(job_type)},
                worker_id=worker_id,
            )
            consoleLogger.error(
                "Core API job_queue: no handler for job_type=%r (job id=%s); "
                "marked failed",
                job_type,
                job_id,
            )
            return True
        try:
            handler(application, job)
            succeed_job(job_id, worker_id=worker_id)
            consoleLogger.info(
                "Core API job_queue: job id=%s type=%s succeeded", job_id, job_type
            )
        except TransientJobError as exc:
            db.session.rollback()
            deferred = defer_job(
                job_id, error_json={"error": repr(exc)}, worker_id=worker_id
            )
            consoleLogger.warning(
                "Core API job_queue: job id=%s type=%s %s: %s",
                job_id,
                job_type,
                "deferred" if deferred is not None else "lost its lease",
                exc,
            )
        except Exception as exc:
            db.session.rollback()  # the handler may have left a failed txn
            fail_job(job_id, error_json={"error": repr(exc)}, worker_id=worker_id)
            consoleLogger.error(
                "Core API job_queue: job id=%s type=%s failed: %s",
                job_id,
                job_type,
                exc,
            )
        return True


def run_job_consumer(application, shutdown, poll=None) -> None:
    """Drain job_queue on this replica until ``shutdown`` is set.

    Runs on EVERY replica (leader and standby): claiming is serialized by
    ``FOR UPDATE SKIP LOCKED``, so concurrent consumers never double-claim. A
    per-iteration error must not kill the thread, so the loop is defensive.
    """
    poll = consumer_poll_seconds() if poll is None else poll
    worker_id = _worker_identity()
    consoleLogger.info(
        "Core API job_queue consumer started (worker_id=%s, poll=%ss)",
        worker_id,
        poll,
    )
    while not shutdown.is_set():
        try:
            processed = process_one_job(application, worker_id)
        except Exception as exc:
            consoleLogger.error("Core API job_queue consumer iteration error: %s", exc)
            processed = False
        if not processed and not shutdown.is_set():
            shutdown.wait(poll)
    consoleLogger.info("Core API job_queue consumer stopped")


def run_scheduler_as_leader(application, leader_lock, shutdown, liveness=None) -> None:
    """Block as the elected leader: run the leader-gated scheduler until shutdown.

    Every periodic task is scheduled generically from its enabled
    task_definitions row (step 9a's loop; SKE included as of step 10b -- its
    dedupe-keyed outbox events made it idempotent, retiring the
    tracker-anchored special case). The stale-lease sweep and retention GC are
    independent maintenance, scheduled regardless of the task catalog.
    """
    scheduler = BlockingScheduler(timezone="UTC")
    consoleLogger.info("Core API task worker starting leader-gated scheduler")
    add_stale_lease_job(scheduler, application)
    add_retention_job(scheduler, application)
    add_health_gauge_job(scheduler, application)
    add_periodic_definition_jobs(scheduler, application)
    # Lock ownership is reported by main() immediately after try_acquire().
    # Scheduler liveness is a separate fact reported by APScheduler's own
    # STARTED event. BaseScheduler.start() flips state to RUNNING and dispatches
    # this event before BlockingScheduler enters _main_loop, so the listener
    # never guesses from a pre-start line. The probe gives the lock holder a
    # bounded DB-stamped startup grace; a pre-start stall becomes unhealthy
    # after that grace instead of masquerading as a standby forever.
    if liveness is not None:
        scheduler.add_listener(
            lambda _event: liveness.set_scheduler_running(scheduler),
            EVENT_SCHEDULER_STARTED,
        )
    # Let the signal handler stop the BlockingScheduler, which unblocks start().
    shutdown.on_shutdown = scheduler
    try:
        # A signal can arrive after leadership is won but before start() blocks;
        # at that point scheduler.running is still False so the handler can't
        # stop it. Re-check here so we never enter an unstoppable start().
        if not shutdown.is_set():
            scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        scheduler.shutdown(wait=False)
    finally:
        shutdown.on_shutdown = None
        if liveness is not None:
            liveness.clear_leader()


class _ShutdownSignal:
    """A SIGTERM/SIGINT-aware event plus a scheduler to stop on signal."""

    def __init__(self):
        self._event = threading.Event()
        self.on_shutdown = None  # set to the running scheduler while leading

    def is_set(self) -> bool:
        return self._event.is_set()

    def set(self) -> None:
        """Set the shutdown event directly (no signal-received log line)."""
        self._event.set()

    def wait(self, timeout) -> bool:
        return self._event.wait(timeout)

    def trigger(self, signum, _frame=None) -> None:
        consoleLogger.info(
            "Core API task worker received signal %s; shutting down", signum
        )
        self._event.set()
        scheduler = self.on_shutdown
        if scheduler is not None and scheduler.running:
            scheduler.shutdown(wait=False)


def main() -> None:
    # Imported lazily so importing this module (e.g. from the test suite) does
    # not build the Connexion/Flask app or load the OpenAPI spec.
    from swagger_server.__main__ import app

    shutdown = _ShutdownSignal()
    signal.signal(signal.SIGTERM, shutdown.trigger)
    signal.signal(signal.SIGINT, shutdown.trigger)

    # The job_queue consumer runs on every replica, independent of leadership.
    consumer = threading.Thread(
        target=run_job_consumer,
        args=(app, shutdown),
        name="job-queue-consumer",
        daemon=True,
    )
    consumer.start()

    # Liveness beacon (W5a), also on every replica: a standby that stopped
    # beating will never take over, which is worth seeing before the leader
    # dies rather than after.
    worker_id = _worker_identity()
    liveness = WorkerLiveness(consumer=consumer)
    heartbeat = threading.Thread(
        target=run_heartbeat,
        args=(app, liveness, shutdown, worker_id),
        name="worker-heartbeat",
        daemon=True,
    )
    heartbeat.start()

    leader_lock = AdvisoryLeaderLock(_engine_for(app), worker_leader_key())
    poll = standby_poll_seconds()
    try:
        while not shutdown.is_set():
            if not leader_lock.try_acquire():
                consoleLogger.info(
                    "Core API task worker on standby: another replica holds "
                    "leadership (advisory key=%s); retrying in %ss",
                    leader_lock.key,
                    poll,
                )
                shutdown.wait(poll)
                continue
            # The advisory lock is already held here. Report that fact before
            # building APScheduler's job catalog; a bounded DB-stamped startup
            # grace distinguishes ordinary construction from a lock holder
            # stalled before EVENT_SCHEDULER_STARTED.
            liveness.set_leader_starting()
            consoleLogger.info(
                "Core API task worker acquired leadership (advisory key=%s)",
                leader_lock.key,
            )
            run_scheduler_as_leader(app, leader_lock, shutdown, liveness=liveness)
            # The scheduler only returns on shutdown -- stop the leader loop.
            break
    finally:
        shutdown.set()  # stop the consumer and heartbeat threads if we are exiting
        leader_lock.release()
        consumer.join(timeout=_CONSUMER_JOIN_TIMEOUT_SECONDS)
        heartbeat.join(timeout=_HEARTBEAT_JOIN_TIMEOUT_SECONDS)
        # Leave no phantom replica behind on a clean exit. Best-effort by
        # nature: a crashed worker never reaches this, which is exactly why
        # readers gate on freshness rather than on the row existing.
        try:
            with app.app_context():
                delete_heartbeat(worker_id)
        except Exception as exc:
            consoleLogger.error(
                "Core API worker heartbeat cleanup failed for %s: %s", worker_id, exc
            )
        consoleLogger.info("Core API task worker released leadership; exiting")


if __name__ == "__main__":
    main()
