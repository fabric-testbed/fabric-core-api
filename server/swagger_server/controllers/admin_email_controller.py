import connexion
import six

from swagger_server.models.admin_email_outbox import AdminEmailOutbox  # noqa: E501
from swagger_server.models.admin_email_outbox_details import AdminEmailOutboxDetails  # noqa: E501
from swagger_server.models.admin_email_templates import AdminEmailTemplates  # noqa: E501
from swagger_server.models.admin_email_templates_details import AdminEmailTemplatesDetails  # noqa: E501
from swagger_server.models.admin_email_templates_patch import AdminEmailTemplatesPatch  # noqa: E501
from swagger_server.models.admin_email_templates_preview import AdminEmailTemplatesPreview  # noqa: E501
from swagger_server.models.admin_email_templates_preview_payload import AdminEmailTemplatesPreviewPayload  # noqa: E501
from swagger_server.models.status200_ok_no_content import Status200OkNoContent  # noqa: E501
from swagger_server.models.status400_bad_request import Status400BadRequest  # noqa: E501
from swagger_server.models.status401_unauthorized import Status401Unauthorized  # noqa: E501
from swagger_server.models.status403_forbidden import Status403Forbidden  # noqa: E501
from swagger_server.models.status404_not_found import Status404NotFound  # noqa: E501
from swagger_server.models.status500_internal_server_error import Status500InternalServerError  # noqa: E501
from swagger_server import util
from swagger_server.response_code import admin_email_controller as rc


def admin_email_outbox_get(status=None, event_type=None, recipient_email=None, offset=None, limit=None):  # noqa: E501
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
    return rc.admin_email_outbox_get(status, event_type, recipient_email, offset, limit)


def admin_email_outbox_uuid_get(uuid):  # noqa: E501
    """Get single Email Outbox row by UUID

    Get single Email Outbox row by UUID # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: AdminEmailOutboxDetails
    """
    return rc.admin_email_outbox_uuid_get(uuid)


def admin_email_outbox_uuid_resume_post(uuid):  # noqa: E501
    """Resume a suppressed Email Outbox row by UUID

    Resume a suppressed Email Outbox row by UUID (returns it to pending; only rows explicitly suppressed by an administrator can be resumed) # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: Status200OkNoContent
    """
    return rc.admin_email_outbox_uuid_resume_post(uuid)


def admin_email_outbox_uuid_retry_post(uuid):  # noqa: E501
    """Retry a failed or dead Email Outbox row by UUID

    Retry a failed or dead Email Outbox row by UUID (returns it to pending with attempts reset; delivery is by the worker outbox task) # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: Status200OkNoContent
    """
    return rc.admin_email_outbox_uuid_retry_post(uuid)


def admin_email_outbox_uuid_suppress_post(uuid):  # noqa: E501
    """Suppress a pending or failed Email Outbox row by UUID

    Suppress a pending or failed Email Outbox row by UUID (prevents delivery; reversible with resume) # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: Status200OkNoContent
    """
    return rc.admin_email_outbox_uuid_suppress_post(uuid)


def admin_email_templates_get(offset=None, limit=None):  # noqa: E501
    """Get list of Email Templates

    Get list of Email Templates # noqa: E501

    :param offset: number of items to skip before starting to collect the result set
    :type offset: int
    :param limit: maximum number of results to return per page (1 or more)
    :type limit: int

    :rtype: AdminEmailTemplates
    """
    return rc.admin_email_templates_get(offset, limit)


def admin_email_templates_key_get(key):  # noqa: E501
    """Get single Email Template by key

    Get single Email Template by key # noqa: E501

    :param key: email template key
    :type key: str

    :rtype: AdminEmailTemplatesDetails
    """
    return rc.admin_email_templates_key_get(key)


def admin_email_templates_key_patch(key, body=None):  # noqa: E501
    """Update single Email Template by key

    Update single Email Template by key (subject/body_text edits are render-validated and bump version; disabled templates suppress instead of send) # noqa: E501

    :param key: email template key
    :type key: str
    :param body: Update an Email Template
    :type body: dict | bytes

    :rtype: Status200OkNoContent
    """
    if connexion.request.is_json:
        body = AdminEmailTemplatesPatch.from_dict(connexion.request.get_json())  # noqa: E501
    return rc.admin_email_templates_key_patch(key, body)


def admin_email_templates_key_preview_post(key, body=None):  # noqa: E501
    """Preview a rendered Email Template by key

    Preview a rendered Email Template by key using sample or caller-provided context (optional subject/body_text overrides preview an edit without saving; nothing is persisted) # noqa: E501

    :param key: email template key
    :type key: str
    :param body: Preview an Email Template with sample or caller-provided context
    :type body: dict | bytes

    :rtype: AdminEmailTemplatesPreview
    """
    if connexion.request.is_json:
        body = AdminEmailTemplatesPreviewPayload.from_dict(connexion.request.get_json())  # noqa: E501
    return rc.admin_email_templates_key_preview_post(key, body)
