"""W1d / 18-1 -- the bastion gate accepts a managed ``bastion`` bearer token.

``secret_required`` guards exactly one operation, ``bastionkeys_get``: the
list of SSH keys every bastion host installs. Two transports are accepted
during the migration window (decision W1d-4):

* ``Authorization: Bearer fabt_...`` -- decided on the managed record ALONE.
  Accepted only as a valid, unexpired, unrevoked ``bastion``-class token whose
  ``allowed_operations`` (if set) includes ``bastionkeys_get``. Every other
  outcome is a terminal 401: the credential is never compared to
  ``SSH_KEY_SECRET`` and never falls through to ``?secret=``.
* the legacy ``?secret=`` query parameter, unchanged.

The converse holds too: a bastion token is worth one operation. It stays out
of ``_BEARER_TOKEN_CLASSES`` on both stacks and authenticates nothing else.

Everything here goes through the REAL Connexion app (the spec as
``__main__.load_api_specification`` hands it over, real parameter validation,
real controller, real decorator), because the path a credential takes is the
thing being pinned. DB-free: ``ServiceToken.query`` is faked the way
``test_service_tokens_auth`` fakes it and the key query is stubbed.

Every credential below is synthetic.
"""

import inspect
import logging
import os
import traceback
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import quote

import pytest
import yaml
from flask import Flask

from swagger_server.database.models.service_tokens import (
    EnumServiceTokenClass,
    ServiceToken,
)
from swagger_server.response_code import (
    decorators,
    sshkeys_controller,
    static_tokens,
)
from swagger_server.response_code.cors_response import cors_400, problem_detail
from swagger_server.response_code.static_tokens import token_sha256

_SWAGGER = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "swagger", "swagger.yaml"
)

_SSH_KEY_SECRET = "synthetic-bastion-shared-secret-18-1"
_SINCE = "2026-01-01 00:00:00+00:00"
_PATH = "/bastionkeys"


def _token(token_id, fill):
    return "fabt_{0}_{1}".format(token_id, fill * 43)


# token_id -> (class, uuid). One live row per class, all with valid hashes.
_ROWS = {
    "bastion": ("ba51100000000001", "ba511000-0000-4000-8000-000000000001"),
    "services": ("5e4c1ce000000002", "5e4c1ce0-0000-4000-8000-000000000002"),
    "readonly": ("4ead000000000003", "4ead0000-0000-4000-8000-000000000003"),
    "storage_operator": ("5704a9e000000004", "5704a9e0-0000-4000-8000-000000000004"),
}
_TOKENS = {name: _token(token_id, "t") for name, (token_id, _u) in _ROWS.items()}
_BASTION = _TOKENS["bastion"]
_BASTION_ID, _BASTION_UUID = _ROWS["bastion"]


def _bearer(token):
    return {"Authorization": "Bearer {0}".format(token)}


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(level=0)
        self.records = []

    def emit(self, record):
        self.records.append((record.name, record.getMessage()))

    def messages(self, logger_name=None):
        return [m for n, m in self.records if logger_name in (None, n)]


@pytest.fixture
def logs():
    """Every line the request writes: metrics, console, and anything that
    reaches the root logger (connexion, werkzeug). metricsLogger and
    consoleLogger do not propagate, so each is tapped directly."""
    capture = _Capture()
    tapped = [
        static_tokens.metricsLogger,
        static_tokens.consoleLogger,
        logging.getLogger(),
    ]
    for logger in tapped:
        logger.addHandler(capture)
    try:
        yield capture
    finally:
        for logger in tapped:
            logger.removeHandler(capture)


def _record_text(record):
    """Everything a handler could write for a record: the logger name, the
    raw message and its arguments, the formatted message, and the traceback
    and stack text that ``exc_info`` / ``stack_info`` add when formatted."""
    parts = [record.name, str(record.msg), repr(record.args)]
    try:
        parts.append(record.getMessage())
    except Exception:  # a message whose arguments do not fit its format
        pass
    if isinstance(record.exc_info, tuple) and record.exc_info[0] is not None:
        parts.append("".join(traceback.format_exception(*record.exc_info)))
    if record.exc_text:
        parts.append(str(record.exc_text))
    if record.stack_info:
        parts.append(str(record.stack_info))
    return "\n".join(parts)


@pytest.fixture
def every_log_record(monkeypatch):
    """Every record ANY logger hands to its handlers while the test runs,
    tapped on ``logging.Logger.callHandlers`` itself: the root logger, every
    named logger whatever its ``propagate`` flag or handlers, and loggers
    created after the tap. The same tap as test_preauth_malformed_requests,
    whose self-test shows what it catches."""
    records = []
    original = logging.Logger.callHandlers

    def _tap(self, record):
        records.append(record)
        return original(self, record)

    monkeypatch.setattr(logging.Logger, "callHandlers", _tap)
    return records


@pytest.fixture
def rows():
    """One live managed token per class behind a fake ``ServiceToken.query``.

    Class-attribute shadowing, not monkeypatch (see the ``record`` fixture in
    test_service_tokens_auth for why). Tests mutate a row to break it.
    """
    table = {}
    for name, (token_id, uuid) in _ROWS.items():
        table[token_id] = SimpleNamespace(
            id=len(table) + 1,
            allowed_operations=None,
            expires_on=None,
            last_used_at=None,
            name="synthetic {0}".format(name),
            revoked_at=None,
            token_class=EnumServiceTokenClass[name],
            token_hash=token_sha256(_TOKENS[name]),
            token_id=token_id,
            uuid=uuid,
        )

    class _FakeQuery:
        def filter_by(self, **kwargs):
            self._token_id = kwargs.get("token_id")
            return self

        def one_or_none(self):
            return table.get(self._token_id)

    ServiceToken.query = _FakeQuery()
    try:
        yield SimpleNamespace(
            **{name: table[token_id] for name, (token_id, _u) in _ROWS.items()}
        )
    finally:
        del ServiceToken.query


@pytest.fixture(scope="module")
def connexion_app():
    """The Connexion app as ``swagger_server.__main__.main()`` builds it,
    minus the database. ``__main__`` itself is not importable DB-free (it
    builds the app at import and creates tables on the first request), so the
    three things that shape this path are repeated: the security blocks are
    stripped, ``pythonic_params`` is on, and a 400 renders through cors_400.
    """
    import connexion
    from connexion.exceptions import BadRequestProblem

    from swagger_server import encoder

    with open(_SWAGGER) as fh:
        specification = yaml.safe_load(fh)
    for path_item in specification["paths"].values():
        for operation in path_item.values():
            if isinstance(operation, dict):
                operation.pop("security", None)
    app = connexion.App(__name__)
    app.app.json_encoder = encoder.JSONEncoder
    app.add_api(specification, pythonic_params=True)
    app.add_error_handler(
        BadRequestProblem,
        lambda exc: cors_400(
            details="Validation error or other malformed request type: {0}".format(
                problem_detail(exc)
            )
        ),
    )
    return app.app


@pytest.fixture
def client(connexion_app, rows, monkeypatch):
    """A test client with the handler's DB read and the usage stamp stubbed.

    ``stamped`` records each record handed to record_managed_token_use; the
    CM-JWT verifier is made to fail closed without touching a database.
    """
    stamped = []
    monkeypatch.setenv("SSH_KEY_SECRET", _SSH_KEY_SECRET)
    monkeypatch.setenv("CORE_API_JSON_RESPONSE_INDENT", "0")
    for var in (
        "ANSIBLE_AUTHORIZATION_TOKEN",
        "READONLY_AUTHORIZATION_TOKEN",
        "SERVICES_AUTHORIZATION_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(
        sshkeys_controller, "bastionkeys_by_since_date", lambda since_date: []
    )
    monkeypatch.setattr(decorators, "record_managed_token_use", stamped.append)

    def _no_signing_key():
        raise RuntimeError("no signing key in a DB-free test")

    monkeypatch.setattr(decorators, "get_cached_public_signing_key", _no_signing_key)
    test_client = connexion_app.test_client()
    test_client.stamped = stamped
    return test_client


def _get(client, headers=None, secret=None, since=_SINCE):
    params = {}
    if since is not None:
        params["since_date"] = since
    if secret is not None:
        params["secret"] = secret
    return client.get(_PATH, query_string=params, headers=headers or {})


def _served(resp):
    """The handler ran: a 200 carrying the (stubbed, empty) key list."""
    return resp.status_code == 200 and resp.get_json()["type"] == "bastionkeys"


# ---------------------------------------------------------------------------
# Managed bearer: acceptance
# ---------------------------------------------------------------------------


def test_valid_bastion_token_is_served(client, rows):
    resp = _get(client, headers=_bearer(_BASTION))
    assert _served(resp), resp.get_data(as_text=True)


def test_acceptance_stamps_last_used_once_and_rejection_never(client, rows):
    assert _served(_get(client, headers=_bearer(_BASTION)))
    assert client.stamped == [rows.bastion]
    del client.stamped[:]
    rows.bastion.revoked_at = datetime.now(timezone.utc)
    assert _get(client, headers=_bearer(_BASTION)).status_code == 401
    assert _served(_get(client, secret=_SSH_KEY_SECRET))
    assert client.stamped == []


def test_scoped_bastion_token_naming_the_operation_is_served(client, rows):
    rows.bastion.allowed_operations = ["bastionkeys_get"]
    assert _served(_get(client, headers=_bearer(_BASTION)))


def test_future_expiry_is_served(client, rows):
    rows.bastion.expires_on = datetime.now(timezone.utc) + timedelta(days=1)
    assert _served(_get(client, headers=_bearer(_BASTION)))


# ---------------------------------------------------------------------------
# Managed bearer: every rejection is a terminal 401
# ---------------------------------------------------------------------------


def _expire(rows):
    rows.bastion.expires_on = datetime.now(timezone.utc) - timedelta(seconds=1)


def _revoke(rows):
    rows.bastion.revoked_at = datetime.now(timezone.utc)


def _rehash(rows):
    rows.bastion.token_hash = token_sha256(_token(_BASTION_ID, "w"))


_BROKEN_RECORDS = [
    ("expired", _expire, _BASTION, "expired"),
    ("revoked", _revoke, _BASTION, "revoked"),
    ("stored-hash-differs", _rehash, _BASTION, "hash-mismatch"),
    ("wrong-secret", None, _token(_BASTION_ID, "w"), "hash-mismatch"),
    ("unknown-token-id", None, _token("f" * 16, "t"), "unknown"),
    ("malformed", None, "fabt_not-a-token", "malformed"),
]


@pytest.mark.parametrize(
    "mutate, presented, reason",
    [case[1:] for case in _BROKEN_RECORDS],
    ids=[case[0] for case in _BROKEN_RECORDS],
)
@pytest.mark.parametrize("with_correct_secret", [False, True], ids=["alone", "+secret"])
def test_invalid_managed_bearer_is_401_even_beside_a_correct_secret(
    client, rows, logs, mutate, presented, reason, with_correct_secret
):
    """The managed path is terminal: a bad fabt_ bearer is never rescued by a
    correct ``?secret=`` riding the same request."""
    if mutate:
        mutate(rows)
    resp = _get(
        client,
        headers=_bearer(presented),
        secret=_SSH_KEY_SECRET if with_correct_secret else None,
    )
    assert resp.status_code == 401, resp.get_data(as_text=True)
    assert client.stamped == []
    rejected = [m for m in logs.messages() if "AUTHN managed-token rejected" in m]
    assert len(rejected) == 1 and "reason={0} ".format(reason) in rejected[0], rejected
    assert not [m for m in logs.messages() if " accepted" in m]


@pytest.mark.parametrize("token_class", ["services", "readonly", "storage_operator"])
@pytest.mark.parametrize("with_correct_secret", [False, True], ids=["alone", "+secret"])
def test_a_valid_token_of_another_class_is_401(
    client, rows, logs, token_class, with_correct_secret
):
    """A live, hash-valid API token is not a bastion credential."""
    resp = _get(
        client,
        headers=_bearer(_TOKENS[token_class]),
        secret=_SSH_KEY_SECRET if with_correct_secret else None,
    )
    assert resp.status_code == 401, resp.get_data(as_text=True)
    assert client.stamped == []
    assert any(
        "reason=class-{0}-not-bastion ".format(token_class) in m
        for m in logs.messages()
    ), logs.messages()


@pytest.mark.parametrize(
    "allowed, reason",
    [
        (["quotas_get"], "op-bastionkeys_get-not-allowed"),
        (["bastionkeys_post", "sshkeys_get"], "op-bastionkeys_get-not-allowed"),
        ([], "invalid-allowed-operations"),
        ("bastionkeys_get", "invalid-allowed-operations"),
        ({"bastionkeys_get": True}, "invalid-allowed-operations"),
    ],
    ids=["other-op", "near-misses", "empty-list", "string", "object"],
)
def test_allowed_operations_that_omit_the_operation_is_401(
    client, rows, logs, allowed, reason
):
    rows.bastion.allowed_operations = allowed
    resp = _get(client, headers=_bearer(_BASTION), secret=_SSH_KEY_SECRET)
    assert resp.status_code == 401, resp.get_data(as_text=True)
    assert client.stamped == []
    assert any("reason={0} ".format(reason) in m for m in logs.messages())


@pytest.mark.parametrize(
    "header",
    [
        "bearer {0}",
        "BEARER {0}",
        "Bearer  {0}",
        "Bearer\t{0}",
        " Bearer {0}",
        "{0}",
        "Bearer {0} trailing",
        "Bearer {0}, Bearer other",
        "Basic c3ludGhldGlj, Bearer {0}",
        "Token {0}",
        "Bearer:{0}",
        "Bearer F{0}",
    ],
    ids=[
        "lowercase",
        "uppercase",
        "two-spaces",
        "tab",
        "leading-space",
        "no-scheme",
        "trailing-junk",
        "folded-duplicate",
        "folded-duplicate-second",
        "other-scheme",
        "no-space",
        "embedded",
    ],
)
def test_a_non_canonical_header_carrying_a_valid_token_is_401_not_the_query_path(
    client, rows, header
):
    """Detection is wider than acceptance. Each of these presents a fabt_
    credential, so each is decided on the managed path -- where only the
    canonical ``Bearer <token>`` is accepted -- and none reaches ``?secret=``.
    ``fabt_`` anywhere in the header is enough, which is a superset of what
    nginx's rate-limit map keys (``~*^Bearer\\s+fabt_``)."""
    resp = _get(
        client,
        headers={"Authorization": header.format(_BASTION)},
        secret=_SSH_KEY_SECRET,
    )
    assert resp.status_code == 401, resp.get_data(as_text=True)
    assert client.stamped == []


def test_db_error_on_the_managed_path_fails_closed(client, rows):
    class _Boom:
        def filter_by(self, **kwargs):
            raise RuntimeError("database unavailable")

    ServiceToken.query = _Boom()
    resp = _get(client, headers=_bearer(_BASTION), secret=_SSH_KEY_SECRET)
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# The env secret is never matched on the bearer path
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "env_secret",
    [_token("e" * 16, "e"), "fabt_env-shaped-secret"],
    ids=["well-formed", "malformed"],
)
def test_env_secret_shaped_like_a_managed_token_is_not_a_bearer(
    client, rows, monkeypatch, env_secret
):
    """If SSH_KEY_SECRET ever begins ``fabt_``, presenting it as a bearer is
    still a 401, with or without the same value in ``?secret=``. The query
    form on its own keeps working: legacy behaviour is unchanged."""
    monkeypatch.setenv("SSH_KEY_SECRET", env_secret)
    assert _get(client, headers=_bearer(env_secret)).status_code == 401
    assert (
        _get(client, headers=_bearer(env_secret), secret=env_secret).status_code == 401
    )
    assert _served(_get(client, secret=env_secret))


def test_a_bastion_token_in_the_query_string_is_not_accepted(client, rows):
    """The managed token is a header credential only -- the point of W1d is
    to get the credential out of the access log."""
    assert _get(client, secret=_BASTION).status_code == 401


# ---------------------------------------------------------------------------
# Both comparisons are the constant-time helper's
# ---------------------------------------------------------------------------
#
# The legacy call site (``?secret=`` against SSH_KEY_SECRET, in
# ``secret_required``) is pinned in test_preauth_malformed_requests, which
# runs against this branch's rewritten decorator too. The managed call site
# (the presented token's SHA-256 against the stored ``token_hash``) is pinned
# here, with the AST half beside the legacy one in that file.

_WRONG_BASTION = _token(_BASTION_ID, "w")


@pytest.mark.parametrize(
    "presented, verdict, status",
    [
        (_BASTION, False, 401),
        (_WRONG_BASTION, True, 200),
        (_BASTION, True, 200),
        (_WRONG_BASTION, False, 401),
    ],
    ids=["right-refused", "wrong-admitted", "right-admitted", "wrong-refused"],
)
def test_the_managed_path_decides_the_hash_through_the_constant_time_helper(
    client, rows, monkeypatch, presented, verdict, status
):
    """The helper is replaced by a stub that answers ``verdict`` whatever it
    is given. The response must follow the stub -- a valid token refused, a
    token with the wrong secret part admitted -- and the stub must have been
    handed the presented token's hash and the stored hash, once. An inline
    ``==``/``!=`` on the hash never consults the stub.

    The gate's own helper reference (the one that compares ``?secret=``) is
    stubbed to say yes and must not be called at all: a managed credential
    is never decided by, or beside, the shared secret."""
    hash_calls = []
    secret_calls = []

    def _hash_stub(presented_hash, stored_hash):
        hash_calls.append((presented_hash, stored_hash))
        return verdict

    def _secret_stub(presented_secret, configured_secret):
        secret_calls.append((presented_secret, configured_secret))
        return True

    monkeypatch.setattr(static_tokens, "_constant_time_equals", _hash_stub)
    monkeypatch.setattr(decorators, "_constant_time_equals", _secret_stub)
    resp = _get(client, headers=_bearer(presented), secret=_SSH_KEY_SECRET)
    assert resp.status_code == status, resp.get_data(as_text=True)
    assert hash_calls == [(token_sha256(presented), rows.bastion.token_hash)]
    assert secret_calls == []


def test_the_legacy_path_decides_through_the_constant_time_helper(
    client, rows, monkeypatch
):
    """The legacy half on this branch's decorator, in one row each way (the
    full matrix is in test_preauth_malformed_requests): the stub's answer is
    the gate's, and the managed comparison is not consulted."""
    secret_calls = []
    verdicts = iter([False, True])

    def _secret_stub(presented_secret, configured_secret):
        secret_calls.append((presented_secret, configured_secret))
        return next(verdicts)

    def _hash_stub(*_args):
        raise AssertionError("the query path compared a token hash")

    monkeypatch.setattr(decorators, "_constant_time_equals", _secret_stub)
    monkeypatch.setattr(static_tokens, "_constant_time_equals", _hash_stub)
    assert _get(client, secret=_SSH_KEY_SECRET).status_code == 401
    assert _served(_get(client, secret="wrong"))
    assert secret_calls == [
        (_SSH_KEY_SECRET, _SSH_KEY_SECRET),
        ("wrong", _SSH_KEY_SECRET),
    ]


# ---------------------------------------------------------------------------
# The date is the date and the secret is the secret
# ---------------------------------------------------------------------------
#
# Making ``secret`` optional moved it to the second position, so the
# controller and the handler both changed their argument order -- and the
# branch this one was merged with still passed (secret, since_date).

_DATE_SHAPED_SECRET = "2025-06-01 00:00:00+00:00"


def test_the_controller_passes_the_date_as_since_date_and_the_secret_as_secret(
    monkeypatch,
):
    """The controller's positional call, bound against the REAL signature of
    the handler it delegates to: whatever order either side uses, the date
    must land in ``since_date`` and the secret in ``secret``."""
    from swagger_server.controllers import sshkeys_controller as controller

    handler_signature = inspect.signature(sshkeys_controller.bastionkeys_get)
    assert list(handler_signature.parameters) == ["since_date", "secret"]
    seen = []
    monkeypatch.setattr(
        controller.rc,
        "bastionkeys_get",
        lambda *args, **kwargs: seen.append(
            dict(handler_signature.bind(*args, **kwargs).arguments)
        ),
    )
    controller.bastionkeys_get(since_date="the-date", secret="the-secret")
    controller.bastionkeys_get("the-date", "the-secret")
    controller.bastionkeys_get(secret="the-secret", since_date="the-date")
    assert seen == [{"since_date": "the-date", "secret": "the-secret"}] * 3
    del seen[:]
    controller.bastionkeys_get(since_date="the-date")
    assert seen == [{"since_date": "the-date", "secret": None}]


@pytest.mark.parametrize("credential", ["query", "bearer", "bearer+query"])
def test_the_key_query_gets_the_requested_date_never_the_secret(
    client, rows, monkeypatch, credential
):
    """End to end, with a shared secret that is itself a valid date. Were
    the two swapped anywhere between the URL and the key query, a
    query-authenticated request would be answered from the SECRET's date
    (2025) and a bearer-only one would be a 400 for a date of ``None``."""
    monkeypatch.setenv("SSH_KEY_SECRET", _DATE_SHAPED_SECRET)
    seen = []
    monkeypatch.setattr(
        sshkeys_controller,
        "bastionkeys_by_since_date",
        lambda since_date: seen.append(since_date) or [],
    )
    resp = _get(
        client,
        headers=_bearer(_BASTION) if "bearer" in credential else None,
        secret=_DATE_SHAPED_SECRET if "query" in credential else None,
    )
    assert _served(resp), resp.get_data(as_text=True)
    assert seen == [datetime(2026, 1, 1, tzinfo=timezone.utc)]


# ---------------------------------------------------------------------------
# Legacy ?secret= -- unchanged
# ---------------------------------------------------------------------------


def test_correct_secret_is_served(client):
    assert _served(_get(client, secret=_SSH_KEY_SECRET))


@pytest.mark.parametrize(
    "secret",
    ["wrong", _SSH_KEY_SECRET + "x", _SSH_KEY_SECRET[:-1], _SSH_KEY_SECRET.upper(), ""],
    ids=["wrong", "suffix", "prefix", "case", "empty"],
)
def test_wrong_secret_is_401(client, secret):
    resp = _get(client, secret=secret)
    assert resp.status_code == 401, resp.get_data(as_text=True)


@pytest.mark.parametrize("unset", ["", None], ids=["empty", "absent"])
def test_unset_env_secret_fails_closed(client, monkeypatch, unset):
    if unset is None:
        monkeypatch.delenv("SSH_KEY_SECRET")
    else:
        monkeypatch.setenv("SSH_KEY_SECRET", unset)
    assert _get(client, secret="").status_code == 401
    assert _get(client, secret="anything").status_code == 401


@pytest.mark.parametrize(
    "authorization",
    [
        "Bearer eyJhbGciOiJSUzI1NiJ9.e30.c3ludGhldGlj",
        "Bearer synthetic-env-style-token",
        "Basic c3ludGhldGljOnN5bnRoZXRpYw==",
        "Bearer",
        "",
    ],
    ids=["jwt-shaped", "opaque", "basic", "scheme-only", "empty"],
)
def test_a_non_managed_authorization_header_leaves_the_query_path_alone(
    client, rows, authorization
):
    """Only a fabt_ credential commits the request to the managed path. Any
    other Authorization header is ignored by this gate, as it always was, so
    the query secret alone decides."""
    headers = {"Authorization": authorization}
    assert _served(_get(client, headers=headers, secret=_SSH_KEY_SECRET))
    assert _get(client, headers=headers, secret="wrong").status_code == 401
    assert client.stamped == []


# ---------------------------------------------------------------------------
# A bastion token authenticates nothing else
# ---------------------------------------------------------------------------


def test_bastion_class_stays_out_of_the_bearer_classes_on_both_stacks():
    assert "bastion" not in static_tokens._BEARER_TOKEN_CLASSES
    service_tokens = pytest.importorskip("fabric_api.security.service_tokens")
    assert "bastion" not in service_tokens._BEARER_TOKEN_CLASSES
    assert service_tokens._BEARER_TOKEN_CLASSES == static_tokens._BEARER_TOKEN_CLASSES


@pytest.mark.parametrize(
    "path", ["/whoami", "/quotas", "/people", "/core-api-metrics/people"]
)
def test_bastion_token_is_rejected_on_other_connexion_operations(
    client, rows, logs, path
):
    resp = client.get(path, headers=_bearer(_BASTION))
    assert resp.status_code == 401, resp.get_data(as_text=True)
    assert client.stamped == []
    assert any("reason=class-bastion-not-bearer " in m for m in logs.messages()), (
        logs.messages()
    )
    assert not [m for m in logs.messages() if " accepted" in m]


def test_the_grant_does_not_follow_the_decorator_to_another_handler(
    rows, logs, monkeypatch
):
    """An unscoped bastion token is still worth exactly one operation: were
    ``@secret_required`` ever put on a second handler, the token is refused
    there while the query secret (the decorator's legacy meaning) is not."""
    monkeypatch.setenv("SSH_KEY_SECRET", _SSH_KEY_SECRET)
    monkeypatch.setattr(decorators, "record_managed_token_use", lambda _r: None)
    app = Flask(__name__)

    @decorators.secret_required
    def other_get():
        return "served"

    app.add_url_rule(
        "/other",
        endpoint="_swagger_server_controllers_other_controller_other_get",
        view_func=other_get,
    )
    other = app.test_client()
    resp = other.get("/other", headers=_bearer(_BASTION))
    assert resp.status_code == 401
    assert any("reason=bastion-token-off-operation " in m for m in logs.messages())
    assert other.get("/other?secret=" + _SSH_KEY_SECRET).get_data(as_text=True) == (
        "served"
    )


def test_bastion_token_is_rejected_on_fastapi_operations(rows, logs, monkeypatch):
    """The FastAPI twin: same row, same class rule, a terminal 401."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from fabric_api.deps.db import get_session
    from fabric_api.main import create_app

    monkeypatch.setenv("NGINX_ACCESS_CONTROL_ALLOW_ORIGIN", "https://127.0.0.1:8443")
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "")
    monkeypatch.setenv("VOUCH_COOKIE_NAME", "SyntheticVouchCookie")
    monkeypatch.setenv("CORE_API_401_UNAUTHORIZED_TEXT", "synthetic 401 text")
    monkeypatch.setenv("CORE_API_JSON_RESPONSE_INDENT", "0")

    class _Result:
        def scalar_one_or_none(self):
            return rows.bastion

    class _Session:
        async def execute(self, _statement):
            return _Result()

    async def _fake_session():
        yield _Session()

    app = create_app("postgresql+asyncpg://nobody:nothing@127.0.0.1:1/nowhere")
    app.dependency_overrides[get_session] = _fake_session
    with TestClient(app) as fastapi_client:
        for path in ("/quotas", "/core-api-metrics/people", "/storage"):
            resp = fastapi_client.get(path, headers=_bearer(_BASTION))
            assert resp.status_code == 401, (path, resp.text)
    rejected = [m for m in logs.messages() if "reason=class-bastion-not-bearer " in m]
    assert len(rejected) == 3, logs.messages()
    assert not [m for m in logs.messages() if " accepted" in m]


# ---------------------------------------------------------------------------
# Audit: one line per accepted request, by transport, never the credential
# ---------------------------------------------------------------------------

_CALLER = {"X-Real-IP": "198.51.100.18"}
_WRONG_SECRET = "synthetic-wrong-secret-18-1"


def _authn(logs):
    return [m for m in logs.messages("metricsLogger") if m.startswith("AUTHN")]


def test_managed_acceptance_writes_one_line_naming_the_token_uuid(client, rows, logs):
    assert _served(_get(client, headers=dict(_bearer(_BASTION), **_CALLER)))
    assert _authn(logs) == [
        "AUTHN bastion accepted: transport=managed uuid={0} "
        "query_secret=absent ip=198.51.100.18 path=/bastionkeys".format(_BASTION_UUID)
    ]


@pytest.mark.parametrize(
    "query, expected",
    [
        ("", "absent"),
        ("&secret=" + _SSH_KEY_SECRET, "present"),
        ("&secret=synthetic-wrong-secret-18-1", "present"),
        ("&secret=", "present"),
        ("&secret", "present"),
        ("&secrets=x&Secret=x&xsecret=x", "absent"),
    ],
    ids=["absent", "correct", "wrong", "empty", "bare-name", "other-names"],
)
def test_managed_line_says_whether_a_secret_parameter_rode_along(
    client, rows, logs, query, expected
):
    """A migrated client that still appends ``?secret=`` keeps putting the
    shared secret in the access log, and the W1d §8 removal gate has to see
    it. ``present`` means the parameter appears at all -- whatever its value,
    including empty -- and the value itself is never written."""
    resp = client.get(
        "{0}?since_date={1}{2}".format(_PATH, quote(_SINCE), query),
        headers=dict(_bearer(_BASTION), **_CALLER),
    )
    assert _served(resp), resp.get_data(as_text=True)
    assert _authn(logs) == [
        "AUTHN bastion accepted: transport=managed uuid={0} "
        "query_secret={1} ip=198.51.100.18 path=/bastionkeys".format(
            _BASTION_UUID, expected
        )
    ]


def test_the_query_line_carries_no_query_secret_field(client, rows, logs):
    """``transport=query`` already says the secret was in the URL."""
    assert _served(_get(client, headers=_CALLER, secret=_SSH_KEY_SECRET))
    assert not [m for m in _authn(logs) if "query_secret" in m]


def test_query_acceptance_writes_one_line_naming_no_one(client, rows, logs):
    assert _served(_get(client, headers=_CALLER, secret=_SSH_KEY_SECRET))
    assert _authn(logs) == [
        "AUTHN bastion accepted: transport=query ip=198.51.100.18 path=/bastionkeys"
    ]


def test_a_non_managed_bearer_beside_a_correct_secret_is_audited_as_query(
    client, rows, logs
):
    headers = dict(_CALLER, Authorization="Bearer synthetic-env-style-token")
    assert _served(_get(client, headers=headers, secret=_SSH_KEY_SECRET))
    assert _authn(logs) == [
        "AUTHN bastion accepted: transport=query ip=198.51.100.18 path=/bastionkeys"
    ]


def test_one_grep_counts_bastion_lines_with_the_other_accepted_lines(
    client, rows, logs, monkeypatch
):
    """`AUTHN <kind> accepted: ... ip= path=` is the shared shape; the W1d
    progress meter reads all credential classes with one expression."""
    import re

    monkeypatch.setenv("SERVICES_AUTHORIZATION_TOKEN", "synthetic-services-token")
    _get(client, headers=_bearer(_BASTION))
    _get(client, secret=_SSH_KEY_SECRET)
    with client.application.test_request_context("/quotas"):
        static_tokens.audit_static_token("services")
        static_tokens.audit_static_token("services", token_uuid=_ROWS["services"][1])
    accepted = re.compile(r"^AUTHN \S+ accepted: (\S+=\S+ )*ip=\S+ path=/\S*$")
    lines = _authn(logs)
    assert len(lines) == 4 and all(accepted.match(line) for line in lines), lines
    assert [line.split()[1] for line in lines] == [
        "bastion",
        "bastion",
        "static-token",
        "managed-token",
    ]


def test_a_rejection_writes_no_accepted_line_and_logs_its_reason(client, rows, logs):
    assert _get(client, secret=_WRONG_SECRET).status_code == 401
    assert _authn(logs) == []
    assert logs.messages("consoleLogger") == [
        "secret_required(): Secret required: incorrect secret provided"
    ]


def _requests_that_carry_credentials(client, rows):
    """Every accept and reject shape, each presenting a credential."""
    wrong_token = _token(_BASTION_ID, "w")
    yield _get(client, headers=_bearer(_BASTION))
    yield _get(client, secret=_SSH_KEY_SECRET)
    yield _get(client, headers=_bearer(_BASTION), secret=_SSH_KEY_SECRET)
    yield _get(client, secret=_WRONG_SECRET)
    yield _get(client, headers=_bearer(wrong_token), secret=_SSH_KEY_SECRET)
    yield _get(client, headers=_bearer(_TOKENS["services"]), secret=_WRONG_SECRET)
    yield _get(client, headers={"Authorization": "bearer " + _BASTION})
    yield _get(client, headers=_bearer("fabt_not-a-token"), secret=_SSH_KEY_SECRET)
    yield client.get("/whoami", headers=_bearer(_BASTION))
    rows.bastion.revoked_at = datetime.now(timezone.utc)
    yield _get(client, headers=_bearer(_BASTION), secret=_SSH_KEY_SECRET)


def test_no_log_line_carries_a_token_or_the_secret(
    client, rows, logs, every_log_record
):
    """On accept and on reject, on every logger in the process.

    A managed token's ``token_id`` is public by design (it keys the DB lookup
    and nginx's rate-limit zone) and does appear in rejection lines; what must
    never appear is a full token, its secret part, or a query-string secret.
    Every value is checked against every record any logger hands to its
    handlers -- message, arguments and exception text (``every_log_record``)
    -- with no logger exempt.

    Connexion's request loggers used to be exempt from the query-string half:
    they write the full URL and were live in this process. They are now set
    to CRITICAL in ``api_logger`` (the logger fix in #395), so the exemption
    is gone and this test fails if that line is removed.
    """
    statuses = [r.status_code for r in _requests_that_carry_credentials(client, rows)]
    assert statuses == [200, 200, 200, 401, 401, 401, 401, 401, 401, 401]
    assert logs.messages("metricsLogger") and logs.messages("consoleLogger")
    assert every_log_record, "the tap saw nothing; it is broken"

    forbidden_values = list(_TOKENS.values()) + [
        "t" * 43,
        "w" * 43,
        "not-a-token",
        _SSH_KEY_SECRET,
        _WRONG_SECRET,
    ]
    for name, message in logs.records:
        for forbidden in forbidden_values:
            assert forbidden not in message, (name, message)
    for record in every_log_record:
        text = _record_text(record)
        for forbidden in forbidden_values:
            assert forbidden not in text, (record.name, record.levelname, text)


# ---------------------------------------------------------------------------
# Named behaviour change: no credential at all is a 401, not Connexion's 400
# ---------------------------------------------------------------------------


def test_no_credential_is_401_not_400(client, logs):
    """BEHAVIOUR CHANGE (W1d §5.3). ``secret`` was a required query parameter,
    so a request with no credential never reached the gate: Connexion answered
    400 "Missing query parameter 'secret'". It is optional now (a bearer-only
    request must validate), so the gate answers, and the answer is 401."""
    resp = _get(client)
    assert resp.status_code == 401, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["errors"][0]["details"] == "Secret required: no credential provided"
    assert logs.messages("consoleLogger") == [
        "secret_required(): Secret required: no credential provided"
    ]
    assert _authn(logs) == []


def test_parameter_validation_still_precedes_the_gate(client, rows):
    """What did not change: ``since_date`` is still required and Connexion
    still validates before the decorator runs, so a request missing it is a
    400 whatever credential it carries -- including none, and a bad one."""
    for headers, secret in (
        (None, None),
        (None, _SSH_KEY_SECRET),
        (None, "wrong"),
        (_bearer(_BASTION), None),
        (_bearer(_token(_BASTION_ID, "w")), None),
    ):
        resp = _get(client, headers=headers, secret=secret, since=None)
        assert resp.status_code == 400, resp.get_data(as_text=True)
        assert "since_date" in resp.get_json()["errors"][0]["details"]
    assert client.stamped == []
