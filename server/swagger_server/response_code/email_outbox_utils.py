"""Email outbox engine (step 10a): dispatch committed domain events into
rendered email_outbox rows, then drain due rows over SMTP with retry/backoff.

Replaced the legacy inline-SMTP-in-request-thread sends (SKE converted in
10b, the project/personnel producers in 10c -- nothing sends from the request
path any more). Three phases, all safe under concurrent execution (leader scheduled
fire vs admin run-now on another replica) WITHOUT an advisory lock, because
every row is claimed with FOR UPDATE SKIP LOCKED:

  1. ``dispatch_domain_events`` -- claim undispatched domain_events, fan each
     out to rendered outbox rows per the event payload's ``email`` instruction
     (see events_utils), and stamp ``dispatched_at`` in the SAME transaction,
     so a crash mid-dispatch re-dispatches the whole event and the per-row
     ``dedupe_key`` (partial unique + ON CONFLICT DO NOTHING) swallows the
     rows that already made it.
  2. ``recover_expired_sends`` -- rows stuck in ``sending`` past their
     delivery lease (worker died mid-send) go back to ``failed``-retryable,
     or ``dead`` once attempts are exhausted. The claim consumed an attempt,
     so a poison row that crashes the sender cannot loop forever.
  3. ``drain_email_outbox`` -- claim due pending/failed rows (lease =
     status ``sending`` + ``next_attempt_at`` pushed out), COMMIT, then send
     with NO open DB transaction (Phase-5 rule: never hold a transaction
     across SMTP), then record sent/failed/dead per row in a short commit.

Suppression (status ``suppressed``) is recorded, never silent: a missing or
disabled template, an unresolvable recipient, or -- for templates whose event
marked ``promotional: true`` -- a recipient with
``FabricPeople.receive_promotional_email == False``.

Failure semantics: the send helper RAISES so the outbox records and retries;
delivery is at-least-once with per-row dedupe (a crash between SMTP accept and
the ``sent`` commit re-sends that one row after the lease expires).

This module deliberately imports only the DB layer + smtplib so the worker and
tests can import it without deployment env.
"""

import os
import smtplib
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from uuid import uuid4

from sqlalchemy.dialects.postgresql import insert

from swagger_server.api_logger import consoleLogger, metricsLogger
from swagger_server.database.db import db
from swagger_server.database.models.events import (
    DomainEvent,
    EmailOutbox,
    EmailTemplate,
    EnumEmailOutboxStatus,
)

# Register FabricPeople's string relationship targets for lean imports that do
# not go through swagger_server.__main__'s full model-import block.
from swagger_server.database.models.preferences import FabricPreferences  # noqa: F401
from swagger_server.database.models.profiles import FabricProfilesPeople  # noqa: F401
from swagger_server.database.models.sshkeys import FabricSshKeys  # noqa: F401
from swagger_server.database.models.people import FabricPeople

# Seconds an SMTP conversation may take before it is abandoned (the legacy
# sender had no timeout, so a hung SMTP host could pin the thread forever).
SMTP_SEND_TIMEOUT_SECONDS = 30

_DEFAULT_BATCH_SIZE = 25
_DEFAULT_MAX_ATTEMPTS = 5
_DEFAULT_BACKOFF_BASE_SECONDS = 300
_DEFAULT_SEND_LEASE_SECONDS = 300


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def outbox_batch_size() -> int:
    return int(os.getenv("EMAIL_OUTBOX_BATCH_SIZE", _DEFAULT_BATCH_SIZE))


def outbox_max_attempts() -> int:
    return int(os.getenv("EMAIL_OUTBOX_MAX_ATTEMPTS", _DEFAULT_MAX_ATTEMPTS))


def outbox_backoff_base_seconds() -> int:
    return int(
        os.getenv("EMAIL_OUTBOX_BACKOFF_BASE_SECONDS", _DEFAULT_BACKOFF_BASE_SECONDS)
    )


def outbox_send_lease_seconds() -> int:
    return int(
        os.getenv("EMAIL_OUTBOX_SEND_LEASE_SECONDS", _DEFAULT_SEND_LEASE_SECONDS)
    )


def send_rendered_email(*, to_email: str, subject: str, body: str) -> None:
    """Deliver one rendered email over SMTP. RAISES on any failure.

    Hardened replacement for the legacy ``core_api_send_email``: context-
    managed connection (no ``finally: server.quit()`` on a possibly-unbound
    name), a socket timeout, and errors PROPAGATE so the outbox can record
    the failure and schedule the retry instead of silently losing the mail.
    Reads SMTP_* env at call time (not import) so tests and config reloads
    see current values.
    """
    msg = MIMEMultipart()
    msg["From"] = os.getenv("SMTP_FROM_EMAIL")
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.add_header("Reply-To", os.getenv("SMTP_REPLY_TO_EMAIL"))
    msg.attach(MIMEText(body, "plain"))

    with smtplib.SMTP(
        os.getenv("SMTP_SERVER"),
        int(os.getenv("SMTP_PORT")),
        timeout=SMTP_SEND_TIMEOUT_SECONDS,
    ) as server:
        server.starttls()
        server.login(os.getenv("SMTP_USER"), os.getenv("SMTP_PASSWORD"))
        server.sendmail(os.getenv("SMTP_FROM_EMAIL"), to_email, msg.as_string())


def _render(template, context: dict):
    """Render subject/body with the legacy positional-placeholder convention."""
    slots = (
        context.get("project_info"),
        context.get("people_info"),
        context.get("sshkey_info"),
    )
    return template.subject.format(*slots), template.body_text.format(*slots)


def _recipient_opted_out(people_uuid) -> bool:
    if not people_uuid:
        return False
    person = FabricPeople.query.filter_by(uuid=people_uuid).one_or_none()
    return person is not None and person.receive_promotional_email is False


def _outbox_row_values(event, email, recipient, template):
    """Build the INSERT values for one (event, recipient) outbox row."""
    context = email.get("context") or {}
    recipient_email = recipient.get("email")
    people_uuid = recipient.get("people_uuid")
    dedupe_base = email.get("dedupe_key")
    dedupe_key = (
        "{0}:{1}".format(dedupe_base, people_uuid or recipient_email)
        if dedupe_base
        else None
    )

    status = EnumEmailOutboxStatus.pending
    error_json = None
    rendered_subject = rendered_body = None

    if template is None:
        status = EnumEmailOutboxStatus.suppressed
        error_json = {
            "reason": "template missing",
            "template_key": email.get("template_key"),
        }
    else:
        try:
            rendered_subject, rendered_body = _render(template, context)
        except Exception as exc:
            # a template that cannot str.format must suppress THIS row, not
            # poison the whole dispatch batch into an endless retry loop
            # (operator edits arrive via the 10d admin PATCH; it render-
            # validates before saving, so this is defense in depth)
            status = EnumEmailOutboxStatus.suppressed
            error_json = {
                "reason": "template render error",
                "error": repr(exc),
                "template_key": template.key,
            }
        else:
            if not template.enabled:
                status = EnumEmailOutboxStatus.suppressed
                error_json = {
                    "reason": "template disabled",
                    "template_key": template.key,
                }
            elif not recipient_email:
                status = EnumEmailOutboxStatus.suppressed
                error_json = {"reason": "recipient email unresolved"}
            elif email.get("promotional") and _recipient_opted_out(people_uuid):
                status = EnumEmailOutboxStatus.suppressed
                error_json = {
                    "reason": "recipient opted out (receive_promotional_email)"
                }

    return dict(
        uuid=str(uuid4()),
        domain_event_id=event.id,
        dedupe_key=dedupe_key,
        recipient_email=recipient_email,
        recipient_people_uuid=people_uuid,
        rendered_subject=rendered_subject,
        rendered_body=rendered_body,
        status=status,
        error_json=error_json,
    )


def dispatch_domain_events(batch_size: int = None) -> dict:
    """Fan undispatched domain events out to email_outbox rows (one txn).

    Events are claimed FOR UPDATE SKIP LOCKED, so concurrent dispatchers never
    process the same event. ``dispatched_at`` is stamped in the same
    transaction that inserts the rows; the per-row dedupe_key ON CONFLICT DO
    NOTHING makes a crash-and-redispatch idempotent for rows that carry one.
    """
    batch = batch_size if batch_size is not None else outbox_batch_size()
    events = (
        DomainEvent.query.filter(DomainEvent.dispatched_at.is_(None))
        .order_by(DomainEvent.id)
        .limit(batch)
        .with_for_update(skip_locked=True)
        .all()
    )
    stats = {"events": 0, "enqueued": 0, "suppressed": 0}
    now = _utcnow()
    for event in events:
        email = (event.payload_json or {}).get("email")
        if email:
            template = EmailTemplate.query.filter_by(
                key=email.get("template_key")
            ).one_or_none()
            for recipient in email.get("recipients") or []:
                values = _outbox_row_values(event, email, recipient, template)
                stmt = insert(EmailOutbox.__table__).values(**values)
                if values["dedupe_key"] is not None:
                    stmt = stmt.on_conflict_do_nothing(
                        index_elements=["dedupe_key"],
                        index_where=db.text("dedupe_key IS NOT NULL"),
                    )
                result = db.session.execute(stmt)
                if result.rowcount:
                    if values["status"] == EnumEmailOutboxStatus.suppressed:
                        stats["suppressed"] += 1
                    else:
                        stats["enqueued"] += 1
        event.dispatched_at = now
        stats["events"] += 1
    db.session.commit()
    return stats


def recover_expired_sends() -> dict:
    """Recover ``sending`` rows whose delivery lease expired (dead worker).

    The claim already consumed an attempt, so recovery is: retryable ->
    ``failed`` (due immediately), exhausted -> ``dead``. Claimed FOR UPDATE
    SKIP LOCKED so live senders holding rows are never touched (their rows'
    leases are in the future anyway).
    """
    # due-ness compares against the DB clock: next_attempt_at defaults/writes
    # come from the server, and a client clock lagging even milliseconds would
    # skip freshly inserted rows for a whole poll interval
    rows = (
        EmailOutbox.query.filter(
            EmailOutbox.status == EnumEmailOutboxStatus.sending,
            EmailOutbox.next_attempt_at <= db.func.now(),
        )
        .with_for_update(skip_locked=True)
        .all()
    )
    stats = {"recovered": 0, "dead": 0}
    for row in rows:
        if row.attempts >= outbox_max_attempts():
            row.status = EnumEmailOutboxStatus.dead
            row.error_json = {
                "reason": "delivery lease expired after final attempt",
                "attempts": row.attempts,
            }
            stats["dead"] += 1
            _audit("dead", row)
        else:
            row.status = EnumEmailOutboxStatus.failed
            row.error_json = {
                "reason": "delivery lease expired (worker died mid-send)",
                "attempts": row.attempts,
            }
            stats["recovered"] += 1
    db.session.commit()
    return stats


def drain_email_outbox(batch_size: int = None) -> dict:
    """Send due outbox rows: claim + commit, SMTP with no open txn, record.

    Claim: pending/failed rows past next_attempt_at, FOR UPDATE SKIP LOCKED;
    each claimed row moves to ``sending`` with attempts+1 and its lease as
    next_attempt_at, then the transaction COMMITS before any SMTP I/O. Rows
    are snapshotted to plain tuples first so no ORM attribute access can
    lazily reopen a transaction during the send loop.
    """
    batch = batch_size if batch_size is not None else outbox_batch_size()
    # due-ness compares against the DB clock (see recover_expired_sends)
    rows = (
        EmailOutbox.query.filter(
            EmailOutbox.status.in_(
                [EnumEmailOutboxStatus.pending, EnumEmailOutboxStatus.failed]
            ),
            EmailOutbox.next_attempt_at <= db.func.now(),
        )
        .order_by(EmailOutbox.id)
        .limit(batch)
        .with_for_update(skip_locked=True)
        .all()
    )
    claimed = []
    lease = _utcnow() + timedelta(seconds=outbox_send_lease_seconds())
    for row in rows:
        row.attempts += 1
        row.status = EnumEmailOutboxStatus.sending
        row.next_attempt_at = lease
        claimed.append(
            (row.id, row.recipient_email, row.rendered_subject, row.rendered_body)
        )
    db.session.commit()  # lease taken; NO transaction stays open across SMTP

    stats = {"sent": 0, "failed": 0, "dead": 0}
    for row_id, recipient_email, subject, body in claimed:
        error = None
        try:
            send_rendered_email(to_email=recipient_email, subject=subject, body=body)
        except Exception as exc:
            error = exc
        row = db.session.get(EmailOutbox, row_id)
        finished = _utcnow()
        if error is None:
            row.status = EnumEmailOutboxStatus.sent
            row.sent_at = finished
            stats["sent"] += 1
            _audit("sent", row)
        elif row.attempts >= outbox_max_attempts():
            row.status = EnumEmailOutboxStatus.dead
            row.error_json = {"error": repr(error), "attempts": row.attempts}
            stats["dead"] += 1
            _audit("dead", row)
            consoleLogger.error(
                "email_outbox: row id=%s dead after %s attempts: %r",
                row_id,
                row.attempts,
                error,
            )
        else:
            row.status = EnumEmailOutboxStatus.failed
            row.error_json = {"error": repr(error), "attempts": row.attempts}
            row.next_attempt_at = finished + timedelta(
                seconds=outbox_backoff_base_seconds() * (2 ** (row.attempts - 1))
            )
            stats["failed"] += 1
        db.session.commit()
    return stats


def _audit(outcome: str, row) -> None:
    """Auditable delivery record (mirrors the metricsLogger event grammar)."""
    event = row.domain_event
    template_key = None
    if event is not None and event.payload_json:
        template_key = (event.payload_json.get("email") or {}).get("template_key")
    metricsLogger.info(
        "Email event eml:{0} {1} '{2}' to usr:{3}".format(
            row.uuid, outcome, template_key, row.recipient_people_uuid
        )
    )


def process_email_outbox() -> None:
    """One worker fire: dispatch new events, recover leases, drain due rows.

    Idempotent and safe to fire at boot, on any cadence, or concurrently via
    admin run-now (every phase claims with SKIP LOCKED). Raises only on
    infrastructure failure (DB unreachable); individual send failures are
    per-row state, not task failure.
    """
    dispatched = dispatch_domain_events()
    recovered = recover_expired_sends()
    drained = drain_email_outbox()
    summary = {**dispatched, **recovered, **drained}
    if any(summary.values()):
        consoleLogger.info("email_outbox: %s", summary)
