"""X-Error must be a header value WSGI and Starlette can send.

Measured under uWSGI 2.0.29 / Werkzeug 2.2.3 (2026-11-09, fabric-dev-1): a
non-latin-1 X-Error made start_response raise "http header must be encodable
in latin1" and the client got the status line, Content-type and a
Content-Length with no body and no CORS headers. Starlette raises
UnicodeEncodeError on the same value (a 500). Both stacks now escape it with
one rule; these pin the rule and that the two copies agree.
"""

import pytest

pytest.importorskip("fastapi")

from fabric_api.responses import latin1_header_value as port_rule  # noqa: E402
from swagger_server.response_code.cors_response import latin1_header_value as legacy_rule  # noqa: E402

CORPUS = [
    "People UUID not found: abc",
    "plain ascii",
    "latin-1 stays: café ÿ",
    "check mark: ✓",
    "replacement: a�b",
    "astral: \U0001f600",
    "mixed é✓ÿ",
    "newline a\nb",
    "carriage a\rb",
    "nul a\x00b del a\x7fb",
    "tab stays a\tb",
    "",
]


@pytest.mark.parametrize("value", CORPUS)
def test_both_stacks_apply_the_same_rule(value):
    assert port_rule(value) == legacy_rule(value)


@pytest.mark.parametrize("value", CORPUS)
def test_result_is_always_latin1_encodable(value):
    port_rule(value).encode("latin-1")


@pytest.mark.parametrize(
    "value",
    [v for v in CORPUS if all(c == "\t" or 0x20 <= ord(c) < 256 and ord(c) != 0x7F for c in v)],
)
def test_latin1_text_is_unchanged(value):
    assert port_rule(value) == value


@pytest.mark.parametrize("value", CORPUS)
def test_result_has_no_header_breaking_control_characters(value):
    out = port_rule(value)
    assert not any((ord(c) < 0x20 and c != "\t") or ord(c) == 0x7F for c in out)


def test_control_characters_become_hex_escapes():
    assert port_rule("a\nb\rc") == "a\\x0ab\\x0dc"
    assert port_rule("a\x00b\x7f") == "a\\x00b\\x7f"
    assert port_rule("a\tb") == "a\tb"


def test_werkzeug_and_h11_accept_every_result():
    # the two validators that refused CR/LF in production
    h11 = pytest.importorskip("h11")
    from werkzeug.datastructures import Headers

    for value in CORPUS:
        out = legacy_rule(value)
        Headers()["X-Error"] = out
        h11.Response(status_code=404, headers=[("X-Error", out.encode("latin-1"))])


def test_non_latin1_becomes_backslash_escapes():
    assert port_rule("x✓y") == "x\\u2713y"
    assert port_rule("a�b") == "a\\ufffdb"
    assert port_rule("\U0001f600") == "\\U0001f600"


def test_legacy_cors_response_sends_an_encodable_header(monkeypatch):
    import flask

    monkeypatch.setenv("NGINX_ACCESS_CONTROL_ALLOW_ORIGIN", "https://portal.example")

    from swagger_server.response_code.cors_response import cors_response

    app = flask.Flask("t")
    with app.test_request_context("/people/x"):
        r = cors_response(flask.request, 404, body="{}", x_error="not found: ✓")
    r.headers["X-Error"].encode("latin-1")
    assert r.headers["X-Error"] == "not found: \\u2713"


def test_port_parity_response_sends_an_encodable_header(monkeypatch):
    from starlette.requests import Request

    monkeypatch.setenv("NGINX_ACCESS_CONTROL_ALLOW_ORIGIN", "https://portal.example")

    from fabric_api.responses import parity_response

    req = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b""})
    r = parity_response(req, 404, "{}", x_error="not found: ✓")
    assert r.headers["x-error"] == "not found: \\u2713"
