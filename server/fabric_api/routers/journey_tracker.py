"""journey_tracker_people_get — step 17 domain 2 (17c-3).

Ported from response_code/journey_tracker_controller.py. One operation,
gated, consumed by publication-tracker's ``sync_fabric_users``.

★ **The guard is domain 1's inverted, and must not be shared with it.**
Measured on the Connexion oracle (docs/step17-17c-parity-cases.md §1):

* only the ``readonly`` token class passes. **``services`` is denied** here,
  the exact opposite of core-api-metrics, behind the *same* error string;
* facility **operators** pass; facility **viewers** are denied — metrics
  admits them;
* denial is a **401**, never a 403, with a body 6 bytes longer than the
  anonymous 401 at indent 0 (183 vs 177), so tripwire (d) can tell them
  apart;
* the guard runs **before** date validation: a 400 is reachable only by an
  authorized caller (§2).

A scoped managed token whose scope excludes this op never reaches `_denied`:
the auth dependency rejects it as anonymous (401 A, not D), as legacy's
decorator does.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import Response

from fabric_api import responses
from fabric_api.deps.auth import IdentityContext, cookie_or_bearer_identity
from fabric_api.deps.db import get_session
from fabric_api.schemas.errors import (
    BadRequestResponse,
    ForbiddenResponse,
    InternalServerErrorResponse,
    NotFoundResponse,
    UnauthorizedResponse,
)
from fabric_api.schemas.journey_tracker import JourneyTrackerPeople
from fabric_api.security.vouch import IdSource
from fabric_api.services import journey_tracker as service
from fabric_api.services.core_api_metrics import MetricsBadRequest

router = APIRouter()

# verbatim from journey_tracker_controller.py -- the metrics string, reused
_DENIED = (
    "Permission Denied: must be fabric read-only service user or fabric "
    "facility operator"
)

_JOURNEY_READ_OPENAPI = {
    "security": [{"VouchSession": []}, {"FabricBearer": []}],
    "x-fabric-authz": {
        "anonymous": False,
        "roles": {"anyOf": ["facility-operators"]},
        "tokenClasses": {"anyOf": ["readonly"]},
        "sideEffects": {
            "callsComanage": False,
            "writesDatabase": False,
            "sendsEmail": False,
        },
    },
}


def _denied(request: Request, identity: IdentityContext):
    """The legacy authorization guard, or None when the caller may proceed.

    `==` where legacy uses `is`, for the reason given in the metrics router.
    No viewer arm and no services arm -- see the module docstring.
    """
    if identity.source == IdSource.READONLY.value or identity.is_facility_operator():
        return None
    return responses.error(request, 401, "Unauthorized", _DENIED)


@router.get(
    "/journey-tracker/people",
    operation_id="journey_tracker_people_get",
    tags=["journey-tracker"],
    summary="Get people information for Journey Tracker",
    description="Get people information for Journey Tracker",
    response_model=None,
    # swagger.yaml's own set. 403 and 404 are declared there but unreachable:
    # denial is a 401 and the op has no path parameter.
    responses={
        200: {"model": JourneyTrackerPeople, "description": "OK"},
        400: {"model": BadRequestResponse, "description": "Bad Request"},
        401: {"model": UnauthorizedResponse, "description": "Unauthorized"},
        403: {"model": ForbiddenResponse, "description": "Forbidden"},
        404: {"model": NotFoundResponse, "description": "Not Found"},
        500: {
            "model": InternalServerErrorResponse,
            "description": "Internal Server Error",
        },
    },
    openapi_extra=_JOURNEY_READ_OPENAPI,
)
async def journey_tracker_people_get(
    request: Request,
    start_date: Annotated[
        str, Query(description="starting date to search from")
    ] = None,
    end_date: Annotated[str, Query(description="end date to search to")] = None,
    identity: IdentityContext = Depends(cookie_or_bearer_identity),
    session: AsyncSession = Depends(get_session),
) -> Response:
    denied = _denied(request, identity)
    if denied is not None:
        return denied
    try:
        body = await service.list_people(session, start_date, end_date)
        return responses.success(request, body)
    except MetricsBadRequest as exc:
        return responses.error(request, 400, "Bad Request", exc.details)
    except Exception as exc:
        details = (
            "Oops! something went wrong with journey_tracker_people_get(): {0}".format(
                exc
            )
        )
        return responses.error(request, 500, "Internal Server Error", details)
