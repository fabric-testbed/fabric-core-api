"""Domain-event emission (step 10a).

``emit_domain_event`` writes the event row into the CALLER's session and never
commits: the caller's own commit makes the event atomic with the domain state
it describes -- the whole point of the outbox pattern. If the mutation rolls
back, the event vanishes with it and no email can ever be sent for a change
that did not happen (the legacy inline sends could email about uncommitted or
crashed-after-commit state).

The optional ``email`` member of ``payload`` is the outbox dispatch
instruction consumed by ``email_outbox_utils.dispatch_domain_events``::

    {
        "template_key": "project_add_member",   # EmailTemplate.key
        "recipients": [{"email": "...", "people_uuid": "..."}],
        "context": {"project_info": "...", "people_info": "...",
                    "sshkey_info": "..."},      # legacy {0}/{1}/{2} slots
        "dedupe_key": "...",                    # optional replay guard base
        "promotional": false                     # gate on receive_promotional_email
    }

Events without an ``email`` member are valid -- they are dispatch no-ops kept
for the audit trail. This module deliberately imports only the DB layer so
producers anywhere (request handlers, worker tasks) can use it.
"""

import os
from uuid import uuid4

from sqlalchemy.dialects.postgresql import insert

from swagger_server.database.db import db
from swagger_server.database.models.events import DomainEvent

# subject_type vocabulary (mirrors the metricsLogger event families)
SUBJECT_PEOPLE = "people"
SUBJECT_PROJECTS = "projects"
SUBJECT_SSHKEYS = "sshkeys"


def emit_domain_event(
    event_type: str,
    subject_type: str,
    subject_uuid: str = None,
    actor_uuid: str = None,
    payload: dict = None,
    idempotency_key: str = None,
    session=None,
) -> DomainEvent:
    """Stage a DomainEvent in the caller's transaction (NO commit here).

    The caller MUST commit (or roll back) -- typically the very commit that
    persists the domain mutation the event describes. ``idempotency_key`` is
    enforced unique by a partial index, so a replayed producer surfaces as an
    IntegrityError on the caller's commit rather than a duplicate event.
    """
    event = DomainEvent(
        uuid=str(uuid4()),
        event_type=event_type,
        subject_type=subject_type,
        subject_uuid=subject_uuid,
        actor_uuid=actor_uuid,
        payload_json=payload,
        idempotency_key=idempotency_key,
    )
    (session if session is not None else db.session).add(event)
    return event


def emit_domain_event_idempotent(
    event_type: str,
    subject_type: str,
    idempotency_key: str,
    subject_uuid: str = None,
    actor_uuid: str = None,
    payload: dict = None,
    session=None,
) -> bool:
    """Stage a DomainEvent, silently skipping an already-emitted key (NO commit).

    For producers that legitimately re-observe the same fact -- e.g. the SSH
    key-expiry scan re-fires and re-finds the same key in the same warning
    window (step 10b). ``emit_domain_event`` would surface the replay as an
    IntegrityError, aborting the caller's WHOLE batch commit; this variant
    issues ``INSERT ... ON CONFLICT DO NOTHING`` against the idempotency-key
    partial index inside the caller's transaction instead, so replays are
    no-ops and fresh events in the same batch still commit. Returns True when
    the event was actually inserted. ``idempotency_key`` is required -- it IS
    the replay contract.
    """
    stmt = (
        insert(DomainEvent.__table__)
        .values(
            uuid=str(uuid4()),
            event_type=event_type,
            subject_type=subject_type,
            subject_uuid=subject_uuid,
            actor_uuid=actor_uuid,
            payload_json=payload,
            idempotency_key=idempotency_key,
        )
        .on_conflict_do_nothing(
            index_elements=["idempotency_key"],
            index_where=db.text("idempotency_key IS NOT NULL"),
        )
    )
    result = (session if session is not None else db.session).execute(stmt)
    return bool(result.rowcount)


def emit_project_email_event(
    event_type: str,
    fab_project,
    recipient,
    actor=None,
    session=None,
) -> DomainEvent:
    """Stage a project-mail DomainEvent in the caller's transaction (step 10c).

    Request-path replacement for the legacy inline ``send_fabric_email``
    sites: one call per (mutation, recipient), staged immediately before the
    commit that persists the mutation so event and state are atomic.
    ``template_key == event_type`` -- both name the legacy EMAIL_TEMPLATES
    entry. Context strings byte-match the legacy wrapper's lookups
    ('<project.name> (<uuid>)' / '<display_name> (<uuid>)'); ``actor=None``
    renders as the service account, mirroring the legacy
    ``people_uuid=SERVICE_ACCOUNT_UUID`` sends. All project mail is
    promotional: dispatch suppresses it for recipients who set
    ``receive_promotional_email == False`` (SSH-key expiry warnings are the
    operational counterexample and stay promotional=False). No idempotency
    key: request mutations are single-shot, so a replayed emit SHOULD surface
    as a duplicate event rather than be silently swallowed.
    """
    if actor is None:
        actor_uuid = os.getenv("SERVICE_ACCOUNT_UUID")
        people_info = "FABRIC Service Account ({0})".format(actor_uuid)
    else:
        actor_uuid = str(actor.uuid)
        people_info = "{0} ({1})".format(actor.display_name, actor_uuid)
    return emit_domain_event(
        event_type=event_type,
        subject_type=SUBJECT_PROJECTS,
        subject_uuid=str(fab_project.uuid),
        actor_uuid=actor_uuid,
        payload={
            "email": {
                "template_key": event_type,
                "recipients": [
                    {
                        "email": recipient.preferred_email,
                        "people_uuid": str(recipient.uuid),
                    }
                ],
                "context": {
                    "project_info": "{0} ({1})".format(
                        fab_project.name, str(fab_project.uuid)
                    ),
                    "people_info": people_info,
                },
                "promotional": True,
            }
        },
        session=session,
    )
