"""The six storage operations -- step 17 domain 4 (17e-3), the first write
domain of the port.

Ported from response_code/storage_controller.py (unchanged on the legacy
stack). All six are ``@login_or_token_required``; the guards are legacy's,
measured in docs/step17-17e-parity-cases.md §1 and carried as they are (A3
adds no auth licence to writes):

* **reads** -- ``storage_get`` and ``storage_uuid_get`` promote a
  readonly/services token to the first facility operator and then apply the
  in-body active-user 403 (B); the list lets a storage_operator token read
  every row AS ITSELF (no active check, no person), the detail has NO
  storage_operator branch and 403s it (B, the D2 shape 17e-1 left on the
  read side); ``storage_sites_get`` is the decorator and nothing else -- an
  inactive or unknown-sub cookie is served the list;
* **writes** -- ``storage_post``, ``storage_uuid_patch``,
  ``storage_uuid_delete`` authorize one axis: the storage_operator class, or
  an active person holding the facility-operators role (C names the caller,
  ``'None'`` for every token). Membership plays no part.

★ **Validation runs before authentication** on this domain as on 17d's:
Connexion validates the query AND the request body before the decorator, so
an anonymous POST with ``volume_name: "abcd"`` is a 400, a ``text/plain``
body is Connexion's 415 problem document, and a valid anonymous body is the
401 A (parity-cases §2). FastAPI validates before the handler too; the
identity is resolved IN THE HANDLER BODY (the 17d-3 rule) so the framework's
400 stays ahead of the gate, and the body 400 bytes come from
``fabric_api.validation.body_validation_verdict`` -- Connexion's own
validator -- through the app-level handler.

The ``{uuid}`` routes are declared LAST so ``/storage/sites`` matches its
own route (Starlette routes in declaration order).

Contract note (D6): ``storage_sites_get`` declares only 200/500 while the
handler returns the framework 400 and the decorator's 401; ``storage_post``
and ``storage_uuid_patch`` return the 404s (project, requested_by, storage)
their spec omits. Those join ``UNDOCUMENTED_IN_CANONICAL``.
"""

import os
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import Response

from fabric_api import responses
from fabric_api.deps.auth import cookie_or_bearer_gate, cookie_or_bearer_identity
from fabric_api.deps.db import get_session
from fabric_api.schemas.errors import (
    BadRequestResponse,
    ConflictResponse,
    ForbiddenResponse,
    InternalServerErrorResponse,
    NotFoundResponse,
    UnauthorizedResponse,
)
from fabric_api.schemas.storage import (
    ApiOptions,
    Status200OkNoContent,
    Storage,
    StorageMany,
    StoragePatch,
    StoragePost,
)
from fabric_api.services import storage as service
from fabric_api.validation import (
    SEARCH_MIN_LENGTH,
    ConnexionLimit,
    ConnexionOffset,
)

router = APIRouter()

_READ_SIDE_EFFECTS = {
    "callsComanage": False,
    "writesDatabase": False,
    "sendsEmail": False,
}
# A3 clause (c): declared honestly -- the database is written, nothing else
_WRITE_SIDE_EFFECTS = {
    "callsComanage": False,
    "writesDatabase": True,
    "sendsEmail": False,
}
_SECURITY = [{"VouchSession": []}, {"FabricBearer": []}]

# the six x-fabric-authz blocks, copied from swagger.yaml (regenerated at
# 17e-1 from auth_policy.yaml: D1 dropped facility-viewers from the reads)
_STORAGE_GET_OPENAPI = {
    "security": _SECURITY,
    "x-fabric-authz": {
        "anonymous": False,
        "roles": {"anyOf": ["facility-operators"]},
        "ownership": {"anyOf": ["project-member"]},
        "tokenClasses": {"anyOf": ["readonly", "services", "storage_operator"]},
        "sideEffects": _READ_SIDE_EFFECTS,
    },
}
_STORAGE_WRITE_OPENAPI = {
    "security": _SECURITY,
    "x-fabric-authz": {
        "anonymous": False,
        "roles": {"anyOf": ["facility-operators"]},
        "tokenClasses": {"anyOf": ["storage_operator"]},
        "sideEffects": _WRITE_SIDE_EFFECTS,
    },
}
_STORAGE_SITES_OPENAPI = {
    "security": _SECURITY,
    "x-fabric-authz": {"anonymous": False, "sideEffects": _READ_SIDE_EFFECTS},
}
_STORAGE_UUID_GET_OPENAPI = {
    "security": _SECURITY,
    "x-fabric-authz": {
        "anonymous": False,
        "roles": {"anyOf": ["facility-operators"]},
        "ownership": {"anyOf": ["project-member"]},
        "tokenClasses": {"anyOf": ["readonly", "services"]},
        "sideEffects": _READ_SIDE_EFFECTS,
    },
}

_R400 = {"model": BadRequestResponse, "description": "Bad Request"}
_R401 = {"model": UnauthorizedResponse, "description": "Unauthorized"}
_R403 = {"model": ForbiddenResponse, "description": "Forbidden"}
_R404 = {"model": NotFoundResponse, "description": "Not Found"}
_R409 = {"model": ConflictResponse, "description": "Conflict"}
_R500 = {"model": InternalServerErrorResponse, "description": "Internal Server Error"}

SearchParam = Annotated[
    str, Query(min_length=SEARCH_MIN_LENGTH, description="search term applied")
]
UuidPath = Annotated[str, Path(description="universally unique identifier")]


def _not_active(request: Request, identity):
    """The read-path active gate (storage_controller.py :110-112, :385-387):
    a 403 naming the caller -- 'None' for a token or an unknown sub."""
    return responses.error(
        request,
        403,
        "Forbidden",
        "User: '{0}' is not registered as an active FABRIC user".format(
            identity.display_name
        ),
    )


def _may_write(identity) -> bool:
    """The write axis (:208, :310, :435): storage_operator, or an active
    facility operator."""
    return identity.is_storage_operator or (
        identity.active and identity.is_facility_operator()
    )


def _not_operator(request: Request, identity):
    return responses.error(
        request,
        403,
        "Forbidden",
        "User: '{0}' is not registered as an active FABRIC user or not in group '{1}'".format(
            identity.display_name, os.getenv("COU_NAME_FACILITY_OPERATORS")
        ),
    )


def _storage_error(request: Request, err: service.StorageError):
    return responses.error(request, err.status, err.message, err.details)


def _internal_error(request: Request, op: str, exc: Exception):
    details = "Oops! something went wrong with {0}(): {1}".format(op, exc)
    return responses.error(request, 500, "Internal Server Error", details)


# --- storage_get -------------------------------------------------------------


@router.get(
    "/storage",
    operation_id="storage_get",
    tags=["storage"],
    summary="Get active Storage allocations",
    description="Get active Storage allocations",
    response_model=None,
    responses={
        200: {"model": StorageMany, "description": "OK"},
        400: _R400,
        401: _R401,
        403: _R403,
        404: _R404,
        500: _R500,
    },
    openapi_extra=_STORAGE_GET_OPENAPI,
)
async def storage_get(
    request: Request,
    offset: Annotated[
        ConnexionOffset,
        Query(
            description="number of items to skip before starting to collect the result set"
        ),
    ] = 0,
    limit: Annotated[
        ConnexionLimit,
        Query(description="maximum number of results to return per page (1 or more)"),
    ] = 5,
    project_uuid: Annotated[str, Query(description="project uuid")] = None,
    session: AsyncSession = Depends(get_session),
) -> Response:
    identity = await cookie_or_bearer_identity(request, session)
    try:
        identity = await service.promote_reader(session, identity)
        # W1b: storage_operator reads every allocation as the credential
        # itself -- promoted to nobody, no active check
        if not identity.is_storage_operator and not identity.active:
            return _not_active(request, identity)
        body = await service.list_storage(
            session, identity, offset, limit, project_uuid
        )
        return responses.success(request, body)
    except service.StorageError as err:
        return _storage_error(request, err)
    except Exception as exc:
        return _internal_error(request, "storage_get", exc)


# --- storage_post ------------------------------------------------------------


@router.post(
    "/storage",
    operation_id="storage_post",
    tags=["storage"],
    summary="Create a Storage allocation",
    description="Create a Storage allocation",
    response_model=None,
    responses={
        200: {"model": Storage, "description": "OK"},
        400: _R400,
        401: _R401,
        403: _R403,
        404: _R404,
        409: _R409,
        500: _R500,
    },
    openapi_extra=_STORAGE_WRITE_OPENAPI,
)
async def storage_post(
    request: Request,
    body: StoragePost,
    session: AsyncSession = Depends(get_session),
) -> Response:
    identity = await cookie_or_bearer_identity(request, session)
    try:
        if not _may_write(identity):
            return _not_operator(request, identity)
        # 17e-1 (D2): the body is the row just created, no tail call into
        # the decorated read
        result = await service.create_storage(session, identity, body)
        return responses.success(request, result)
    except service.StorageError as err:
        return _storage_error(request, err)
    except Exception as exc:
        return _internal_error(request, "storage_post", exc)


# --- storage_sites_get --------------------------------------------------------


@router.get(
    "/storage/sites",
    operation_id="storage_sites_get",
    tags=["storage"],
    summary="List of Storage site options",
    description="List of Storage site options",
    response_model=None,
    responses={
        200: {"model": ApiOptions, "description": "OK"},
        400: _R400,
        401: _R401,
        500: _R500,
    },
    openapi_extra=_STORAGE_SITES_OPENAPI,
)
async def storage_sites_get(
    request: Request,
    search: SearchParam = None,
    session: AsyncSession = Depends(get_session),
) -> Response:
    # the decorator is the whole gate: no person is ever resolved
    await cookie_or_bearer_gate(request, session)
    try:
        return responses.success(request, service.STORAGE_SITES.envelope(search))
    except Exception:
        # legacy: a constant, not the exception text
        return responses.error(
            request,
            500,
            "Internal Server Error",
            "Ooops! something has gone wrong with storage_sites_get()",
        )


# --- the {uuid} routes, declared last -----------------------------------------


@router.get(
    "/storage/{uuid}",
    operation_id="storage_uuid_get",
    tags=["storage"],
    summary="Storage allocation details by UUID",
    description="Storage allocation details by UUID",
    response_model=None,
    responses={
        200: {"model": Storage, "description": "OK"},
        401: _R401,
        403: _R403,
        404: _R404,
        500: _R500,
    },
    openapi_extra=_STORAGE_UUID_GET_OPENAPI,
)
async def storage_uuid_get(
    request: Request,
    uuid: UuidPath,
    session: AsyncSession = Depends(get_session),
) -> Response:
    identity = await cookie_or_bearer_identity(request, session)
    try:
        identity = await service.promote_reader(session, identity)
        # no storage_operator branch here: the token's empty person fails
        # the active check (parity-cases §1.2, the D2 read side)
        if not identity.active:
            return _not_active(request, identity)
        body = await service.get_storage(session, identity, uuid)
        return responses.success(request, body)
    except service.StorageError as err:
        return _storage_error(request, err)
    except Exception as exc:
        return _internal_error(request, "storage_uuid_get", exc)


@router.delete(
    "/storage/{uuid}",
    operation_id="storage_uuid_delete",
    tags=["storage"],
    summary="Delete Storage allocation by UUID",
    description="Delete Storage allocation by UUID",
    response_model=None,
    responses={
        200: {"model": Status200OkNoContent, "description": "OK"},
        401: _R401,
        403: _R403,
        404: _R404,
        500: _R500,
    },
    openapi_extra=_STORAGE_WRITE_OPENAPI,
)
async def storage_uuid_delete(
    request: Request,
    uuid: UuidPath,
    session: AsyncSession = Depends(get_session),
) -> Response:
    identity = await cookie_or_bearer_identity(request, session)
    try:
        if not _may_write(identity):
            return _not_operator(request, identity)
        result = await service.delete_storage(session, identity, uuid)
        return responses.success(request, result)
    except service.StorageError as err:
        return _storage_error(request, err)
    except Exception as exc:
        return _internal_error(request, "storage_uuid_delete", exc)


@router.patch(
    "/storage/{uuid}",
    operation_id="storage_uuid_patch",
    tags=["storage"],
    summary="Update existing Storage allocation",
    description="Update existing Storage allocation",
    response_model=None,
    responses={
        200: {"model": Status200OkNoContent, "description": "OK"},
        400: _R400,
        401: _R401,
        403: _R403,
        404: _R404,
        409: _R409,
        500: _R500,
    },
    openapi_extra=_STORAGE_WRITE_OPENAPI,
)
async def storage_uuid_patch(
    request: Request,
    uuid: UuidPath,
    body: StoragePatch,
    session: AsyncSession = Depends(get_session),
) -> Response:
    identity = await cookie_or_bearer_identity(request, session)
    try:
        if not _may_write(identity):
            return _not_operator(request, identity)
        result = await service.patch_storage(session, identity, uuid, body)
        return responses.success(request, result)
    except service.StorageError as err:
        return _storage_error(request, err)
    except Exception as exc:
        return _internal_error(request, "storage_uuid_patch", exc)
