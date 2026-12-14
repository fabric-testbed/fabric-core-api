"""GET /projects/{uuid} — operationId projects_uuid_get (the step-14b spike).

Anonymous per auth_policy (in-body tiering); since 16a the authenticated
tiers resolve through the ported auth stack (deps/auth.optional_identity —
the legacy get_person_by_login_claims contract: never 401s, bad credentials
degrade to the anonymous tier).
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Path
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import Response

from fabric_api import responses
from fabric_api.deps.auth import IdentityContext, optional_identity
from fabric_api.deps.db import get_session
from fabric_api.schemas.errors import (
    ForbiddenResponse,
    InternalServerErrorResponse,
    NotFoundResponse,
    UnauthorizedResponse,
)
from fabric_api.schemas.projects import ProjectsDetails
from fabric_api.services import projects as service
from fabric_api.services.projects import ProjectForbidden

router = APIRouter()

_PROJECT_READ_OPENAPI = {
    # The canonical operation contract, enforced at runtime by
    # deps/auth.optional_identity since 16a.
    "security": [{}, {"VouchSession": []}, {"FabricBearer": []}],
    "x-fabric-authz": {
        "anonymous": True,
        "roles": {"anyOf": ["facility-operators", "facility-viewers"]},
        "sideEffects": {
            "callsComanage": False,
            "writesDatabase": False,
            "sendsEmail": False,
        },
    },
}


@router.get(
    "/projects/{uuid}",
    operation_id="projects_uuid_get",
    tags=["projects"],
    summary="Project details by UUID",
    description="Project details by UUID",
    response_model=None,
    responses={
        200: {"model": ProjectsDetails, "description": "OK"},
        401: {"model": UnauthorizedResponse, "description": "Unauthorized"},
        403: {"model": ForbiddenResponse, "description": "Forbidden"},
        404: {"model": NotFoundResponse, "description": "Not Found"},
        500: {
            "model": InternalServerErrorResponse,
            "description": "Internal Server Error",
        },
    },
    openapi_extra=_PROJECT_READ_OPENAPI,
)
async def projects_uuid_get(
    request: Request,
    uuid: Annotated[str, Path(description="universally unique identifier")],
    session: AsyncSession = Depends(get_session),
    identity: IdentityContext = Depends(optional_identity),
) -> Response:
    try:
        try:
            body = await service.get_project_details(session, uuid, identity)
        except ProjectForbidden as forbidden:
            return responses.error(request, 403, "Forbidden", forbidden.details)
        if body is None:
            return responses.error(
                request,
                404,
                "Not Found",
                "No match for Project with uuid = '{0}'".format(uuid),
            )
        return responses.success(request, body)
    except Exception as exc:
        details = "Oops! something went wrong with projects_uuid_get(): {0}".format(exc)
        return responses.error(request, 500, "Internal Server Error", details)
