"""Connexion-parity query-parameter validation for the ported operations.

Replicates connexion 2.14.2 ParameterValidator semantics for
announcements_get, empirically verified against the live app:

* coercion via TYPE_MAP (int(), and connexion.utils.boolean which accepts
  'true'/'false' case-insensitively) — a coercion failure or a schema
  violation (enum / minLength / pattern / minimum / maximum) is a 400;
* the 400 details string: the constant prefix below (trailing space
  included) plus, since 1.11.4's problem_detail() (absorbed at W10), the
  most specific message the connexion/jsonschema error carries —
  whitespace-collapsed and capped at 200 chars. The suffix is reconstructed
  here by running connexion's OWN ParameterValidator over the raw query
  values (connexion_validation_detail below), so the two stacks cannot
  drift while both are live; the oracle dies with connexion at step 18;
* unknown query parameters are ignored (strict_validation is off);
* absent parameters take the spec defaults (offset=0, limit=5).

Step 17 domain 4 (17e-3) adds the REQUEST-BODY half for the two storage
writes: ``body_validation_verdict`` reproduces Connexion 2.14.2's
``RequestBodyValidator`` -- the 415 problem for an unparsed body under a
non-JSON Content-Type, the "Request body is not valid JSON" 400, and the
jsonschema message ``<message> - '<field>'`` from Connexion's OWN
``Draft4RequestValidator`` over the swagger body schema. Measured shapes in
docs/step17-17e-parity-cases.md §2 (V1-V5, N).

The custom Pydantic pre-validators below let FastAPI expose the real typed
query contract in ``/openapi.json`` without widening Connexion's coercion
rules (Pydantic's stock boolean parser also accepts 1/0, yes/no, and on/off).
Every validation failure is translated to the constant 400 response by the
app-level ``RequestValidationError`` handler.
"""

import json
from typing import Annotated, Literal

from pydantic import BeforeValidator, Field

VALIDATION_ERROR_DETAILS = "Validation error or other malformed request type: "

SEARCH_MIN_LENGTH = 3
SEARCH_PATTERN = r"^[^\x00]*$"
OFFSET_MINIMUM = 0
LIMIT_MINIMUM = 1
LIMIT_MAXIMUM = 200
OFFSET_DEFAULT = 0
LIMIT_DEFAULT = 5


def _boolean(value: str) -> bool:
    """Port of connexion.utils.boolean."""
    if isinstance(value, bool):
        return value
    if not hasattr(value, "lower"):
        raise ValueError("invalid boolean")
    if value.lower() == "true":
        return True
    if value.lower() == "false":
        return False
    raise ValueError("invalid boolean")


def _integer(value: str) -> int:
    """Use Python int() exactly as Connexion 2.14.2's TYPE_MAP does."""
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError("invalid integer")


AnnouncementType = Literal["carousel", "facility", "maintenance", "news"]
MetricsEventType = Literal["all", "people", "projects"]
ConnexionBoolean = Annotated[bool, BeforeValidator(_boolean)]
ConnexionOffset = Annotated[
    int,
    Field(ge=OFFSET_MINIMUM),
    BeforeValidator(_integer),
]
ConnexionLimit = Annotated[
    int,
    Field(ge=LIMIT_MINIMUM, le=LIMIT_MAXIMUM),
    BeforeValidator(_integer),
]

# swagger.yaml query-parameter schemas for the ported operations, in SPEC
# order and with keys in FILE order — jsonschema's error rendering preserves
# dict insertion order, so the key order is part of the wire bytes the
# legacy stack emits.
OPERATION_QUERY_SCHEMAS = {
    # Keys within each schema follow swagger.yaml's own order: jsonschema
    # renders the schema dict into the 400 body, so insertion order is part of
    # the wire bytes. `example` is deliberately NOT reproduced -- it is an
    # inert annotation keyword jsonschema ignores, and start_date/end_date are
    # unconstrained strings that can never fail validation, so neither the
    # keyword nor those two entries can reach an error body. They are listed
    # anyway to keep spec order explicit, since first-failure-wins depends on
    # it if either ever gains a constraint.
    "core_api_metrics_events_get": (
        (
            "event_type",
            {"type": "string", "default": "all", "enum": ["all", "people", "projects"]},
        ),
        ("start_date", {"type": "string"}),
        ("end_date", {"type": "string"}),
    ),
    "journey_tracker_people_get": (
        ("start_date", {"type": "string"}),
        ("end_date", {"type": "string"}),
    ),
    # step 17 domain 3 (17d-3). Connexion validates these BEFORE the auth
    # decorator runs, so every 400 here is reachable anonymously
    # (docs/step17-17d-parity-cases.md §2) -- the people routers resolve
    # identity in the handler body for that reason. `search` carries only
    # minLength (no pattern, unlike announcements): '%' is a V7 "too short".
    "people_get": (
        ("search", {"minLength": SEARCH_MIN_LENGTH, "type": "string"}),
        ("exact_match", {"type": "boolean", "default": False}),
        (
            "offset",
            {
                "minimum": OFFSET_MINIMUM,
                "type": "integer",
                "format": "int32",
                "default": OFFSET_DEFAULT,
            },
        ),
        (
            "limit",
            {
                "maximum": LIMIT_MAXIMUM,
                "minimum": LIMIT_MINIMUM,
                "type": "integer",
                "format": "int32",
                "default": LIMIT_DEFAULT,
            },
        ),
    ),
    "people_uuid_get": (("as_self", {"type": "boolean", "default": False}),),
    "people_preferences_get": (
        ("search", {"minLength": SEARCH_MIN_LENGTH, "type": "string"}),
    ),
    "people_profile_otheridentity_types_get": (
        ("search", {"minLength": SEARCH_MIN_LENGTH, "type": "string"}),
    ),
    "people_profile_personalpage_types_get": (
        ("search", {"minLength": SEARCH_MIN_LENGTH, "type": "string"}),
    ),
    "people_profile_preferences_get": (
        ("search", {"minLength": SEARCH_MIN_LENGTH, "type": "string"}),
    ),
    "people_services_auth_get": (
        ("sub", {"minLength": SEARCH_MIN_LENGTH, "type": "string"}),
    ),
    "announcements_get": (
        (
            "announcement_type",
            {"type": "string", "enum": ["carousel", "facility", "maintenance", "news"]},
        ),
        ("is_active", {"type": "boolean"}),
        (
            "search",
            {
                "minLength": SEARCH_MIN_LENGTH,
                "pattern": SEARCH_PATTERN,
                "type": "string",
            },
        ),
        (
            "offset",
            {
                "minimum": OFFSET_MINIMUM,
                "type": "integer",
                "format": "int32",
                "default": OFFSET_DEFAULT,
            },
        ),
        (
            "limit",
            {
                "maximum": LIMIT_MAXIMUM,
                "minimum": LIMIT_MINIMUM,
                "type": "integer",
                "format": "int32",
                "default": LIMIT_DEFAULT,
            },
        ),
    ),
}

# step 17 domain 4 (17e-3). storage_get carries the paginated pair plus an
# unconstrained project_uuid; storage_sites_get the minLength-3 search (its
# 400 is reachable anonymously: docs/step17-17e-parity-cases.md §2, §8).
OPERATION_QUERY_SCHEMAS.update(
    {
        "storage_get": (
            (
                "offset",
                {
                    "minimum": OFFSET_MINIMUM,
                    "type": "integer",
                    "format": "int32",
                    "default": OFFSET_DEFAULT,
                },
            ),
            (
                "limit",
                {
                    "maximum": LIMIT_MAXIMUM,
                    "minimum": LIMIT_MINIMUM,
                    "type": "integer",
                    "format": "int32",
                    "default": LIMIT_DEFAULT,
                },
            ),
            ("project_uuid", {"type": "string"}),
        ),
        "storage_sites_get": (
            ("search", {"minLength": SEARCH_MIN_LENGTH, "type": "string"}),
        ),
    }
)

# swagger.yaml request-body schemas for the ported WRITE operations, keys in
# FILE order (components/schemas storage_post :8322, storage_patch :8345).
# jsonschema's iter_errors walks the schema dict in insertion order and
# Connexion raises the FIRST error, so `required` before `properties` and the
# property order are part of the wire bytes: `{}` names 'expires_on', a
# too-short name beside a null site_list names site_list.
# Pinned against the canonical spec by test_fastapi_storage_port.
VOLUME_NAME_MIN_LENGTH = 5
OPERATION_BODY_SCHEMAS = {
    "storage_post": {
        "required": ["expires_on", "project_uuid", "requested_by_uuid", "volume_name"],
        "type": "object",
        "properties": {
            "expires_on": {"type": "string"},
            "project_uuid": {"type": "string"},
            "requested_by_uuid": {"type": "string"},
            "site_list": {"type": "array", "items": {"type": "string"}},
            "volume_name": {"minLength": VOLUME_NAME_MIN_LENGTH, "type": "string"},
            "volume_size_gb": {"type": "integer"},
        },
    },
    "storage_uuid_patch": {
        "type": "object",
        "properties": {
            "active": {"type": "boolean"},
            "expires_on": {"type": "string"},
            "site_list": {"type": "array", "items": {"type": "string"}},
            "volume_name": {"minLength": VOLUME_NAME_MIN_LENGTH, "type": "string"},
            "volume_size_gb": {"type": "integer"},
        },
    },
}

# step 17 domain 5 (17f-3). quotas_get: an unconstrained project_uuid
# FIRST (spec order), then the paginated pair -- reachable anonymously, as
# every query 400 here (docs/step17-17f-parity-cases.md §2).
OPERATION_QUERY_SCHEMAS["quotas_get"] = (
    ("project_uuid", {"type": "string"}),
    (
        "offset",
        {
            "minimum": OFFSET_MINIMUM,
            "type": "integer",
            "format": "int32",
            "default": OFFSET_DEFAULT,
        },
    ),
    (
        "limit",
        {
            "maximum": LIMIT_MAXIMUM,
            "minimum": LIMIT_MINIMUM,
            "type": "integer",
            "format": "int32",
            "default": LIMIT_DEFAULT,
        },
    ),
)

# components/schemas quotas_post / quotas_put, keys in FILE order. The
# +-1e15 bounds are INTEGERS as written in swagger.yaml (jsonschema prints
# the bound as written; parity-cases §12.7) and quota_used's default is the
# float 0.0. PUT is a body-validated write too: quotas is the first
# PUT-carrying domain. Pinned against the canonical spec by
# test_fastapi_quotas_port.
QUOTA_NUMBER_MAXIMUM = 1000000000000000
QUOTA_NUMBER_MINIMUM = -1000000000000000
OPERATION_BODY_SCHEMAS.update(
    {
        "quotas_post": {
            "required": ["project_uuid", "quota_limit", "resource_type", "resource_unit"],
            "type": "object",
            "properties": {
                "project_uuid": {"type": "string"},
                "quota_limit": {
                    "maximum": QUOTA_NUMBER_MAXIMUM,
                    "minimum": QUOTA_NUMBER_MINIMUM,
                    "type": "number",
                },
                "quota_used": {
                    "maximum": QUOTA_NUMBER_MAXIMUM,
                    "minimum": QUOTA_NUMBER_MINIMUM,
                    "type": "number",
                    "default": 0.0,
                },
                "resource_type": {"type": "string"},
                "resource_unit": {"type": "string"},
            },
        },
        "quotas_uuid_put": {
            "type": "object",
            "properties": {
                "project_uuid": {"type": "string"},
                "quota_limit": {
                    "maximum": QUOTA_NUMBER_MAXIMUM,
                    "minimum": QUOTA_NUMBER_MINIMUM,
                    "type": "number",
                },
                "quota_used": {
                    "maximum": QUOTA_NUMBER_MAXIMUM,
                    "minimum": QUOTA_NUMBER_MINIMUM,
                    "type": "number",
                },
                "resource_type": {"type": "string"},
                "resource_unit": {"type": "string"},
            },
        },
    }
)

# Required query parameters: connexion renders an ABSENT required parameter
# as "Missing query parameter '<name>'" (ParameterValidator.validate_parameter,
# the `elif param.get('required')` arm) -- the only 400 a missing value can
# produce, since every other parameter here has a default or is optional.
REQUIRED_QUERY_PARAMS = {
    "people_services_auth_get": ("sub",),
}

# cors_response._X_ERROR_MAX_LEN: X-Error is a header, single-line + bounded
_X_ERROR_MAX_LEN = 200


def _flatten_and_cap(detail: str) -> str:
    """The problem_detail() post-processing: one line, at most 200 chars."""
    detail = " ".join(str(detail).split())
    if len(detail) > _X_ERROR_MAX_LEN:
        detail = detail[: _X_ERROR_MAX_LEN - 3] + "..."
    return detail


def connexion_validation_detail(operation_id, query_params) -> str:
    """The 1.11.4 problem_detail() suffix for a query-validation 400.

    Runs connexion 2.14.2's own ParameterValidator over the raw query values
    in spec order (first failure wins, as connexion does), so the message —
    including jsonschema's schema rendering — is produced by the same code
    the legacy stack runs. Returns '' when nothing reconstructs (the
    pre-1.11.4 constant-only body).
    """
    try:
        from connexion.decorators.validation import ParameterValidator
    except Exception:
        return ""
    required = REQUIRED_QUERY_PARAMS.get(operation_id) or ()
    for name, schema in OPERATION_QUERY_SCHEMAS.get(operation_id) or ():
        if name not in query_params and name not in required:
            continue
        param = {
            "name": name,
            "in": "query",
            "required": name in required,
            "schema": dict(schema),
        }
        error = ParameterValidator.validate_parameter(
            "query", query_params.get(name), param, name
        )
        if error:
            return _flatten_and_cap(error)
    return ""


# --- request bodies (17e-3) -------------------------------------------------

BODY_NOT_JSON_DETAIL = "Request body is not valid JSON"


def is_json_mimetype(mimetype: str) -> bool:
    """Port of connexion.utils.is_json_mimetype -- on the RAW header value,
    parameters included, exactly as RequestBodyValidator calls it (so
    ``application/json; charset=utf-8`` is NOT json here while Flask's
    parameter-stripped ``is_json`` says it is; both halves are reproduced).
    Raises ValueError on a header with no slash, as the original does."""
    maintype, subtype = mimetype.split("/")
    return maintype == "application" and (
        subtype == "json" or subtype.endswith("+json")
    )


def _flask_parses_as_json(content_type: str) -> bool:
    """werkzeug's ``Request.is_json``: the mimetype with its parameters
    stripped and lower-cased -- what decides whether ``get_json(silent=True)``
    parses the body at all."""
    mimetype = content_type.split(";", 1)[0].strip().lower()
    return mimetype == "application/json" or (
        mimetype.startswith("application/") and mimetype.endswith("+json")
    )


def body_validation_verdict(operation_id, raw: bytes, content_type: str):
    """``(status, detail)`` for a request body Connexion would refuse.

    The exact branch order of RequestBodyValidator.__call__ (connexion
    2.14.2, decorators/validation.py:147-170):

    * a NON-empty body that Flask did not parse (non-JSON mimetype, invalid
      JSON, or the literal ``null``) is the 400 "Request body is not valid
      JSON" when the raw Content-Type is json by connexion's own test, else
      the **415** ``Invalid Content-type (<header>), expected JSON data`` --
      rendered as connexion's problem document, not the error envelope;
    * otherwise the parsed data (``None`` for an empty body) is validated by
      Connexion's Draft4RequestValidator over the swagger schema and the
      first error renders as ``<message> - '<path>'`` (no path suffix at
      the root: ``None is not of type 'object'``).

    Returns ``(400, "")`` when the body validates -- the caller (FastAPI's
    RequestValidationError handler) only runs after pydantic refused the
    body, so a verdict of "valid" means the two validators disagree; the
    strict pydantic models are pinned against this function so that cannot
    happen silently.
    """
    data = None
    if raw:
        parsed_ok = False
        if _flask_parses_as_json(content_type):
            try:
                data = json.loads(raw)
                parsed_ok = data is not None
            except ValueError:
                parsed_ok = False
        if not parsed_ok:
            try:
                ctype_is_json = is_json_mimetype(content_type)
            except ValueError:
                ctype_is_json = False
            if ctype_is_json:
                return 400, BODY_NOT_JSON_DETAIL
            return 415, "Invalid Content-type ({0}), expected JSON data".format(
                content_type
            )
    try:
        from connexion.json_schema import Draft4RequestValidator
        from jsonschema import ValidationError
        from jsonschema.validators import Draft4Validator
    except Exception:
        return 400, ""
    validator = Draft4RequestValidator(
        OPERATION_BODY_SCHEMAS[operation_id],
        format_checker=Draft4Validator.FORMAT_CHECKER,
    )
    try:
        validator.validate(data)
    except ValidationError as exception:
        path = ".".join(str(item) for item in exception.path)
        suffix = " - '{0}'".format(path) if path else ""
        return 400, _flatten_and_cap(exception.message + suffix)
    return 400, ""
