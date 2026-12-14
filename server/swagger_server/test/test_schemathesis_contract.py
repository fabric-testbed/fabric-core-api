"""Schemathesis contract harness (agent G3, Deployment step 3).

schemathesis 4.x is pytest-based. This harness has two halves:

1. Schema validation (NO server needed): load swagger.yaml from disk and assert
   schemathesis parses it into a well-formed OpenAPI schema exposing all 70
   operations. This exercises the new ``security`` / ``securitySchemes`` /
   ``x-fabric-authz`` blocks for parse-ability without any running app.

2. Live property-based contract checks (server needed): when ``SCHEMATHESIS_BASE_URL``
   is set, run schemathesis' generated cases against the running app. Without it,
   the live portion is skipped with a clear message.

Run the schema-only portion (always available):
    uv run python -m pytest \\
        server/swagger_server/test/test_schemathesis_contract.py -q

Run against a live server:
    # bring the app up (DB via docker compose, app on :6000) behind nginx :8443
    SCHEMATHESIS_BASE_URL=https://127.0.0.1:8443 PYTHONPATH=./server \\
        uv run python -m pytest \\
        server/swagger_server/test/test_schemathesis_contract.py -q

    # or drive schemathesis' own CLI:
    SCHEMATHESIS_BASE_URL=https://127.0.0.1:8443 \\
        uv run schemathesis run server/swagger_server/swagger/swagger.yaml \\
        --url $SCHEMATHESIS_BASE_URL

NOTE: this directory's package __init__ imports flask_testing, which is
incompatible with some installed Flask versions. This module avoids importing
that package and loads only the on-disk schema, so the schema-validation half
works regardless.
"""

from __future__ import absolute_import

import os

try:
    import pytest
except Exception:  # pragma: no cover
    pytest = None

import schemathesis

# Resolve swagger.yaml path without importing the (flask_testing-tainted) package.
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_SWAGGER_SERVER_DIR = os.path.dirname(_THIS_DIR)
SWAGGER_YAML_PATH = os.path.join(_SWAGGER_SERVER_DIR, "swagger", "swagger.yaml")

EXPECTED_OPERATION_COUNT = 99

BASE_URL_ENV = "SCHEMATHESIS_BASE_URL"

# Optional comma-separated operationId include-list for the live half. The
# step-14 FastAPI pilot serves only its ported operations, so pointing
# SCHEMATHESIS_BASE_URL at it without this filter yields spurious 404s for
# the other operations.
INCLUDE_OPS_ENV = "SCHEMATHESIS_INCLUDE_OPS"


def _load_schema():
    """Load the OpenAPI schema from disk (no server required)."""
    return schemathesis.openapi.from_path(SWAGGER_YAML_PATH)


# ---------------------------------------------------------------------------
# Half 1: schema is well-formed and complete (no server)
# ---------------------------------------------------------------------------


def test_schema_is_parseable():
    """schemathesis must parse the spec (incl. security blocks) without error."""
    schema = _load_schema()
    assert schema is not None


def test_schema_exposes_all_operations():
    """The parsed schema must surface all 70 operations."""
    schema = _load_schema()
    count = sum(1 for _ in schema.get_all_operations())
    assert count == EXPECTED_OPERATION_COUNT, (
        "schemathesis found %d operations, expected %d"
        % (count, EXPECTED_OPERATION_COUNT)
    )


# ---------------------------------------------------------------------------
# Half 2: live property-based contract checks (server required)
# ---------------------------------------------------------------------------

_BASE_URL = os.environ.get(BASE_URL_ENV)

if _BASE_URL and pytest is not None:
    # Bind the live base URL onto the schema and let schemathesis parametrize a
    # property-based test per operation. Each generated request is checked
    # against the response contract derived from the spec.
    _live_schema = schemathesis.openapi.from_path(SWAGGER_YAML_PATH)
    try:  # schemathesis 4.x config API
        _live_schema.config.update(base_url=_BASE_URL)
    except Exception:  # pragma: no cover - tolerate API drift
        pass
    _include_ops = [
        part.strip()
        for part in os.environ.get(INCLUDE_OPS_ENV, "").split(",")
        if part.strip()
    ]
    if _include_ops:
        _live_schema = _live_schema.include(operation_id=_include_ops)

    @_live_schema.parametrize()
    def test_live_contract(case):
        """Property-based contract check against the running app."""
        case.call_and_validate()

else:

    def test_live_contract():
        """Placeholder that skips when no live base URL is configured."""
        reason = (
            "live schemathesis contract checks require %s to be set to a "
            "running server (e.g. https://127.0.0.1:8443); skipping" % BASE_URL_ENV
        )
        if pytest is not None:
            pytest.skip(reason)
        else:
            try:
                from unittest import SkipTest
            except Exception:  # pragma: no cover
                raise RuntimeError("SKIP: " + reason)
            raise SkipTest(reason)


if __name__ == "__main__":
    # Quick manual schema check without pytest.
    schema = _load_schema()
    n = sum(1 for _ in schema.get_all_operations())
    print("schemathesis parsed swagger.yaml: %d operations" % n)
    if _BASE_URL:
        print("live base url configured: %s" % _BASE_URL)
    else:
        print("no %s set; live contract checks would skip" % BASE_URL_ENV)
