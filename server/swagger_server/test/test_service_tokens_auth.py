"""DB-free tests for the W1a managed-token verification path.

Covers ``response_code/static_tokens.py``: the fabt_ namespace parse, the
constant-time hash compare, revocation/expiry/class checks, the fail-closed
behavior on every rejection branch, allowed_operations scoping, and the env
static-token fallback ordering. The DB is faked by monkeypatching
``ServiceToken.query``; instantiating the model requires no app context.

Pure-stdlib + import, so these run in the default ``uv run pytest`` invocation.
"""

import base64
import gzip
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from flask import Flask

from swagger_server.database.models.service_tokens import (
    EnumServiceTokenClass,
    ServiceToken,
)
from swagger_server.response_code import decorators, static_tokens, vouch_utils
from swagger_server.response_code.static_tokens import (
    managed_token_operation_allowed,
    resolve_static_token,
    token_sha256,
)

_TOKEN_ID = "0123456789abcdef"
_SECRET = "u" * 43
_TOKEN = "fabt_{0}_{1}".format(_TOKEN_ID, _SECRET)


class _FakeQuery:
    """Stands in for ServiceToken.query; returns a canned row by token_id."""

    def __init__(self, record):
        self._record = record

    def filter_by(self, **kwargs):
        self._filter = kwargs
        return self

    def one_or_none(self):
        if self._record is not None and self._filter.get("token_id") == (
            self._record.token_id
        ):
            return self._record
        return None


@pytest.fixture
def record():
    """An active managed services token wired into a fake ServiceToken.query.

    Direct class-attribute shadowing, not monkeypatch.setattr: monkeypatch
    saves the old value via getattr, which fires the Flask-SQLAlchemy query
    descriptor and demands an app context these DB-free tests don't have.
    The row is a plain namespace, not a ServiceToken() instance — instantiating
    a mapped class triggers configure_mappers() across every model the test
    session has imported, which needs modules these DB-free tests don't load.
    """
    row = SimpleNamespace()
    row.id = 1
    row.allowed_operations = None
    row.expires_on = None
    row.last_used_at = datetime.now(timezone.utc)  # inside throttle: no commit
    row.name = "test token"
    row.revoked_at = None
    row.token_class = EnumServiceTokenClass.services
    row.token_hash = token_sha256(_TOKEN)
    row.token_id = _TOKEN_ID
    row.uuid = "11111111-2222-3333-4444-555555555555"
    ServiceToken.query = _FakeQuery(row)
    yield row
    del ServiceToken.query


@pytest.fixture
def clear_token_env(monkeypatch):
    for var in (
        "ANSIBLE_AUTHORIZATION_TOKEN",
        "READONLY_AUTHORIZATION_TOKEN",
        "SERVICES_AUTHORIZATION_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


# ---------------------------------------------------------------------------
# Acceptance
# ---------------------------------------------------------------------------


def test_valid_managed_token_resolves_class_and_record(record):
    token_class, resolved = resolve_static_token(_TOKEN)
    assert token_class == "services"
    assert resolved is record


def test_valid_managed_token_with_bearer_prefix(record):
    token_class, resolved = resolve_static_token(
        "Bearer {0}".format(_TOKEN), expected_prefix="Bearer "
    )
    assert token_class == "services"
    assert resolved is record


def test_future_expiry_is_accepted(record):
    record.expires_on = datetime.now(timezone.utc) + timedelta(days=1)
    assert resolve_static_token(_TOKEN)[0] == "services"


# ---------------------------------------------------------------------------
# Rejection branches — every one fails closed to (None, None)
# ---------------------------------------------------------------------------


def test_malformed_fabt_tokens_are_rejected(record):
    for bad in (
        "fabt_",
        "fabt_short_secret",
        "fabt_{0}".format(_TOKEN_ID),
        "fabt_{0}_bad!chars".format(_TOKEN_ID),
        "fabt_{0}_".format(_TOKEN_ID),
        "fabt_ABCDEF0123456789_{0}".format(_SECRET),  # uppercase token_id
    ):
        assert resolve_static_token(bad) == (None, None), bad


def test_unknown_token_id_is_rejected(record):
    unknown = "fabt_{0}_{1}".format("f" * 16, _SECRET)
    assert resolve_static_token(unknown) == (None, None)


def test_hash_mismatch_is_rejected(record):
    wrong_secret = "fabt_{0}_{1}".format(_TOKEN_ID, "w" * 43)
    assert resolve_static_token(wrong_secret) == (None, None)


def test_revoked_token_is_rejected(record):
    record.revoked_at = datetime.now(timezone.utc)
    assert resolve_static_token(_TOKEN) == (None, None)


def test_expired_token_is_rejected(record):
    record.expires_on = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert resolve_static_token(_TOKEN) == (None, None)


def test_naive_expiry_is_treated_as_utc(record):
    record.expires_on = datetime.utcnow() - timedelta(hours=1)
    assert resolve_static_token(_TOKEN) == (None, None)


def test_bastion_class_is_rejected_on_bearer_path(record):
    # Reserved for the W1b bastion dual-accept: a bastion-class managed token
    # must not authenticate as an API identity.
    record.token_class = EnumServiceTokenClass.bastion
    assert resolve_static_token(_TOKEN) == (None, None)


def test_db_error_fails_closed():
    class _Boom:
        def filter_by(self, **kwargs):
            raise RuntimeError("no app context")

    ServiceToken.query = _Boom()
    try:
        assert resolve_static_token(_TOKEN) == (None, None)
    finally:
        del ServiceToken.query


def test_fabt_namespace_never_falls_through_to_env_tokens(record, clear_token_env):
    # A fabt_ credential that fails managed verification must not be compared
    # against the env static tokens, even when one holds the same literal.
    clear_token_env.setenv("SERVICES_AUTHORIZATION_TOKEN", _TOKEN)
    record.revoked_at = datetime.now(timezone.utc)
    assert resolve_static_token(_TOKEN) == (None, None)


# ---------------------------------------------------------------------------
# Env static-token fallback (unchanged behavior)
# ---------------------------------------------------------------------------


def test_env_fallback_still_resolves(clear_token_env):
    clear_token_env.setenv("ANSIBLE_AUTHORIZATION_TOKEN", "env-secret")
    # the env var keeps its ANSIBLE_ name; W1b renamed only the class it maps to
    assert resolve_static_token("env-secret") == ("storage_operator", None)
    assert resolve_static_token("Bearer env-secret", expected_prefix="Bearer ") == (
        "storage_operator",
        None,
    )


def test_missing_bearer_prefix_is_rejected(clear_token_env):
    clear_token_env.setenv("ANSIBLE_AUTHORIZATION_TOKEN", "env-secret")
    assert resolve_static_token("env-secret", expected_prefix="Bearer ") == (
        None,
        None,
    )


# ---------------------------------------------------------------------------
# allowed_operations scoping
# ---------------------------------------------------------------------------


def test_null_allowed_operations_means_class_default(record):
    record.allowed_operations = None
    assert managed_token_operation_allowed(record) is True


def test_scoped_token_allows_listed_operation(record, monkeypatch):
    record.allowed_operations = ["admin_service_tokens_get"]
    monkeypatch.setattr(
        static_tokens, "_current_operation_id", lambda: "admin_service_tokens_get"
    )
    assert managed_token_operation_allowed(record) is True


def test_scoped_token_rejects_unlisted_operation(record, monkeypatch):
    record.allowed_operations = ["admin_service_tokens_get"]
    monkeypatch.setattr(static_tokens, "_current_operation_id", lambda: "projects_get")
    assert managed_token_operation_allowed(record) is False


def test_scoped_token_fails_closed_when_operation_unresolved(record, monkeypatch):
    record.allowed_operations = ["admin_service_tokens_get"]
    monkeypatch.setattr(static_tokens, "_current_operation_id", lambda: None)
    assert managed_token_operation_allowed(record) is False


@pytest.mark.parametrize("invalid", [[], {}, "admin_tasks_get", ["admin_tasks_get", 7]])
def test_malformed_persisted_scopes_fail_closed(record, invalid):
    record.allowed_operations = invalid
    assert managed_token_operation_allowed(record) is False


def test_claim_resolution_enforces_scope_before_synthesizing_identity(record, monkeypatch):
    record.token_class = EnumServiceTokenClass.storage_operator
    record.allowed_operations = ["admin_tasks_get"]
    monkeypatch.setattr(static_tokens, "_current_operation_id", lambda: "projects_get")
    monkeypatch.setattr(
        vouch_utils,
        "record_managed_token_use",
        lambda _record: pytest.fail("denied scope must not update last_used_at"),
    )

    claims = vouch_utils.token_get_custom_claims(_TOKEN)
    assert claims["source"] is None
    assert claims["sub"] is None


def test_current_operation_id_is_none_outside_request_context():
    assert static_tokens._current_operation_id() is None


# ---------------------------------------------------------------------------
# last_used_at throttle
# ---------------------------------------------------------------------------


def test_recent_last_used_skips_write(record):
    # last_used_at is inside the throttle window; acceptance must not attempt
    # a DB commit (no app context here — a write attempt would warn/raise).
    before = record.last_used_at
    static_tokens.record_managed_token_use(record)
    assert record.last_used_at == before


def test_stale_last_used_attempts_write_and_fails_soft(record):
    # Outside the throttle window with no app context: the write fails, the
    # failure is swallowed (auth bookkeeping must never break auth), and the
    # token still authenticates.
    record.last_used_at = datetime.now(timezone.utc) - timedelta(days=1)
    static_tokens.record_managed_token_use(record)


def test_atomic_last_used_statement_is_versioned_and_metadata_preserving():
    captured = {}

    class _Result:
        rowcount = 1

    class _Session:
        def execute(self, statement, parameters):
            captured["sql"] = str(statement)
            captured["parameters"] = parameters
            return _Result()

    now = datetime.now(timezone.utc)
    count = static_tokens._write_last_used_if_stale(
        _Session(),
        record_id=7,
        token_id=_TOKEN_ID,
        now=now,
        cutoff=now - timedelta(hours=1),
    )
    normalized_sql = " ".join(captured["sql"].split())
    assert count == 1
    assert "SET last_used_at = :now" in normalized_sql
    assert "token_id = :token_id" in normalized_sql
    assert "revoked_at IS NULL" in normalized_sql
    assert "last_used_at <= :cutoff" in normalized_sql
    assert "modified" not in normalized_sql


def test_cookie_only_claim_resolution_ignores_authorization(monkeypatch):
    app = Flask(__name__)
    monkeypatch.setenv("VOUCH_COOKIE_NAME", "VouchCookie")
    encoded = base64.urlsafe_b64encode(gzip.compress(b"signed-cookie-jwt")).decode("ascii")
    monkeypatch.setattr(
        vouch_utils.jwt,
        "decode",
        lambda **_kwargs: {"CustomClaims": {"sub": "cookie-person"}},
    )
    monkeypatch.setattr(
        vouch_utils,
        "token_get_custom_claims",
        lambda **_kwargs: pytest.fail("Authorization must be ignored on a cookie-only route"),
    )

    headers = {
        "Authorization": "Bearer managed-token",
        "Cookie": "VouchCookie={0}".format(encoded),
    }
    with app.test_request_context("/cookie-only", headers=headers):
        vouch_utils.use_vouch_cookie_claims_for_request()
        claims = vouch_utils.vouch_get_custom_claims()

    assert claims["source"] == vouch_utils.IdSourceEnum.COOKIE.value
    assert claims["sub"] == "cookie-person"


def test_login_required_rejects_invalid_named_cookie(monkeypatch):
    app = Flask(__name__)
    monkeypatch.setenv("VOUCH_COOKIE_NAME", "VouchCookie")
    monkeypatch.setenv("CORE_API_401_UNAUTHORIZED_TEXT", "unauthorized")

    @decorators.login_required
    def protected():
        return "should-not-run"

    headers = {"Cookie": "VouchCookie=not-a-signed-cookie"}
    with app.test_request_context("/cookie-only", headers=headers):
        response = protected()

    assert response.status_code == 401
