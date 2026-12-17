"""Unit tests for the step-6 security hardening (deployment step 6).

Covers the three deliverables that carry logic:

  * constant-time static-token comparison + centralized class lookup
    (``response_code/decorators.py``)
  * credentialed-CORS allowlist resolution that never reflects an arbitrary
    Origin (``response_code/cors_response.py``)

These exercise pure functions only — no DB, no running app, no network — so
they run in the default ``uv run pytest`` invocation with the other drift tests.
"""

import re
from pathlib import Path

import pytest

from swagger_server.response_code.cors_response import (
    _allowed_origins,
    _resolve_cors_origin,
    cors_response,
)
from swagger_server.response_code.decorators import (
    validate_authorization_token,
)
from swagger_server.response_code.static_tokens import (
    _constant_time_equals,
    static_token_class,
    static_token_secret_class,
)
from swagger_server.response_code.vouch_utils import (
    IdSourceEnum,
    token_get_custom_claims,
)

_TOKEN_ENV_VARS = (
    "ANSIBLE_AUTHORIZATION_TOKEN",
    "READONLY_AUTHORIZATION_TOKEN",
    "SERVICES_AUTHORIZATION_TOKEN",
)


@pytest.fixture
def clear_token_env(monkeypatch):
    """Start each token test from a known-empty static-token environment."""
    for var in _TOKEN_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


class _FakeRequest:
    """Minimal stand-in for a Flask request exposing ``.headers.get``."""

    def __init__(self, origin=None):
        self.headers = {} if origin is None else {"Origin": origin}


# ---------------------------------------------------------------------------
# constant-time compare — fails closed
# ---------------------------------------------------------------------------


def test_constant_time_equals_matches_equal_strings():
    assert _constant_time_equals("s3cret", "s3cret") is True


def test_constant_time_equals_rejects_mismatch():
    assert _constant_time_equals("s3cret", "other") is False


@pytest.mark.parametrize(
    "presented,expected",
    [
        (None, "s3cret"),
        ("s3cret", None),
        (None, None),
        ("", "s3cret"),
        ("s3cret", ""),
        ("", ""),
    ],
)
def test_constant_time_equals_fails_closed_on_missing(presented, expected):
    # The old ``a != b`` check authenticated when both sides were None; the
    # constant-time helper must deny on any missing/empty value.
    assert _constant_time_equals(presented, expected) is False


# ---------------------------------------------------------------------------
# static_token_class — centralized lookup by class
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "env_var,expected_class",
    [
        ("ANSIBLE_AUTHORIZATION_TOKEN", "storage_operator"),
        ("READONLY_AUTHORIZATION_TOKEN", "readonly"),
        ("SERVICES_AUTHORIZATION_TOKEN", "services"),
    ],
)
def test_static_token_class_matches_each_class(
    clear_token_env, env_var, expected_class
):
    clear_token_env.setenv(env_var, "the-secret-value")
    assert static_token_class("Bearer the-secret-value") == expected_class


def test_static_token_class_returns_none_for_unknown(clear_token_env):
    clear_token_env.setenv("SERVICES_AUTHORIZATION_TOKEN", "the-secret-value")
    assert static_token_class("Bearer not-the-secret") is None


def test_static_token_class_does_not_match_bearer_none_when_unset(clear_token_env):
    # All three env vars are unset; a caller sending the literal "Bearer None"
    # (str(None)) must NOT authenticate — guards the os.getenv() -> None footgun.
    assert static_token_class("Bearer None") is None


def test_static_token_class_handles_empty_authorization(clear_token_env):
    clear_token_env.setenv("ANSIBLE_AUTHORIZATION_TOKEN", "the-secret-value")
    assert static_token_class("") is None
    assert static_token_class(None) is None


def test_static_token_secret_class_does_not_match_literal_none_when_unset(
    clear_token_env,
):
    assert static_token_secret_class("None") is None


def test_validate_authorization_token_accepts_static_token(clear_token_env):
    # Static-token path returns before any DB/JWT work, so this needs no app.
    clear_token_env.setenv("SERVICES_AUTHORIZATION_TOKEN", "svc-secret")
    assert validate_authorization_token("Bearer svc-secret") is True


def test_token_get_custom_claims_uses_central_static_token_helper(clear_token_env):
    clear_token_env.setenv("SERVICES_AUTHORIZATION_TOKEN", "svc-secret")
    claims = token_get_custom_claims("svc-secret")
    assert claims["source"] == IdSourceEnum.SERVICES.value


# ---------------------------------------------------------------------------
# CORS allowlist — never reflects an arbitrary Origin
# ---------------------------------------------------------------------------


def test_allowed_origins_unions_primary_and_extra(monkeypatch):
    monkeypatch.setenv("NGINX_ACCESS_CONTROL_ALLOW_ORIGIN", "https://primary")
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "https://b , https://c,")
    assert _allowed_origins() == {"https://primary", "https://b", "https://c"}


def test_allowed_origins_primary_only_when_extra_unset(monkeypatch):
    monkeypatch.setenv("NGINX_ACCESS_CONTROL_ALLOW_ORIGIN", "https://primary")
    monkeypatch.delenv("CORS_ALLOWED_ORIGINS", raising=False)
    assert _allowed_origins() == {"https://primary"}


def test_resolve_cors_origin_echoes_allowlisted_origin(monkeypatch):
    monkeypatch.setenv("NGINX_ACCESS_CONTROL_ALLOW_ORIGIN", "https://primary")
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "https://portal")
    assert _resolve_cors_origin(_FakeRequest("https://portal")) == "https://portal"


def test_resolve_cors_origin_does_not_reflect_disallowed_origin(monkeypatch):
    # The core anti-reflection guarantee: an attacker-supplied Origin must never
    # be echoed back; resolution falls back to the configured primary instead.
    monkeypatch.setenv("NGINX_ACCESS_CONTROL_ALLOW_ORIGIN", "https://primary")
    monkeypatch.delenv("CORS_ALLOWED_ORIGINS", raising=False)
    assert (
        _resolve_cors_origin(_FakeRequest("https://evil.example")) == "https://primary"
    )


def test_resolve_cors_origin_without_origin_header(monkeypatch):
    monkeypatch.setenv("NGINX_ACCESS_CONTROL_ALLOW_ORIGIN", "https://primary")
    assert _resolve_cors_origin(_FakeRequest(None)) == "https://primary"


def test_cors_response_allows_idempotency_key_and_exposes_location(monkeypatch):
    monkeypatch.setenv("NGINX_ACCESS_CONTROL_ALLOW_ORIGIN", "https://primary")
    response = cors_response(
        req=_FakeRequest("https://primary"), status_code=202, body="{}"
    )

    allowed_headers = {
        header.strip()
        for header in response.headers["Access-Control-Allow-Headers"].split(",")
    }
    exposed_headers = {
        header.strip()
        for header in response.headers["Access-Control-Expose-Headers"].split(",")
    }
    assert "Idempotency-Key" in allowed_headers
    # Prefer carries the step-11 async opt-in (respond-async); like
    # Idempotency-Key it is not CORS-safelisted and must be allow-listed
    assert "Prefer" in allowed_headers
    assert "Location" in exposed_headers


def test_nginx_preflight_allows_authorization_header():
    repo_root = Path(__file__).resolve().parents[3]
    template = (repo_root / "nginx" / "default.conf.template").read_text()
    assert "Access-Control-Allow-Headers" in template
    assert "Authorization" in template
    assert "Idempotency-Key" in template
    assert "Prefer" in template


def test_nginx_template_documents_manual_cors_sync():
    repo_root = Path(__file__).resolve().parents[3]
    template = (repo_root / "nginx" / "default.conf.template").read_text()
    assert "Add every origin from" in template
    assert "CORS_ALLOWED_ORIGINS" in template


def _env_template_value(var):
    """Return the value assigned to ``export VAR=...`` in env.template (or None)."""
    repo_root = Path(__file__).resolve().parents[3]
    prefix = "export {0}=".format(var)
    for line in (repo_root / "env.template").read_text().splitlines():
        line = line.strip()
        if line.startswith(prefix):
            value = line[len(prefix) :].split("#", 1)[0].strip()
            return value.strip("\"'")
    return None


def _nginx_map_origins():
    """Origins explicitly allowed by the uncommented $cors_allow_origin map."""
    repo_root = Path(__file__).resolve().parents[3]
    text = (repo_root / "nginx" / "default.conf.template").read_text()
    origins = set()
    in_map = False
    for raw in text.splitlines():
        if "map $http_origin $cors_allow_origin" in raw:
            in_map = True
            continue
        if in_map:
            if "}" in raw:
                break
            code = raw.split("#", 1)[0]  # drop comments, incl. ### CHANGE-ME
            if "$http_origin" in code:  # excludes the `default ""` fallback line
                match = re.search(r'"([^"]+)"', code)
                if match:
                    origins.add(match.group(1))
    return origins


def test_flask_cors_origins_present_in_nginx_preflight_map():
    """Every origin Flask would allow (env.template defaults) must also appear in
    the nginx $cors_allow_origin preflight map.

    This enforces the manual-sync contract: an origin allowed by Flask but absent
    from the nginx map passes the actual response yet fails the OPTIONS preflight
    in the browser — the exact drift the template/README/env notes warn about.
    """
    flask_origins = set()
    primary = _env_template_value("NGINX_ACCESS_CONTROL_ALLOW_ORIGIN")
    if primary:
        flask_origins.add(primary)
    extra = _env_template_value("CORS_ALLOWED_ORIGINS") or ""
    flask_origins.update(o.strip() for o in extra.split(",") if o.strip())

    # Guard the parsers themselves: the committed default origin must be found.
    assert "https://127.0.0.1:8443" in flask_origins
    nginx_origins = _nginx_map_origins()
    assert "https://127.0.0.1:8443" in nginx_origins

    missing = flask_origins - nginx_origins
    assert not missing, (
        "origins allowed by Flask (env.template) but absent from the nginx "
        "$cors_allow_origin preflight map: {0}".format(sorted(missing))
    )

# --- the nginx half of the same allowlist (fabric-core-api-dev#245) --------
# _resolve_cors_origin() fails closed on non-preflight responses, and these
# tests pin it. But a PREFLIGHT never reaches Flask -- nginx answers it -- so
# the two halves can disagree, and on alpha-6 they did: hardened Flask behind a
# conf still serving the template's `### CHANGE-ME` default of '*' with
# credentials, which no browser accepts for any origin. Nothing in the suite
# looked at that half. These pin the template; scripts/tier-sweep.sh checks the
# rendered per-tier confs, which are hand-edited and gitignored.

def _nginx_template():
    import io
    import os

    path = os.path.join(
        os.path.dirname(__file__), "..", "..", "..", "nginx", "default.conf.template"
    )
    return io.open(os.path.abspath(path), encoding="utf-8").read()


def test_nginx_template_preflight_never_wildcards_with_credentials():
    """'*' plus Allow-Credentials is rejected by every browser, for every origin."""
    conf = _nginx_template()
    assert "add_header 'Access-Control-Allow-Origin' '*'" not in conf, (
        "the template must echo an allowlisted origin, never the wildcard -- "
        "credentialed CORS forbids it"
    )
    assert "add_header 'Access-Control-Allow-Origin' $cors_allow_origin;" in conf


def test_nginx_template_declares_the_cors_allowlist_map():
    """The map is what lets one conf serve two browser origins.

    A literal cannot: the portal and the Credential Manager are different
    origins, and #245 was the CM never being declared as the second one.
    """
    conf = _nginx_template()
    assert "map $http_origin $cors_allow_origin {" in conf
    assert 'default                   "";' in conf, (
        "the map must default to empty so a disallowed origin gets no header"
    )


def test_nginx_template_preflight_allows_authorization():
    """A preflight that forbids Authorization blocks every bearer-carrying call.

    Measured 2026-09-05: alpha-6 and uis both omit it, so this is a real
    rendered-conf gap and not a hypothetical.
    """
    conf = _nginx_template()
    line = [
        ln for ln in conf.splitlines() if "Access-Control-Allow-Headers" in ln
    ]
    assert line, "no Access-Control-Allow-Headers in the template"
    assert "Authorization" in line[0], line[0]


def test_vouch_template_does_not_default_to_debug_logging():
    """nginx sends every request's headers to vouch (`auth_request /validate`
    forwards them), bearer credentials included -- since W1d that is the
    managed bastion token on /bastionkeys too. At `debug` vouch writes request
    headers and the IdP tokens to its log. The tiers have run `info` since
    2026-09-15; the template must not hand a new deployment `debug`."""
    import os

    import yaml

    path = os.path.join(
        os.path.dirname(__file__), "..", "..", "..", "vouch", "config.yml.template"
    )
    with open(os.path.abspath(path), encoding="utf-8") as fh:
        config = yaml.safe_load(fh)
    assert config["vouch"]["logLevel"] == "info", config["vouch"]["logLevel"]
    assert "testing" not in config["vouch"], "vouch.testing forces debug logging"
