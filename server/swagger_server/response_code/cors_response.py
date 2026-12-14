import json
import os
from typing import Union

from flask import request, Response

from swagger_server.models.admin_email_outbox import AdminEmailOutbox
from swagger_server.models.admin_email_outbox_details import AdminEmailOutboxDetails
from swagger_server.models.admin_email_templates import AdminEmailTemplates
from swagger_server.models.admin_email_templates_details import AdminEmailTemplatesDetails
from swagger_server.models.admin_email_templates_preview import AdminEmailTemplatesPreview
from swagger_server.models.admin_jobs import AdminJobs
from swagger_server.models.admin_jobs_details import AdminJobsDetails
from swagger_server.models.admin_operations import AdminOperations
from swagger_server.models.admin_operations_details import AdminOperationsDetails
from swagger_server.models.admin_task_runs import AdminTaskRuns
from swagger_server.models.admin_task_runs_details import AdminTaskRunsDetails
from swagger_server.models.admin_tasks import AdminTasks
from swagger_server.models.admin_tasks_details import AdminTasksDetails
from swagger_server.models.admin_worker_health import AdminWorkerHealth
from swagger_server.models.announcements import Announcements
from swagger_server.models.announcements_details import AnnouncementsDetails
from swagger_server.models.api_options import ApiOptions
from swagger_server.models.bastionkeys import Bastionkeys
from swagger_server.models.check_cookie import CheckCookie
from swagger_server.models.core_api_metrics import CoreApiMetrics
from swagger_server.models.core_api_metrics_events import CoreApiMetricsEvents
from swagger_server.models.people import People
from swagger_server.models.people_details import PeopleDetails
from swagger_server.models.projects import Projects
from swagger_server.models.projects_details import ProjectsDetails
from swagger_server.models.quotas import Quotas
from swagger_server.models.quotas_details import QuotasDetails
from swagger_server.models.service_auth_details import ServiceAuthDetails
from swagger_server.models.sshkey_pair import SshkeyPair
from swagger_server.models.sshkeys import Sshkeys
from swagger_server.models.status200_ok_no_content import Status200OkNoContent, Status200OkNoContentResults
from swagger_server.models.status400_bad_request import Status400BadRequest, Status400BadRequestErrors
from swagger_server.models.status401_unauthorized import Status401Unauthorized, Status401UnauthorizedErrors
from swagger_server.models.status403_forbidden import Status403Forbidden, Status403ForbiddenErrors
from swagger_server.models.status404_not_found import Status404NotFound, Status404NotFoundErrors
from swagger_server.models.status409_conflict import Status409Conflict, Status409ConflictErrors
from swagger_server.models.status423_locked import Status423Locked, Status423LockedErrors
from swagger_server.models.status500_internal_server_error import Status500InternalServerError, \
    Status500InternalServerErrorErrors
from swagger_server.models.storage import Storage
from swagger_server.models.storage_many import StorageMany
from swagger_server.models.testbed_info import TestbedInfo
from swagger_server.models.version import Version
from swagger_server.models.whoami import Whoami

# Constants
_INDENT = int(os.getenv('CORE_API_JSON_RESPONSE_INDENT', '0'))
INTERNAL_ERROR_DETAILS = 'An internal server error occurred.'


def _allowed_origins() -> set:
    """Browser origins permitted for credentialed CORS.

    The primary NGINX_ACCESS_CONTROL_ALLOW_ORIGIN unioned with the optional
    comma-separated CORS_ALLOWED_ORIGINS. Read at call time so deployments can
    change the allowlist without a code change.
    """
    origins = set()
    primary = (os.getenv('NGINX_ACCESS_CONTROL_ALLOW_ORIGIN') or '').strip()
    if primary:
        origins.add(primary)
    for origin in (os.getenv('CORS_ALLOWED_ORIGINS') or '').split(','):
        origin = origin.strip()
        if origin:
            origins.add(origin)
    return origins


def _resolve_cors_origin(req: request) -> str:
    """Echo the request Origin only when it is allowlisted.

    Credentialed CORS forbids the '*' wildcard and must never reflect an
    arbitrary caller-supplied Origin. A disallowed/absent Origin falls back to
    the configured primary origin, which will not match the caller, so the
    browser blocks the cross-origin read (fail closed).
    """
    requested = req.headers.get('Origin')
    if requested and requested in _allowed_origins():
        return requested
    return os.getenv('NGINX_ACCESS_CONTROL_ALLOW_ORIGIN')


def delete_none(_dict):
    """
    Delete None values recursively from all of the dictionaries, tuples, lists, sets
    """
    if isinstance(_dict, dict):
        for key, value in list(_dict.items()):
            if isinstance(value, (list, dict, tuple, set)):
                _dict[key] = delete_none(value)
            elif value is None or key is None:
                del _dict[key]

    elif isinstance(_dict, (list, set, tuple)):
        _dict = type(_dict)(delete_none(item) for item in _dict if item is not None)

    return _dict


# X-Error is a response header, so its value must stay single-line and bounded.
_X_ERROR_MAX_LEN = 200


def latin1_header_value(value: str) -> str:
    """A header value WSGI can send: non-latin-1 text as backslash escapes.

    X-Error echoes caller input (a uuid path segment, a query value). A segment
    that decodes to a non-latin-1 string (an overlong ``%c0%af`` or any invalid
    UTF-8 becomes U+FFFD; ``%E2%9C%93`` is a real non-latin-1 character) made
    Werkzeug's start_response raise "http header must be encodable in latin1";
    under uWSGI that went out as the status line, Content-type and a
    Content-Length with NO body and no CORS headers. The JSON body is not
    affected (it is ASCII-escaped already). The FastAPI stack applies the same
    rule (fabric_api.responses.latin1_header_value), pinned equal.

    Control characters other than tab are escaped too: a CR or LF (``%0A``)
    made Werkzeug refuse the header (legacy 500) while uvicorn's h11 dropped
    the connection after the port's handler returned (a 502 through nginx).
    """
    text = str(value).encode('latin-1', 'backslashreplace').decode('latin-1')
    return ''.join('\\x{0:02x}'.format(ord(c)) if (ord(c) < 0x20 and c != '\t') or ord(c) == 0x7f else c
                   for c in text)


def problem_detail(exception) -> str:
    """Most specific message a Connexion/jsonschema error carries.

    ``BadRequestProblem`` keeps its message on ``.detail`` and stringifies to an
    empty string, so formatting the exception itself discarded the only
    diagnostic a 400 ever had -- which field failed validation and why. Connexion
    builds that detail as "<message> - '<field>'". jsonschema's ``ValidationError``
    keeps the message on ``.message`` and the field on ``.absolute_path``.
    """
    detail = getattr(exception, 'detail', None) or getattr(exception, 'message', None) or str(exception)
    path = getattr(exception, 'absolute_path', None)
    if path:
        detail = "{0} - '{1}'".format(detail, '.'.join([str(item) for item in path]))
    # collapse to one line: a newline in a header value is fatal to the response
    detail = ' '.join(str(detail).split()) or exception.__class__.__name__
    if len(detail) > _X_ERROR_MAX_LEN:
        detail = detail[:_X_ERROR_MAX_LEN - 3] + '...'
    return detail


def cors_response(req: request, status_code: int = 200, body: object = None, x_error: str = None) -> Response:
    """
    Return CORS Response object
    """
    response = Response()
    response.status_code = status_code
    response.data = body
    response.headers['Content-type'] = 'application/json'
    response.headers['Access-Control-Allow-Origin'] = _resolve_cors_origin(req)
    response.headers['Vary'] = 'Origin'
    response.headers['Access-Control-Allow-Credentials'] = 'true'
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, PATCH, DELETE, OPTIONS'
    response.headers['Access-Control-Allow-Headers'] = \
        'DNT, User-Agent, X-Requested-With, If-Modified-Since, Cache-Control, Content-Type, Range, Authorization, Idempotency-Key, Prefer'
    response.headers['Access-Control-Expose-Headers'] = 'Content-Length, Content-Range, X-Error, Location'

    if x_error:
        response.headers['X-Error'] = latin1_header_value(x_error)

    return response


def cors_200(response_body: Union[
    ApiOptions, Bastionkeys, CheckCookie, CoreApiMetrics, CoreApiMetricsEvents, People, PeopleDetails, Projects, ProjectsDetails,
    ServiceAuthDetails, SshkeyPair, Sshkeys, Status200OkNoContent, Announcements, Version, Whoami,
    AnnouncementsDetails, TestbedInfo, StorageMany, Storage, Quotas, QuotasDetails,
    AdminTasks, AdminTasksDetails, AdminTaskRuns, AdminTaskRunsDetails,
    AdminEmailOutbox, AdminEmailOutboxDetails, AdminEmailTemplates, AdminEmailTemplatesDetails, AdminEmailTemplatesPreview,
    AdminOperations, AdminOperationsDetails, AdminWorkerHealth, AdminJobs, AdminJobsDetails
] = None, preserve_none: bool = False) -> cors_response:
    """
    Return 200 - OK. ``preserve_none`` keeps semantic nulls in compact JSON.
    """
    response_dict = response_body.to_dict()
    if _INDENT != 0:
        body = json.dumps(response_dict, indent=_INDENT, sort_keys=True)
    elif preserve_none:
        body = json.dumps(response_dict, sort_keys=True)
    else:
        body = json.dumps(delete_none(response_dict), sort_keys=True)
    return cors_response(
        req=request,
        status_code=200,
        body=body,
    )


def cors_200_no_content(details: str = None) -> cors_response:
    """
    Return 200 - No Content
    """
    results = Status200OkNoContentResults()
    results.details = details
    results_object = Status200OkNoContent([results])
    return cors_response(
        req=request,
        status_code=200,
        body=json.dumps(delete_none(results_object.to_dict()), indent=_INDENT, sort_keys=True)
        if _INDENT != 0 else json.dumps(delete_none(results_object.to_dict()), sort_keys=True),
        x_error=details
    )


def cors_202(response_body=None, location: str = None) -> cors_response:
    """
    Return 202 - Accepted (async operation admitted; Location points at the
    operation record URL the caller polls, per the step-11 dual-mode contract)
    """
    response = cors_response(
        req=request,
        status_code=202,
        body=json.dumps(response_body.to_dict(), indent=_INDENT, sort_keys=True)
        if _INDENT != 0 else json.dumps(delete_none(response_body.to_dict()), sort_keys=True)
    )
    if location:
        response.headers['Location'] = location
    return response


def cors_400(details: str = None) -> cors_response:
    """
    Return 400 - Bad Request
    """
    errors = Status400BadRequestErrors()
    errors.details = details
    error_object = Status400BadRequest([errors])
    return cors_response(
        req=request,
        status_code=400,
        body=json.dumps(delete_none(error_object.to_dict()), indent=_INDENT, sort_keys=True)
        if _INDENT != 0 else json.dumps(delete_none(error_object.to_dict()), sort_keys=True),
        x_error=details
    )


def cors_401(details: str = None) -> cors_response:
    """
    Return 401 - Unauthorized
    """
    errors = Status401UnauthorizedErrors()
    errors.details = details
    error_object = Status401Unauthorized([errors])
    return cors_response(
        req=request,
        status_code=401,
        body=json.dumps(delete_none(error_object.to_dict()), indent=_INDENT, sort_keys=True)
        if _INDENT != 0 else json.dumps(delete_none(error_object.to_dict()), sort_keys=True),
        x_error=details
    )


def cors_403(details: str = None) -> cors_response:
    """
    Return 403 - Forbidden
    """
    errors = Status403ForbiddenErrors()
    errors.details = details
    error_object = Status403Forbidden([errors])
    return cors_response(
        req=request,
        status_code=403,
        body=json.dumps(delete_none(error_object.to_dict()), indent=_INDENT, sort_keys=True)
        if _INDENT != 0 else json.dumps(delete_none(error_object.to_dict()), sort_keys=True),
        x_error=details
    )


def cors_404(details: str = None) -> cors_response:
    """
    Return 404 - Not Found
    """
    errors = Status404NotFoundErrors()
    errors.details = details
    error_object = Status404NotFound([errors])
    return cors_response(
        req=request,
        status_code=404,
        body=json.dumps(delete_none(error_object.to_dict()), indent=_INDENT, sort_keys=True)
        if _INDENT != 0 else json.dumps(delete_none(error_object.to_dict()), sort_keys=True),
        x_error=details
    )


def cors_409(details: str = None) -> cors_response:
    """
    Return 409 - Conflict
    """
    errors = Status409ConflictErrors()
    errors.details = details
    error_object = Status409Conflict([errors])
    return cors_response(
        req=request,
        status_code=409,
        body=json.dumps(delete_none(error_object.to_dict()), indent=_INDENT, sort_keys=True)
        if _INDENT != 0 else json.dumps(delete_none(error_object.to_dict()), sort_keys=True),
        x_error=details
    )


def cors_423(details: str = None) -> cors_response:
    """
    Return 423 - Locked
    """
    errors = Status423LockedErrors()
    errors.details = details
    error_object = Status423Locked([errors])
    return cors_response(
        req=request,
        status_code=423,
        body=json.dumps(delete_none(error_object.to_dict()), indent=_INDENT, sort_keys=True)
        if _INDENT != 0 else json.dumps(delete_none(error_object.to_dict()), sort_keys=True),
        x_error=details
    )


def cors_500(details: str = None) -> cors_response:
    """
    Return 500 - Internal Server Error.

    Callers log the diagnostic detail before reaching this helper. Never put
    that exception text on the wire: SQLAlchemy/driver strings may contain SQL,
    bound parameters, control characters, or other internal state.
    """
    errors = Status500InternalServerErrorErrors()
    errors.details = INTERNAL_ERROR_DETAILS
    error_object = Status500InternalServerError([errors])
    return cors_response(
        req=request,
        status_code=500,
        body=json.dumps(delete_none(error_object.to_dict()), indent=_INDENT, sort_keys=True)
        if _INDENT != 0 else json.dumps(delete_none(error_object.to_dict()), sort_keys=True),
        x_error=INTERNAL_ERROR_DETAILS
    )
