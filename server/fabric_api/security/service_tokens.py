"""Managed + env static service tokens (step 16a) — async port of
response_code/static_tokens.py.

Same fail-closed branches, same audit strings, same constant-time compares.
Differences forced by the ASGI runtime, each deliberate:

  * DB lookups run on the caller's AsyncSession (select(), not Model.query).
  * The current operationId is a PARAMETER: Connexion resolved it from
    request.url_rule.endpoint; FastAPI callers pass
    request.scope["route"].operation_id. None preserves the fail-closed
    "scoped-op-unresolved" denial verbatim.
  * record_managed_token_use commits on a DEDICATED short-lived session from
    the app's session factory, never the request session — the request
    session stays read-only, preserving the legacy contract that GET
    handlers are side-effect free with respect to their own ledger.
  * Audit context (caller ip, path) is passed explicitly instead of read
    from a request global.
"""

import hashlib
import hmac
import os
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, text

from swagger_server.api_logger import consoleLogger, metricsLogger
from swagger_server.database.models.service_tokens import ServiceToken

# (token class, env var holding the secret) — the bootstrap fallback tokens,
# scheduled for deletion at step 18. Order and names mirror the legacy module.
_STATIC_TOKEN_ENV = (
    ("storage_operator", "ANSIBLE_AUTHORIZATION_TOKEN"),
    ("readonly", "READONLY_AUTHORIZATION_TOKEN"),
    ("services", "SERVICES_AUTHORIZATION_TOKEN"),
)

# Managed service tokens (W1a): fabt_<token_id>_<secret>; namespace disjoint
# from env static tokens and CM JWTs, so a fabt_ credential never falls
# through to another verifier.
MANAGED_TOKEN_RE = re.compile(r"^fabt_(?P<token_id>[0-9a-f]{16})_[A-Za-z0-9_-]+$")

# Bearer paths accept every class except bastion (reserved for W1d).
_BEARER_TOKEN_CLASSES = ("readonly", "services", "storage_operator")

_LAST_USED_THROTTLE_DEFAULT = 3600


def constant_time_equals(presented: str, expected: str) -> bool:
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
    # deliberately no short-circuit: every class is compared each call
    for token_class, env_var in _STATIC_TOKEN_ENV:
        secret = os.getenv(env_var)
        expected = "{0}{1}".format(expected_prefix, secret) if secret else None
        if constant_time_equals(presented, expected):
            matched = token_class
    return matched


def token_sha256(token: str) -> str:
    """SHA-256 hex digest of a full token string (the stored credential form)."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _audit_managed_rejected(reason: str, token_id: str, path: str) -> None:
    """One AUTHN rejection line. ``path`` is required (17e-4): a defaulted
    path let a caller drop it silently and write ``path=n/a`` where legacy
    writes Flask's decoded ``request.path``."""
    metricsLogger.info(
        "AUTHN managed-token rejected: reason={0} token_id={1} path={2}".format(
            reason, token_id, path
        )
    )


def audit_static_token(
    token_class: str,
    token_uuid: str = None,
    caller_ip: str = "n/a",
    path: str = "n/a",
) -> None:
    """Record acceptance of a service token (class + caller) for audit."""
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


def _last_used_throttle_seconds() -> int:
    try:
        configured = int(os.getenv("SERVICE_TOKENS_LAST_USED_THROTTLE_SECONDS"))
    except (TypeError, ValueError):
        return _LAST_USED_THROTTLE_DEFAULT
    return configured if configured > 0 else _LAST_USED_THROTTLE_DEFAULT


async def record_managed_token_use(session_factory, record) -> None:
    """Best-effort bounded last_used_at stamp — legacy semantics, own session.

    The conditional raw UPDATE bypasses TimestampMixin.modified exactly as
    the legacy statement does, with token_id as the credential version so a
    concurrent rotate/revoke turns the write into a no-op. Fails soft.
    """
    now = datetime.now(timezone.utc)
    throttle = _last_used_throttle_seconds()
    last = record.last_used_at
    if last is not None:
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        if (now - last).total_seconds() < throttle:
            return
    try:
        async with session_factory() as session:
            await session.execute(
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
                    "cutoff": now - timedelta(seconds=throttle),
                    "now": now,
                    "record_id": record.id,
                    "token_id": record.token_id,
                },
            )
            await session.commit()
    except Exception as exc:
        consoleLogger.warning(
            "record_managed_token_use(): {0}: {1}".format(type(exc).__name__, exc)
        )


async def _valid_managed_token_record(session, token: str, path: str = "n/a"):
    """Return the active ServiceToken row for a presented fabt_ token, else None.

    Fail closed on every branch: malformed shape, unknown token_id, hash
    mismatch, revocation, expiry, and any DB error all deny.
    """
    match = MANAGED_TOKEN_RE.match(token or "")
    if not match:
        if (token or "").startswith("fabt_"):
            _audit_managed_rejected("malformed", "n/a", path)
        return None
    token_id = match.group("token_id")
    try:
        record = (
            await session.execute(
                select(ServiceToken).where(ServiceToken.token_id == token_id)
            )
        ).scalar_one_or_none()
    except Exception as exc:
        consoleLogger.warning(
            "_valid_managed_token_record(): {0}: {1}".format(type(exc).__name__, exc)
        )
        return None
    if record is None:
        _audit_managed_rejected("unknown", token_id, path)
        return None
    if not constant_time_equals(token_sha256(token), record.token_hash):
        _audit_managed_rejected("hash-mismatch", token_id, path)
        return None
    if record.revoked_at is not None:
        _audit_managed_rejected("revoked", token_id, path)
        return None
    # Admin-provided expiry checked against wall clock, as legacy: operator
    # skew cannot skip rows or change correctness here.
    if record.expires_on is not None:
        expires_on = record.expires_on
        if expires_on.tzinfo is None:
            expires_on = expires_on.replace(tzinfo=timezone.utc)
        if expires_on <= datetime.now(timezone.utc):
            _audit_managed_rejected("expired", token_id, path)
            return None
    return record


async def resolve_static_token(
    session, presented: str, expected_prefix: str = "", path: str = "n/a"
):
    """Resolve a presented credential to ``(token_class, managed_record)``.

    Managed fabt_ tokens resolve first (record returned for audit/scoping);
    the env static tokens remain the bootstrap fallback with managed_record
    None. Unmatched credentials return ``(None, None)`` — a fabt_ credential
    never falls through to the env comparison.
    """
    if not presented or not presented.startswith(expected_prefix):
        return None, None
    token = presented[len(expected_prefix) :]
    if token.startswith("fabt_"):
        record = await _valid_managed_token_record(session, token, path)
        if record is None:
            return None, None
        token_class = record.token_class.name
        if token_class not in _BEARER_TOKEN_CLASSES:
            _audit_managed_rejected(
                "class-{0}-not-bearer".format(token_class), record.token_id, path
            )
            return None, None
        return token_class, record
    return _matching_static_token_class(presented, expected_prefix), None


def managed_token_operation_allowed(record, operation_id, path: str) -> bool:
    """True when a managed record's allowed_operations permits this operation.

    Only SQL NULL means class-default privileges. Any malformed persisted
    JSON (including an empty array) fails closed, and a scoped token fails
    closed when the current operationId cannot be determined
    (operation_id=None -> "scoped-op-unresolved", verbatim from legacy).
    """
    allowed = record.allowed_operations
    if allowed is None:
        return True
    if (
        not isinstance(allowed, list)
        or not allowed
        or not all(
            isinstance(operation, str) and operation.strip() for operation in allowed
        )
    ):
        _audit_managed_rejected("invalid-allowed-operations", record.token_id, path)
        return False
    if operation_id is None:
        _audit_managed_rejected("scoped-op-unresolved", record.token_id, path)
        return False
    if operation_id not in allowed:
        _audit_managed_rejected(
            "op-{0}-not-allowed".format(operation_id), record.token_id, path
        )
        return False
    return True
