"""The five quotas operations -- step 17 domain 5 (17f-3).

Ported from controllers/quotas_controller.py + response_code/
quotas_controller.py (both unchanged on the legacy stack). All five are
``@login_or_token_required``; the guard is legacy's on every op --
``id_source == token-services`` or ``is_facility_operator()`` (no active
check, Q14) -- and the deny split is legacy's: ``quotas_get`` answers 401
"Permission Denied ...", the other four 403 (Q8).

Request order, as legacy (parity-cases §2):

1. FastAPI validates query and body BEFORE the handler, and the 400 bytes
   come from Connexion's own validator through the app-level handler
   (``fabric_api.validation``) -- so validation precedes authentication;
2. ``codegen_payload`` -- the ``QuotasPost``/``QuotasPut.from_dict`` int ->
   float coercion -- runs next, still before auth (it cannot fail since the
   +-1e15 bound, §12.7);
3. the identity is resolved IN THE HANDLER BODY (the 17d-3 rule), then the
   guard, then the handler's pre-checks (POST pre-validation; the PUT /
   DELETE 404; DELETE's replay before its 404), then the producer.

Contract note (D6): ``quotas_post`` returns the missing-project 404 its spec
omits (``UNDOCUMENTED_IN_CANONICAL``); POST's documented 423 is unreachable
(creates carry no resource uuid) and stays documented.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import Response

from swagger_server.api_logger import consoleLogger

from fabric_api import responses
from fabric_api.deps.auth import cookie_or_bearer_identity
from fabric_api.deps.db import get_session
from fabric_api.schemas.errors import (
    BadRequestResponse,
    ConflictResponse,
    ForbiddenResponse,
    InternalServerErrorResponse,
    LockedResponse,
    NotFoundResponse,
    UnauthorizedResponse,
)
from fabric_api.schemas.quotas import (
    Quotas,
    QuotasDetails,
    QuotasPost,
    QuotasPut,
    Status200OkNoContent,
    codegen_payload,
)
from fabric_api.services import quotas as service
from fabric_api.validation import ConnexionLimit, ConnexionOffset

router = APIRouter()

_READ_SIDE_EFFECTS = {
    "callsComanage": False,
    "writesDatabase": False,
    "sendsEmail": False,
}
_WRITE_SIDE_EFFECTS = {
    "callsComanage": False,
    "writesDatabase": True,
    "sendsEmail": False,
}
_SECURITY = [{"VouchSession": []}, {"FabricBearer": []}]


def _openapi(side_effects):
    # the x-fabric-authz blocks, copied from swagger.yaml
    return {
        "security": _SECURITY,
        "x-fabric-authz": {
            "anonymous": False,
            "roles": {"anyOf": ["facility-operators"]},
            "tokenClasses": {"anyOf": ["services"]},
            "sideEffects": side_effects,
        },
    }


_QUOTAS_READ_OPENAPI = _openapi(_READ_SIDE_EFFECTS)
_QUOTAS_WRITE_OPENAPI = _openapi(_WRITE_SIDE_EFFECTS)

_R400 = {"model": BadRequestResponse, "description": "Bad Request"}
_R401 = {"model": UnauthorizedResponse, "description": "Unauthorized"}
_R403 = {"model": ForbiddenResponse, "description": "Forbidden"}
_R404 = {"model": NotFoundResponse, "description": "Not Found"}
_R409 = {"model": ConflictResponse, "description": "Conflict"}
_R423 = {"model": LockedResponse, "description": "Locked"}
_R500 = {"model": InternalServerErrorResponse, "description": "Internal Server Error"}
_R202 = {
    "model": Status200OkNoContent,
    "description": "Accepted",
    "headers": {
        "Location": {
            "description": "URL of the operation record to poll",
            "schema": {"type": "string"},
        }
    },
}

UuidPath = Annotated[str, Path(description="universally unique identifier")]


def _denied(request: Request, status: int):
    message = "Unauthorized" if status == 401 else "Forbidden"
    return responses.error(request, status, message, service.DENIED_DETAILS)


def _internal_error(request: Request, op: str, exc: Exception):
    details = "Oops! something went wrong with {0}(): {1}".format(op, exc)
    consoleLogger.error(details)
    return responses.error(request, 500, "Internal Server Error", details)


# --- /quotas ----------------------------------------------------------------------


@router.get(
    "/quotas",
    operation_id="quotas_get",
    tags=["quotas"],
    summary="Get list of Resource Quotas",
    description="Get list of Resource Quotas",
    response_model=None,
    responses={
        200: {"model": Quotas, "description": "OK"},
        400: _R400,
        401: _R401,
        403: _R403,
        404: _R404,
        500: _R500,
    },
    openapi_extra=_QUOTAS_READ_OPENAPI,
)
async def quotas_get(
    request: Request,
    project_uuid: Annotated[str, Query(description="project uuid")] = None,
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
    session: AsyncSession = Depends(get_session),
) -> Response:
    identity = await cookie_or_bearer_identity(request, session)
    # Q16: legacy print(id_source) is dropped (stdout only)
    if not service.may_access(identity):
        return _denied(request, 401)
    try:
        body = await service.list_quotas(session, offset, limit, project_uuid)
        return responses.success(request, body)
    except service.QuotaReadNotFound as err:
        return responses.error(request, 404, "Not Found", err.details)
    except Exception as exc:
        return _internal_error(request, "quotas_get", exc)


@router.post(
    "/quotas",
    operation_id="quotas_post",
    tags=["quotas"],
    summary="Create new Resource Quota",
    description="Create new Resource Quota",
    response_model=None,
    responses={
        200: {"model": QuotasDetails, "description": "OK"},
        202: _R202,
        400: _R400,
        401: _R401,
        403: _R403,
        404: _R404,
        409: _R409,
        423: _R423,
        500: _R500,
    },
    openapi_extra=_QUOTAS_WRITE_OPENAPI,
)
async def quotas_post(
    request: Request,
    body: QuotasPost,
    session: AsyncSession = Depends(get_session),
) -> Response:
    payload = codegen_payload(body)
    identity = await cookie_or_bearer_identity(request, session)
    if not service.may_access(identity):
        return _denied(request, 403)
    try:
        try:
            await service.prevalidate_post(session, payload)
        except service.QuotaPreValidationError as err:
            if err.log:
                consoleLogger.error(err.details)
            message = "Not Found" if err.status == 404 else "Bad Request"
            return responses.error(request, err.status, message, err.details)
        return await service.run_quota_operation(
            request,
            session,
            operation_type=service.OPERATION_TYPE_CREATE,
            resource_uuid=None,
            requested_by_uuid=service.requested_by(identity),
            payload=payload,
        )
    except Exception as exc:
        return _internal_error(request, "quotas_post", exc)


# --- /quotas/{uuid} -----------------------------------------------------------------


@router.get(
    "/quotas/{uuid}",
    operation_id="quotas_uuid_get",
    tags=["quotas"],
    summary="Get single Resource Quota by UUID",
    description="Get single Resource Quota by UUID",
    response_model=None,
    responses={
        200: {"model": QuotasDetails, "description": "OK"},
        401: _R401,
        403: _R403,
        404: _R404,
        500: _R500,
    },
    openapi_extra=_QUOTAS_READ_OPENAPI,
)
async def quotas_uuid_get(
    request: Request,
    uuid: UuidPath,
    session: AsyncSession = Depends(get_session),
) -> Response:
    identity = await cookie_or_bearer_identity(request, session)
    if not service.may_access(identity):
        return _denied(request, 403)
    try:
        row = await service.find_quota(session, uuid)
        if row is None:
            return responses.error(
                request, 404, "Not Found", service.quota_not_found_details(uuid)
            )
        return responses.success(request, service.quota_details_dict(row))
    except Exception as exc:
        return _internal_error(request, "quotas_uuid_get", exc)


@router.put(
    "/quotas/{uuid}",
    operation_id="quotas_uuid_put",
    tags=["quotas"],
    summary="Update single Resource Quota by UUID",
    description="Update single Resource Quota by UUID",
    response_model=None,
    responses={
        200: {"model": Status200OkNoContent, "description": "OK"},
        202: _R202,
        400: _R400,
        401: _R401,
        403: _R403,
        404: _R404,
        409: _R409,
        423: _R423,
        500: _R500,
    },
    openapi_extra=_QUOTAS_WRITE_OPENAPI,
)
async def quotas_uuid_put(
    request: Request,
    uuid: UuidPath,
    body: QuotasPut,
    session: AsyncSession = Depends(get_session),
) -> Response:
    payload = codegen_payload(body)
    identity = await cookie_or_bearer_identity(request, session)
    if not service.may_access(identity):
        return _denied(request, 403)
    try:
        row = await service.find_quota(session, uuid)
        if row is None:
            return responses.error(
                request, 404, "Not Found", service.quota_not_found_details(uuid)
            )
        # Q3: the body's own checks run inside the executor, after admission
        return await service.run_quota_operation(
            request,
            session,
            operation_type=service.OPERATION_TYPE_UPDATE,
            resource_uuid=str(row.uuid),
            requested_by_uuid=service.requested_by(identity),
            payload=payload,
        )
    except Exception as exc:
        return _internal_error(request, "quotas_uuid_put", exc)


@router.delete(
    "/quotas/{uuid}",
    operation_id="quotas_uuid_delete",
    tags=["quotas"],
    summary="Delete single Resource Quota by UUID",
    description="Delete single Resource Quota by UUID",
    response_model=None,
    responses={
        200: {"model": Status200OkNoContent, "description": "OK"},
        202: _R202,
        400: _R400,
        401: _R401,
        403: _R403,
        404: _R404,
        423: _R423,
        500: _R500,
    },
    openapi_extra=_QUOTAS_WRITE_OPENAPI,
)
async def quotas_uuid_delete(
    request: Request,
    uuid: UuidPath,
    session: AsyncSession = Depends(get_session),
) -> Response:
    identity = await cookie_or_bearer_identity(request, session)
    if not service.may_access(identity):
        return _denied(request, 403)
    try:
        row = await service.find_quota(session, uuid)
        if row is None:
            replay = await service.replay_quota_operation_if_present(
                request, session, service.OPERATION_TYPE_DELETE, uuid
            )
            if replay is not None:
                return replay
            return responses.error(
                request, 404, "Not Found", service.quota_not_found_details(uuid)
            )
        return await service.run_quota_operation(
            request,
            session,
            operation_type=service.OPERATION_TYPE_DELETE,
            resource_uuid=str(row.uuid),
            requested_by_uuid=service.requested_by(identity),
            payload={},
        )
    except Exception as exc:
        return _internal_error(request, "quotas_uuid_delete", exc)
