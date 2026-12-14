import os
import secrets
from datetime import datetime, timezone
from uuid import uuid4

from swagger_server.api_logger import consoleLogger, metricsLogger
from swagger_server.database.db import db
from swagger_server.database.models.service_tokens import (
    EnumServiceTokenClass,
    ServiceToken,
)
from swagger_server.models.admin_service_tokens import AdminServiceTokens  # noqa: E501
from swagger_server.models.admin_service_tokens_created import AdminServiceTokensCreated
from swagger_server.models.admin_service_tokens_created_one import (
    AdminServiceTokensCreatedOne,
)
from swagger_server.models.admin_service_tokens_details import (
    AdminServiceTokensDetails,
)
from swagger_server.models.admin_service_tokens_one import AdminServiceTokensOne
from swagger_server.models.status200_ok_no_content import (
    Status200OkNoContent,
    Status200OkNoContentResults,
)
from swagger_server.response_code.admin_tasks_controller import (
    _actor,
    _offset_page,
    _page_links,
    _rfc3339,
)
from swagger_server.response_code.cors_response import (
    cors_200,
    cors_400,
    cors_403,
    cors_404,
    cors_500,
)
from swagger_server.response_code.decorators import login_or_token_required
from swagger_server.response_code.people_utils import get_person_by_login_claims
from swagger_server.response_code.static_tokens import token_sha256
from swagger_server.response_code.vouch_utils import IdSourceEnum

# Constants
_SERVER_URL = os.getenv("CORE_API_SERVER_URL", "")

# Human credential sources: vouch cookie or a CM user JWT. Every token class is
# deliberately excluded — the env ansible token impersonates a live facility
# operator (until the W1b re-scope), and any token able to mint, rotate, or
# revoke tokens would be self-escalation.
_HUMAN_ID_SOURCES = (IdSourceEnum.COOKIE.value, IdSourceEnum.USER.value)

_PERMISSION_DETAILS = (
    "Permission Denied: must be a fabric facility operator using a personal "
    "credential (vouch cookie or user token)"
)

_TOKEN_CLASS_NAMES = tuple(m.name for m in EnumServiceTokenClass)


def _guarded_service_token_update(item: ServiceToken, values: dict) -> bool:
    """Apply one lifecycle transition iff the credential version is unchanged.

    ``token_id`` acts as the optimistic version. A concurrent rotate or revoke
    changes either it or ``revoked_at``, so only one stale reader can win.
    """
    updated = ServiceToken.query.filter(
        ServiceToken.id == item.id,
        ServiceToken.token_id == item.token_id,
        ServiceToken.revoked_at.is_(None),
    ).update(values, synchronize_session=False)
    return updated == 1


def _reload_service_token(db_id: int) -> ServiceToken:
    return ServiceToken.query.filter_by(id=db_id).one()


def _is_human_facility_operator(api_user, id_source) -> bool:
    """Facility-operator authz restricted to human credentials (see above)."""
    return id_source in _HUMAN_ID_SOURCES and api_user.is_facility_operator()


def _mint_token() -> tuple:
    """Return ``(token_id, plaintext)`` for a fresh fabt_ credential."""
    token_id = secrets.token_hex(8)
    plaintext = "fabt_{0}_{1}".format(token_id, secrets.token_urlsafe(32))
    return token_id, plaintext


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _admin_service_tokens_one(item: ServiceToken, cls=AdminServiceTokensOne):
    """Map a ServiceToken row to a response object (token_hash never leaves)."""
    st = cls()
    st.allowed_operations = item.allowed_operations
    st.created = _rfc3339(item.created)
    st.created_by_uuid = item.created_by_uuid
    st.expires_on = _rfc3339(item.expires_on)
    st.last_used_at = _rfc3339(item.last_used_at)
    st.modified = _rfc3339(item.modified)
    st.name = item.name
    st.revoked_at = _rfc3339(item.revoked_at)
    st.revoked_by_uuid = item.revoked_by_uuid
    st.token_class = item.token_class.name if item.token_class else None
    st.token_id = item.token_id
    st.uuid = item.uuid
    return st


def _created_response(item: ServiceToken, plaintext: str):
    """The one-time plaintext response used by both create and rotate."""
    one = _admin_service_tokens_one(item, cls=AdminServiceTokensCreatedOne)
    one.token = plaintext
    response = AdminServiceTokensCreated()
    response.results = [one]
    response.size = len(response.results)
    response.status = 200
    response.type = "admin_service_tokens.created"
    return cors_200(response_body=response)


def _no_content_response(details: str):
    info = Status200OkNoContentResults()
    info.details = details
    response = Status200OkNoContent()
    response.results = [info]
    response.size = len(response.results)
    response.status = 200
    response.type = "no_content"
    return cors_200(response_body=response)


def _validate_post_body(body):
    """Return (name, token_class, allowed_operations, expires_on) or an error string."""
    if body is None:
        return "provide a valid JSON request body"
    name = (body.name or "").strip() if isinstance(body.name, str) else ""
    if not name:
        return "'name' is required and must be a non-empty string"
    if body.token_class not in _TOKEN_CLASS_NAMES:
        return "'token_class' must be one of {0}".format(list(_TOKEN_CLASS_NAMES))
    allowed_operations = body.allowed_operations
    if allowed_operations is not None:
        if (
            not isinstance(allowed_operations, list)
            or not allowed_operations
            or not all(isinstance(o, str) and o.strip() for o in allowed_operations)
        ):
            return (
                "'allowed_operations' must be a non-empty list of operationId "
                "strings (omit it for class-default privileges)"
            )
        allowed_operations = [o.strip() for o in allowed_operations]
    expires_on = body.expires_on
    if expires_on is not None:
        if not isinstance(expires_on, datetime):
            return "'expires_on' must be an RFC3339 date-time"
        expires_on = _as_utc(expires_on)
        if expires_on <= datetime.now(timezone.utc):
            return "'expires_on' must be in the future"
    return name, body.token_class, allowed_operations, expires_on


@login_or_token_required
def admin_service_tokens_get(
    offset: int = None, limit: int = None
) -> AdminServiceTokens:  # noqa: E501
    """Get list of managed Service Tokens

    Get list of managed Service Tokens # noqa: E501

    :param offset: number of items to skip before starting to collect the result set
    :type offset: int
    :param limit: maximum number of results to return per page (1 or more)
    :type limit: int

    :rtype: AdminServiceTokens
    """
    api_user, id_source = get_person_by_login_claims()
    if not _is_human_facility_operator(api_user, id_source):
        return cors_403(details=_PERMISSION_DETAILS)
    try:
        offset = 0 if offset is None else int(offset)
        limit = 5 if limit is None else int(limit)
        query = ServiceToken.query.order_by(ServiceToken.name, ServiceToken.id)
        items, total = _offset_page(query, offset, limit)
        response = AdminServiceTokens()
        response.results = [_admin_service_tokens_one(item) for item in items]
        base = "{0}/admin/service-tokens?".format(_SERVER_URL)
        response.links = _page_links(base, offset, limit, total)
        response.limit = limit
        response.offset = offset
        response.total = total
        response.size = len(response.results)
        response.type = "admin_service_tokens"
        return cors_200(response_body=response)
    except Exception as exc:
        details = (
            "Oops! something went wrong with admin_service_tokens_get(): {0}".format(
                exc
            )
        )
        consoleLogger.error(details)
        return cors_500(details=details)


@login_or_token_required
def admin_service_tokens_post(body=None) -> AdminServiceTokensCreated:  # noqa: E501
    """Create a managed Service Token

    Create a managed Service Token (the plaintext token is returned only in this response) # noqa: E501

    :param body: Create a managed Service Token
    :type body: dict | bytes

    :rtype: AdminServiceTokensCreated
    """
    api_user, id_source = get_person_by_login_claims()
    if not _is_human_facility_operator(api_user, id_source):
        return cors_403(details=_PERMISSION_DETAILS)
    validated = _validate_post_body(body)
    if isinstance(validated, str):
        details = "Admin Service Tokens POST: {0}".format(validated)
        consoleLogger.error(details)
        return cors_400(details=details)
    name, token_class, allowed_operations, expires_on = validated
    try:
        token_id, plaintext = _mint_token()
        fab_token = ServiceToken()
        fab_token.allowed_operations = allowed_operations
        fab_token.created = datetime.now(timezone.utc)
        fab_token.created_by_uuid = str(api_user.uuid)
        fab_token.expires_on = expires_on
        fab_token.modified = fab_token.created
        fab_token.modified_by_uuid = str(api_user.uuid)
        fab_token.name = name
        fab_token.token_class = EnumServiceTokenClass[token_class]
        fab_token.token_hash = token_sha256(plaintext)
        fab_token.token_id = token_id
        fab_token.uuid = str(uuid4())
        db.session.add(fab_token)
        db.session.commit()
        metricsLogger.info(
            "Service token event tkn:{0} create class:{1} token_id:{2} by usr:{3}".format(
                fab_token.uuid, token_class, token_id, _actor(api_user, id_source)
            )
        )
        return _created_response(fab_token, plaintext)
    except Exception as exc:
        db.session.rollback()
        details = (
            "Oops! something went wrong with admin_service_tokens_post(): {0}".format(
                exc
            )
        )
        consoleLogger.error(details)
        return cors_500(details=details)


@login_or_token_required
def admin_service_tokens_uuid_get(uuid: str) -> AdminServiceTokensDetails:  # noqa: E501
    """Get single managed Service Token by UUID

    Get single managed Service Token by UUID # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: AdminServiceTokensDetails
    """
    api_user, id_source = get_person_by_login_claims()
    if not _is_human_facility_operator(api_user, id_source):
        return cors_403(details=_PERMISSION_DETAILS)
    try:
        fab_token = ServiceToken.query.filter_by(uuid=uuid).one_or_none()
        if not fab_token:
            return cors_404(
                details="No match for Service Token with uuid = '{0}'".format(uuid)
            )
        response = AdminServiceTokensDetails()
        response.results = [_admin_service_tokens_one(fab_token)]
        response.size = len(response.results)
        response.status = 200
        response.type = "admin_service_tokens.details"
        return cors_200(response_body=response)
    except Exception as exc:
        details = "Oops! something went wrong with admin_service_tokens_uuid_get(): {0}".format(
            exc
        )
        consoleLogger.error(details)
        return cors_500(details=details)


@login_or_token_required
def admin_service_tokens_uuid_revoke_post(uuid: str) -> Status200OkNoContent:  # noqa: E501
    """Revoke a managed Service Token by UUID

    Revoke a managed Service Token by UUID (immediate; a revoked token cannot be rotated back) # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: Status200OkNoContent
    """
    api_user, id_source = get_person_by_login_claims()
    if not _is_human_facility_operator(api_user, id_source):
        return cors_403(details=_PERMISSION_DETAILS)
    try:
        fab_token = ServiceToken.query.filter_by(uuid=uuid).one_or_none()
        if not fab_token:
            return cors_404(
                details="No match for Service Token with uuid = '{0}'".format(uuid)
            )
        if fab_token.revoked_at is not None:
            details = "Service Token with uuid = '{0}' is already revoked".format(uuid)
            consoleLogger.error(details)
            return cors_400(details=details)
        now = datetime.now(timezone.utc)
        token_db_id = fab_token.id
        if not _guarded_service_token_update(
            fab_token,
            {
                ServiceToken.modified: now,
                ServiceToken.modified_by_uuid: str(api_user.uuid),
                ServiceToken.revoked_at: now,
                ServiceToken.revoked_by_uuid: str(api_user.uuid),
            },
        ):
            db.session.rollback()
            details = "Service Token with uuid = '{0}' changed concurrently; retry".format(uuid)
            consoleLogger.error(details)
            return cors_400(details=details)
        db.session.commit()
        fab_token = _reload_service_token(token_db_id)
        metricsLogger.info(
            "Service token event tkn:{0} revoke token_id:{1} by usr:{2}".format(
                fab_token.uuid, fab_token.token_id, _actor(api_user, id_source)
            )
        )
        return _no_content_response(
            "Service Token '{0}' ({1}) has been revoked".format(
                fab_token.name, fab_token.uuid
            )
        )
    except Exception as exc:
        db.session.rollback()
        details = "Oops! something went wrong with admin_service_tokens_uuid_revoke_post(): {0}".format(
            exc
        )
        consoleLogger.error(details)
        return cors_500(details=details)


@login_or_token_required
def admin_service_tokens_uuid_rotate_post(uuid: str) -> AdminServiceTokensCreated:  # noqa: E501
    """Rotate a managed Service Token by UUID

    Rotate a managed Service Token by UUID (replaces the credential; the new plaintext token is
    returned only in this response; the prior credential stops verifying immediately) # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: AdminServiceTokensCreated
    """
    api_user, id_source = get_person_by_login_claims()
    if not _is_human_facility_operator(api_user, id_source):
        return cors_403(details=_PERMISSION_DETAILS)
    try:
        fab_token = ServiceToken.query.filter_by(uuid=uuid).one_or_none()
        if not fab_token:
            return cors_404(
                details="No match for Service Token with uuid = '{0}'".format(uuid)
            )
        if fab_token.revoked_at is not None:
            details = "Service Token with uuid = '{0}' is revoked and cannot be rotated".format(
                uuid
            )
            consoleLogger.error(details)
            return cors_400(details=details)
        token_id, plaintext = _mint_token()
        token_db_id = fab_token.id
        if not _guarded_service_token_update(
            fab_token,
            {
                ServiceToken.last_used_at: None,
                ServiceToken.modified: datetime.now(timezone.utc),
                ServiceToken.modified_by_uuid: str(api_user.uuid),
                ServiceToken.token_hash: token_sha256(plaintext),
                ServiceToken.token_id: token_id,
            },
        ):
            db.session.rollback()
            details = "Service Token with uuid = '{0}' changed concurrently; retry".format(uuid)
            consoleLogger.error(details)
            return cors_400(details=details)
        db.session.commit()
        fab_token = _reload_service_token(token_db_id)
        metricsLogger.info(
            "Service token event tkn:{0} rotate token_id:{1} by usr:{2}".format(
                fab_token.uuid, token_id, _actor(api_user, id_source)
            )
        )
        return _created_response(fab_token, plaintext)
    except Exception as exc:
        db.session.rollback()
        details = "Oops! something went wrong with admin_service_tokens_uuid_rotate_post(): {0}".format(
            exc
        )
        consoleLogger.error(details)
        return cors_500(details=details)
