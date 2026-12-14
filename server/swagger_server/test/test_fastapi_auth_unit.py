"""Step-16a cross-stack auth parity pins (DB-free).

The fabric_api auth stack is a re-implementation, not an import, of the
legacy modules (the import fence keeps the Flask-bound response_code chain
out of fabric_api). These pins are what keeps the two stacks from drifting
while both are live: enum values, claim shapes, token regex, advisory-lock
keys, and the vouch decode chain are asserted EQUAL AT RUNTIME against the
legacy modules. They retire with the Connexion stack at step 18.

Gates: pytest.importorskip("fastapi") — the pilot dependency group is
opt-in, so this module only runs in a pilot-enabled env.
"""

from types import SimpleNamespace

import pytest

fastapi = pytest.importorskip("fastapi")

from swagger_server.response_code import auth_cache_utils as legacy_auth_cache  # noqa: E402
from swagger_server.response_code import static_tokens as legacy_static_tokens  # noqa: E402
from swagger_server.response_code import vouch_utils as legacy_vouch_utils  # noqa: E402
from swagger_server.test import _pilot_fixture as fixture  # noqa: E402

from fabric_api.security import auth_cache, cm_token, service_tokens, vouch  # noqa: E402


def test_id_source_values_match_legacy():
    legacy = {m.name: m.value for m in legacy_vouch_utils.IdSourceEnum}
    ported = {m.name: m.value for m in vouch.IdSource}
    assert ported == legacy


def test_empty_claims_match_legacy():
    assert vouch.empty_claims() == legacy_vouch_utils._empty_claims()


def test_managed_token_regex_matches_legacy():
    assert (
        service_tokens.MANAGED_TOKEN_RE.pattern
        == legacy_static_tokens._MANAGED_TOKEN_RE.pattern
    )


def test_static_token_env_mapping_matches_legacy():
    assert service_tokens._STATIC_TOKEN_ENV == legacy_static_tokens._STATIC_TOKEN_ENV
    assert (
        service_tokens._BEARER_TOKEN_CLASSES
        == legacy_static_tokens._BEARER_TOKEN_CLASSES
    )


def test_advisory_lock_keys_match_legacy():
    """The cross-stack single-flight pin: identical ints or mutual exclusion
    between the sync and async stacks silently evaporates."""
    assert auth_cache.PSK_REFRESH_LOCK_KEY == legacy_auth_cache.PSK_REFRESH_LOCK_KEY
    assert auth_cache.TRL_REFRESH_LOCK_KEY == legacy_auth_cache.TRL_REFRESH_LOCK_KEY
    assert (
        auth_cache.FALLBACK_STALENESS_MULTIPLE
        == legacy_auth_cache.FALLBACK_STALENESS_MULTIPLE
    )


def test_synthetic_claims_match_legacy_shapes():
    """The three service-token claim dicts, byte-identical to the literals in
    legacy token_get_custom_claims (source-pinned below so a legacy edit
    fails here too)."""
    expected = {
        "storage_operator": {
            "aud": "FABRIC",
            "email": None,
            "family_name": "Operator",
            "given_name": "STORAGE",
            "iss": "core-api",
            "name": "FABRIC Storage Operator",
            "source": "token-storage-operator",
            "sub": None,
        },
        "readonly": {
            "aud": "FABRIC",
            "email": None,
            "family_name": "Services",
            "given_name": "READONLY",
            "iss": "core-api",
            "name": "FABRIC Read Only",
            "source": "token-readonly",
            "sub": None,
        },
        "services": {
            "aud": "FABRIC",
            "email": None,
            "family_name": "Services",
            "given_name": "FABRIC",
            "iss": "core-api",
            "name": "FABRIC Services",
            "source": "token-services",
            "sub": None,
        },
    }
    for token_class, claims in expected.items():
        assert cm_token.synthetic_claims(token_class) == claims
    # the legacy literals still carry the same distinctive values
    import inspect

    legacy_source = inspect.getsource(legacy_vouch_utils.token_get_custom_claims)
    for claims in expected.values():
        assert "'{0}'".format(claims["name"]) in legacy_source


def test_vouch_decode_chain_oracle(monkeypatch):
    """decode_vouch_cookie against the independently forged cookie: valid,
    tampered, and wrong-secret cases, plus parity with the legacy predicate."""
    monkeypatch.setenv("VOUCH_JWT_SECRET", "unit-test-vouch-secret")
    monkeypatch.setenv("VOUCH_COOKIE_NAME", "UnitVouchCookie")
    sub = "http://cilogon.org/serverA/users/unit-1"
    cookie = fixture.mint_vouch_cookie(sub)

    claims = vouch.decode_vouch_cookie(cookie)
    assert claims["sub"] == sub
    assert claims["source"] == vouch.IdSource.COOKIE.value
    assert vouch.valid_cookie_claims(claims)

    # tampered payload -> empty claims, never an exception
    assert vouch.decode_vouch_cookie(cookie[:-4]) == vouch.empty_claims()
    assert vouch.decode_vouch_cookie("garbage") == vouch.empty_claims()
    assert vouch.decode_vouch_cookie(None) == vouch.empty_claims()

    # wrong secret -> empty claims
    monkeypatch.setenv("VOUCH_JWT_SECRET", "a-different-secret")
    assert vouch.decode_vouch_cookie(cookie) == vouch.empty_claims()

    # empty claims never validate
    assert not vouch.valid_cookie_claims(vouch.empty_claims())
    assert not vouch.valid_cookie_claims({})


def test_constant_time_equals_fails_closed():
    assert not service_tokens.constant_time_equals(None, "x")
    assert not service_tokens.constant_time_equals("x", None)
    assert not service_tokens.constant_time_equals("", "")
    assert service_tokens.constant_time_equals("same", "same")
    assert not service_tokens.constant_time_equals("same", "other")


def _record(allowed_operations):
    return SimpleNamespace(allowed_operations=allowed_operations, token_id="ab" * 8)


def test_managed_token_operation_allowed_matrix():
    """NULL = class default; everything malformed or unresolved fails closed,
    including operation_id=None (the ported scoped-op-unresolved branch)."""
    allowed = service_tokens.managed_token_operation_allowed
    p = "/storage/sites"
    assert allowed(_record(None), "storage_sites_get", p)
    assert allowed(_record(["storage_sites_get"]), "storage_sites_get", p)
    assert not allowed(_record(["storage_sites_get"]), "projects_uuid_get", p)
    assert not allowed(_record([]), "storage_sites_get", p)
    assert not allowed(_record(["ok", " "]), "storage_sites_get", p)
    assert not allowed(_record("storage_sites_get"), "storage_sites_get", p)
    assert not allowed(_record(["storage_sites_get"]), None, p)


def test_token_sha256_matches_legacy():
    token = "fabt_" + "0" * 16 + "_secretsecret"
    assert service_tokens.token_sha256(token) == legacy_static_tokens.token_sha256(
        token
    )


def test_cm_claims_shape():
    token_json = {
        "aud": "cilogon:/client_id/x",
        "email": "user@example.org",
        "family_name": "User",
        "given_name": "Test",
        "iss": "https://cilogon.org",
        "name": "Test User",
        "sub": "http://cilogon.org/serverA/users/1",
        "exp": 1,
        "projects": [],
    }
    claims = cm_token.cm_claims(token_json)
    assert set(claims.keys()) == set(vouch.empty_claims().keys())
    assert claims["source"] == vouch.IdSource.USER.value
    assert claims["sub"] == token_json["sub"]
    assert claims["aud"] == token_json["aud"]


def test_audit_strings_match_legacy_formats():
    """The AUTHN audit line formats are byte-compatible with legacy (W1a
    audit continuity): pin the format strings in both sources."""
    import inspect

    ported = inspect.getsource(service_tokens)
    legacy = inspect.getsource(legacy_static_tokens)
    for marker in (
        "AUTHN managed-token accepted: class={0} uuid={1} ip={2} path={3}",
        "AUTHN static-token accepted: class={0} ip={1} path={2}",
        "AUTHN managed-token rejected: reason={0} token_id={1} path={2}",
    ):
        assert marker in ported
        assert marker in legacy


def test_scope_rejection_audit_line_carries_the_path(caplog):
    """17e-4: the port's scope rejection wrote path=n/a where legacy writes
    the request path; the bearer paths now hand the path through."""
    import logging
    from types import SimpleNamespace

    record = SimpleNamespace(allowed_operations=["storage_get"], token_id="00000000000000b8")
    with caplog.at_level(logging.INFO, logger="metricsLogger"):
        allowed = service_tokens.managed_token_operation_allowed(
            record, "storage_uuid_get", "/storage/abc"
        )
    assert allowed is False
    lines = [r.getMessage() for r in caplog.records if "managed-token rejected" in r.getMessage()]
    assert lines and lines[-1].endswith(" path=/storage/abc"), lines


def test_rejection_path_is_a_required_argument():
    """17e-4 review: ``path`` has no default on the scope check or the
    rejection audit, so a caller that drops it is a TypeError, not a silent
    ``path=n/a`` line."""
    import inspect

    for fn in (
        service_tokens.managed_token_operation_allowed,
        service_tokens._audit_managed_rejected,
    ):
        param = inspect.signature(fn).parameters["path"]
        assert param.default is inspect.Parameter.empty, fn.__name__
    with pytest.raises(TypeError):
        service_tokens.managed_token_operation_allowed(
            _record(["storage_get"]), "storage_get"
        )
    with pytest.raises(TypeError):
        service_tokens._audit_managed_rejected("unknown", "ab" * 8)


def test_caller_meta_path_is_the_decoded_scope_path():
    """17e-4 review: the audit path is ``scope["path"]`` (legacy's decoded
    Flask ``request.path``), not ``request.url.path``, which Starlette
    re-splits so a decoded ``?``/``#`` truncated it."""
    from starlette.requests import Request

    from fabric_api.deps.auth import _caller_meta

    def _req(path, query=b""):
        return Request(
            {
                "type": "http",
                "method": "GET",
                "path": path,
                "raw_path": path.encode(),
                "query_string": query,
                "headers": [(b"host", b"testserver")],
                "client": ("10.0.0.1", 1),
                "server": ("testserver", 80),
                "scheme": "http",
            }
        )

    for path in ("/storage/ab?cd", "/storage/ab#cd", "/storage/a b", "/storage/sites"):
        assert _caller_meta(_req(path, b"limit=5")) == ("10.0.0.1", path)
    # the old reader truncated at the decoded delimiter
    assert _req("/storage/ab?cd").url.path == "/storage/ab"
