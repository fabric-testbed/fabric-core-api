"""Request identity resolution (step 16a) — the port of the legacy gates.

Three route-facing dependencies mirror the legacy contract exactly:

  * cookie_identity        <- @login_required   (cookie-only; an Authorization
                              header is never consulted — the cookie-only pin)
  * cookie_or_bearer_identity <- @login_or_token_required (header present ->
                              bearer only; an INVALID header is a TERMINAL
                              401, never a cookie fallback)
  * optional_identity      <- get_person_by_login_claims() on the two
                              optional-auth reads (never 401s; bad
                              credentials degrade to the anonymous tier)

Each dependency resolves the credential EXACTLY ONCE per request (FastAPI's
per-request dependency cache) — the legacy stack validates a bearer 2-3
times per request; the wire contract is identical, the work is not repeated.

Deliberate legacy parity notes:
  * The optional path does NOT consult the TRL (legacy
    token_get_custom_claims never did); the strict bearer path does. Same
    effective access as 1.x — recorded in docs/step16-auth-evidence.md.
  * An unknown cookie sub yields an authenticated context with person=None
    (the legacy blank-FabricPeople -> in-body 403 contract).
  * 401 details strings are byte-identical to the legacy decorators.
"""

import os
from dataclasses import dataclass, field

from fastapi import Depends
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from starlette.requests import Request

from swagger_server.api_logger import consoleLogger
from swagger_server.database.models.people import FabricPeople, UserSubjectIdentifiers

from fabric_api.deps.db import get_session
from fabric_api.security import cm_token, service_tokens, vouch


class AuthenticationRequired(Exception):
    """Raised by the strict dependencies; rendered as the legacy cors_401."""

    def __init__(self, details: str):
        super().__init__(details)
        self.details = details


@dataclass
class IdentityContext:
    """Resolved caller identity — plan :162 shape + the service-layer surface.

    The properties/methods below are the exact surface services consume
    (previously PilotIdentity): person, is_anonymous, active, display_name,
    role_names, is_facility_operator/viewer/project_admin().
    """

    authenticated: bool = False
    source: str = None  # IdSource value, None for anonymous
    subject: str = None
    person_uuid: str = None
    token_class: str = None
    claims: dict = field(default_factory=dict)
    person: FabricPeople = None
    role_names: list = field(default_factory=list)
    service_token_uuid: str = None

    @property
    def is_anonymous(self) -> bool:
        return not self.authenticated

    @property
    def active(self) -> bool:
        return bool(self.person is not None and self.person.active)

    @property
    def display_name(self):
        return self.person.display_name if self.person is not None else None

    def _has_role(self, env_name: str) -> bool:
        cou = os.getenv(env_name)
        if not cou:
            return False
        return cou.casefold() in [r.casefold() for r in self.role_names]

    def is_facility_operator(self) -> bool:
        return self._has_role("COU_NAME_FACILITY_OPERATORS")

    def is_facility_viewer(self) -> bool:
        return self._has_role("COU_NAME_FACILITY_VIEWERS")

    def is_project_admin(self) -> bool:
        return self._has_role("COU_NAME_PROJECT_ADMINS")

    @property
    def is_storage_operator(self) -> bool:
        """The W1b storage_operator class: a credential with no person behind
        it. The storage writes authorize it as itself (17e-3), the storage
        list reads it as nobody, and the detail read has no branch for it."""
        return self.token_class == "storage_operator"


def _caller_meta(request: Request):
    """(caller_ip, path) for audit lines — X-Real-IP as set by nginx, else peer.

    The path is the decoded ``scope["path"]``, legacy's Flask ``request.path``
    (decoded PATH_INFO). Not ``request.url.path``: Starlette rebuilds the URL
    from the decoded path and re-splits it, so a decoded ``?`` or ``#``
    (``/storage/ab%3Fcd``) truncated the audit path (17e-4 review).
    """
    caller_ip = request.headers.get("X-Real-IP") or (
        request.client.host if request.client else "n/a"
    )
    return caller_ip, request.scope["path"]


def _operation_id(request: Request):
    """The operationId serving this request, or None (scoped tokens fail closed).

    FastAPI's routing puts the matched APIRoute in request.scope["route"];
    every ported route declares operation_id (pinned by
    test_router_operation_ids_and_paths_preserved).
    """
    route = request.scope.get("route")
    return getattr(route, "operation_id", None)


async def _load_person(session, sub):
    """sub -> UserSubjectIdentifiers -> FabricPeople with roles eagerly loaded.

    Unknown sub returns (None, []) — the legacy blank-person semantics.
    """
    person = await session.scalar(
        select(FabricPeople)
        .join(
            UserSubjectIdentifiers, UserSubjectIdentifiers.people_id == FabricPeople.id
        )
        .where(UserSubjectIdentifiers.sub == sub)
        .options(selectinload(FabricPeople.roles))
    )
    if person is None:
        return None, []
    return person, [r.name for r in person.roles]


async def _identity_from_claims(
    session,
    claims: dict,
    token_class: str = None,
    service_token_uuid: str = None,
    resolve_person: bool = True,
) -> IdentityContext:
    source = claims.get("source")
    if not source:
        # legacy: no id_source means the anonymous tier
        return IdentityContext(claims=claims)
    sub = claims.get("sub")
    person = None
    role_names = []
    if sub and resolve_person:
        person, role_names = await _load_person(session, sub)
    return IdentityContext(
        authenticated=True,
        source=source,
        subject=sub,
        person_uuid=str(person.uuid) if person is not None else None,
        token_class=token_class,
        claims=claims,
        person=person,
        role_names=role_names,
        service_token_uuid=service_token_uuid,
    )


async def _strict_bearer_identity(
    request: Request, session, header_value: str, resolve_person: bool = True
):
    """Port of validate_authorization_token + claim resolution in ONE pass.

    Returns an IdentityContext, or None when the credential is invalid (the
    caller renders the terminal 401). Static/managed tokens require the
    'Bearer ' prefix for resolution, exactly as legacy. ``resolve_person``
    False skips the person lookup (cookie_or_bearer_gate).
    """
    caller_ip, path = _caller_meta(request)
    state = request.app.state
    token_class, record = await service_tokens.resolve_static_token(
        session, header_value, expected_prefix="Bearer ", path=path
    )
    if token_class is not None:
        if record is not None and not service_tokens.managed_token_operation_allowed(
            record, _operation_id(request), path
        ):
            # scoped managed token, operation outside allowed_operations
            return None
        if record is not None:
            await service_tokens.record_managed_token_use(state.session_factory, record)
        service_tokens.audit_static_token(
            token_class,
            token_uuid=record.uuid if record else None,
            caller_ip=caller_ip,
            path=path,
        )
        return await _identity_from_claims(
            session,
            cm_token.synthetic_claims(token_class),
            token_class=token_class,
            service_token_uuid=str(record.uuid) if record else None,
        )
    # CM user token: PSK decode (fails closed) + TRL check (fails open)
    bare_token = header_value.replace("Bearer ", "")
    token_json = await cm_token.decode_cm_token(
        state.engine, state.session_factory, bare_token, path
    )
    if token_json is None:
        return None
    if await cm_token.is_token_revoked(state.engine, state.session_factory, bare_token):
        return None
    return await _identity_from_claims(
        session, cm_token.cm_claims(token_json), resolve_person=resolve_person
    )


async def _lenient_bearer_identity(
    request: Request, session, header_value: str
) -> IdentityContext:
    """Port of token_get_custom_claims for the optional-auth reads.

    Never raises: a failed or out-of-scope credential degrades to the
    anonymous tier (empty claims), and — legacy parity, deliberate — the TRL
    is NOT consulted on this path.
    """
    caller_ip, path = _caller_meta(request)
    state = request.app.state
    bare_token = header_value.replace("Bearer ", "")
    token_class, record = await service_tokens.resolve_static_token(
        session, bare_token, path=path
    )
    if record is not None:
        if not service_tokens.managed_token_operation_allowed(
            record, _operation_id(request), path
        ):
            return IdentityContext(claims=vouch.empty_claims())
        await service_tokens.record_managed_token_use(state.session_factory, record)
    if token_class in ("storage_operator", "readonly", "services"):
        service_tokens.audit_static_token(
            token_class,
            token_uuid=record.uuid if record else None,
            caller_ip=caller_ip,
            path=path,
        )
        return await _identity_from_claims(
            session,
            cm_token.synthetic_claims(token_class),
            token_class=token_class,
            service_token_uuid=str(record.uuid) if record else None,
        )
    token_json = await cm_token.decode_cm_token(
        state.engine, state.session_factory, bare_token, path
    )
    if token_json is None:
        return IdentityContext(claims=vouch.empty_claims())
    return await _identity_from_claims(session, cm_token.cm_claims(token_json))


def _cookie_claims_or_raise(request: Request, missing_details: str) -> dict:
    """Shared cookie gate: presence check, then decode + claim validation."""
    cookie_name = os.getenv("VOUCH_COOKIE_NAME")
    if cookie_name not in request.cookies:
        consoleLogger.info("cookie gate: {0}".format(missing_details))
        raise AuthenticationRequired(missing_details)
    claims = vouch.decode_vouch_cookie(request.cookies.get(cookie_name))
    if not vouch.valid_cookie_claims(claims):
        details = "Cookie signature has expired: {0}".format(
            os.getenv("CORE_API_401_UNAUTHORIZED_TEXT")
        )
        consoleLogger.info("cookie gate: {0}".format(details))
        raise AuthenticationRequired(details)
    return claims


def cookie_gate(request: Request) -> dict:
    """@login_required parity for handlers that never resolve a person.

    Verifies the cookie and returns its claims; the database is not touched.
    Legacy @login_required does no person lookup, so a handler that discards
    the identity must not pay for one: on the four people option lists that
    lookup doubled the median latency and tripped D8 (c) on alpha-6.
    """
    return _cookie_claims_or_raise(
        request,
        "Login required: {0}".format(os.getenv("CORE_API_401_UNAUTHORIZED_TEXT")),
    )


async def cookie_identity(
    request: Request, session=Depends(get_session)
) -> IdentityContext:
    """@login_required parity: cookie-only, Authorization never consulted."""
    return await _identity_from_claims(session, cookie_gate(request))


async def _cookie_or_bearer(
    request: Request, session, resolve_person: bool
) -> IdentityContext:
    if "authorization" in request.headers:
        identity = await _strict_bearer_identity(
            request,
            session,
            request.headers.get("authorization"),
            resolve_person=resolve_person,
        )
        if identity is None:
            details = "Login or Valid Token required: {0}".format(
                os.getenv("CORE_API_401_UNAUTHORIZED_TEXT")
            )
            consoleLogger.info("cookie_or_bearer_identity(): {0}".format(details))
            raise AuthenticationRequired(details)
        return identity
    claims = _cookie_claims_or_raise(
        request,
        "Login or Valid Token required: {0}".format(
            os.getenv("CORE_API_401_UNAUTHORIZED_TEXT")
        ),
    )
    return await _identity_from_claims(session, claims, resolve_person=resolve_person)


async def cookie_or_bearer_identity(
    request: Request, session=Depends(get_session)
) -> IdentityContext:
    """@login_or_token_required parity.

    A present Authorization header is authoritative: valid -> accept, invalid
    -> terminal 401 with no cookie fallback (the legacy hard stop).
    """
    return await _cookie_or_bearer(request, session, resolve_person=True)


async def cookie_or_bearer_gate(
    request: Request, session=Depends(get_session)
) -> IdentityContext:
    """@login_or_token_required parity for a handler that never resolves a
    person (storage_sites_get, 17e-3): the credential is verified -- the
    bearer classes, scope, revocation and the managed last_used_at stamp
    exactly as above -- but the people table is not read. Legacy's decorator
    does no person lookup either, so an inactive or unknown-sub cookie is
    served the list and a cookie costs zero statements (parity-cases §1.3;
    the #308 cookie_gate lesson on the bearer path)."""
    return await _cookie_or_bearer(request, session, resolve_person=False)


async def optional_identity(
    request: Request, session=Depends(get_session)
) -> IdentityContext:
    """Optional-auth parity for the anonymous-allowed reads (never 401s)."""
    header_value = request.headers.get("Authorization")
    if header_value:
        return await _lenient_bearer_identity(request, session, header_value)
    claims = vouch.decode_vouch_cookie(
        request.cookies.get(os.getenv("VOUCH_COOKIE_NAME") or "")
    )
    return await _identity_from_claims(session, claims)
