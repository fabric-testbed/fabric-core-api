"""GET /announcements + GET /announcements/{uuid} — operationIds
announcements_get / announcements_uuid_get (ported from
response_code/announcements_controller.py; both anonymous per auth_policy).

Typed query parameters keep the generated OpenAPI contract complete. Custom
Pydantic pre-validators preserve Connexion's narrower coercion behavior, and
the app-level validation handler renders the constant cors_400 body (not 422).
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import Response

from fabric_api import responses
from fabric_api.deps.db import get_session
from fabric_api.schemas.announcements import Announcements, AnnouncementsDetails
from fabric_api.schemas.errors import (
    BadRequestResponse,
    ForbiddenResponse,
    InternalServerErrorResponse,
    NotFoundResponse,
    UnauthorizedResponse,
)
from fabric_api.services import announcements as service
from fabric_api.validation import (
    AnnouncementType,
    ConnexionBoolean,
    ConnexionLimit,
    ConnexionOffset,
    LIMIT_DEFAULT,
    OFFSET_DEFAULT,
    SEARCH_MIN_LENGTH,
    SEARCH_PATTERN,
)

router = APIRouter()

_PUBLIC_READ_OPENAPI = {
    "security": [],
    "x-fabric-authz": {
        "anonymous": True,
        "sideEffects": {
            "callsComanage": False,
            "writesDatabase": False,
            "sendsEmail": False,
        },
    },
}


@router.get(
    "/announcements",
    operation_id="announcements_get",
    tags=["announcements"],
    summary="Search for FABRIC Announcements",
    description="Search for FABRIC Announcements",
    response_model=None,
    responses={
        200: {"model": Announcements, "description": "OK"},
        400: {"model": BadRequestResponse, "description": "Bad Request"},
        401: {"model": UnauthorizedResponse, "description": "Unauthorized"},
        403: {"model": ForbiddenResponse, "description": "Forbidden"},
        500: {
            "model": InternalServerErrorResponse,
            "description": "Internal Server Error",
        },
    },
    openapi_extra=_PUBLIC_READ_OPENAPI,
)
async def announcements_get(
    request: Request,
    announcement_type: Annotated[
        AnnouncementType,
        Query(description="announcement type"),
    ] = None,
    is_active: Annotated[
        ConnexionBoolean,
        Query(description="is active"),
    ] = None,
    search: Annotated[
        str,
        Query(
            min_length=SEARCH_MIN_LENGTH,
            pattern=SEARCH_PATTERN,
            description="search term applied",
        ),
    ] = None,
    offset: Annotated[
        ConnexionOffset,
        Query(
            description="number of items to skip before starting to collect the result set",
        ),
    ] = OFFSET_DEFAULT,
    limit: Annotated[
        ConnexionLimit,
        Query(
            description="maximum number of results to return per page (1 or more)",
        ),
    ] = LIMIT_DEFAULT,
    session: AsyncSession = Depends(get_session),
) -> Response:
    try:
        body = await service.list_announcements(
            session, announcement_type, is_active, search, offset, limit
        )
        return responses.success(request, body)
    except Exception as exc:
        details = "Oops! something went wrong with announcements_get(): {0}".format(exc)
        return responses.error(request, 500, "Internal Server Error", details)


@router.get(
    "/announcements/{uuid}",
    operation_id="announcements_uuid_get",
    tags=["announcements"],
    summary="Announcement details by UUID",
    description="Announcement details by UUID",
    response_model=None,
    responses={
        200: {"model": AnnouncementsDetails, "description": "OK"},
        401: {"model": UnauthorizedResponse, "description": "Unauthorized"},
        403: {"model": ForbiddenResponse, "description": "Forbidden"},
        404: {"model": NotFoundResponse, "description": "Not Found"},
        500: {
            "model": InternalServerErrorResponse,
            "description": "Internal Server Error",
        },
    },
    openapi_extra=_PUBLIC_READ_OPENAPI,
)
async def announcements_uuid_get(
    request: Request,
    uuid: Annotated[str, Path(description="universally unique identifier")],
    session: AsyncSession = Depends(get_session),
) -> Response:
    try:
        body = await service.get_announcement(session, uuid)
        if body is None:
            return responses.error(
                request,
                404,
                "Not Found",
                "No match for Announcement with uuid = '{0}'".format(uuid),
            )
        return responses.success(request, body)
    except Exception as exc:
        details = (
            "Oops! something went wrong with announcements_uuid_get(): {0}".format(exc)
        )
        return responses.error(request, 500, "Internal Server Error", details)
