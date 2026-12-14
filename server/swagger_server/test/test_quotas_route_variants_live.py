"""17f-5a: what the domain-5 arms send to FastAPI that the 17f-3 matrix does not.

The routing check (``scripts/step17/rehearsal/route-check-domain5.sh``)
proves on real nginx which raw requests take a quotas arm. Two kinds reach
FastAPI that the port's A/B (``test_fastapi_quotas_port_live.py``) never
sends, so their parity was unmeasured -- the 17e-5a lesson for storage:

* **case variants of the literals.** nginx matches literal map keys
  case-insensitively, so ``GET /QUOTAS``, ``GET /Quotas``, ``POST /QUOTAS``
  and ``POST /Quotas`` take the ``"GET:/quotas"`` / ``"POST:/quotas"`` arms.
  (An upper-case uuid under ``/quotas/`` is already in the port's matrix as
  ``uuid_upper``; the regexes only match ``/quotas/`` as written.)
* **raw shapes past the veto.** nginx routes on the decoded ``$uri`` and
  forwards the raw ``$request_uri``, so ``;``, ``%3F``, ``%23``, ``%5C``,
  an encoded letter and an encoded space in the uuid segment take the GET,
  PUT and DELETE regexes, ``/%71uotas`` takes the POST literal, and a ``//``
  in the QUERY keeps the list arm (the veto never reads the query).

Every cell runs on both in-process stacks through the 17f-3 harness (its
identities, its state oracle with the write journal, its auth-console rule)
and must agree on status, headers, raw bytes, state and journal. In-process
only, as 17e's were: Werkzeug's and Starlette's test clients, never uWSGI vs
uvicorn. A uuid that decodes to non-latin-1 text is the 17e-5a section 9
case, already measured for every arm shape there; it is not repeated here.

Indent is per process (see the port module): run once at 0 and once at 2.

    DSN="$(cat .pgdsn)p17f5_arms"
    for i in 0 2; do
      CORE_API_JSON_RESPONSE_INDENT=$i FASTAPI_PILOT_TEST_DSN="$DSN" \\
        uv run --group dev --group pilot pytest -q \\
        server/swagger_server/test/test_quotas_route_variants_live.py -rs
    done

It DROPS AND RECREATES every table at that DSN (the port module's ``ab``
fixture). Skips cleanly without FASTAPI_PILOT_TEST_DSN.
"""

import json
import os

import pytest

pytestmark = pytest.mark.skipif(
    not os.getenv("FASTAPI_PILOT_TEST_DSN"),
    reason="live quotas route-variant A/B requires FASTAPI_PILOT_TEST_DSN (a reachable Postgres)",
)

pytest.importorskip("fastapi")

# the 17f-3 harness: its module fixture (seeded world, journal, both stacks)
# and its per-test restore, re-registered here; no test of that module is
# imported, so none is collected twice
from swagger_server.test.test_fastapi_quotas_port_live import (  # noqa: E402,F401
    L,
    Q_PUT,
    Q_S1_CORE,
    R,
    U,
    _compare,
    _diff_report,
    _restored,
    _run_ab,
    ab,
)
from swagger_server.test import _quotas_oracle as oracle  # noqa: E402

# admitted for reads and writes, a denied project member, anonymous, a
# read-only token: the four answers a quotas call can give before its body
CALLERS = ("anon", "facop", "static_services", "s1_member", "managed_readonly")

PUT_BODY = {"quota_used": 6.5}
POST_BODY = {
    "project_uuid": "ignored-by-routing",
    "quota_limit": 1.0,
    "quota_used": 0.0,
    "resource_type": "core",
    "resource_unit": "hours",
}

# (name, method, raw path, kwargs). Every path takes a domain-5 arm on real
# nginx (route-check-domain5.sh TABLE rows) -- the case variants by the
# literals, the rest by the regexes past the veto.
SHAPES = (
    ("get_QUOTAS", "GET", "/QUOTAS", {}),
    ("get_Quotas", "GET", "/Quotas", {}),
    ("get_Quotas_query", "GET", "/Quotas?limit=2", {}),
    ("post_QUOTAS", "POST", "/QUOTAS", {"body": POST_BODY}),
    ("post_Quotas", "POST", "/Quotas", {"body": POST_BODY}),
    ("get_list_query_slashes", "GET", L + "?project_uuid=a//b", {}),
    ("post_encoded_q", "POST", "/%71uotas", {"body": POST_BODY}),
    ("get_semicolon", "GET", U + "a;b", {}),
    ("get_encoded_qmark", "GET", U + "a%3Fb", {}),
    ("get_encoded_hash", "GET", U + "a%23b", {}),
    ("get_encoded_backslash", "GET", U + "a%5Cb", {}),
    ("get_encoded_space", "GET", U + "ab%20cd", {}),
    (
        "get_encoded_letter_real_row",
        "GET",
        U + "%" + "%02x" % ord(Q_S1_CORE[0]) + Q_S1_CORE[1:],
        {},
    ),
    ("put_semicolon", "PUT", U + "a;b", {"body": PUT_BODY}),
    ("put_encoded_qmark", "PUT", U + "a%3Fb", {"body": PUT_BODY}),
    ("put_encoded_backslash", "PUT", U + "a%5Cb", {"body": PUT_BODY}),
    (
        "put_encoded_letter_real_row",
        "PUT",
        U + "%" + "%02x" % ord(Q_PUT[0]) + Q_PUT[1:],
        {"body": PUT_BODY},
    ),
    ("put_upper_real_row", "PUT", U + Q_PUT.upper(), {"body": PUT_BODY}),
    ("delete_semicolon", "DELETE", U + "a;b", {}),
    ("delete_encoded_hash", "DELETE", U + "a%23b", {}),
    ("delete_encoded_space", "DELETE", U + "ab%20cd", {}),
    ("delete_upper_real_row", "DELETE", U + Q_PUT.upper(), {}),
)


@pytest.mark.parametrize("who", CALLERS)
def test_quotas_route_variants_ab(ab, who):
    """Each shape x caller on both stacks: every oracle facet equal (status,
    masked body, headers, state diff, write journal, console lines), and
    the raw body bytes equal wherever nothing is generated (no state
    change). Asserted on legacy too, not just agreed: no case variant of a
    literal is a route on either stack, and no shape here changes a quota
    row."""
    failures, seen = [], {}
    for name, method, path, kwargs in SHAPES:
        legacy, port = _run_ab(ab, [R(who, method, path, **kwargs)])
        (l_obs, _lo), (p_obs, _po) = legacy[0], port[0]
        differences = _compare(l_obs, p_obs)
        if (
            not l_obs.state_diff
            and l_obs.body_bytes != p_obs.body_bytes
            and "body" not in oracle.facet_names(differences)
        ):
            differences.append("body: raw bytes differ (nothing was generated)")
        if differences:
            failures.append(
                _diff_report("%s/%s" % (who, name), 0, l_obs, p_obs, differences)
            )
        seen[name] = (l_obs.status, l_obs.body_bytes, l_obs.state_diff)
    assert not failures, "quotas route-variant A/B divergence (indent %d): %s" % (
        ab.indent,
        json.dumps(failures, indent=1, default=str),
    )
    assert len(seen) == len(SHAPES)
    admitted = who in ("facop", "static_services")
    for name, (status, body, state) in seen.items():
        changed = set(((state or {}).get("quotas") or {}).get("changed", {}))
        if name == "put_encoded_letter_real_row" and admitted:
            # both stacks percent-decode the segment, so the encoded form IS
            # the real row's uuid: the PUT lands on it, on both alike
            assert status == 200 and changed == {Q_PUT}, (who, name, status, state)
            continue
        # every other uuid here is unknown to the lookup (a raw shape, or
        # the upper-cased form of a real row), and no case variant is a route
        assert not (state or {}).get("quotas"), (who, name, state)
        if name == "get_encoded_letter_real_row" and admitted:
            assert status == 200 and Q_S1_CORE.encode() in body, (who, name, status, body[:300])
        if name.startswith(("get_Q", "post_Q")):
            assert status == 404, (who, name, status, body[:300])
        if who == "anon":
            assert status in (401, 404), (who, name, status, body[:300])
