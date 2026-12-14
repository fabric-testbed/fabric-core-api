"""The seven people reads -- step 17 domain 3 (17d-3).

Ported from response_code/people_controller.py. Three authentication shapes,
not one (docs/step17-17d-plan.md §0, parity-cases §1):

* the four option lists are ``@login_required``: a vouch cookie that
  verifies, nothing more -- the handler never resolves a person, so an
  inactive person and an unknown sub both get the list, every bearer class
  (a valid CM user token included) gets the 162-byte "Login required" 401
  (E), and a present Authorization header is IGNORED, even a malformed one;
* ``people_get`` and ``people_uuid_get`` are ``@login_or_token_required``
  with an in-body active-user **403** (B/D) that denies every static token
  class -- ``storage_operator`` is the one token arm, on ``people_get``
  only, and only with ``search`` + ``exact_match=true`` (C otherwise);
* ``people_services_auth_get``: the ``services`` class passes for any sub;
  everyone else only for one of their OWN subs (F) -- there is no facility
  operator arm, whatever the pre-17d-0 policy said.

★ **Identity is resolved in the handler body, not through ``Depends``.**
Connexion validates query parameters BEFORE the auth decorator runs, so on
this domain a 400 is reachable anonymously (parity-cases §2: ``search=ab``,
``limit=201``, ``as_self=garbage``, a missing ``sub``). FastAPI solves
dependencies before it raises ``RequestValidationError``, so an identity
dependency would 401 first -- the inverse order. Calling the dependency
inside the body puts the framework's 400 ahead of the gate, as legacy does.
The ``AuthenticationRequired`` it raises is still rendered by the app-level
handler; the once-per-request resolution (and the single ``last_used_at``
stamp) is unchanged.

Facility operators and viewers get the FULL view of anyone on
``people_uuid_get`` without ``as_self`` (the policy correction at 17d-0);
self without ``as_self=true`` gets the other view of self.

Contract note (D6): the option lists declare only 200 and 500 in
swagger.yaml while the handlers return 400 and 401 as well; those join
``UNDOCUMENTED_IN_CANONICAL``. The other three declare the full set,
including a ``404`` on ``people_get`` that nothing returns -- kept, because
dropping a documented response is always wrong.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import Response

from fabric_api import responses
from fabric_api.deps.auth import cookie_gate, cookie_or_bearer_identity
from fabric_api.deps.db import get_session
from fabric_api.schemas.errors import (
    BadRequestResponse,
    ForbiddenResponse,
    InternalServerErrorResponse,
    NotFoundResponse,
    UnauthorizedResponse,
)
from fabric_api.schemas.people import (
    ApiOptions,
    People,
    PeopleDetails,
    ServiceAuthDetails,
)
from fabric_api.security.vouch import IdSource
from fabric_api.services import people as service
from fabric_api.validation import (
    SEARCH_MIN_LENGTH,
    ConnexionBoolean,
    ConnexionLimit,
    ConnexionOffset,
)

router = APIRouter()

_SIDE_EFFECTS = {
    "callsComanage": False,
    "writesDatabase": False,
    "sendsEmail": False,
}

# the four lists: swagger.yaml's cookie-only security, no roles, no classes
_LIST_OPENAPI = {
    "security": [{"VouchSession": []}],
    "x-fabric-authz": {"anonymous": False, "sideEffects": _SIDE_EFFECTS},
}

# the three corrected blocks (17d-0 §1.2), copied from swagger.yaml
_PEOPLE_GET_OPENAPI = {
    "security": [{"VouchSession": []}, {"FabricBearer": []}],
    "x-fabric-authz": {
        "anonymous": False,
        "roles": {"anyOf": ["facility-operators", "facility-viewers"]},
        "tokenClasses": {"anyOf": ["storage_operator"]},
        "sideEffects": _SIDE_EFFECTS,
    },
}
_PEOPLE_UUID_GET_OPENAPI = {
    "security": [{"VouchSession": []}, {"FabricBearer": []}],
    "x-fabric-authz": {
        "anonymous": False,
        "roles": {"anyOf": ["facility-operators", "facility-viewers"]},
        "ownership": {"anyOf": ["self"]},
        "sideEffects": _SIDE_EFFECTS,
    },
}
_SERVICES_AUTH_OPENAPI = {
    "security": [{"VouchSession": []}, {"FabricBearer": []}],
    "x-fabric-authz": {
        "anonymous": False,
        "ownership": {"anyOf": ["self"]},
        "tokenClasses": {"anyOf": ["services"]},
        "sideEffects": _SIDE_EFFECTS,
    },
}

_LIST_RESPONSES = {
    200: {"model": ApiOptions, "description": "OK"},
    400: {"model": BadRequestResponse, "description": "Bad Request"},
    401: {"model": UnauthorizedResponse, "description": "Unauthorized"},
    500: {"model": InternalServerErrorResponse, "description": "Internal Server Error"},
}

_FULL_RESPONSES = {
    400: {"model": BadRequestResponse, "description": "Bad Request"},
    401: {"model": UnauthorizedResponse, "description": "Unauthorized"},
    403: {"model": ForbiddenResponse, "description": "Forbidden"},
    404: {"model": NotFoundResponse, "description": "Not Found"},
    500: {"model": InternalServerErrorResponse, "description": "Internal Server Error"},
}

SearchParam = Annotated[
    str, Query(min_length=SEARCH_MIN_LENGTH, description="search term applied")
]


def _not_active(request: Request, identity):
    """The in-body active-user gate (people_controller.py:71-72, 319-320):
    a 403 naming the caller -- 'None' for a token or an unknown sub."""
    return responses.error(
        request,
        403,
        "Forbidden",
        "User: '{0}' is not registered as an active FABRIC user".format(
            identity.display_name
        ),
    )


def _internal_error(request: Request, op: str, exc: Exception):
    details = "Oops! something went wrong with {0}(): {1}".format(op, exc)
    return responses.error(request, 500, "Internal Server Error", details)


# --- the four option lists --------------------------------------------------
# Four literal `router.get(...)` declarations rather than a factory: the
# DB-free route registry (test_router_operation_ids_and_paths_preserved) reads
# paths and operationIds from the AST and refuses a route it cannot name.


async def _option_list(request, search, option_list, legacy_label):
    # cookie only, no person: the identity is never used here (see cookie_gate)
    cookie_gate(request)
    try:
        return responses.success(request, option_list.envelope(search))
    except Exception:
        # legacy: a constant, not the exception text
        return responses.error(
            request,
            500,
            "Internal Server Error",
            "Ooops! something has gone wrong with {0}()".format(legacy_label),
        )


@router.get(
    "/people/preferences",
    operation_id="people_preferences_get",
    tags=["people"],
    summary="List of People Preference options",
    description="List of People Preference options",
    response_model=None,
    responses=_LIST_RESPONSES,
    openapi_extra=_LIST_OPENAPI,
)
async def people_preferences_get(
    request: Request,
    search: SearchParam = None,
) -> Response:
    return await _option_list(
        request, search, service.PEOPLE_PREFERENCES, "People.Preferences.Get"
    )


@router.get(
    "/people/profile/otheridentity-types",
    operation_id="people_profile_otheridentity_types_get",
    tags=["people"],
    summary="List of People Profile Other Identity Type options",
    description="List of People Profile Other Identity Type options",
    response_model=None,
    responses=_LIST_RESPONSES,
    openapi_extra=_LIST_OPENAPI,
)
async def people_profile_otheridentity_types_get(
    request: Request,
    search: SearchParam = None,
) -> Response:
    return await _option_list(
        request,
        search,
        service.PEOPLE_PROFILE_OTHER_IDENTITY_TYPES,
        "People.Profile.OtherIdentity.Types.Get",
    )


@router.get(
    "/people/profile/personalpage-types",
    operation_id="people_profile_personalpage_types_get",
    tags=["people"],
    summary="List of People Profile Personal Page Type options",
    description="List of People Profile Personal Page Type options",
    response_model=None,
    responses=_LIST_RESPONSES,
    openapi_extra=_LIST_OPENAPI,
)
async def people_profile_personalpage_types_get(
    request: Request,
    search: SearchParam = None,
) -> Response:
    return await _option_list(
        request,
        search,
        service.PEOPLE_PROFILE_PERSONALPAGE_TYPES,
        "People.Profile.PersonalPage.Types.Get",
    )


@router.get(
    "/people/profile/preferences",
    operation_id="people_profile_preferences_get",
    tags=["people"],
    summary="List of People Profile Preference options",
    description="List of People Profile Preference options",
    response_model=None,
    responses=_LIST_RESPONSES,
    openapi_extra=_LIST_OPENAPI,
)
async def people_profile_preferences_get(
    request: Request,
    search: SearchParam = None,
) -> Response:
    return await _option_list(
        request,
        search,
        service.PEOPLE_PROFILE_PREFERENCES,
        "People.Profile.Preferences.Get",
    )


# --- people_get -------------------------------------------------------------


@router.get(
    "/people",
    operation_id="people_get",
    tags=["people"],
    summary="Search for FABRIC People by email, name, or UUID",
    description="Search for FABRIC People email, name, or UUID",
    response_model=None,
    responses={200: {"model": People, "description": "OK"}, **_FULL_RESPONSES},
    openapi_extra=_PEOPLE_GET_OPENAPI,
)
async def people_get(
    request: Request,
    search: SearchParam = None,
    exact_match: Annotated[
        ConnexionBoolean, Query(description="Exact Match for Search term")
    ] = False,
    offset: Annotated[
        ConnexionOffset,
        Query(description="number of items to skip before starting to collect the result set"),
    ] = 0,
    limit: Annotated[
        ConnexionLimit,
        Query(description="maximum number of results to return per page (1 or more)"),
    ] = 5,
    session: AsyncSession = Depends(get_session),
) -> Response:
    identity = await cookie_or_bearer_identity(request, session)
    # W1b: a storage_operator token has no person and cannot pass the active
    # gate; it is granted exactly one capability -- an exact lookup
    if identity.source == IdSource.STORAGE_OPERATOR.value:
        if not search or not exact_match:
            return responses.error(
                request,
                403,
                "Forbidden",
                "Permission Denied: a storage operator token may only look up "
                "people with 'search' and 'exact_match=true'",
            )
    elif not identity.active:
        return _not_active(request, identity)
    try:
        body = await service.list_people(session, identity, search, exact_match, offset, limit)
        return responses.success(request, body)
    except Exception as exc:
        return _internal_error(request, "people_get", exc)


# --- people_services_auth_get -----------------------------------------------


@router.get(
    "/people/services-auth",
    operation_id="people_services_auth_get",
    tags=["people"],
    summary="Service authorization details by OIDC sub",
    description="Service authorization details by OIDC sub",
    response_model=None,
    responses={200: {"model": ServiceAuthDetails, "description": "OK"}, **_FULL_RESPONSES},
    openapi_extra=_SERVICES_AUTH_OPENAPI,
)
async def people_services_auth_get(
    request: Request,
    sub: Annotated[str, Query(min_length=SEARCH_MIN_LENGTH, description="subject identifier")],
    session: AsyncSession = Depends(get_session),
) -> Response:
    identity = await cookie_or_bearer_identity(request, session)
    try:
        subs = await service.caller_subs(session, identity)
        if identity.source != IdSource.SERVICES.value and sub not in subs:
            return responses.error(
                request,
                403,
                "Forbidden",
                "User: Does not have permission to access this information.",
            )
        body = await service.services_auth(session, sub)
        if body is None:
            return responses.error(
                request,
                404,
                "Not Found",
                "No match for Person with sub = '{0}'".format(sub),
            )
        return responses.success(request, body)
    except Exception as exc:
        return _internal_error(request, "people_services_auth_get", exc)


# --- people_uuid_get --------------------------------------------------------
# Declared LAST: /people/preferences and /people/services-auth would otherwise
# match {uuid} (Starlette routes in declaration order; the first run of this
# port served services-auth's anonymous 400 as the uuid op's 401).


@router.get(
    "/people/{uuid}",
    operation_id="people_uuid_get",
    tags=["people"],
    summary="Person details by UUID",
    description="Person details by UUID",
    response_model=None,
    responses={200: {"model": PeopleDetails, "description": "OK"}, **_FULL_RESPONSES},
    openapi_extra=_PEOPLE_UUID_GET_OPENAPI,
)
async def people_uuid_get(
    request: Request,
    uuid: Annotated[str, Path(description="universally unique identifier")],
    as_self: Annotated[ConnexionBoolean, Query(description="GET object as Self")] = False,
    session: AsyncSession = Depends(get_session),
) -> Response:
    identity = await cookie_or_bearer_identity(request, session)
    if not identity.active:
        return _not_active(request, identity)
    try:
        body = await service.get_person(session, identity, uuid, as_self)
        if body is None:
            return responses.error(
                request,
                404,
                "Not Found",
                "No match for Person with uuid = '{0}'".format(uuid),
            )
        return responses.success(request, body)
    except Exception as exc:
        return _internal_error(request, "people_uuid_get", exc)
