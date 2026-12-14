"""The eight core-api-metrics read operations — step 17 domain 1.

Ported from response_code/core_api_metrics_controller.py. Seven of the eight
gate on identity; ``/core-api-metrics/overview`` is anonymous.

★ **Read `_denied` before anything else in this file.** The plan called domain
1 the domain that "needs no new auth machinery", which is true of
*authentication* and false of *authorization*. Every one of the seven gated
handlers repeats a guard the first survey missed
(core_api_metrics_controller.py:48, 138, 179, 257, 335, 410, 482), and three
of its properties are easy to get wrong:

* the status is **401, not 403**, for a caller who is demonstrably
  authenticated. Semantically wrong, shipped, and confirmed on alpha-6
  2026-09-05 with a body distinct from the anonymous 401 (219 vs 213 bytes);
* only the ``services`` token class passes. **``readonly`` is denied**, despite
  an error string that reads "must be fabric read-only service user" and
  invites exactly the wrong fix;
* the guard runs **before** any query, so a denied caller never touches the
  data. Preserve that ordering.

Seven call sites. Missing one discloses preferred_email, bastion_login,
display_name and role membership for every person in the testbed.

Contract note (D6): all eight operations declare only 200 and 500 in
swagger.yaml while the handlers also return 400, 401 and 404. The routers
below declare what the wire actually does, following the announcements
precedent where `announcements_get` already declares a 400 the spec does not.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import Response

from fabric_api import responses
from fabric_api.deps.auth import IdentityContext, cookie_or_bearer_identity
from fabric_api.deps.db import get_session
from fabric_api.schemas.core_api_metrics import (
    CoreApiMetricsEvents,
    CoreApiMetricsMemberships,
    CoreApiMetricsOverview,
    CoreApiMetricsPeople,
    CoreApiMetricsPeopleOne,
    CoreApiMetricsProjects,
    CoreApiMetricsProjectsOne,
)
from fabric_api.schemas.errors import (
    BadRequestResponse,
    ForbiddenResponse,
    InternalServerErrorResponse,
    NotFoundResponse,
    UnauthorizedResponse,
)
from fabric_api.security.vouch import IdSource
from fabric_api.services import core_api_metrics as service
from fabric_api.services.core_api_metrics import MetricsBadRequest
from fabric_api.validation import MetricsEventType

router = APIRouter()

# verbatim from core_api_metrics_controller.py -- seven identical call sites
_DENIED = (
    "Permission Denied: must be fabric read-only service user or fabric "
    "facility operator"
)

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

_METRICS_READ_OPENAPI = {
    "security": [{"VouchSession": []}, {"FabricBearer": []}],
    "x-fabric-authz": {
        "anonymous": False,
        "roles": {"anyOf": ["facility-operators", "facility-viewers"]},
        "tokenClasses": {"anyOf": ["services"]},
        "sideEffects": {
            "callsComanage": False,
            "writesDatabase": False,
            "sendsEmail": False,
        },
    },
}

_GATED_RESPONSES = {
    401: {"model": UnauthorizedResponse, "description": "Unauthorized"},
    403: {"model": ForbiddenResponse, "description": "Forbidden"},
    500: {
        "model": InternalServerErrorResponse,
        "description": "Internal Server Error",
    },
}


def _denied(request: Request, identity: IdentityContext):
    """The legacy authorization guard, or None when the caller may proceed.

    `==` where legacy uses `is`: legacy compares against
    IdSourceEnum.SERVICES.value and happens to hit the same interned string
    object, so `is` works there by accident. Value equality is identical in
    behaviour and does not depend on interning.
    """
    if (
        identity.source == IdSource.SERVICES.value
        or identity.is_facility_operator()
        or identity.is_facility_viewer()
    ):
        return None
    return responses.error(request, 401, "Unauthorized", _DENIED)


@router.get(
    "/core-api-metrics/overview",
    operation_id="core_api_metrics_overview_get",
    tags=["core-api-metrics"],
    summary="Core API metrics overview",
    description="Core API metrics overview",
    response_model=None,
    responses={
        200: {"model": CoreApiMetricsOverview, "description": "OK"},
        500: {
            "model": InternalServerErrorResponse,
            "description": "Internal Server Error",
        },
    },
    openapi_extra=_PUBLIC_READ_OPENAPI,
)
async def core_api_metrics_overview_get(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> Response:
    try:
        return responses.success(request, await service.get_overview(session))
    except Exception as exc:
        details = (
            "Oops! something went wrong with core_api_metrics_overview_get(): "
            "{0}".format(exc)
        )
        return responses.error(request, 500, "Internal Server Error", details)


@router.get(
    "/core-api-metrics/events",
    operation_id="core_api_metrics_events_get",
    tags=["core-api-metrics"],
    summary="Core API metrics events",
    description="Core API metrics events",
    response_model=None,
    responses={
        200: {"model": CoreApiMetricsEvents, "description": "OK"},
        400: {"model": BadRequestResponse, "description": "Bad Request"},
        **_GATED_RESPONSES,
    },
    openapi_extra=_METRICS_READ_OPENAPI,
)
async def core_api_metrics_events_get(
    request: Request,
    event_type: Annotated[MetricsEventType, Query(description="event type")] = "all",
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
        body = await service.list_events(session, event_type, start_date, end_date)
        return responses.success(request, body)
    except MetricsBadRequest as exc:
        return responses.error(request, 400, "Bad Request", exc.details)
    except Exception as exc:
        details = (
            "Oops! something went wrong with core_api_metrics_events_get(): {0}".format(
                exc
            )
        )
        return responses.error(request, 500, "Internal Server Error", details)


@router.get(
    "/core-api-metrics/events/people-membership/{uuid}",
    operation_id="core_api_metrics_events_people_membership_uuid_get",
    tags=["core-api-metrics"],
    summary="Core API metrics people membership events by UUID",
    description="Core API metrics people membership events by UUID",
    response_model=None,
    responses={
        200: {"model": CoreApiMetricsMemberships, "description": "OK"},
        **_GATED_RESPONSES,
    },
    openapi_extra=_METRICS_READ_OPENAPI,
)
async def core_api_metrics_events_people_membership_uuid_get(
    request: Request,
    uuid: Annotated[str, Path(description="universally unique identifier")],
    identity: IdentityContext = Depends(cookie_or_bearer_identity),
    session: AsyncSession = Depends(get_session),
) -> Response:
    denied = _denied(request, identity)
    if denied is not None:
        return denied
    try:
        # an unknown uuid is an empty 200 here, NOT a 404 -- the details
        # operations 404 and the membership operations do not
        body = await service.list_people_memberships(session, uuid)
        return responses.success(request, body)
    except Exception as exc:
        details = (
            "Oops! something went wrong with "
            "core_api_metrics_events_people_membership_uuid_get(): {0}".format(exc)
        )
        return responses.error(request, 500, "Internal Server Error", details)


@router.get(
    "/core-api-metrics/events/projects-membership/{uuid}",
    operation_id="core_api_metrics_events_projects_membership_uuid_get",
    tags=["core-api-metrics"],
    summary="Core API metrics projects membership events by UUID",
    description="Core API metrics projects membership events by UUID",
    response_model=None,
    responses={
        200: {"model": CoreApiMetricsMemberships, "description": "OK"},
        **_GATED_RESPONSES,
    },
    openapi_extra=_METRICS_READ_OPENAPI,
)
async def core_api_metrics_events_projects_membership_uuid_get(
    request: Request,
    uuid: Annotated[str, Path(description="universally unique identifier")],
    identity: IdentityContext = Depends(cookie_or_bearer_identity),
    session: AsyncSession = Depends(get_session),
) -> Response:
    denied = _denied(request, identity)
    if denied is not None:
        return denied
    try:
        body = await service.list_project_memberships(session, uuid)
        return responses.success(request, body)
    except Exception as exc:
        details = (
            "Oops! something went wrong with "
            "core_api_metrics_events_projects_membership_uuid_get(): {0}".format(exc)
        )
        return responses.error(request, 500, "Internal Server Error", details)


@router.get(
    "/core-api-metrics/people",
    operation_id="core_api_metrics_people_get",
    tags=["core-api-metrics"],
    summary="Core API metrics people",
    description="Core API metrics people",
    response_model=None,
    responses={
        200: {"model": CoreApiMetricsPeople, "description": "OK"},
        **_GATED_RESPONSES,
    },
    openapi_extra=_METRICS_READ_OPENAPI,
)
async def core_api_metrics_people_get(
    request: Request,
    identity: IdentityContext = Depends(cookie_or_bearer_identity),
    session: AsyncSession = Depends(get_session),
) -> Response:
    denied = _denied(request, identity)
    if denied is not None:
        return denied
    try:
        return responses.success(request, await service.list_people(session))
    except Exception as exc:
        details = (
            "Oops! something went wrong with core_api_metrics_people_get(): {0}".format(
                exc
            )
        )
        return responses.error(request, 500, "Internal Server Error", details)


@router.get(
    "/core-api-metrics/people-details/{uuid}",
    operation_id="core_api_metrics_people_details_uuid_get",
    tags=["core-api-metrics"],
    summary="Core API metrics people details by UUID",
    description="Core API metrics people details by UUID",
    response_model=None,
    responses={
        200: {"model": CoreApiMetricsPeopleOne, "description": "OK"},
        404: {"model": NotFoundResponse, "description": "Not Found"},
        **_GATED_RESPONSES,
    },
    openapi_extra=_METRICS_READ_OPENAPI,
)
async def core_api_metrics_people_details_uuid_get(
    request: Request,
    uuid: Annotated[str, Path(description="universally unique identifier")],
    identity: IdentityContext = Depends(cookie_or_bearer_identity),
    session: AsyncSession = Depends(get_session),
) -> Response:
    denied = _denied(request, identity)
    if denied is not None:
        return denied
    try:
        body = await service.get_person(session, uuid)
        if body is None:
            return responses.error(
                request,
                404,
                "Not Found",
                "No match for Person with uuid = '{0}'".format(uuid),
            )
        return responses.success(request, body)
    except Exception as exc:
        # legacy names the OLD operationId in this string -- keep it
        details = (
            "Oops! something went wrong with core_api_metrics_people_uuid_get(): "
            "{0}".format(exc)
        )
        return responses.error(request, 500, "Internal Server Error", details)


@router.get(
    "/core-api-metrics/projects",
    operation_id="core_api_metrics_projects_get",
    tags=["core-api-metrics"],
    summary="Core API metrics projects",
    description="Core API metrics projects",
    response_model=None,
    responses={
        200: {"model": CoreApiMetricsProjects, "description": "OK"},
        **_GATED_RESPONSES,
    },
    openapi_extra=_METRICS_READ_OPENAPI,
)
async def core_api_metrics_projects_get(
    request: Request,
    identity: IdentityContext = Depends(cookie_or_bearer_identity),
    session: AsyncSession = Depends(get_session),
) -> Response:
    denied = _denied(request, identity)
    if denied is not None:
        return denied
    try:
        return responses.success(request, await service.list_projects(session))
    except Exception as exc:
        details = (
            "Oops! something went wrong with core_api_metrics_projects_get(): "
            "{0}".format(exc)
        )
        return responses.error(request, 500, "Internal Server Error", details)


@router.get(
    "/core-api-metrics/projects-details/{uuid}",
    operation_id="core_api_metrics_projects_details_uuid_get",
    tags=["core-api-metrics"],
    summary="Core API metrics projects details by UUID",
    description="Core API metrics projects details by UUID",
    response_model=None,
    responses={
        200: {"model": CoreApiMetricsProjectsOne, "description": "OK"},
        404: {"model": NotFoundResponse, "description": "Not Found"},
        **_GATED_RESPONSES,
    },
    openapi_extra=_METRICS_READ_OPENAPI,
)
async def core_api_metrics_projects_details_uuid_get(
    request: Request,
    uuid: Annotated[str, Path(description="universally unique identifier")],
    identity: IdentityContext = Depends(cookie_or_bearer_identity),
    session: AsyncSession = Depends(get_session),
) -> Response:
    denied = _denied(request, identity)
    if denied is not None:
        return denied
    try:
        body = await service.get_project(session, uuid)
        if body is None:
            return responses.error(
                request,
                404,
                "Not Found",
                "No match for Project with uuid = '{0}'".format(uuid),
            )
        return responses.success(request, body)
    except Exception as exc:
        # legacy names the OLD operationId in this string -- keep it
        details = (
            "Oops! something went wrong with core_api_metrics_projects_uuid_get(): "
            "{0}".format(exc)
        )
        return responses.error(request, 500, "Internal Server Error", details)
