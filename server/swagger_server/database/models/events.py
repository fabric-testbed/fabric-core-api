import enum

from sqlalchemy.dialects.postgresql import JSONB

from swagger_server.database.db import db
from swagger_server.database.models.mixins import (
    BaseMixin,
    TimestampMixin,
    TrackingMixin,
)


# Enum for EmailOutbox status
class EnumEmailOutboxStatus(enum.Enum):
    pending = 0
    sending = 1
    sent = 2
    failed = 3
    dead = 4
    suppressed = 5


class DomainEvent(BaseMixin, db.Model):
    """
    DomainEvent - transactional record of a domain mutation (step 10a)
    (* denotes required)
    - actor_uuid - people uuid of who caused the event (null for system events)
    - dispatched_at - when the outbox dispatcher fanned this event out (null =
      not yet dispatched; the dispatcher's cursor)
    - * event_type - event vocabulary key (e.g. project_create,
      people_sshkey_expiry_30_day)
    - * id - primary key (BaseMixin)
    - idempotency_key - producer-supplied replay guard; unique when present
    - * occurred_at - timestamp the event occurred (DB server_default now())
    - payload_json - JSONB event payload; the optional ``email`` member is the
      outbox dispatch instruction (see response_code/email_outbox_utils.py)
    - * subject_type - what the event is about (people, projects, sshkeys, ...)
    - subject_uuid - uuid of the subject resource
    - * uuid - unique universal identifier

    Written by ``events_utils.emit_domain_event`` in the SAME transaction as
    the domain mutation (the helper only session.add()s; the caller's commit
    makes event + state atomic). Distinct from the ``core_api_events``
    analytics table, which is an API-facing metrics surface committed in its
    own transaction.

    No TimestampMixin: its created/modified defaults are evaluated once at
    import time (frozen per process), which is wrong for a high-churn event
    stream. occurred_at carries a real per-row server_default of now() instead.
    """

    query: db.Query
    __tablename__ = "domain_events"
    __allow_unmapped__ = True
    __table_args__ = (
        db.Index(
            "uq_domain_events_idempotency_key",
            "idempotency_key",
            unique=True,
            postgresql_where=db.text("idempotency_key IS NOT NULL"),
        ),
        db.Index(
            "ix_domain_events_dispatch",
            "occurred_at",
            postgresql_where=db.text("dispatched_at IS NULL"),
        ),
    )

    actor_uuid = db.Column(db.String(), nullable=True)
    dispatched_at = db.Column(db.DateTime(timezone=True), nullable=True)
    event_type = db.Column(db.String(), nullable=False)
    idempotency_key = db.Column(db.String(), nullable=True)
    occurred_at = db.Column(
        db.DateTime(timezone=True), server_default=db.func.now(), nullable=False
    )
    payload_json = db.Column(JSONB, nullable=True)
    subject_type = db.Column(db.String(), nullable=False)
    subject_uuid = db.Column(db.String(), nullable=True)
    uuid = db.Column(db.String(), primary_key=False, nullable=False)

    outbox_rows = db.relationship("EmailOutbox", backref="domain_event", lazy=True)


class EmailTemplate(BaseMixin, TimestampMixin, TrackingMixin, db.Model):
    """
    EmailTemplate - versioned notification templates (step 10a)
    (* denotes required)
    - * body_text - plain-text body; positional format placeholders
      {0}=project_info {1}=people_info {2}=sshkey_info (legacy EMAIL_TEMPLATES
      convention, preserved so migrated sends render byte-identically)
    - * created - timestamp created (TimestampMixin)
    - created_by_uuid - string (TrackingMixin)
    - * enabled - kill-switch; disabled templates suppress instead of send
    - * id - primary key (BaseMixin)
    - * key - unique template key (== the emitting event_type by convention)
    - metadata_json - JSONB free-form metadata
    - modified - timestamp modified (TimestampMixin)
    - modified_by_uuid - string (TrackingMixin)
    - * subject - subject line; same positional placeholders
    - * uuid - unique universal identifier
    - * version - bumped on operator edits (audit aid; not a history table)
    """

    query: db.Query
    __tablename__ = "email_templates"
    __allow_unmapped__ = True
    __table_args__ = (
        db.UniqueConstraint("key", name="constraint_email_templates_key"),
    )

    body_text = db.Column(db.String(), nullable=False)
    enabled = db.Column(
        db.Boolean, default=True, server_default=db.text("true"), nullable=False
    )
    key = db.Column(db.String(), nullable=False)
    metadata_json = db.Column(JSONB, nullable=True)
    subject = db.Column(db.String(), nullable=False)
    uuid = db.Column(db.String(), primary_key=False, nullable=False)
    version = db.Column(
        db.Integer(), default=1, server_default=db.text("1"), nullable=False
    )


class EmailOutbox(BaseMixin, db.Model):
    """
    EmailOutbox - rendered, deliverable email rows drained by the worker
    (step 10a) (* denotes required)
    - * attempts - delivery attempts so far (starts at 0)
    - * created_at - timestamp the row was created (DB server_default now())
    - dedupe_key - replay guard; unique when present, so a re-dispatched or
      re-emitted event cannot enqueue the same email twice
    - * domain_event_id - FK -> domain_events.id (every row is event-derived)
    - error_json - JSONB detail of the most recent failure or suppression
    - * id - primary key (BaseMixin)
    - * next_attempt_at - when pending rows become due; while ``sending`` it is
      the delivery lease expiry (a sending row past it is recovered to pending)
    - provider_msg_id - message id returned by the SMTP provider, when any
    - recipient_email - destination address (null only for suppressed rows
      whose recipient could not be resolved)
    - recipient_people_uuid - FabricPeople uuid of the recipient, when known
    - rendered_body / rendered_subject - rendered at dispatch time from the
      then-current EmailTemplate (null when suppression preceded rendering)
    - sent_at - timestamp of successful delivery
    - * status - [pending, sending, sent, failed, dead, suppressed]
    - * uuid - unique universal identifier

    No TimestampMixin (high-churn table); created_at carries a per-row
    server_default. Claiming is served by ix_email_outbox_claim
    (status, next_attempt_at) with FOR UPDATE SKIP LOCKED, so concurrent
    drains (leader fire vs admin run-now on another replica) never
    double-send.
    """

    query: db.Query
    __tablename__ = "email_outbox"
    __allow_unmapped__ = True
    __table_args__ = (
        db.Index(
            "uq_email_outbox_dedupe_key",
            "dedupe_key",
            unique=True,
            postgresql_where=db.text("dedupe_key IS NOT NULL"),
        ),
        db.Index("ix_email_outbox_claim", "status", "next_attempt_at"),
    )

    attempts = db.Column(
        db.Integer(), default=0, server_default=db.text("0"), nullable=False
    )
    created_at = db.Column(
        db.DateTime(timezone=True), server_default=db.func.now(), nullable=False
    )
    dedupe_key = db.Column(db.String(), nullable=True)
    domain_event_id = db.Column(
        db.Integer, db.ForeignKey("domain_events.id"), index=True, nullable=False
    )
    error_json = db.Column(JSONB, nullable=True)
    next_attempt_at = db.Column(
        db.DateTime(timezone=True), server_default=db.func.now(), nullable=False
    )
    provider_msg_id = db.Column(db.String(), nullable=True)
    recipient_email = db.Column(db.String(), nullable=True)
    recipient_people_uuid = db.Column(db.String(), nullable=True)
    rendered_body = db.Column(db.String(), nullable=True)
    rendered_subject = db.Column(db.String(), nullable=True)
    sent_at = db.Column(db.DateTime(timezone=True), nullable=True)
    status = db.Column(
        db.Enum(EnumEmailOutboxStatus),
        default=EnumEmailOutboxStatus.pending,
        nullable=False,
    )
    uuid = db.Column(db.String(), primary_key=False, nullable=False)
