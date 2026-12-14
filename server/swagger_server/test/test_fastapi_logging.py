"""16c — the uvicorn loggers must survive the api_logger fileConfig.

Found in the 16c local routing rehearsal: `swagger_server.api_logger`
(imported by the 16a auth stack) calls ``logging.config.fileConfig`` with its
default ``disable_existing_loggers=True``. Inside a uvicorn worker that runs
AFTER uvicorn configured its own loggers, so the app import silenced
``uvicorn``/``uvicorn.error``/``uvicorn.access`` — no access lines, no
startup lines, and the step-16c which-stack attribution check (runbook step
6: uvicorn log vs uwsgi log) reads blind on exactly the routed requests.

``create_app()`` re-enables them (fileConfig only sets the ``disabled`` flag;
the handler config survives), which runs after the imports in every worker.
This pin simulates the worker's ordering so the fix cannot regress silently —
the failure mode is an UNLOGGED production upstream, which is the quiet kind.

Gates: pytest.importorskip("fastapi") — the pilot dependency group is opt-in.
"""

import logging

import pytest

pytest.importorskip("fastapi")

from fabric_api.main import create_app  # noqa: E402


def test_create_app_reenables_uvicorn_loggers():
    # the worker's order of events: uvicorn loggers exist and are configured,
    # then the app import runs fileConfig (already happened at this module's
    # import, via fabric_api.main -> deps.auth -> api_logger), then the
    # factory is called. Disable by hand to simulate the fileConfig effect
    # regardless of import ordering across the test session.
    names = ("uvicorn", "uvicorn.error", "uvicorn.access")
    for name in names:
        logging.getLogger(name).disabled = True

    create_app()

    still_disabled = [n for n in names if logging.getLogger(n).disabled]
    assert not still_disabled, (
        "create_app() must re-enable the uvicorn loggers that "
        "api_logger's fileConfig disabled — an unlogged upstream breaks the "
        "16c attribution check and ships a silent production service: %s"
        % still_disabled
    )
