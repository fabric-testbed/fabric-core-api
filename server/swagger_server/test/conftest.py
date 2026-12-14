"""Pytest configuration for the Core API test suite.

Some behavior tests import application modules (e.g.
``response_code.decorators``) which, at import time, construct a ``ComanageApi``
client from ``COMANAGE_API_*`` environment variables. In a bare test
environment (no ``.env`` sourced) ``COMANAGE_API_CO_ID`` is unset and
``ComanageApi``'s ``int(co_api_org_id)`` raises during collection.

Seed harmless dummy values here — only when absent, via ``setdefault`` so a
real sourced ``.env`` is never clobbered — so app modules import cleanly.
Tests that need real COmanage / DB access remain independently guarded/skipped.
"""

import os

# Just enough for ComanageApi() to construct at import; value is never used by
# the pure token/CORS unit tests.
os.environ.setdefault("COMANAGE_API_CO_ID", "1")
