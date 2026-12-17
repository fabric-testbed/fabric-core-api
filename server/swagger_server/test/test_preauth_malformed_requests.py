"""A malformed request is answered before or by the auth gate -- never a 500.

Three defects found while building the W1d bastion bearer (18-1), all of them
reachable WITHOUT a valid credential:

1. ``Content-Type: application/json`` on ``GET /bastionkeys`` was a 500: a
   leftover swagger-codegen line in the controller called ``str.from_dict``
   on the (absent) JSON body, before ``@secret_required`` ran.
2. A non-ASCII ``?secret=`` was a 500, and so was a non-ASCII env-style
   bearer on any token operation, on both stacks: ``hmac.compare_digest``
   raises ``TypeError`` for a ``str`` holding a non-ASCII character.
3. Connexion's request loggers write the full request URL -- ``?secret=``
   included -- and were silent only by an accident of import order.

The requests go through the real Connexion app (spec, parameter validation,
controller, decorator) and the real FastAPI app, DB-free.

Every credential below is synthetic.
"""

import ast
import glob
import hmac
import importlib.util
import logging
import os
import subprocess
import sys
import traceback
import warnings
from types import SimpleNamespace

import pytest
import yaml

from swagger_server.response_code import (
    decorators,
    sshkeys_controller,
    static_tokens,
)
from swagger_server.response_code.cors_response import cors_400, problem_detail

_HERE = os.path.dirname(os.path.abspath(__file__))
_SERVER = os.path.abspath(os.path.join(_HERE, "..", ".."))
_SWAGGER = os.path.join(_HERE, "..", "swagger", "swagger.yaml")
_CONTROLLERS = os.path.join(_HERE, "..", "controllers")

_SSH_KEY_SECRET = "synthetic-bastion-shared-secret-18-1e"
_ENV_TOKEN = "synthetic-services-env-token-18-1e"
_SINCE = "2026-01-01 00:00:00+00:00"
_PATH = "/bastionkeys"


def _spec():
    with open(_SWAGGER) as fh:
        return yaml.safe_load(fh)


@pytest.fixture(scope="module")
def connexion_app():
    """The Connexion app as ``swagger_server.__main__`` builds it, minus the
    database (``__main__`` builds the app and binds the DB at import): the
    security blocks stripped, ``pythonic_params`` on, a 400 through cors_400.
    """
    import connexion
    from connexion.exceptions import BadRequestProblem

    from swagger_server import encoder

    specification = _spec()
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
def client(connexion_app, monkeypatch):
    monkeypatch.setenv("SSH_KEY_SECRET", _SSH_KEY_SECRET)
    monkeypatch.setenv("SERVICES_AUTHORIZATION_TOKEN", _ENV_TOKEN)
    monkeypatch.setenv("CORE_API_JSON_RESPONSE_INDENT", "0")
    for var in ("ANSIBLE_AUTHORIZATION_TOKEN", "READONLY_AUTHORIZATION_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(
        sshkeys_controller, "bastionkeys_by_since_date", lambda since_date: []
    )

    def _no_signing_key():
        raise RuntimeError("no signing key in a DB-free test")

    monkeypatch.setattr(decorators, "get_cached_public_signing_key", _no_signing_key)
    return connexion_app.test_client()


def _get(client, secret, headers=None, since=_SINCE, data=None):
    params = {"secret": secret}
    if since is not None:
        params["since_date"] = since
    return client.get(_PATH, query_string=params, headers=headers or {}, data=data)


def _served(resp):
    return resp.status_code == 200 and resp.get_json()["type"] == "bastionkeys"


# ---------------------------------------------------------------------------
# 1. Content-Type: application/json on a GET is not a 500
# ---------------------------------------------------------------------------

_JSON_REQUESTS = [
    ("application/json", None),
    ("application/json; charset=utf-8", None),
    ("application/vnd.api+json", None),
    ("application/json", b"{}"),
    ("application/json", b'"a string"'),
    ("application/json", b"not json"),
]


@pytest.mark.parametrize(
    "content_type, body",
    _JSON_REQUESTS,
    ids=["json", "json-charset", "plus-json", "object", "string", "invalid"],
)
def test_json_content_type_on_bastionkeys_get_is_decided_by_the_gate(
    client, content_type, body
):
    """The controller ran ``str.from_dict(request.get_json())`` whenever the
    request claimed a JSON body, which raised before authentication. A GET
    has no body to read: the gate decides, whatever the Content-Type says."""
    headers = {"Content-Type": content_type}
    wrong = _get(client, "synthetic-wrong-secret", headers=headers, data=body)
    assert wrong.status_code == 401, wrong.get_data(as_text=True)
    right = _get(client, _SSH_KEY_SECRET, headers=headers, data=body)
    assert _served(right), right.get_data(as_text=True)


def _controller_functions():
    for path in sorted(glob.glob(os.path.join(_CONTROLLERS, "*.py"))):
        with open(path) as fh:
            tree = ast.parse(fh.read())
        for node in tree.body:
            if isinstance(node, ast.FunctionDef):
                yield os.path.basename(path), node


def test_no_controller_reads_a_json_body_the_operation_does_not_declare():
    """The leftover was one line of generated code. Pin the whole class: a
    controller may touch ``connexion.request`` JSON only for an operation
    whose spec declares a requestBody, and never deserialises through a
    builtin type (``str.from_dict`` does not exist)."""
    has_body = {}
    for path_item in _spec()["paths"].values():
        for operation in path_item.values():
            if isinstance(operation, dict) and "operationId" in operation:
                has_body[operation["operationId"]] = "requestBody" in operation
    offenders = []
    checked = 0
    for filename, function in _controller_functions():
        if function.name not in has_body:
            continue
        checked += 1
        for node in ast.walk(function):
            if not isinstance(node, ast.Attribute):
                continue
            if node.attr in ("is_json", "get_json") and not has_body[function.name]:
                offenders.append((filename, function.name, node.attr))
            if (
                node.attr == "from_dict"
                and isinstance(node.value, ast.Name)
                and node.value.id
                in ("str", "int", "float", "bool", "list", "dict", "bytes")
            ):
                offenders.append(
                    (filename, function.name, node.value.id + ".from_dict")
                )
    assert checked == len(has_body), "every operation should have a controller"
    assert offenders == [], offenders


# ---------------------------------------------------------------------------
# 2. A non-ASCII credential is a 401, compared in constant time
# ---------------------------------------------------------------------------

_NON_ASCII = [
    "synthétique",
    "秘密",
    _SSH_KEY_SECRET + "é",
    "é" + _SSH_KEY_SECRET,
    "�",
    "\U0001f511",
]
_NON_ASCII_IDS = ["latin", "cjk", "suffix", "prefix", "replacement", "astral"]


@pytest.mark.parametrize("secret", _NON_ASCII, ids=_NON_ASCII_IDS)
def test_non_ascii_query_secret_is_401(client, secret):
    resp = _get(client, secret)
    assert resp.status_code == 401, resp.get_data(as_text=True)


def test_undecodable_query_secret_is_401(client):
    """Raw bytes that are not UTF-8: werkzeug decodes them to U+FFFD."""
    resp = client.get(
        "{0}?since_date=2026-01-01%2000:00:00%2B00:00&secret=%ff%fe".format(_PATH)
    )
    assert resp.status_code == 401, resp.get_data(as_text=True)


def test_the_correct_secret_is_still_served(client):
    assert _served(_get(client, _SSH_KEY_SECRET))


def _helpers():
    """(name, constant-time helper, its module) for each stack."""
    found = [("connexion", static_tokens._constant_time_equals, static_tokens)]
    if importlib.util.find_spec("fastapi") is None:
        return found  # default env, no `pilot` group: the Connexion half only
    service_tokens = importlib.import_module("fabric_api.security.service_tokens")
    return found + [("fastapi", service_tokens.constant_time_equals, service_tokens)]


def test_both_stacks_have_a_constant_time_helper():
    """Without the ``pilot`` group the FastAPI half below would not run."""
    pytest.importorskip("fastapi")
    assert [name for name, _f, _m in _helpers()] == ["connexion", "fastapi"]


_COMPARISONS = [
    ("s3cret", "s3cret", True),
    ("s3cret", "other", False),
    ("sécret", "sécret", True),
    ("sécret", "secret", False),
    ("secret", "sécret", False),
    ("秘密", "秘密", True),
    ("秘密", "秘", False),
    ("\udcff", "\udcff", True),
    ("\udcff", "x", False),
    ("é", "Ã©", False),
    (None, "sécret", False),
    ("sécret", None, False),
    ("", "", False),
    (b"s3cret", "s3cret", False),
    ("s3cret", b"s3cret", False),
    (12345, "12345", False),
]


@pytest.mark.parametrize("presented, expected, equal", _COMPARISONS)
def test_constant_time_helper_never_raises_on_either_stack(presented, expected, equal):
    """Same answer from both stacks, and an answer rather than a TypeError.
    A lone surrogate is what ``os.getenv`` yields for an undecodable byte."""
    for name, helper, _module in _helpers():
        assert helper(presented, expected) is equal, name


@pytest.mark.parametrize(
    "presented, expected",
    [("s3cret", "s3cret"), ("s3cret", "other"), ("sécret", "s3cret")],
    ids=["equal", "different", "non-ascii"],
)
def test_the_comparison_is_still_hmac_compare_digest(monkeypatch, presented, expected):
    """Staying constant-time means the decision is hmac.compare_digest's, on
    the full values: no ``==``, and no early return on a non-ASCII input."""
    for name, helper, module in _helpers():
        calls = []

        def _spy(a, b, _calls=calls):
            _calls.append((a, b))
            return hmac.compare_digest(a, b)

        with monkeypatch.context() as patch:
            patch.setattr(module, "hmac", SimpleNamespace(compare_digest=_spy))
            result = helper(presented, expected)
        assert calls == [(presented.encode("utf-8"), expected.encode("utf-8"))], name
        assert result is (presented == expected), name


# What a client's UTF-8 bytes look like once WSGI has decoded the header as
# latin-1, plus characters that are latin-1 on the wire.
_NON_ASCII_BEARERS = [
    "Bearer synthétique",
    "Bearer synthÃ©tique",
    "Bearer {0}é".format(_ENV_TOKEN),
    "Bearer é{0}".format(_ENV_TOKEN),
    "Béarer {0}".format(_ENV_TOKEN),
    "é",
]
_NON_ASCII_BEARER_IDS = [
    "latin",
    "utf8-as-latin1",
    "suffix",
    "prefix",
    "scheme",
    "bare",
]

_CONNEXION_TOKEN_PATHS = ["/whoami", "/quotas", "/people", "/core-api-metrics/people"]


@pytest.mark.parametrize("path", _CONNEXION_TOKEN_PATHS)
@pytest.mark.parametrize("authorization", _NON_ASCII_BEARERS, ids=_NON_ASCII_BEARER_IDS)
def test_non_ascii_bearer_is_401_on_connexion_token_operations(
    client, path, authorization
):
    """With an env token configured every bearer is compared to it, on the
    decorator path and on the in-body claims path alike."""
    control = client.get(path, headers={"Authorization": "Bearer synthetic-wrong"})
    assert control.status_code == 401, control.get_data(as_text=True)
    resp = client.get(path, headers={"Authorization": authorization})
    assert resp.status_code == 401, resp.get_data(as_text=True)


_FASTAPI_TOKEN_PATHS = ["/quotas", "/core-api-metrics/people", "/storage"]


@pytest.fixture
def fastapi_client(monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from fabric_api.deps.db import get_session
    from fabric_api.main import create_app

    monkeypatch.setenv("SERVICES_AUTHORIZATION_TOKEN", _ENV_TOKEN)
    for var in ("ANSIBLE_AUTHORIZATION_TOKEN", "READONLY_AUTHORIZATION_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("NGINX_ACCESS_CONTROL_ALLOW_ORIGIN", "https://127.0.0.1:8443")
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "")
    monkeypatch.setenv("VOUCH_COOKIE_NAME", "SyntheticVouchCookie")
    monkeypatch.setenv("CORE_API_401_UNAUTHORIZED_TEXT", "synthetic 401 text")
    monkeypatch.setenv("CORE_API_JSON_RESPONSE_INDENT", "0")

    class _Result:
        def scalar_one_or_none(self):
            return None

    class _Session:
        async def execute(self, _statement):
            return _Result()

    async def _fake_session():
        yield _Session()

    app = create_app("postgresql+asyncpg://nobody:nothing@127.0.0.1:1/nowhere")
    app.dependency_overrides[get_session] = _fake_session
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


@pytest.mark.parametrize("path", _FASTAPI_TOKEN_PATHS)
@pytest.mark.parametrize("authorization", _NON_ASCII_BEARERS, ids=_NON_ASCII_BEARER_IDS)
def test_non_ascii_bearer_is_401_on_fastapi_token_operations(
    fastapi_client, path, authorization
):
    """The FastAPI twin answers the same way as Connexion."""
    control = fastapi_client.get(
        path, headers={"Authorization": "Bearer synthetic-wrong"}
    )
    assert control.status_code == 401, control.text
    resp = fastapi_client.get(
        path, headers={"Authorization": authorization.encode("latin-1")}
    )
    assert resp.status_code == 401, resp.text


# ---------------------------------------------------------------------------
# 2b. The bastion gate's decision IS the constant-time helper's
# ---------------------------------------------------------------------------
#
# The spy above proves the helper is constant-time. It says nothing about
# whether the gate still calls it: replacing the call in secret_required with
# ``secret != os.getenv('SSH_KEY_SECRET')`` left the whole suite green.


@pytest.mark.parametrize(
    "secret, verdict, status",
    [
        (_SSH_KEY_SECRET, False, 401),
        ("synthetic-wrong-secret", True, 200),
        (_SSH_KEY_SECRET, True, 200),
        ("synthetic-wrong-secret", False, 401),
    ],
    ids=["right-refused", "wrong-admitted", "right-admitted", "wrong-refused"],
)
def test_the_bastion_gate_decides_through_the_constant_time_helper(
    client, monkeypatch, secret, verdict, status
):
    """The helper is replaced by a stub that answers ``verdict`` whatever it
    is given. The response must follow the stub -- a correct secret refused,
    a wrong one admitted -- and the stub must have been handed the presented
    secret and the configured one, once. An inline ``==``/``!=`` at the call
    site never consults the stub, so it fails the first two rows."""
    calls = []

    def _stub(presented, expected):
        calls.append((presented, expected))
        return verdict

    monkeypatch.setattr(decorators, "_constant_time_equals", _stub)
    resp = _get(client, secret)
    assert resp.status_code == status, resp.get_data(as_text=True)
    assert calls == [(secret, _SSH_KEY_SECRET)]


_SERVED_PACKAGES = [
    os.path.join(_SERVER, "swagger_server"),
    os.path.join(_SERVER, "fabric_api"),
]
_CONSTANT_TIME_HELPERS = ("_constant_time_equals", "constant_time_equals")
_EQUALITY_OPS = (ast.Eq, ast.NotEq, ast.In, ast.NotIn)


def _served_sources():
    for package in _SERVED_PACKAGES:
        for root, _dirs, files in os.walk(package):
            if os.sep + "test" in root[len(package) :]:
                continue
            for filename in sorted(files):
                if filename.endswith(".py"):
                    yield os.path.join(root, filename)


def _parents(tree):
    parents = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    return parents


def _called_name(call):
    func = call.func
    return func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)


def _reads_of(tree, env_name):
    """Every ``os.getenv('<env_name>')`` / ``os.environ[...]`` / ``.get(...)``
    expression in a module, with the expression that consumes its value."""
    parents = _parents(tree)
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Constant) and node.value == env_name):
            continue
        read = parents.get(node)
        if not isinstance(read, (ast.Call, ast.Subscript)):
            continue  # a docstring or a message, not a read
        yield read, parents.get(read)


def test_every_read_of_the_bastion_secret_goes_into_the_constant_time_helper():
    """The static half of the pin above, over all served code: wherever
    SSH_KEY_SECRET is read, the value is passed straight to a constant-time
    helper and nowhere else -- not bound to a name, not compared."""
    reads = []
    offenders = []
    for path in _served_sources():
        with open(path) as fh, warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(fh.read())
        for read, consumer in _reads_of(tree, "SSH_KEY_SECRET"):
            where = "{0}:{1}".format(os.path.relpath(path, _SERVER), read.lineno)
            reads.append(where)
            if not (
                isinstance(consumer, ast.Call)
                and _called_name(consumer) in _CONSTANT_TIME_HELPERS
                and read in consumer.args
            ):
                offenders.append(where)
    assert reads, "no read of SSH_KEY_SECRET found; the pin checks nothing"
    assert offenders == [], offenders


_MANAGED_TOKEN_MODULES = [
    os.path.join(_SERVER, "swagger_server", "response_code", "static_tokens.py"),
    os.path.join(_SERVER, "fabric_api", "security", "service_tokens.py"),
]


def test_every_read_of_a_stored_token_hash_goes_into_the_constant_time_helper():
    """The managed half (W1d, 18-1): the bastion gate, like every managed
    path, decides on ``record.token_hash``. In both stacks' token modules
    each read of that attribute is a direct argument of the constant-time
    helper -- never bound to a name, never compared."""
    reads = []
    offenders = []
    for path in _MANAGED_TOKEN_MODULES:
        with open(path) as fh:
            tree = ast.parse(fh.read())
        parents = _parents(tree)
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Attribute)
                and node.attr == "token_hash"
                and isinstance(node.ctx, ast.Load)
            ):
                continue
            where = "{0}:{1}".format(os.path.relpath(path, _SERVER), node.lineno)
            reads.append(where)
            consumer = parents.get(node)
            if not (
                isinstance(consumer, ast.Call)
                and _called_name(consumer) in _CONSTANT_TIME_HELPERS
                and node in consumer.args
            ):
                offenders.append(where)
    assert len(reads) >= len(_MANAGED_TOKEN_MODULES), reads
    assert offenders == [], offenders


def test_secret_required_contains_no_equality_comparison():
    """``secret_required`` itself never uses ``==``, ``!=`` or ``in``: every
    credential decision in it is a call. (``is None`` is not a comparison of
    values and is allowed.)"""
    with open(decorators.__file__) as fh:
        tree = ast.parse(fh.read())
    gate = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "secret_required"
    ]
    assert len(gate) == 1
    offenders = [
        (node.lineno, type(op).__name__)
        for node in ast.walk(gate[0])
        if isinstance(node, ast.Compare)
        for op in node.ops
        if isinstance(op, _EQUALITY_OPS)
    ]
    assert offenders == [], offenders
    helper_calls = [
        node
        for node in ast.walk(gate[0])
        if isinstance(node, ast.Call) and _called_name(node) in _CONSTANT_TIME_HELPERS
    ]
    assert helper_calls, "secret_required no longer calls the constant-time helper"


# ---------------------------------------------------------------------------
# 2c. A configured secret or token must be ASCII
# ---------------------------------------------------------------------------
#
# The UTF-8 comparison made a non-ASCII configured value usable on the query
# string, where werkzeug decodes the percent-encoded bytes as UTF-8. It did
# NOT make one usable as a bearer: both stacks decode request headers as
# latin-1 (WSGI by PEP 3333, Starlette by choice), while os.getenv decodes the
# environment as UTF-8. A client that sends the configured value as UTF-8
# presents a different string, and is refused. That fails closed and is left
# alone; env.template says the values must be ASCII. These tests put the
# limit on record.

_NON_ASCII_CONFIGURED = "synthétique-configured-value-18-1e"


def _utf8_bearer_as_wsgi_sees_it(token):
    """The header value a WSGI server hands the app for UTF-8 bytes."""
    return "Bearer {0}".format(token).encode("utf-8").decode("latin-1")


def test_non_ascii_configured_query_secret_is_served(client, monkeypatch):
    """The half of the claim that holds: on ``?secret=`` a non-ASCII
    configured secret compares like any other (it was a 500 for every
    request, the correct one included)."""
    monkeypatch.setenv("SSH_KEY_SECRET", _NON_ASCII_CONFIGURED)
    assert _served(_get(client, _NON_ASCII_CONFIGURED))
    assert _get(client, _NON_ASCII_CONFIGURED + "x").status_code == 401


@pytest.mark.parametrize("path", _CONNEXION_TOKEN_PATHS)
def test_non_ascii_env_token_sent_as_utf8_bearer_is_401_on_connexion(
    client, monkeypatch, path
):
    """The half that does not: the exact configured token, sent as UTF-8,
    is a 401 -- not a 500, and not accepted."""
    monkeypatch.setenv("SERVICES_AUTHORIZATION_TOKEN", _NON_ASCII_CONFIGURED)
    authorization = _utf8_bearer_as_wsgi_sees_it(_NON_ASCII_CONFIGURED)
    assert authorization != "Bearer {0}".format(_NON_ASCII_CONFIGURED)
    assert static_tokens.static_token_class(authorization) is None
    resp = client.get(path, headers={"Authorization": authorization})
    assert resp.status_code == 401, resp.get_data(as_text=True)


@pytest.mark.parametrize("path", _FASTAPI_TOKEN_PATHS)
def test_non_ascii_env_token_sent_as_utf8_bearer_is_401_on_fastapi(
    fastapi_client, monkeypatch, path
):
    """The FastAPI twin: the raw UTF-8 header bytes go through the real ASGI
    stack, which decodes them as latin-1."""
    monkeypatch.setenv("SERVICES_AUTHORIZATION_TOKEN", _NON_ASCII_CONFIGURED)
    resp = fastapi_client.get(
        path,
        headers={
            "Authorization": "Bearer {0}".format(_NON_ASCII_CONFIGURED).encode("utf-8")
        },
    )
    assert resp.status_code == 401, resp.text


# ---------------------------------------------------------------------------
# 3. No logger writes the request URL's secret
# ---------------------------------------------------------------------------

_LOG_SENTINEL = "synthetic-url-secret-must-not-be-logged-18-1e"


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
    """Every record that ANY logger hands to its handlers while the test
    runs. Tapped on ``logging.Logger.callHandlers`` itself, so it covers the
    root logger, every named logger whatever its ``propagate`` flag or
    handlers, and loggers created after the tap -- and nothing a logger's
    level, ``disabled`` flag or filters would have dropped."""
    records = []
    original = logging.Logger.callHandlers

    def _tap(self, record):
        records.append(record)
        return original(self, record)

    monkeypatch.setattr(logging.Logger, "callHandlers", _tap)
    return records


def _leaks(records, sentinel):
    return [
        (record.name, record.levelname)
        for record in records
        if sentinel in _record_text(record)
    ]


def test_the_log_tap_sees_every_logger_and_the_exception_text(every_log_record):
    """The tap is only worth what it can see. A logger that does not
    propagate and has no handler of ours, a secret that is only in a format
    argument, and a secret that is only in the traceback of ``exc_info`` are
    each caught; a logger that is disabled or below its level emits nothing."""
    quiet = logging.getLogger("synthetic.tap.probe.18-1e")
    quiet.propagate = False
    quiet.setLevel(logging.INFO)
    quiet.addHandler(logging.NullHandler())
    quiet.info("argument only: %s", _LOG_SENTINEL + "-args")
    try:
        raise ValueError(_LOG_SENTINEL + "-traceback")
    except ValueError:
        quiet.exception("the message itself is clean")
    quiet.debug("below the level: %s", _LOG_SENTINEL + "-debug")
    quiet.disabled = True
    quiet.error("disabled: %s", _LOG_SENTINEL + "-disabled")
    quiet.disabled = False
    assert _leaks(every_log_record, _LOG_SENTINEL + "-args") == [(quiet.name, "INFO")]
    assert _leaks(every_log_record, _LOG_SENTINEL + "-traceback") == [
        (quiet.name, "ERROR")
    ]
    assert _leaks(every_log_record, _LOG_SENTINEL + "-debug") == []
    assert _leaks(every_log_record, _LOG_SENTINEL + "-disabled") == []


def test_no_logger_writes_the_query_secret(client, monkeypatch, every_log_record):
    """Connexion's validation and produces decorators log ``request.url`` at
    DEBUG (and at ERROR on a schema failure), and logging.ini sends the root
    logger to the console at DEBUG. In the served app those loggers happen to
    be disabled, because ``__main__`` imports connexion before ``api_logger``
    runs fileConfig. In this process the order is the other way round -- the
    reordered import this test guards -- so they are live, and only an
    explicit level keeps the secret out of the console log.

    Accept, reject, validation failure and a JSON content type are all driven
    with the secret in the URL. No record that any logger in the process
    hands to its handlers may carry it -- in the message, its arguments, or
    the traceback text of ``exc_info`` (see ``every_log_record``).

    What this does not see: output that bypasses ``logging`` (a ``print``, a
    C extension), and the access log of the server in front of the app."""
    monkeypatch.setenv("SSH_KEY_SECRET", _LOG_SENTINEL)
    statuses = [
        _get(client, _LOG_SENTINEL).status_code,
        _get(client, _LOG_SENTINEL + "x").status_code,
        _get(client, _LOG_SENTINEL, since=None).status_code,
        _get(client, _LOG_SENTINEL, since="not a date").status_code,
        _get(
            client, _LOG_SENTINEL, headers={"Content-Type": "application/json"}
        ).status_code,
        client.get(
            "/quotas?secret={0}".format(_LOG_SENTINEL),
            headers={"Authorization": "Bearer synthetic-wrong"},
        ).status_code,
    ]
    assert statuses == [200, 401, 400, 400, 200, 401]
    assert every_log_record, "the tap saw nothing; it is broken"
    assert _leaks(every_log_record, _LOG_SENTINEL) == []


_LOGGER_PROBE = """
import logging
{first}
{second}
import connexion.decorators.validation, connexion.decorators.produces
loud = []
for name, logger in sorted(logging.root.manager.loggerDict.items()):
    if name != "connexion" and not name.startswith("connexion."):
        continue
    if not isinstance(logger, logging.Logger):
        continue  # a PlaceHolder: a package name nothing logs through
    if not logger.disabled and logger.isEnabledFor(logging.ERROR):
        loud.append(name)
assert "connexion.decorators.validation" in logging.root.manager.loggerDict
print("LOUD=" + ",".join(loud))
"""


@pytest.mark.parametrize(
    "first, second",
    [
        ("import connexion", "import swagger_server.api_logger"),
        ("import swagger_server.api_logger", "import connexion"),
    ],
    ids=["connexion-first (served app)", "api_logger-first (reordered)"],
)
def test_connexion_loggers_are_silent_in_either_import_order(first, second):
    """A fresh interpreter per order, because logger state is process-global.
    No connexion logger may be able to emit at ERROR or below once the
    application's logging configuration has been applied."""
    env = dict(os.environ, PYTHONPATH=_SERVER)
    result = subprocess.run(
        [sys.executable, "-c", _LOGGER_PROBE.format(first=first, second=second)],
        capture_output=True,
        cwd=os.path.join(_SERVER, ".."),
        env=env,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "LOUD=\n" in result.stdout, result.stdout
