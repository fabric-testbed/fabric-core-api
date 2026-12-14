"""GET /version — operationId version_get (ported from version_controller)."""

from fastapi import APIRouter
from starlette.requests import Request
from starlette.responses import Response

from swagger_server import __API_REFERENCE__, __API_VERSION__

from fabric_api import responses
from fabric_api.schemas.errors import InternalServerErrorResponse
from fabric_api.schemas.version import Version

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
    "/version",
    operation_id="version_get",
    tags=["version"],
    summary="Version",
    description="Version",
    response_model=None,
    responses={
        200: {"model": Version, "description": "OK"},
        500: {
            "model": InternalServerErrorResponse,
            "description": "Internal Server Error",
        },
    },
    openapi_extra=_PUBLIC_READ_OPENAPI,
)
async def version_get(request: Request) -> Response:
    try:
        body = {
            "results": [{"reference": __API_REFERENCE__, "version": __API_VERSION__}],
            "size": 1,
            "status": 200,
            "type": "version",
        }
        return responses.success(request, body)
    except Exception as exc:
        details = "Oops! something went wrong with version_get(): {0}".format(exc)
        return responses.error(request, 500, "Internal Server Error", details)
