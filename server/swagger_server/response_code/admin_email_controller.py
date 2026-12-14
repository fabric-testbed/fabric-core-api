"""Admin email API (step 10d): operator surface over the 10a outbox engine.

Templates: list/get/patch/preview. PATCH render-validates subject/body_text
against sample context BEFORE saving (a template that cannot ``str.format``
would otherwise be suppressed row-by-row at dispatch time) and bumps
``version`` on content edits; edits affect only not-yet-dispatched events.
Preview renders in-memory (stored text or caller-supplied candidate text)
and persists nothing.

Outbox: list/get plus guarded transitions retry (failed|dead -> pending,
attempts reset), suppress (pending|failed -> suppressed) and resume
(suppressed -> pending). Transitions follow the request-path locking rule:
the row is claimed with a non-blocking FOR UPDATE SKIP LOCKED so an admin
request never waits behind the worker's drain claim; a row that is missing,
in an ineligible state, or currently claimed by the worker yields 404/400
instead of blocking. Delivery itself remains worker-only.
"""

import os

from types import SimpleNamespace
from urllib.parse import urlencode

from swagger_server.api_logger import consoleLogger, metricsLogger
from swagger_server.database.db import db
from swagger_server.database.models.events import (
    DomainEvent,
    EmailOutbox,
    EmailTemplate,
    EnumEmailOutboxStatus,
)
from swagger_server.models.admin_email_outbox import AdminEmailOutbox  # noqa: E501
from swagger_server.models.admin_email_outbox_details import AdminEmailOutboxDetails
from swagger_server.models.admin_email_outbox_one import AdminEmailOutboxOne
from swagger_server.models.admin_email_templates import AdminEmailTemplates  # noqa: E501
from swagger_server.models.admin_email_templates_details import AdminEmailTemplatesDetails
from swagger_server.models.admin_email_templates_one import AdminEmailTemplatesOne
from swagger_server.models.admin_email_templates_preview import AdminEmailTemplatesPreview
from swagger_server.models.admin_email_templates_preview_one import AdminEmailTemplatesPreviewOne
from swagger_server.models.status200_ok_no_content import Status200OkNoContent, \
    Status200OkNoContentResults  # noqa: E501
from swagger_server.response_code.admin_tasks_controller import _actor, _offset_page, _page_links, _rfc3339
from swagger_server.response_code.cors_response import cors_200, cors_400, cors_403, cors_404, cors_500
from swagger_server.response_code.decorators import login_or_token_required
from swagger_server.response_code.email_outbox_utils import _render
from swagger_server.response_code.people_utils import get_person_by_login_claims
from swagger_server.response_code.vouch_utils import IdSourceEnum

# Constants
_SERVER_URL = os.getenv('CORE_API_SERVER_URL', '')

# Sample render context for preview defaults and PATCH render-validation;
# shapes mirror the producer context strings ('<name> (<uuid>)').
_SAMPLE_CONTEXT = {
    'project_info': 'Example Project (00000000-0000-0000-0000-0000000000f1)',
    'people_info': 'Example User (00000000-0000-0000-0000-0000000000f2)',
    'sshkey_info': 'sliver key (00000000-0000-0000-0000-0000000000f3)',
}

# Guarded transitions: which CURRENT statuses each admin action may claim.
_TRANSITION_SOURCES = {
    'retry': (EnumEmailOutboxStatus.failed, EnumEmailOutboxStatus.dead),
    'suppress': (EnumEmailOutboxStatus.pending, EnumEmailOutboxStatus.failed),
    'resume': (EnumEmailOutboxStatus.suppressed,),
}
_ADMIN_SUPPRESSION_REASON = 'suppressed by administrator'


def _admin_email_templates_one(item: EmailTemplate) -> AdminEmailTemplatesOne:
    """Map an EmailTemplate row to an AdminEmailTemplatesOne response object."""
    template = AdminEmailTemplatesOne()
    template.body_text = item.body_text
    template.created = _rfc3339(item.created)
    template.enabled = item.enabled
    template.key = item.key
    template.modified = _rfc3339(item.modified)
    template.subject = item.subject
    template.uuid = item.uuid
    template.version = item.version
    return template


def _admin_email_outbox_one(item: EmailOutbox) -> AdminEmailOutboxOne:
    """Map an EmailOutbox row to an AdminEmailOutboxOne response object."""
    event = item.domain_event
    row = AdminEmailOutboxOne()
    row.attempts = item.attempts
    row.created_at = _rfc3339(item.created_at)
    row.dedupe_key = item.dedupe_key
    row.error_json = item.error_json
    row.event_type = event.event_type if event else None
    row.event_uuid = event.uuid if event else None
    row.next_attempt_at = _rfc3339(item.next_attempt_at)
    row.provider_msg_id = item.provider_msg_id
    row.recipient_email = item.recipient_email
    row.recipient_people_uuid = item.recipient_people_uuid
    row.rendered_body = item.rendered_body
    row.rendered_subject = item.rendered_subject
    row.sent_at = _rfc3339(item.sent_at)
    row.status = item.status.name if item.status else None
    row.uuid = item.uuid
    return row


def _render_candidate(subject: str, body_text: str, context: dict):
    """Render candidate template text through the ONE production renderer.

    Uses email_outbox_utils._render so preview/validation exercise exactly
    the dispatch-time code path (positional {0}/{1}/{2} slot convention).
    """
    return _render(SimpleNamespace(subject=subject, body_text=body_text), context)


def _preview_context(body) -> dict:
    """Sample context overlaid with any caller-provided *_info strings."""
    context = dict(_SAMPLE_CONTEXT)
    if body is not None:
        for slot in ('project_info', 'people_info', 'sshkey_info'):
            value = getattr(body, slot, None)
            if value is not None:
                context[slot] = str(value)
    return context


def _page_base(path: str, filters: dict = None) -> str:
    """Build a pagination link prefix with query filters URL-encoded."""
    query = urlencode([
        (key, value) for key, value in (filters or {}).items()
        if value not in (None, '')
    ])
    if query:
        return '{0}{1}?{2}&'.format(_SERVER_URL, path, query)
    return '{0}{1}?'.format(_SERVER_URL, path)


def _suppression_reason(fab_row) -> str | None:
    error_json = fab_row.error_json if isinstance(fab_row.error_json, dict) else {}
    return error_json.get('reason')


def _resume_block_details(fab_row) -> str | None:
    """Return a 400 detail when a suppressed row is not safe to resume."""
    if fab_row.rendered_subject is None or fab_row.rendered_body is None \
            or not fab_row.recipient_email:
        return ("Admin Email Outbox resume: row uuid = '{0}' was suppressed before "
                "rendering (missing template or unresolved recipient) and cannot be "
                "resumed").format(fab_row.uuid)
    reason = _suppression_reason(fab_row)
    if reason != _ADMIN_SUPPRESSION_REASON:
        return ("Admin Email Outbox resume: row uuid = '{0}' was suppressed by system "
                "policy (reason = '{1}') and cannot be resumed; only rows suppressed "
                "by an administrator are resumable").format(fab_row.uuid, reason)
    return None


def _claim_outbox_row(uuid: str, action: str):
    """Claim one outbox row for a guarded transition; return (row, error).

    Two-step: a plain read distinguishes 404 from ineligible, then a
    non-blocking FOR UPDATE SKIP LOCKED re-read claims the row ONLY when its
    status is an allowed source for the action. A row the worker currently
    holds (drain/dispatch claim) is treated as ineligible rather than waited
    on -- request paths never block on background work.
    """
    fab_row = EmailOutbox.query.filter_by(uuid=uuid).one_or_none()
    if not fab_row:
        return None, cors_404(details="No match for Email Outbox row with uuid = '{0}'".format(uuid))
    claimed = EmailOutbox.query.filter(
        EmailOutbox.uuid == uuid,
        EmailOutbox.status.in_(_TRANSITION_SOURCES[action]),
    ).with_for_update(skip_locked=True).one_or_none()
    if not claimed:
        allowed = '|'.join(s.name for s in _TRANSITION_SOURCES[action])
        details = ("Admin Email Outbox {0}: row uuid = '{1}' is not in an eligible state "
                   "(status = '{2}', must be {3}) or is currently claimed by the worker - try again").format(
            action, uuid, fab_row.status.name if fab_row.status else None, allowed)
        consoleLogger.error(details)
        db.session.rollback()
        return None, cors_400(details=details)
    return claimed, None


def _no_content_response(details: str) -> cors_200:
    result = Status200OkNoContentResults()
    result.details = details
    response = Status200OkNoContent()
    response.results = [result]
    response.size = len(response.results)
    response.status = 200
    response.type = 'no_content'
    return cors_200(response_body=response)


@login_or_token_required
def admin_email_templates_get(offset: int = None, limit: int = None) -> AdminEmailTemplates:  # noqa: E501
    """Get list of Email Templates

    Get list of Email Templates # noqa: E501

    :param offset: number of items to skip before starting to collect the result set
    :type offset: int
    :param limit: maximum number of results to return per page (1 or more)
    :type limit: int

    :rtype: AdminEmailTemplates
    """
    # get api_user
    api_user, id_source = get_person_by_login_claims()
    if id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator():
        try:
            offset = 0 if offset is None else int(offset)
            limit = 5 if limit is None else int(limit)
            # get offset-based search results
            query = EmailTemplate.query.order_by(
                EmailTemplate.key
            )
            items, total = _offset_page(query, offset, limit)
            # set admin_email_templates response
            response = AdminEmailTemplates()
            response.results = [_admin_email_templates_one(item) for item in items]
            # set links
            base = _page_base('/admin/email/templates')
            response.links = _page_links(base, offset, limit, total)
            # set offset, limit and size
            response.limit = limit
            response.offset = offset
            response.total = total
            response.size = len(response.results)
            response.type = 'admin_email_templates'
            return cors_200(response_body=response)
        except Exception as exc:
            details = 'Oops! something went wrong with admin_email_templates_get(): {0}'.format(exc)
            consoleLogger.error(details)
            return cors_500(details=details)
    else:
        return cors_403(
            details="Permission Denied: must be fabric service user or fabric facility operator",
        )


@login_or_token_required
def admin_email_templates_key_get(key: str) -> AdminEmailTemplatesDetails:  # noqa: E501
    """Get single Email Template by key

    Get single Email Template by key # noqa: E501

    :param key: email template key
    :type key: str

    :rtype: AdminEmailTemplatesDetails
    """
    # get api_user
    api_user, id_source = get_person_by_login_claims()
    if id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator():
        try:
            # get EmailTemplate by key
            fab_template = EmailTemplate.query.filter_by(key=key).one_or_none()
            if not fab_template:
                return cors_404(details="No match for Email Template with key = '{0}'".format(key))
            # set admin_email_templates_details response
            response = AdminEmailTemplatesDetails()
            response.results = [_admin_email_templates_one(fab_template)]
            response.size = len(response.results)
            response.status = 200
            response.type = 'admin_email_templates.details'
            return cors_200(response_body=response)
        except Exception as exc:
            details = 'Oops! something went wrong with admin_email_templates_key_get(): {0}'.format(exc)
            consoleLogger.error(details)
            return cors_500(details=details)
    else:
        return cors_403(
            details="Permission Denied: must be fabric service user or fabric facility operator",
        )


@login_or_token_required
def admin_email_templates_key_patch(key: str, body=None):  # noqa: E501
    """Update single Email Template by key

    Update single Email Template by key (subject/body_text edits are
    render-validated and bump version; disabled templates suppress instead
    of send) # noqa: E501

    :param key: email template key
    :type key: str
    :param body: Update an Email Template
    :type body: dict | bytes

    :rtype: Status200OkNoContent
    """
    # get api_user
    api_user, id_source = get_person_by_login_claims()
    if id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator():
        try:
            # get EmailTemplate by key
            fab_template = EmailTemplate.query.filter_by(key=key).with_for_update().one_or_none()
            if not fab_template:
                return cors_404(details="No match for Email Template with key = '{0}'".format(key))
            if body is None:
                details = "Admin Email Templates PATCH: provide a valid JSON request body"
                consoleLogger.error(details)
                return cors_400(details=details)
            # resolve candidate content and validate non-empty
            candidate_subject = fab_template.subject
            candidate_body_text = fab_template.body_text
            if body.subject is not None:
                candidate_subject = str(body.subject)
                if len(candidate_subject.strip()) == 0:
                    details = "Admin Email Templates PATCH: provide a non-empty subject"
                    consoleLogger.error(details)
                    return cors_400(details=details)
            if body.body_text is not None:
                candidate_body_text = str(body.body_text)
                if len(candidate_body_text.strip()) == 0:
                    details = "Admin Email Templates PATCH: provide a non-empty body_text"
                    consoleLogger.error(details)
                    return cors_400(details=details)
            content_modified = candidate_subject != fab_template.subject \
                or candidate_body_text != fab_template.body_text
            # render-validate BEFORE saving: a template that cannot format
            # would otherwise suppress every row at dispatch time
            if content_modified:
                try:
                    _render_candidate(candidate_subject, candidate_body_text, _SAMPLE_CONTEXT)
                except Exception as exc:
                    details = "Admin Email Templates PATCH: template does not render " \
                              "(placeholders are positional {{0}}=project_info {{1}}=people_info " \
                              "{{2}}=sshkey_info): {0!r}".format(exc)
                    consoleLogger.error(details)
                    return cors_400(details=details)
            fab_template_modified = False
            if content_modified:
                fab_template.subject = candidate_subject
                fab_template.body_text = candidate_body_text
                fab_template.version = int(fab_template.version or 0) + 1
                fab_template_modified = True
                consoleLogger.info('UPDATE: EmailTemplate: key={0}, version={1}'.format(
                    fab_template.key, fab_template.version))
            # check for enabled
            if body.enabled is not None and bool(body.enabled) != fab_template.enabled:
                fab_template.enabled = bool(body.enabled)
                fab_template_modified = True
                consoleLogger.info('UPDATE: EmailTemplate: key={0}, enabled={1}'.format(
                    fab_template.key, fab_template.enabled))
            # save modified template
            if fab_template_modified:
                # TimestampMixin.modified onupdate default is frozen at import time,
                # so stamp the modification time and actor explicitly.
                fab_template.modified = db.func.now()
                fab_template.modified_by_uuid = str(api_user.uuid) if api_user.uuid else None
                db.session.commit()
                # metrics log - Email template modified:
                # 2026-07-11 12:00:00,000 Email template event tmpl:project_create modify by usr:0000-0000-0000-0001
                log_msg = 'Email template event tmpl:{0} modify by usr:{1}'.format(
                    fab_template.key, _actor(api_user, id_source))
                metricsLogger.info(log_msg)
            return _no_content_response(
                "Email Template: '{0}' has been successfully updated".format(fab_template.key))
        except Exception as exc:
            db.session.rollback()
            details = 'Oops! something went wrong with admin_email_templates_key_patch(): {0}'.format(exc)
            consoleLogger.error(details)
            return cors_500(details=details)
    else:
        return cors_403(
            details="Permission Denied: must be fabric service user or fabric facility operator",
        )


@login_or_token_required
def admin_email_templates_key_preview_post(key: str, body=None) -> AdminEmailTemplatesPreview:  # noqa: E501
    """Preview a rendered Email Template by key

    Preview a rendered Email Template by key using sample or caller-provided
    context (optional subject/body_text overrides preview an edit without
    saving; nothing is persisted) # noqa: E501

    :param key: email template key
    :type key: str
    :param body: Preview an Email Template with sample or caller-provided context
    :type body: dict | bytes

    :rtype: AdminEmailTemplatesPreview
    """
    # get api_user
    api_user, id_source = get_person_by_login_claims()
    if id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator():
        try:
            # get EmailTemplate by key
            fab_template = EmailTemplate.query.filter_by(key=key).one_or_none()
            if not fab_template:
                return cors_404(details="No match for Email Template with key = '{0}'".format(key))
            # candidate text: caller-provided overrides preview an unsaved edit
            candidate_subject = fab_template.subject
            candidate_body_text = fab_template.body_text
            if body is not None and body.subject is not None:
                candidate_subject = str(body.subject)
            if body is not None and body.body_text is not None:
                candidate_body_text = str(body.body_text)
            try:
                rendered_subject, rendered_body = _render_candidate(
                    candidate_subject, candidate_body_text, _preview_context(body))
            except Exception as exc:
                details = "Admin Email Templates PREVIEW: template does not render " \
                          "(placeholders are positional {{0}}=project_info {{1}}=people_info " \
                          "{{2}}=sshkey_info): {0!r}".format(exc)
                consoleLogger.error(details)
                return cors_400(details=details)
            # set admin_email_templates_preview response
            preview = AdminEmailTemplatesPreviewOne()
            preview.key = fab_template.key
            preview.rendered_body = rendered_body
            preview.rendered_subject = rendered_subject
            response = AdminEmailTemplatesPreview()
            response.results = [preview]
            response.size = len(response.results)
            response.status = 200
            response.type = 'admin_email_templates.preview'
            return cors_200(response_body=response)
        except Exception as exc:
            details = 'Oops! something went wrong with admin_email_templates_key_preview_post(): {0}'.format(exc)
            consoleLogger.error(details)
            return cors_500(details=details)
    else:
        return cors_403(
            details="Permission Denied: must be fabric service user or fabric facility operator",
        )


@login_or_token_required
def admin_email_outbox_get(status: str = None, event_type: str = None, recipient_email: str = None,
                           offset: int = None, limit: int = None) -> AdminEmailOutbox:  # noqa: E501
    """Get list of Email Outbox rows

    Get list of Email Outbox rows # noqa: E501

    :param status: email outbox status
    :type status: str
    :param event_type: domain event type of the originating event (== template key by convention)
    :type event_type: str
    :param recipient_email: recipient email address (case-insensitive exact match)
    :type recipient_email: str
    :param offset: number of items to skip before starting to collect the result set
    :type offset: int
    :param limit: maximum number of results to return per page (1 or more)
    :type limit: int

    :rtype: AdminEmailOutbox
    """
    # get api_user
    api_user, id_source = get_person_by_login_claims()
    if id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator():
        try:
            offset = 0 if offset is None else int(offset)
            limit = 5 if limit is None else int(limit)
            # build query - newest rows first
            query = EmailOutbox.query
            if status:
                if str(status).casefold() not in [x.name for x in EnumEmailOutboxStatus]:
                    details = "Admin Email Outbox GET: provide a valid status"
                    consoleLogger.error(details)
                    return cors_400(details=details)
                query = query.filter(EmailOutbox.status == EnumEmailOutboxStatus[str(status).casefold()])
            if event_type:
                query = query.join(DomainEvent, EmailOutbox.domain_event_id == DomainEvent.id).filter(
                    DomainEvent.event_type == event_type)
            if recipient_email:
                query = query.filter(
                    db.func.lower(EmailOutbox.recipient_email) == str(recipient_email).casefold())
            # get offset-based search results
            query = query.order_by(
                EmailOutbox.created_at.desc(), EmailOutbox.id.desc()
            )
            items, total = _offset_page(query, offset, limit)
            # set admin_email_outbox response
            response = AdminEmailOutbox()
            response.results = [_admin_email_outbox_one(item) for item in items]
            # set links
            base = _page_base('/admin/email/outbox', {
                'status': status,
                'event_type': event_type,
                'recipient_email': recipient_email,
            })
            response.links = _page_links(base, offset, limit, total)
            # set offset, limit and size
            response.limit = limit
            response.offset = offset
            response.total = total
            response.size = len(response.results)
            response.type = 'admin_email_outbox'
            return cors_200(response_body=response)
        except Exception as exc:
            details = 'Oops! something went wrong with admin_email_outbox_get(): {0}'.format(exc)
            consoleLogger.error(details)
            return cors_500(details=details)
    else:
        return cors_403(
            details="Permission Denied: must be fabric service user or fabric facility operator",
        )


@login_or_token_required
def admin_email_outbox_uuid_get(uuid: str) -> AdminEmailOutboxDetails:  # noqa: E501
    """Get single Email Outbox row by UUID

    Get single Email Outbox row by UUID # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: AdminEmailOutboxDetails
    """
    # get api_user
    api_user, id_source = get_person_by_login_claims()
    if id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator():
        try:
            # get EmailOutbox by uuid
            fab_row = EmailOutbox.query.filter_by(uuid=uuid).one_or_none()
            if not fab_row:
                return cors_404(details="No match for Email Outbox row with uuid = '{0}'".format(uuid))
            # set admin_email_outbox_details response
            response = AdminEmailOutboxDetails()
            response.results = [_admin_email_outbox_one(fab_row)]
            response.size = len(response.results)
            response.status = 200
            response.type = 'admin_email_outbox.details'
            return cors_200(response_body=response)
        except Exception as exc:
            details = 'Oops! something went wrong with admin_email_outbox_uuid_get(): {0}'.format(exc)
            consoleLogger.error(details)
            return cors_500(details=details)
    else:
        return cors_403(
            details="Permission Denied: must be fabric service user or fabric facility operator",
        )


@login_or_token_required
def admin_email_outbox_uuid_retry_post(uuid: str):  # noqa: E501
    """Retry a failed or dead Email Outbox row by UUID

    Retry a failed or dead Email Outbox row by UUID (returns it to pending
    with attempts reset; delivery is by the worker outbox task) # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: Status200OkNoContent
    """
    # get api_user
    api_user, id_source = get_person_by_login_claims()
    if id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator():
        try:
            fab_row, error = _claim_outbox_row(uuid, 'retry')
            if error is not None:
                return error
            # fresh delivery cycle: attempts reset, due immediately (DB clock)
            fab_row.status = EnumEmailOutboxStatus.pending
            fab_row.attempts = 0
            fab_row.next_attempt_at = db.func.now()
            fab_row.error_json = None
            db.session.commit()
            # metrics log - Email outbox row retried:
            # 2026-07-11 12:00:00,000 Email outbox event eml:feed-beef retry by usr:0000-0000-0000-0001
            log_msg = 'Email outbox event eml:{0} retry by usr:{1}'.format(
                fab_row.uuid, _actor(api_user, id_source))
            metricsLogger.info(log_msg)
            return _no_content_response(
                "Email Outbox row: '{0}' has been reset to pending for redelivery".format(fab_row.uuid))
        except Exception as exc:
            db.session.rollback()
            details = 'Oops! something went wrong with admin_email_outbox_uuid_retry_post(): {0}'.format(exc)
            consoleLogger.error(details)
            return cors_500(details=details)
    else:
        return cors_403(
            details="Permission Denied: must be fabric service user or fabric facility operator",
        )


@login_or_token_required
def admin_email_outbox_uuid_suppress_post(uuid: str):  # noqa: E501
    """Suppress a pending or failed Email Outbox row by UUID

    Suppress a pending or failed Email Outbox row by UUID (prevents delivery;
    reversible with resume) # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: Status200OkNoContent
    """
    # get api_user
    api_user, id_source = get_person_by_login_claims()
    if id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator():
        try:
            fab_row, error = _claim_outbox_row(uuid, 'suppress')
            if error is not None:
                return error
            fab_row.status = EnumEmailOutboxStatus.suppressed
            fab_row.error_json = {
                'reason': 'suppressed by administrator',
                'by': _actor(api_user, id_source),
            }
            db.session.commit()
            # metrics log - Email outbox row suppressed:
            # 2026-07-11 12:00:00,000 Email outbox event eml:feed-beef suppress by usr:0000-0000-0000-0001
            log_msg = 'Email outbox event eml:{0} suppress by usr:{1}'.format(
                fab_row.uuid, _actor(api_user, id_source))
            metricsLogger.info(log_msg)
            return _no_content_response(
                "Email Outbox row: '{0}' has been suppressed".format(fab_row.uuid))
        except Exception as exc:
            db.session.rollback()
            details = 'Oops! something went wrong with admin_email_outbox_uuid_suppress_post(): {0}'.format(exc)
            consoleLogger.error(details)
            return cors_500(details=details)
    else:
        return cors_403(
            details="Permission Denied: must be fabric service user or fabric facility operator",
        )


@login_or_token_required
def admin_email_outbox_uuid_resume_post(uuid: str):  # noqa: E501
    """Resume a suppressed Email Outbox row by UUID

    Resume a suppressed Email Outbox row by UUID (returns it to pending; only
    rows explicitly suppressed by an administrator can be resumed) # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: Status200OkNoContent
    """
    # get api_user
    api_user, id_source = get_person_by_login_claims()
    if id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator():
        try:
            fab_row, error = _claim_outbox_row(uuid, 'resume')
            if error is not None:
                return error
            # Resume is the inverse of the explicit admin suppress operation.
            # System suppressions (opt-out, disabled/missing template, unresolved
            # recipient, render errors) must not be turned into delivery.
            details = _resume_block_details(fab_row)
            if details:
                consoleLogger.error(details)
                db.session.rollback()
                return cors_400(details=details)
            fab_row.status = EnumEmailOutboxStatus.pending
            fab_row.next_attempt_at = db.func.now()
            fab_row.error_json = None
            db.session.commit()
            # metrics log - Email outbox row resumed:
            # 2026-07-11 12:00:00,000 Email outbox event eml:feed-beef resume by usr:0000-0000-0000-0001
            log_msg = 'Email outbox event eml:{0} resume by usr:{1}'.format(
                fab_row.uuid, _actor(api_user, id_source))
            metricsLogger.info(log_msg)
            return _no_content_response(
                "Email Outbox row: '{0}' has been resumed and reset to pending".format(fab_row.uuid))
        except Exception as exc:
            db.session.rollback()
            details = 'Oops! something went wrong with admin_email_outbox_uuid_resume_post(): {0}'.format(exc)
            consoleLogger.error(details)
            return cors_500(details=details)
    else:
        return cors_403(
            details="Permission Denied: must be fabric service user or fabric facility operator",
        )
