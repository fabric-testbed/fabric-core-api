"""Person refresh job (step 13c) - the worker-owned replacement for the
login-path ``update_fabric_person`` sync refresh.

Job type ``person_refresh`` on the generic job_queue: enqueued from request
paths (check-cookie / whoami) when a person's ``updated`` stamp is stale,
singleton per person (resource_key = person uuid - the partial unique index
uq_job_queue_singleton collapses concurrent enqueues while one is active).

Deliberate semantics (confirmed step-13 plan decisions):

* The refresh body IS the legacy ``people_utils.update_fabric_person`` -
  COmanage reads (emails/roles/subs/org affiliations), project-role
  reconciliation, the token-holder membership check (which may delete a
  registry role and emit email), active recompute, and set_jupyterhub_role.
  Moving it here changes WHEN external writes happen (worker cadence), not
  what happens.
* The heavy chain (people_utils -> comanage_utils constructs the COmanage
  client at import) is imported at CALL time inside the handler - the 12a
  lazy pattern. This module stays import-lean so the worker can register the
  handler at boot without the COmanage client environment being touched.
* The handler runs ``update_fabric_person`` in strict mode. Substeps still keep
  the legacy log-and-return behavior for request-path callers, but they report
  failures to strict refresh so the consumer's retry/backoff/dead-letter applies
  instead of silently succeeding a partial refresh.
* The org-affiliation FK backfill (folded here from people_uuid_get, which
  used to re-fire COmanage on EVERY view of an unresolvable person) runs
  after the refresh and never raises - unresolvable stays NULL until the
  next refresh job, which is the cooldown the GET path lacked.
* Staleness (``person_is_stale``) keeps whoami's legacy compare against
  CORE_API_USER_UPDATE_FREQUENCY_IN_SECONDS, with one fix: a None ``updated``
  is simply stale (it used to force a sync refresh on EVERY call).
* A person whose refresh cannot succeed is NOT re-enqueued on every login.
  Strict mode raises before ``fab_person.updated`` is stamped, so a person who
  fails a substep stays stale forever; the singleton index only collapses
  duplicates while a job is queued/claimed, so once the job dead-letters the
  next request enqueues a fresh one and burns another five attempts.
  ``enqueue_person_refresh`` consults ``recent_dead_letter`` first and skips
  while a dead letter for that person is inside
  CORE_API_PERSON_REFRESH_DEAD_LETTER_COOLDOWN_SECONDS, which turns one job
  per login into one per cooldown. The dead_letter row is left alone: it is
  the operator's signal that this person needs attention.
* An upstream outage is not this person's defect (#328). When EVERY failed step
  failed on transport the handler raises TransientJobError, which defers the
  job without spending an attempt for up to a day. A data failure seen before
  the transport one keeps the normal budget, and the refresh stops at the first
  transport failure, so a defect behind the outage surfaces once it clears. The
  jobs still hold the singleton, so logins during the outage collapse onto them.

Lean module (at import): stdlib + db + job_queue_ops + the people model.
"""

import os
from datetime import datetime, timezone

from swagger_server.api_logger import consoleLogger
from swagger_server.database.db import db
from swagger_server.database.job_queue_ops import (
    TransientJobError,
    enqueue_job,
    recent_dead_letter,
)
from swagger_server.database.models.people import FabricPeople

PERSON_REFRESH_JOB_TYPE = "person_refresh"
# pushed into payload_json['lease_seconds'] (the project_mutation precedent);
# a refresh is a handful of COmanage reads plus small writes
PERSON_REFRESH_LEASE_SECONDS = 300

_DEFAULT_UPDATE_FREQUENCY_SECONDS = 60
# How long a dead-lettered refresh suppresses re-enqueue for that person. Must
# comfortably exceed one full attempt budget (5 attempts of exponential backoff
# from 60s is ~15 minutes) or the breaker never closes ahead of the treadmill.
_DEFAULT_DEAD_LETTER_COOLDOWN_SECONDS = 3600


def _update_frequency_seconds() -> int:
    return int(
        os.getenv(
            "CORE_API_USER_UPDATE_FREQUENCY_IN_SECONDS",
            _DEFAULT_UPDATE_FREQUENCY_SECONDS,
        )
    )


def _dead_letter_cooldown_seconds() -> int:
    return int(
        os.getenv(
            "CORE_API_PERSON_REFRESH_DEAD_LETTER_COOLDOWN_SECONDS",
            _DEFAULT_DEAD_LETTER_COOLDOWN_SECONDS,
        )
    )


def person_is_stale(fab_person) -> bool:
    """True when the person's COmanage mirror is due for a refresh.

    None ``updated`` counts as stale (the legacy whoami fallback treated it as
    refresh-every-call; here it becomes one enqueue that the singleton index
    collapses).
    """
    updated = getattr(fab_person, "updated", None)
    if updated is None:
        return True
    now = datetime.now(timezone.utc)
    return updated.timestamp() + _update_frequency_seconds() <= now.timestamp()


def enqueue_person_refresh(person_uuid: str, reason: str = None):
    """Enqueue a person_refresh job (collapse-safe; commits).

    Returns (job, created) from enqueue_job - created is False when an active
    job for this person already exists (the request path treats both the same),
    and also when a recent dead letter is holding the breaker open. Callers
    treat every not-created case identically: they serve local state.
    """
    cooldown_seconds = _dead_letter_cooldown_seconds()
    dead_lettered = recent_dead_letter(
        PERSON_REFRESH_JOB_TYPE,
        str(person_uuid),
        within_seconds=cooldown_seconds,
    )
    if dead_lettered is not None:
        consoleLogger.debug(
            "SKIP person_refresh: usr:{0} dead-lettered at {1} "
            "(reason={2}, cooldown={3}s)".format(
                person_uuid, dead_lettered.finished_at, reason, cooldown_seconds
            )
        )
        return dead_lettered, False
    job, created = enqueue_job(
        PERSON_REFRESH_JOB_TYPE,
        payload_json={
            "person_uuid": str(person_uuid),
            "reason": reason,
            "lease_seconds": PERSON_REFRESH_LEASE_SECONDS,
        },
        resource_key=str(person_uuid),
    )
    if created:
        consoleLogger.info(
            "ENQUEUE person_refresh: usr:{0} (reason={1})".format(person_uuid, reason)
        )
    return job, created


def person_refresh_job_handler(application, job) -> None:
    """Refresh one person's COmanage mirror (job_queue consumer handler).

    run_now_handler shape: raise for infrastructure problems (malformed
    payload, refresh did not complete) so the consumer records the failure
    with retry/backoff; a vanished person is a benign skip, not a failure.
    Runs inside process_one_job's app context.
    """
    payload = job.payload_json or {}
    person_uuid = payload.get("person_uuid")
    if not person_uuid:
        raise ValueError("person_refresh job {0} has no person_uuid".format(job.uuid))
    fab_person = FabricPeople.query.filter_by(uuid=person_uuid).one_or_none()
    if fab_person is None or not fab_person.co_person_id:
        consoleLogger.info(
            "person_refresh: usr:{0} missing or not enrolled - nothing to refresh".format(
                person_uuid
            )
        )
        return

    # the heavy chain constructs the COmanage client at import - imported at
    # CALL time (12a lazy pattern) so worker boot never touches it
    from swagger_server.response_code.comanage_utils import (
        IncompleteRefresh,
        recording_transport_failures,
        update_org_affiliation,
    )
    from swagger_server.response_code.people_utils import update_fabric_person

    stamp_before = fab_person.updated
    with recording_transport_failures() as transport_failed:
        try:
            refresh_ok = update_fabric_person(
                fab_person=fab_person, fail_on_partial=True
            )
        except IncompleteRefresh as exc:
            if set(exc.failed_steps) <= set(transport_failed):
                # cause first: sweeps and dead-letter rows truncate this text
                raise TransientJobError(
                    "{0}; {1}".format(next(iter(transport_failed.values())), exc)
                ) from exc
            raise
    if not refresh_ok or fab_person.updated == stamp_before:
        # Keep the stamp guard as a final backstop for unexpected legacy-style
        # failures; strict mode should raise before this branch on partial
        # refreshes.
        raise RuntimeError(
            "person_refresh: refresh did not complete for usr:{0}".format(person_uuid)
        )

    # org-affiliation FK backfill (from people_uuid_get): best-effort, never
    # raises - a sub-less/unresolvable org identity stays NULL until the next
    # refresh job rather than re-firing per GET
    if not fab_person.org_affiliation:
        try:
            update_org_affiliation(
                fab_person_id=fab_person.id, co_person_id=fab_person.co_person_id
            )
        except Exception as exc:
            db.session.rollback()
            consoleLogger.warning(
                "person_refresh: org-affiliation backfill failed for usr:{0} - {1}".format(
                    person_uuid, exc
                )
            )
