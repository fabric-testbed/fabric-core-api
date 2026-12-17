"""Aggregate worker/queue health for operators (W5b).

W5a answered "is this container's worker alive and working?" for the container
healthcheck. This answers the questions a human asks next, across the whole
cluster: which replicas are up, which one is leading, how deep the queues are,
how long the oldest un-finished work has been waiting, and how much has gone to
dead-letter.

The numbers come from the lean ``database/worker_health_ops`` collector, shared
verbatim with the worker's gauge log lines — one definition of "queue depth",
so a graph and a log line can never disagree.

**Aggregates only.** Per-job listing and mutation are W2's ``/admin/jobs``;
this endpoint must not grow into it.
"""

from swagger_server.api_logger import consoleLogger
from swagger_server.database.worker_health_ops import collect_worker_health
from swagger_server.models.admin_worker_health import AdminWorkerHealth  # noqa: E501
from swagger_server.models.admin_worker_health_domain_events import (
    AdminWorkerHealthDomainEvents,
)
from swagger_server.models.admin_worker_health_job_queue import (
    AdminWorkerHealthJobQueue,
)
from swagger_server.models.admin_worker_health_one import AdminWorkerHealthOne
from swagger_server.models.admin_worker_health_outbox import AdminWorkerHealthOutbox
from swagger_server.models.admin_worker_health_replica import AdminWorkerHealthReplica
from swagger_server.models.admin_worker_health_service_tokens import (
    AdminWorkerHealthServiceTokens,
)
from swagger_server.response_code.admin_tasks_controller import _rfc3339
from swagger_server.response_code.cors_response import cors_200, cors_403, cors_500
from swagger_server.response_code.decorators import login_or_token_required
from swagger_server.response_code.people_utils import get_person_by_login_claims
from swagger_server.response_code.vouch_utils import IdSourceEnum

_PERMISSION_DETAILS = (
    "User does not have permission to view worker health: "
    "requires facility-operator role or a services token"
)


def _replica(entry: dict) -> AdminWorkerHealthReplica:
    replica = AdminWorkerHealthReplica()
    replica.worker_id = entry["worker_id"]
    replica.is_leader = entry["is_leader"]
    replica.consumer_alive = entry["consumer_alive"]
    replica.scheduler_alive = entry["scheduler_alive"]
    replica.last_seen = _rfc3339(entry["last_seen"])
    replica.started_at = _rfc3339(entry["started_at"])
    replica.leader_since = _rfc3339(entry["leader_since"])
    return replica


def _job_queue(entry: dict) -> AdminWorkerHealthJobQueue:
    jobs = AdminWorkerHealthJobQueue()
    jobs.queued = entry["queued"]
    jobs.claimed = entry["claimed"]
    jobs.succeeded = entry["succeeded"]
    jobs.failed = entry["failed"]
    jobs.dead_letter = entry["dead_letter"]
    jobs.oldest_queued_age_seconds = entry["oldest_queued_age_seconds"]
    return jobs


def _email_outbox(entry: dict) -> AdminWorkerHealthOutbox:
    outbox = AdminWorkerHealthOutbox()
    outbox.pending = entry["pending"]
    outbox.sending = entry["sending"]
    outbox.sent = entry["sent"]
    outbox.failed = entry["failed"]
    outbox.dead = entry["dead"]
    outbox.suppressed = entry["suppressed"]
    outbox.oldest_pending_age_seconds = entry["oldest_pending_age_seconds"]
    return outbox


def _domain_events(entry: dict) -> AdminWorkerHealthDomainEvents:
    events = AdminWorkerHealthDomainEvents()
    events.undispatched = entry["undispatched"]
    events.oldest_undispatched_age_seconds = entry["oldest_undispatched_age_seconds"]
    return events


def _service_tokens(entry: dict) -> AdminWorkerHealthServiceTokens:
    tokens = AdminWorkerHealthServiceTokens()
    tokens.expiring_within_30_days = entry["expiring_within_30_days"]
    tokens.expiring_within_60_days = entry["expiring_within_60_days"]
    tokens.expired_unrevoked = entry["expired_unrevoked"]
    return tokens


@login_or_token_required
def admin_worker_health_get() -> AdminWorkerHealth:  # noqa: E501
    """Get worker and queue health

    Get aggregate worker replica liveness and queue depth/backlog health # noqa: E501

    :rtype: AdminWorkerHealth
    """
    api_user, id_source = get_person_by_login_claims()
    if not (
        id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator()
    ):
        return cors_403(details=_PERMISSION_DETAILS)
    try:
        health = collect_worker_health()
        one = AdminWorkerHealthOne()
        one.replicas = [_replica(entry) for entry in health["replicas"]]
        one.replica_count = health["replica_count"]
        # None means NO replica is both leading and running a scheduler --
        # periodic work is not being scheduled by anyone. An empty string here
        # would read as "a leader named ''", so the null is load-bearing.
        one.leader = health["leader"]
        one.job_queue = _job_queue(health["job_queue"])
        one.email_outbox = _email_outbox(health["email_outbox"])
        one.domain_events = _domain_events(health["domain_events"])
        one.service_tokens = _service_tokens(health["service_tokens"])

        response = AdminWorkerHealth()
        response.results = [one]
        response.size = 1
        response.status = 200
        response.type = "admin_worker_health"
        # The nullable fields carry state: leader=null means nobody is
        # scheduling, and a null age means that backlog is empty. Preserve
        # those nulls even in compact (INDENT=0) responses.
        return cors_200(response_body=response, preserve_none=True)
    except Exception as exc:
        details = (
            "Oops! something went wrong with admin_worker_health_get(): {0}".format(exc)
        )
        consoleLogger.error(details)
        return cors_500(details=details)
