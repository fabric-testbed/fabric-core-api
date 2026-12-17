import functools
import hashlib
import hmac
import os
import re
from datetime import datetime, timedelta, timezone

import yaml
from flask import request
from sqlalchemy import text

from swagger_server.api_logger import consoleLogger, metricsLogger

# Static service tokens accepted as a bootstrap fallback until managed,
# DB-backed tokens land (see core-api-plan.md Phase 3). Centralized here so the
# comparison is constant-time and every static-token path can share the same
# fail-closed behavior.
# (token class, env var holding the secret) -- do not expand these privileges.
# The env var keeps its ANSIBLE_ name while the class is 'storage_operator':
# it is the bootstrap fallback already scheduled for deletion at step 18, and
# renaming it would mean editing .env on three deployed hosts for a variable
# being removed. The mapping is documented, not churned.
_STATIC_TOKEN_ENV = (
    ("storage_operator", "ANSIBLE_AUTHORIZATION_TOKEN"),
    ("readonly", "READONLY_AUTHORIZATION_TOKEN"),
    ("services", "SERVICES_AUTHORIZATION_TOKEN"),
)

# Managed service tokens (W1a): fabt_<token_id>_<secret>. The token_id prefix
# is public (it keys DB lookup and, in W1c, the nginx rate-limit map); only the
# SHA-256 of the full token string is stored. The namespace is disjoint from
# both env static tokens and CM JWTs, so a fabt_ credential never falls through
# to another verifier.
_MANAGED_TOKEN_RE = re.compile(r"^fabt_(?P<token_id>[0-9a-f]{16})_[A-Za-z0-9_-]+$")

# Bearer paths accept every class except bastion, which is reserved for the
# W1d bastion dual-accept and must not authenticate as an API identity.
_BEARER_TOKEN_CLASSES = ("readonly", "services", "storage_operator")

# W1d bastion dual-accept: the one class the bastion gate takes, and the one
# operation it may serve. Deliberately NOT a member of _BEARER_TOKEN_CLASSES.
_BASTION_TOKEN_CLASS = "bastion"
_BASTION_OPERATION_ID = "bastionkeys_get"

# "This Authorization header presents a managed token." Detection is wider
# than acceptance on purpose: `fabt_` ANYWHERE in the value, in any case --
# under any scheme or none, after any whitespace, or behind another
# credential when a server folds duplicate Authorization headers into one --
# commits the request to the managed path, where only the canonical
# "Bearer fabt_<id>_<secret>" can be accepted. Everything else on that path is
# a 401, so no header that carries a managed token can reach the ?secret=
# comparison.
_MANAGED_AUTHORIZATION_RE = re.compile(r"fabt_", re.IGNORECASE)

_LAST_USED_THROTTLE_DEFAULT = 3600


def _constant_time_equals(presented: str, expected: str) -> bool:
    """Constant-time string comparison that fails closed.

    Compared as UTF-8 bytes. hmac.compare_digest raises TypeError for a str
    holding a non-ASCII character, which made a malformed credential a 500
    before authentication; bytes of any content compare in constant time.
    ``surrogatepass`` keeps the encode total (os.getenv yields lone surrogates
    for undecodable bytes). Anything that is not a str is not a credential.
    """
    if not presented or not expected:
        return False
    if not isinstance(presented, str) or not isinstance(expected, str):
        return False
    return hmac.compare_digest(
        presented.encode("utf-8", "surrogatepass"),
        expected.encode("utf-8", "surrogatepass"),
    )


def _matching_static_token_class(presented: str, expected_prefix: str = ""):
    matched = None
    for token_class, env_var in _STATIC_TOKEN_ENV:
        secret = os.getenv(env_var)
        expected = "{0}{1}".format(expected_prefix, secret) if secret else None
        if _constant_time_equals(presented, expected):
            matched = token_class
    return matched


def token_sha256(token: str) -> str:
    """SHA-256 hex digest of a full token string (the stored credential form)."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _audit_managed_rejected(reason: str, token_id: str) -> None:
    try:
        path = request.path
    except Exception:
        path = "n/a"
    metricsLogger.info(
        "AUTHN managed-token rejected: reason={0} token_id={1} path={2}".format(
            reason, token_id, path
        )
    )


def _last_used_throttle_seconds() -> int:
    try:
        configured = int(os.getenv("SERVICE_TOKENS_LAST_USED_THROTTLE_SECONDS"))
    except (TypeError, ValueError):
        return _LAST_USED_THROTTLE_DEFAULT
    return configured if configured > 0 else _LAST_USED_THROTTLE_DEFAULT


def _write_last_used_if_stale(session, record_id, token_id, now, cutoff) -> int:
    """Atomically stamp one still-current token without touching audit metadata.

    The raw statement deliberately bypasses ``TimestampMixin.modified``'s
    client-side ``onupdate`` hook. ``token_id`` is the credential version: a
    concurrent rotate/revoke makes the update a no-op rather than attributing
    use of the old credential to the new or revoked one.
    """
    result = session.execute(
        text(
            """
            UPDATE service_tokens
               SET last_used_at = :now
             WHERE id = :record_id
               AND token_id = :token_id
               AND revoked_at IS NULL
               AND (last_used_at IS NULL OR last_used_at <= :cutoff)
            """
        ),
        {
            "cutoff": cutoff,
            "now": now,
            "record_id": record_id,
            "token_id": token_id,
        },
    )
    return result.rowcount


def record_managed_token_use(record) -> None:
    """Best-effort bounded last_used_at update after request authorization.

    A conditional UPDATE makes the throttle authoritative across processes:
    concurrent first uses may all attempt the statement, but at most one row is
    changed per window. The write has its own commit before handler work, so GET
    handlers themselves stay side-effect free and their auth-policy ledgers are
    unchanged.
    """
    from swagger_server.database.db import db

    now = datetime.now(timezone.utc)
    throttle = _last_used_throttle_seconds()
    last = record.last_used_at
    if last is not None:
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        if (now - last).total_seconds() < throttle:
            return
    try:
        _write_last_used_if_stale(
            db.session,
            record_id=record.id,
            token_id=record.token_id,
            now=now,
            cutoff=now - timedelta(seconds=throttle),
        )
        db.session.commit()
    except Exception as exc:
        try:
            db.session.rollback()
        except Exception:
            pass
        consoleLogger.warning(
            "record_managed_token_use(): {0}: {1}".format(type(exc).__name__, exc)
        )


def _valid_managed_token_record(token: str):
    """Return the active ServiceToken row for a presented fabt_ token, else None.

    Fail closed on every branch: malformed shape, unknown token_id, hash
    mismatch, revocation, expiry, and any DB/app-context error all deny.
    """
    match = _MANAGED_TOKEN_RE.match(token or "")
    if not match:
        if (token or "").startswith("fabt_"):
            _audit_managed_rejected("malformed", "n/a")
        return None
    token_id = match.group("token_id")
    try:
        from swagger_server.database.models.service_tokens import ServiceToken

        record = ServiceToken.query.filter_by(token_id=token_id).one_or_none()
    except Exception as exc:
        consoleLogger.warning(
            "_valid_managed_token_record(): {0}: {1}".format(type(exc).__name__, exc)
        )
        return None
    if record is None:
        _audit_managed_rejected("unknown", token_id)
        return None
    if not _constant_time_equals(token_sha256(token), record.token_hash):
        _audit_managed_rejected("hash-mismatch", token_id)
        return None
    if record.revoked_at is not None:
        _audit_managed_rejected("revoked", token_id)
        return None
    # Admin-provided expiry checked against wall clock: unlike the
    # server-stamped-row rule (func.now()), seconds of skew on an operator-set
    # expiry cannot skip rows or change correctness.
    if record.expires_on is not None:
        expires_on = record.expires_on
        if expires_on.tzinfo is None:
            expires_on = expires_on.replace(tzinfo=timezone.utc)
        if expires_on <= datetime.now(timezone.utc):
            _audit_managed_rejected("expired", token_id)
            return None
    return record


def resolve_static_token(presented: str, expected_prefix: str = ""):
    """Resolve a presented credential to ``(token_class, managed_record)``.

    Managed fabt_ tokens resolve first (record returned for audit/scoping);
    the env static tokens remain as the bootstrap fallback with
    ``managed_record`` None. Unmatched credentials return ``(None, None)``.
    """
    if not presented or not presented.startswith(expected_prefix):
        return None, None
    token = presented[len(expected_prefix) :]
    if token.startswith("fabt_"):
        record = _valid_managed_token_record(token)
        if record is None:
            return None, None
        token_class = record.token_class.name
        if token_class not in _BEARER_TOKEN_CLASSES:
            _audit_managed_rejected(
                "class-{0}-not-bearer".format(token_class), record.token_id
            )
            return None, None
        return token_class, record
    return _matching_static_token_class(presented, expected_prefix), None


def presents_managed_token(authorization: str) -> bool:
    """True when an Authorization header value carries a fabt_ credential."""
    return bool(authorization and _MANAGED_AUTHORIZATION_RE.search(authorization))


def resolve_bastion_token(authorization: str):
    """Return the managed ``bastion`` record this header authenticates, else None.

    The W1d bastion gate. Decided on the managed record alone: the credential
    is never compared to SSH_KEY_SECRET or to the env static tokens. Fails
    closed on every branch -- a non-canonical header, each
    _valid_managed_token_record rejection (malformed, unknown, hash mismatch,
    revoked, expired, DB error), any class other than ``bastion``, a request
    that is not ``bastionkeys_get``, and an ``allowed_operations`` list that
    omits it.

    The operation is checked even for an unscoped (NULL) token: the class is
    worth exactly one operation, so the grant must not follow the decorator
    if it is ever applied to a second handler.
    """
    if not authorization or not authorization.startswith("Bearer fabt_"):
        _audit_managed_rejected("malformed", "n/a")
        return None
    record = _valid_managed_token_record(authorization[len("Bearer ") :])
    if record is None:
        return None
    token_class = record.token_class.name
    if token_class != _BASTION_TOKEN_CLASS:
        _audit_managed_rejected(
            "class-{0}-not-bastion".format(token_class), record.token_id
        )
        return None
    if _current_operation_id() != _BASTION_OPERATION_ID:
        _audit_managed_rejected("bastion-token-off-operation", record.token_id)
        return None
    if not managed_token_operation_allowed(record):
        return None
    return record


def static_token_class(authorization: str):
    """Return the static-token class for a matching Authorization header."""
    return resolve_static_token(authorization, expected_prefix="Bearer ")[0]


def static_token_secret_class(token: str):
    """Return the static-token class for a raw bearer token value."""
    return resolve_static_token(token)[0]


def allowed_operations_well_formed(allowed) -> bool:
    """True for a non-empty list of non-blank strings: the only shape a
    non-NULL allowed_operations may take. Shared by the request-time check
    below and by create-time validation, so the two cannot disagree on it."""
    return (
        isinstance(allowed, list)
        and bool(allowed)
        and all(isinstance(operation, str) and operation.strip() for operation in allowed)
    )


# auth_policy.yaml ships inside the package (server/ is baked into the image).
_AUTH_POLICY_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "auth_policy.yaml"
)


@functools.lru_cache(maxsize=1)
def token_class_operation_grants() -> dict:
    """``{"*": every operationId, <class>: operationIds granted to it}``.

    Read once from auth_policy.yaml. Its keys are the swagger operationIds
    (pinned by test_auth_policy_drift), which is the vocabulary
    ``_current_operation_id`` yields at request time, so an entry this accepts
    is one the request-time comparison can actually match. A bearer class is
    granted the ops naming it under ``token_classes.anyOf``; ``bastion`` is
    granted the ops that accept a Bastion* scheme, since it is not a bearer
    class and never appears in ``token_classes``. A load failure raises and is
    not cached.
    """
    with open(_AUTH_POLICY_PATH) as fh:
        operations = yaml.safe_load(fh)["operations"]
    grants = {"*": set(operations), "bastion": set()}
    for token_class in _BEARER_TOKEN_CLASSES:
        grants[token_class] = set()
    for operation_id, entry in operations.items():
        for token_class in (entry.get("token_classes") or {}).get("anyOf") or ():
            grants.setdefault(token_class, set()).add(operation_id)
        if any(str(scheme).startswith("Bastion") for scheme in entry.get("accepts") or ()):
            grants["bastion"].add(operation_id)
    return {key: frozenset(value) for key, value in grants.items()}


def allowed_operations_violations(token_class: str, allowed_operations) -> tuple:
    """``(unknown, not_granted)`` for a well-formed allowed_operations list.

    ``unknown`` are entries that are no operationId at all; ``not_granted``
    are real operationIds outside what ``token_class`` is granted. Either
    kind mints a token that fails closed on that entry, so both are refused
    at creation. Each offender is listed once, in the order given.
    """
    grants = token_class_operation_grants()
    known = grants["*"]
    granted = grants.get(token_class, frozenset())
    unknown, not_granted = [], []
    for operation in dict.fromkeys(allowed_operations):
        if operation not in known:
            unknown.append(operation)
        elif operation not in granted:
            not_granted.append(operation)
    return unknown, not_granted


def managed_token_operation_allowed(record) -> bool:
    """True when a managed record's allowed_operations permits this request.

    Only NULL means class-default privileges (no per-op restriction). Any
    malformed persisted JSON, including an empty array, fails closed. A scoped
    token also fails closed when the current operationId cannot be determined.
    """
    allowed = record.allowed_operations
    if allowed is None:
        return True
    if not allowed_operations_well_formed(allowed):
        _audit_managed_rejected("invalid-allowed-operations", record.token_id)
        return False
    operation_id = _current_operation_id()
    if operation_id is None:
        _audit_managed_rejected("scoped-op-unresolved", record.token_id)
        return False
    if operation_id not in allowed:
        _audit_managed_rejected(
            "op-{0}-not-allowed".format(operation_id), record.token_id
        )
        return False
    return True


def _current_operation_id():
    """The swagger operationId serving this request, or None.

    Connexion 2.x registers flask endpoints from the resolved operation id
    ``swagger_server.controllers.<module>_controller.<operationId>`` with dots
    flattened, so the segment after the final ``_controller_`` marker is the
    operationId (pinned by test_service_tokens_auth).
    """
    try:
        endpoint = request.url_rule.endpoint
    except Exception:
        return None
    if not endpoint or "_controller_" not in endpoint:
        return None
    return endpoint.rsplit("_controller_", 1)[-1]


# WSGI environ key marking that this request's token acceptance was audited.
_AUTHN_AUDITED_ENVIRON_KEY = "fabric.authn_audited"


def audit_static_token(token_class: str, token_uuid: str = None) -> None:
    """Record acceptance of a service token (class + caller) for audit.

    Written ONCE per request (#251). A Connexion request accepts a token
    twice -- ``@login_or_token_required`` (validate_authorization_token), then
    claim resolution (token_get_custom_claims) -- and neither call site knows
    about the other, so every accepted token used to write two identical
    AUTHN lines. The marker lives in the WSGI environ, which is per request by
    construction (``g`` is app-context scoped and can span requests nested in
    one app context). The FastAPI port resolves identity once and needs none.
    Outside a request there is no second call to suppress, so it always writes.
    """
    try:
        caller_ip = request.headers.get("X-Real-IP") or request.remote_addr
        path = request.path
        environ = request.environ
    except Exception:
        caller_ip = path = "n/a"
        environ = None
    if environ is not None:
        audit_key = (token_class, str(token_uuid) if token_uuid else None)
        if environ.get(_AUTHN_AUDITED_ENVIRON_KEY) == audit_key:
            return
        environ[_AUTHN_AUDITED_ENVIRON_KEY] = audit_key
    if token_uuid:
        metricsLogger.info(
            "AUTHN managed-token accepted: class={0} uuid={1} ip={2} path={3}".format(
                token_class, token_uuid, caller_ip, path
            )
        )
    else:
        metricsLogger.info(
            "AUTHN static-token accepted: class={0} ip={1} path={2}".format(
                token_class, caller_ip, path
            )
        )


def audit_bastion_accepted(transport: str, token_uuid: str = None) -> None:
    """Record one accepted bastion request: the transport, never the value.

    ``transport=managed`` carries the token's uuid (what the operator matches
    against /admin/service-tokens); ``transport=query`` is the legacy
    ``?secret=`` and names nothing, because the shared secret has no identity.
    The ``ip=`` / ``path=`` tail is the one the other ``AUTHN ... accepted``
    lines carry, so a single ``AUTHN .* accepted:`` grep counts every
    credential class. ``request.path`` excludes the query string.

    The managed line also says ``query_secret=present|absent``: whether a
    ``secret`` query parameter rode along with the bearer, whatever its value
    (empty included). The managed path never reads that parameter, but a
    migrated client that still sends it is still writing the shared secret to
    the access log. The W1d §8 removal gate is therefore zero
    ``transport=query`` AND zero ``query_secret=present``. Only the
    parameter's presence is logged, never its value.
    """
    try:
        caller_ip = request.headers.get("X-Real-IP") or request.remote_addr
        path = request.path
        query_secret = "present" if "secret" in request.args else "absent"
    except Exception:
        caller_ip = path = query_secret = "n/a"
    if transport == "managed":
        metricsLogger.info(
            "AUTHN bastion accepted: transport=managed uuid={0} "
            "query_secret={1} ip={2} path={3}".format(
                token_uuid, query_secret, caller_ip, path
            )
        )
    else:
        metricsLogger.info(
            "AUTHN bastion accepted: transport=query ip={0} path={1}".format(
                caller_ip, path
            )
        )
