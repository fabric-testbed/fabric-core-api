"""The four people option lists answer a valid cookie without the database.

Legacy ``@login_required`` verifies the vouch cookie and stops: no person
lookup. The port's lists used to call ``cookie_identity``, which resolved the
person (a pool checkout and two queries) and then discarded it. On alpha-6's
domain-3 flip (2026-10-14) that doubled the median on all four arms and
tripped D8 (c) at 15 minutes; the flip was reverted
(docs/step17-17d-evidence.md §11.1).

These tests boot the real pilot app with a session factory that records every
use and refuses it, so any database access on a list fails here rather than
on a tier. ``/people/services-auth`` is the control: it resolves a person on
both stacks, so it must reach the factory -- which proves the trap is wired.

DB-free: no lifespan runs, no engine is built.
"""

import pytest

fastapi = pytest.importorskip("fastapi")

from starlette.testclient import TestClient  # noqa: E402

from swagger_server.test import _pilot_fixture as fixture  # noqa: E402

COOKIE_NAME = "fabric-service-test"

OPTION_LISTS = (
    "/people/preferences",
    "/people/profile/otheridentity-types",
    "/people/profile/personalpage-types",
    "/people/profile/preferences",
)


class _DatabaseTouched(Exception):
    pass


@pytest.fixture
def app_and_calls(monkeypatch):
    monkeypatch.setenv("VOUCH_JWT_SECRET", "option-lists-no-db-secret")
    monkeypatch.setenv("VOUCH_COOKIE_NAME", COOKIE_NAME)
    # every tier sets it; unset, the CORS header is None and every response 500s
    monkeypatch.setenv("NGINX_ACCESS_CONTROL_ALLOW_ORIGIN", "https://127.0.0.1:8443")
    from fabric_api.main import create_app

    app = create_app()
    calls = []

    def _refusing_factory(*args, **kwargs):
        calls.append(1)
        raise _DatabaseTouched("the database was touched")

    app.state.session_factory = _refusing_factory
    return app, calls


def _client(app):
    # not entered as a context manager: the lifespan (and its engine) never runs
    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize("path", OPTION_LISTS)
def test_option_list_with_a_valid_cookie_never_touches_the_database(
    app_and_calls, path
):
    app, calls = app_and_calls
    client = _client(app)
    client.cookies.set(COOKIE_NAME, fixture.mint_vouch_cookie("sub-unknown-to-any-db"))
    resp = client.get(path)
    assert resp.status_code == 200, resp.text
    assert calls == [], "{0} opened a database session".format(path)


@pytest.mark.parametrize("path", OPTION_LISTS)
def test_option_list_without_a_cookie_is_still_the_login_required_401(
    app_and_calls, path
):
    app, calls = app_and_calls
    resp = _client(app).get(path)
    assert resp.status_code == 401
    assert "Login required" in resp.text
    assert calls == []


def test_control_services_auth_does_reach_the_database(app_and_calls):
    """Without this, a factory that is never consulted would pass the above."""
    app, calls = app_and_calls
    client = _client(app)
    client.cookies.set(COOKIE_NAME, fixture.mint_vouch_cookie("sub-control"))
    client.get("/people/services-auth", params={"sub": "sub-control"})
    assert calls, "services-auth resolved no person: the trap is not wired"
