"""#251 — an accepted service token writes ONE AUTHN audit line per request.

A Connexion request authenticates a bearer token twice: ``@login_or_token_required``
runs ``validate_authorization_token``, then the handler's claim resolution runs
``token_get_custom_claims``. Both called ``audit_static_token`` and neither knew
about the other, so the metrics audit log carried every acceptance twice with
an identical millisecond timestamp (measured on alpha-6, 2026-09-13). The
FastAPI port resolves identity once and was never affected.

These drive the real decorator wrapping a real claim resolution — the path the
line actually takes — rather than calling ``audit_static_token`` twice by hand.
The ``last_used_at`` stamp is deliberately still attempted twice on this path
(throttled to one write/hour; pinned as a parity fact by the pilot spike suite),
so only the audit line is asserted here.

DB-free: env static tokens compare in memory, and the managed-token row is
faked the same way ``test_service_tokens_auth`` fakes it.
"""

import logging
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from flask import Flask

from swagger_server.database.models.service_tokens import (
    EnumServiceTokenClass,
    ServiceToken,
)
from swagger_server.response_code import decorators, static_tokens, vouch_utils
from swagger_server.response_code.static_tokens import token_sha256

_STATIC_SECRET = "static-services-secret-251"
_TOKEN_ID = "0123456789abcdef"
_MANAGED_TOKEN = "fabt_{0}_{1}".format(_TOKEN_ID, "m" * 43)
_MANAGED_UUID = "25125125-2512-4512-8512-251251251251"
_PATH = "/core-api-metrics/people"
_CALLER_IP = "198.51.100.25"


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.INFO)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


@pytest.fixture
def authn_lines():
    """AUTHN messages written to metricsLogger while the test runs.

    metricsLogger has propagate=0, so caplog never sees it; attach directly.
    """
    capture = _Capture()
    static_tokens.metricsLogger.addHandler(capture)
    try:
        yield lambda: [m for m in capture.messages if m.startswith("AUTHN")]
    finally:
        static_tokens.metricsLogger.removeHandler(capture)


@pytest.fixture
def services_env(monkeypatch):
    monkeypatch.setenv("SERVICES_AUTHORIZATION_TOKEN", _STATIC_SECRET)
    monkeypatch.delenv("READONLY_AUTHORIZATION_TOKEN", raising=False)
    monkeypatch.delenv("ANSIBLE_AUTHORIZATION_TOKEN", raising=False)


@pytest.fixture
def managed_record(monkeypatch):
    """An active managed services token behind a fake ServiceToken.query.

    Class-attribute shadowing for the query (see test_service_tokens_auth's
    ``record`` fixture for why monkeypatch cannot do it), and both
    record_managed_token_use call sites stubbed so no commit is attempted.
    """
    row = SimpleNamespace(
        id=1,
        allowed_operations=None,
        expires_on=None,
        last_used_at=datetime.now(timezone.utc),
        name="251 token",
        revoked_at=None,
        token_class=EnumServiceTokenClass.services,
        token_hash=token_sha256(_MANAGED_TOKEN),
        token_id=_TOKEN_ID,
        uuid=_MANAGED_UUID,
    )

    class _FakeQuery:
        def filter_by(self, **kwargs):
            self._token_id = kwargs.get("token_id")
            return self

        def one_or_none(self):
            return row if self._token_id == row.token_id else None

    ServiceToken.query = _FakeQuery()
    monkeypatch.setattr(decorators, "record_managed_token_use", lambda _r: None)
    monkeypatch.setattr(vouch_utils, "record_managed_token_use", lambda _r: None)
    try:
        yield row
    finally:
        del ServiceToken.query


def _connexion_auth_chain(token):
    """The decorator wrapping a handler that resolves its claims — as served."""

    @decorators.login_or_token_required
    def handler():
        return vouch_utils.token_get_custom_claims(token)

    return handler()


def _request(app, token):
    return app.test_request_context(
        _PATH,
        headers={"Authorization": "Bearer " + token, "X-Real-IP": _CALLER_IP},
    )


def test_static_token_request_writes_exactly_one_authn_line(services_env, authn_lines):
    app = Flask(__name__)
    with _request(app, _STATIC_SECRET):
        claims = _connexion_auth_chain(_STATIC_SECRET)

    assert claims["source"] == vouch_utils.IdSourceEnum.SERVICES.value
    assert authn_lines() == [
        "AUTHN static-token accepted: class=services ip={0} path={1}".format(
            _CALLER_IP, _PATH
        )
    ]


def test_managed_token_request_writes_exactly_one_authn_line(
    services_env, managed_record, authn_lines
):
    app = Flask(__name__)
    with _request(app, _MANAGED_TOKEN):
        claims = _connexion_auth_chain(_MANAGED_TOKEN)

    assert claims["source"] == vouch_utils.IdSourceEnum.SERVICES.value
    assert authn_lines() == [
        "AUTHN managed-token accepted: class=services uuid={0} ip={1} path={2}".format(
            _MANAGED_UUID, _CALLER_IP, _PATH
        )
    ]


def test_each_request_still_writes_its_own_line_inside_one_app_context(
    services_env, authn_lines
):
    # The trap a flask.g marker would fall into: request contexts nested in a
    # single pushed app context share g, so the second request's acceptance
    # would be silently swallowed. The marker is per request (WSGI environ).
    app = Flask(__name__)
    with app.app_context():
        for _ in range(2):
            with _request(app, _STATIC_SECRET):
                _connexion_auth_chain(_STATIC_SECRET)

    assert len(authn_lines()) == 2


def test_audit_outside_a_request_still_writes(authn_lines):
    static_tokens.audit_static_token("services")
    static_tokens.audit_static_token("services")

    assert (
        authn_lines()
        == ["AUTHN static-token accepted: class=services ip=n/a path=n/a"] * 2
    )
