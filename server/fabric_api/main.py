"""FastAPI app factory.

create_app() wires the ported routers, the Connexion-parity exception
handlers, and an async engine per app instance. Deployed since 16b as the
``fastapi-server`` compose service (``uvicorn --factory`` via the
``run_fastapi`` entrypoint arm); locally also runnable with
``python -m fabric_api`` (port 6001 by default).
"""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request

from swagger_server import __API_VERSION__

from fabric_api import responses
from fabric_api.deps.auth import AuthenticationRequired
from fabric_api.deps.db import build_engine, build_session_factory
from fabric_api.routers.announcements import router as announcements_router
from fabric_api.routers.core_api_metrics import router as core_api_metrics_router
from fabric_api.routers.journey_tracker import router as journey_tracker_router
from fabric_api.routers.people import router as people_router
from fabric_api.routers.projects import router as projects_router
from fabric_api.routers.quotas import router as quotas_router
from fabric_api.routers.storage import router as storage_router
from fabric_api.routers.version import router as version_router
from fabric_api.validation import (
    OPERATION_BODY_SCHEMAS,
    VALIDATION_ERROR_DETAILS,
    body_validation_verdict,
    connexion_validation_detail,
)

PORTED_OPERATION_IDS = {
    "version_get",
    "announcements_get",
    "announcements_uuid_get",
    "projects_uuid_get",
    # step 17 domain 1 -- core-api-metrics
    "core_api_metrics_overview_get",
    "core_api_metrics_events_get",
    "core_api_metrics_events_people_membership_uuid_get",
    "core_api_metrics_events_projects_membership_uuid_get",
    "core_api_metrics_people_get",
    "core_api_metrics_people_details_uuid_get",
    "core_api_metrics_projects_get",
    "core_api_metrics_projects_details_uuid_get",
    # step 17 domain 2 -- journey-tracker
    "journey_tracker_people_get",
    # step 17 domain 3 -- people reads
    "people_get",
    "people_uuid_get",
    "people_preferences_get",
    "people_profile_otheridentity_types_get",
    "people_profile_personalpage_types_get",
    "people_profile_preferences_get",
    "people_services_auth_get",
    # step 17 domain 4 -- the storage reads
    "storage_get",
    "storage_sites_get",
    "storage_uuid_get",
    # step 17 domain 5 -- the quotas reads
    "quotas_get",
    "quotas_uuid_get",
}

# Amendment A3 clause (d) (docs/step15-gate-decision.md §A3): the write
# ports live in a set of their own. PORTED_OPERATION_IDS keeps its read-only
# invariants (writesDatabase false, GET only); this set carries A3's
# assertions instead -- writesDatabase TRUE, callsComanage and sendsEmail
# false, no remote-I/O name in the legacy handler closure -- pinned by
# test_fastapi_pilot. Every op here writes rows on its own session and an
# audit line, one transaction per request (docs/step17-17e-plan.md §1.2).
PORTED_WRITE_OPERATION_IDS = {
    # step 17 domain 4 -- the storage writes
    "storage_post",
    "storage_uuid_patch",
    "storage_uuid_delete",
    # step 17 domain 5 -- the quotas writes (17f-3); quotas is the first
    # PUT-carrying domain
    "quotas_post",
    "quotas_uuid_put",
    "quotas_uuid_delete",
}

# Amendment A4 clause (f) (docs/step15-gate-decision.md §A4): the writes
# whose closure reaches a job enqueue committed in the same transaction as
# the operation row it is about (A4(a)) -- a subset of
# PORTED_WRITE_OPERATION_IDS that keeps every write-set assertion. Only
# these are exempt from the ``enqueue_job`` name, and only while the domain
# signals test pins the single site: the top-level ``if respond_async:`` of
# fabric_api.services.quotas.run_quota_operation (Prefer: respond-async).
# The worker half stays legacy (A4(c)).
PORTED_ENQUEUE_OPERATION_IDS = {
    "quotas_post",
    "quotas_uuid_put",
    "quotas_uuid_delete",
}


def create_app(dsn: str = None) -> FastAPI:
    # swagger_server.api_logger (imported via deps.auth) runs fileConfig with
    # its default disable_existing_loggers=True INSIDE each uvicorn worker,
    # which silences uvicorn/uvicorn.error/uvicorn.access the moment the app
    # imports — no access lines, no startup lines, and the 16c which-stack
    # attribution check reads blind. Their handler config survives (fileConfig
    # only set the disabled flag), so re-enabling here — which runs after the
    # imports in every worker — restores them without touching legacy logging.
    for logger_name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logging.getLogger(logger_name).disabled = False

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        engine = build_engine(dsn)
        app.state.engine = engine
        app.state.session_factory = build_session_factory(engine)
        yield
        await engine.dispose()

    app = FastAPI(
        title="FABRIC Core API",
        version=__API_VERSION__,
        description=(
            "FastAPI pilot (step 14): ported read operations with wire parity "
            "against the Connexion app. Local-only."
        ),
        lifespan=lifespan,
        redirect_slashes=False,
    )

    app.include_router(version_router)
    app.include_router(announcements_router)
    app.include_router(projects_router)
    app.include_router(core_api_metrics_router)
    app.include_router(journey_tracker_router)
    app.include_router(people_router)
    app.include_router(storage_router)
    app.include_router(quotas_router)

    @app.exception_handler(RequestValidationError)
    async def parity_validation_handler(request: Request, exc: RequestValidationError):
        # constant prefix + the 1.11.4 problem_detail() suffix, reconstructed
        # with connexion's own validator (see validation.py) so both stacks
        # render identical 400 bytes through the split window
        route = request.scope.get("route")
        operation_id = getattr(route, "operation_id", None)
        detail = connexion_validation_detail(operation_id, request.query_params)
        if not detail and operation_id in OPERATION_BODY_SCHEMAS:
            # the request-body half (17e-3): Connexion's ParameterValidator
            # wraps its RequestBodyValidator, so query 400s come first; a
            # body that Flask could not parse under a non-JSON Content-Type
            # is connexion's 415 problem document, not the error envelope
            status, detail = body_validation_verdict(
                operation_id,
                await request.body(),
                request.headers.get("content-type", ""),
            )
            if status == 415:
                return responses.problem_response(415, detail)
        return responses.error(
            request, 400, "Bad Request", VALIDATION_ERROR_DETAILS + detail
        )

    @app.exception_handler(AuthenticationRequired)
    async def authentication_required_handler(
        request: Request, exc: AuthenticationRequired
    ):
        # the legacy cors_401 envelope: errors[{details}] + X-Error + CORS
        return responses.error(request, 401, "Unauthorized", exc.details)

    @app.exception_handler(StarletteHTTPException)
    async def route_miss_handler(request: Request, exc: StarletteHTTPException):
        route = request.scope.get("route")
        operation_id = getattr(route, "operation_id", None)
        if exc.status_code == 400 and operation_id in OPERATION_BODY_SCHEMAS:
            # FastAPI's "There was an error parsing the body": a body json.loads
            # raised a non-JSONDecodeError ValueError on (an integer of more
            # than 4300 digits, invalid UTF-8). Connexion answers those with
            # its own verdict -- "Request body is not valid JSON" (17f-3,
            # parity-cases §12.7)
            status, detail = body_validation_verdict(
                operation_id,
                await request.body(),
                request.headers.get("content-type", ""),
            )
            if status == 415:
                return responses.problem_response(415, detail)
            return responses.error(
                request, 400, "Bad Request", VALIDATION_ERROR_DETAILS + detail
            )
        # requests that never match an operation render connexion's
        # problem+json (no CORS headers), e.g. unknown path or bad method
        return responses.problem_response(exc.status_code)

    def pilot_openapi():
        """Generate the code-first contract without FastAPI's default 422.

        Request validation is deliberately translated to Connexion's 400 wire
        contract above, so advertising 422 would be false. All other operation
        metadata comes from the typed route declarations.
        """
        if app.openapi_schema:
            return app.openapi_schema
        schema = get_openapi(
            title=app.title,
            version=app.version,
            description=app.description,
            routes=app.routes,
        )
        # projects_uuid_get carries the canonical optional-auth contract;
        # since 16a the runtime enforces it through deps/auth.py. Security
        # requirement names must have matching component definitions for a
        # valid OpenAPI document.
        security_schemes = schema.setdefault("components", {}).setdefault(
            "securitySchemes", {}
        )
        security_schemes.update(
            {
                "VouchSession": {
                    "type": "apiKey",
                    "in": "cookie",
                    "name": "VouchCookie",
                    "x-env-name": "VOUCH_COOKIE_NAME",
                },
                "FabricBearer": {
                    "type": "http",
                    "scheme": "bearer",
                    "bearerFormat": "JWT",
                },
            }
        )
        for path_item in schema["paths"].values():
            for operation in path_item.values():
                if not isinstance(operation, dict):
                    continue
                if operation.get("operationId") not in (
                    PORTED_OPERATION_IDS | PORTED_WRITE_OPERATION_IDS
                ):
                    continue
                operation.get("responses", {}).pop("422", None)
        app.openapi_schema = schema
        return schema

    app.openapi = pilot_openapi

    return app
