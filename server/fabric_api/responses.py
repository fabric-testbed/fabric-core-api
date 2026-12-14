"""Wire-parity response layer: the pilot's port of cors_response.py.

Every byte and header here replicates the Connexion app's observed behavior
(captured empirically against connexion 2.14.2 / flask 2.2.5):

* success bodies:  indent==0 -> json.dumps(delete_none(body), sort_keys=True)
                   indent!=0 -> json.dumps(body, indent=indent, sort_keys=True)
                   (the indent branch does NOT delete_none — an env-coupled
                   serialization fork the legacy cors_200 has; preserved)
* error bodies:    delete_none in BOTH branches (legacy cors_4xx/cors_500),
                   with internal 5xx details replaced by one public constant
* headers:         the fixed CORS contract + credentialed-origin echo
* route misses:    connexion's problem+json (Flask NotFound via
                   common_error_handler) with NO CORS headers and a trailing
                   newline (flask.jsonify)
"""

import json
import logging
import os
import sys

from starlette.requests import Request
from starlette.responses import Response

from fabric_api import config

CORS_ALLOW_METHODS = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
CORS_ALLOW_HEADERS = (
    "DNT, User-Agent, X-Requested-With, If-Modified-Since, Cache-Control, "
    "Content-Type, Range, Authorization, Idempotency-Key, Prefer"
)
CORS_EXPOSE_HEADERS = "Content-Length, Content-Range, X-Error, Location"
INTERNAL_ERROR_DETAILS = "An internal server error occurred."

logger = logging.getLogger(__name__)

# werkzeug's stock descriptions, rendered by connexion's problem handler for
# requests that never match a route (the pilot must not import werkzeug).
HTTP_PROBLEM_DETAILS = {
    404: (
        "Not Found",
        "The requested URL was not found on the server. If you entered the "
        "URL manually please check your spelling and try again.",
    ),
    405: ("Method Not Allowed", "The method is not allowed for the requested URL."),
    # connexion's UnsupportedMediaTypeProblem: a request body under a
    # non-JSON Content-Type (17e-3; the detail names the header value)
    415: ("Unsupported Media Type", "Unsupported Media Type"),
}


def delete_none(_dict):
    """Delete None values recursively (verbatim port of cors_response)."""
    if isinstance(_dict, dict):
        for key, value in list(_dict.items()):
            if isinstance(value, (list, dict, tuple, set)):
                _dict[key] = delete_none(value)
            elif value is None or key is None:
                del _dict[key]
    elif isinstance(_dict, (list, set, tuple)):
        _dict = type(_dict)(delete_none(item) for item in _dict if item is not None)
    return _dict


def _allowed_origins() -> set:
    origins = set()
    primary = (os.getenv("NGINX_ACCESS_CONTROL_ALLOW_ORIGIN") or "").strip()
    if primary:
        origins.add(primary)
    for origin in (os.getenv("CORS_ALLOWED_ORIGINS") or "").split(","):
        origin = origin.strip()
        if origin:
            origins.add(origin)
    return origins


def _resolve_cors_origin(request: Request) -> str:
    requested = request.headers.get("Origin")
    if requested and requested in _allowed_origins():
        return requested
    return os.getenv("NGINX_ACCESS_CONTROL_ALLOW_ORIGIN")


def latin1_header_value(value: str) -> str:
    """Starlette latin-1-encodes header values and raises on anything else.
    Same rule as the Connexion stack's cors_response.latin1_header_value
    (pinned equal): non-latin-1 text becomes backslash escapes, and so does
    a control character other than tab (h11 drops the connection on CR/LF)."""
    text = str(value).encode("latin-1", "backslashreplace").decode("latin-1")
    return "".join(
        "\\x{0:02x}".format(ord(c))
        if (ord(c) < 0x20 and c != "\t") or ord(c) == 0x7F
        else c
        for c in text
    )


def parity_response(
    request: Request, status_code: int, body_text: str, x_error: str = None
) -> Response:
    headers = {
        "Access-Control-Allow-Origin": _resolve_cors_origin(request),
        "Vary": "Origin",
        "Access-Control-Allow-Credentials": "true",
        "Access-Control-Allow-Methods": CORS_ALLOW_METHODS,
        "Access-Control-Allow-Headers": CORS_ALLOW_HEADERS,
        "Access-Control-Expose-Headers": CORS_EXPOSE_HEADERS,
    }
    if x_error:
        headers["X-Error"] = latin1_header_value(x_error)
    return Response(
        content=body_text,
        status_code=status_code,
        media_type="application/json",
        headers=headers,
    )


def success(request: Request, body: dict, status_code: int = 200) -> Response:
    indent = config.json_response_indent()
    if indent != 0:
        body_text = json.dumps(body, indent=indent, sort_keys=True)
    else:
        body_text = json.dumps(delete_none(body), sort_keys=True)
    return parity_response(request, status_code, body_text)


def error(request: Request, status_code: int, message: str, details: str) -> Response:
    if status_code >= 500:
        # SQLAlchemy/driver exception strings can include SQL text, bound
        # parameters, control characters, and non-Latin text. Keep the full
        # diagnostic server-side; the response body and X-Error header get an
        # ASCII-safe constant shared with the Connexion stack.
        logger.error(
            "Suppressed internal error details: %s",
            details,
            exc_info=sys.exc_info()[0] is not None,
        )
        details = INTERNAL_ERROR_DETAILS
    body = {
        "errors": [{"details": details, "message": message}],
        "size": 1,
        "status": status_code,
        "type": "error",
    }
    indent = config.json_response_indent()
    if indent != 0:
        body_text = json.dumps(delete_none(body), indent=indent, sort_keys=True)
    else:
        body_text = json.dumps(delete_none(body), sort_keys=True)
    return parity_response(request, status_code, body_text, x_error=details)


def problem_response(status_code: int, detail: str = None) -> Response:
    """Connexion's problem+json for requests that never reach an operation."""
    title, default_detail = HTTP_PROBLEM_DETAILS.get(
        status_code, ("Error", detail or "")
    )
    body = {
        "detail": detail if detail is not None else default_detail,
        "status": status_code,
        "title": title,
        "type": "about:blank",
    }
    return Response(
        content=json.dumps(body, indent=2, sort_keys=True) + "\n",
        status_code=status_code,
        media_type="application/problem+json",
    )
