import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from connexion.exceptions import UnsupportedMediaTypeProblem
from flask import request
from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError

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
from swagger_server.response_code.static_tokens import (
    allowed_operations_violations,
    allowed_operations_well_formed,
    token_sha256,
)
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

# The furthest ahead a caller may set expires_on, on create and on rotate,
# measured from now() on the database clock. W1d-6 issues tokens for one year;
# two leaves room to renew early. swagger.yaml states the same number in the
# description of both expires_on properties (pinned by a test).
_EXPIRES_ON_MAX_DAYS = 730

# RFC 3339 section 5.6 date-time, nothing else: full date, "T", full time with
# seconds, optional fraction, and an explicit "Z" or numeric offset. ASCII
# digits only ([0-9], not \d), matched with fullmatch (no trailing newline).
_RFC3339_DATE_TIME = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})"
    r"[Tt]([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.([0-9]+))?"
    r"(?:[Zz]|([+-])([0-9]{2}):([0-9]{2}))"
)
# The longest value worth reading: nine fractional digits and an offset is 35.
_RFC3339_MAX_LENGTH = 64
_EXPIRES_ON_FORM = (
    "'expires_on' must be an RFC3339 date-time with an explicit offset or Z: "
    "YYYY-MM-DDThh:mm:ss[.fraction] followed by Z or +hh:mm or -hh:mm"
)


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


def _exception_for_log(exc: Exception) -> str:
    """What may be logged about a failure of the create INSERT or the rotate
    UPDATE. Both statements carry the new ``token_hash`` as a bound parameter.
    SQLAlchemy's message for a failed statement includes the statement and
    its parameters, and the driver's own message can quote the whole failing
    row (a NOT NULL or CHECK violation does), so neither is logged: only the
    kind of error, the SQLSTATE and the constraint, which hold no row data.
    """
    orig = getattr(exc, "orig", exc)
    if not isinstance(exc, SQLAlchemyError) and not hasattr(orig, "pgcode"):
        return str(exc)
    parts = [type(exc).__name__]
    if getattr(orig, "pgcode", None):
        parts.append("sqlstate {0}".format(orig.pgcode))
    constraint = getattr(getattr(orig, "diag", None), "constraint_name", None)
    if constraint:
        parts.append("constraint {0}".format(constraint))
    return "{0} (statement, parameters and driver detail withheld)".format(
        ", ".join(parts)
    )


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


def _parse_rfc3339_utc(value: str):
    """Return the UTC instant a strict RFC 3339 date-time names, else None.

    Not dateutil, which reads "28", "Sat" and "2030" as dates near today and
    a missing offset as whatever the caller wants it to mean. A value that is
    well formed but names no storable instant is None too: Feb 30, hour 24,
    second 60 (datetime has no leap second), an offset of 24 hours or more,
    or an instant outside year 1..9999 once the offset is applied. Fractional
    seconds finer than a microsecond are cut, not rounded.
    """
    if len(value) > _RFC3339_MAX_LENGTH:
        return None
    match = _RFC3339_DATE_TIME.fullmatch(value)
    if match is None:
        return None
    year, month, day, hour, minute, second = (int(g) for g in match.groups()[:6])
    microsecond = int((match.group(7) or "")[:6].ljust(6, "0"))
    offset = timedelta(0)
    if match.group(8):
        offset_hours, offset_minutes = int(match.group(9)), int(match.group(10))
        if offset_hours > 23 or offset_minutes > 59:
            return None
        offset = timedelta(hours=offset_hours, minutes=offset_minutes)
        if match.group(8) == "-":
            offset = -offset
    try:
        local = datetime(
            year, month, day, hour, minute, second, microsecond, tzinfo=timezone.utc
        )
        return local - offset
    except (ValueError, OverflowError):
        return None


def _db_now() -> datetime:
    """now() on the database clock, in UTC: the clock the row is stamped and
    swept on, so the bound does not move with app/DB clock skew."""
    return _as_utc(db.session.query(func.now()).scalar()).astimezone(timezone.utc)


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


def _validate_expires_on(expires_on):
    """Return a UTC expiry, None when absent, or an error string.

    The one rule for a caller-supplied ``expires_on``: create and rotate both
    go through it, so a rotate cannot store an expiry create would refuse.
    Both generated models hand over the raw JSON string (neither property is
    declared ``format: date-time``, which would make the generated model
    parse it leniently first, and raise on what it could not parse). The
    value must be a strict RFC 3339 date-time with an explicit offset; the
    result is in UTC, in the future, and no more than
    ``_EXPIRES_ON_MAX_DAYS`` ahead on the database clock. All of it is decided
    here, before any write, so every accepted value can be written and read
    back."""
    if expires_on is None:
        return None
    parsed = _parse_rfc3339_utc(expires_on) if isinstance(expires_on, str) else None
    if parsed is None:
        return _EXPIRES_ON_FORM
    now = _db_now()
    if parsed <= now:
        return "'expires_on' must be in the future"
    if parsed > now + timedelta(days=_EXPIRES_ON_MAX_DAYS):
        # Unbounded, a year-9999 value with a negative offset is stored as
        # year 10000, which the driver cannot read back: the row is then a
        # 500 on every read, and so is any list page that contains it.
        return "'expires_on' must be no more than {0} days from now".format(
            _EXPIRES_ON_MAX_DAYS
        )
    return parsed


def _rotate_body_problem():
    """Return ``(status, details)`` when the request carries a body that is
    not a JSON object, else None. Read from the raw request, not from what
    the generated controller parsed.

    Rotate's body schema is nullable so that a bodiless request validates.
    That also disarms Connexion's own 415, and the generated controller only
    reads a body whose content type is JSON, so a form-encoded
    ``{"expires_on": ...}`` (``curl -d`` without ``-H``) would arrive here as
    "no body": the credential replaced, the expiry silently dropped. The rule
    is: zero bytes, or a JSON object. Anything else is refused before any
    write.

    415 when the content type is not JSON (or missing): the answer Connexion
    gives on every other body-taking operation, create included. 400 when the
    content type is JSON and the body is not an object (``null``, an array, a
    scalar, or text that does not parse).
    """
    has_body = bool(
        request.get_data()
        # a form or multipart body is consumed by the form parser before
        # get_data() can see it
        or request.form
        or request.files
        or (request.content_length or 0) > 0
        # a chunked body has no Content-Length and WSGI may not expose it
        or request.headers.get("Transfer-Encoding")
    )
    if not has_body:
        return None
    if not request.is_json:
        return 415, (
            "Invalid Content-type ({0}), expected JSON data: send the body as "
            "application/json, or send no body".format(request.content_type or "")
        )
    if not isinstance(request.get_json(silent=True), dict):
        return 400, "the request body must be a JSON object, or absent"
    return None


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
        if not allowed_operations_well_formed(allowed_operations):
            return (
                "'allowed_operations' must be a non-empty list of operationId "
                "strings (omit it for class-default privileges)"
            )
        allowed_operations = [o.strip() for o in allowed_operations]
        # A typo or an op the class is not granted would mint a token that
        # silently fails closed on every call (W1d section 5 item 4).
        unknown, not_granted = allowed_operations_violations(
            body.token_class, allowed_operations
        )
        problems = []
        if unknown:
            problems.append("unknown operationIds {0}".format(unknown))
        if not_granted:
            problems.append(
                "operationIds not granted to token_class '{0}' {1}".format(
                    body.token_class, not_granted
                )
            )
        if problems:
            return "'allowed_operations' contains {0}".format("; ".join(problems))
    expires_on = _validate_expires_on(body.expires_on)
    if isinstance(expires_on, str):
        return expires_on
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
    try:
        validated = _validate_post_body(body)
    except Exception as exc:
        # auth_policy.yaml unreadable: mint nothing rather than an unchecked scope
        details = (
            "Oops! something went wrong with admin_service_tokens_post(): {0}".format(
                exc
            )
        )
        consoleLogger.error(details)
        return cors_500(details=details)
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
                _exception_for_log(exc)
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
def admin_service_tokens_uuid_rotate_post(uuid: str, body=None) -> AdminServiceTokensCreated:  # noqa: E501
    """Rotate a managed Service Token by UUID

    Rotate a managed Service Token by UUID (replaces the credential; the new plaintext token is
    returned only in this response; the prior credential stops verifying immediately). An optional
    body may set a new expires_on in the same step, which also renews a token that has expired
    but is not revoked; without it the expiry is left as it is # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str
    :param body: Optionally set a new expiry while rotating a managed Service Token
    :type body: dict | bytes

    :rtype: AdminServiceTokensCreated
    """
    api_user, id_source = get_person_by_login_claims()
    if not _is_human_facility_operator(api_user, id_source):
        return cors_403(details=_PERMISSION_DETAILS)
    # Before the row is even read: a body that would be ignored must not
    # reach the UPDATE below.
    body_problem = _rotate_body_problem()
    if body_problem is not None:
        status, details = body_problem
        consoleLogger.error("Admin Service Tokens rotate POST: {0}".format(details))
        if status == 415:
            raise UnsupportedMediaTypeProblem(detail=details)
        return cors_400(details="Admin Service Tokens rotate POST: {0}".format(details))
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
        # Only expires_on is read from the body. An absent body, or one
        # without expires_on, leaves the stored expiry alone.
        expires_on = _validate_expires_on(
            body.expires_on if body is not None else None
        )
        if isinstance(expires_on, str):
            details = "Admin Service Tokens rotate POST: {0}".format(expires_on)
            consoleLogger.error(details)
            return cors_400(details=details)
        token_id, plaintext = _mint_token()
        token_db_id = fab_token.id
        values = {
            ServiceToken.last_used_at: None,
            ServiceToken.modified: datetime.now(timezone.utc),
            ServiceToken.modified_by_uuid: str(api_user.uuid),
            ServiceToken.token_hash: token_sha256(plaintext),
            ServiceToken.token_id: token_id,
        }
        if expires_on is not None:
            # Same UPDATE as the new hash: there is no committed state with
            # the new credential and the old expiry, or the reverse.
            values[ServiceToken.expires_on] = expires_on
        if not _guarded_service_token_update(fab_token, values):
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
            _exception_for_log(exc)
        )
        consoleLogger.error(details)
        return cors_500(details=details)
