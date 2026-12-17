"""Structural OpenAPI security assertions (agent G3, Deployment step 3).

Pure file-parsing checks on swagger.yaml's security wiring -- no DB, no app.
Plain ``assert`` style so it runs under BOTH ``uv run nosetests`` and pytest.

These assertions encode the C4 security-scheme vocabulary and the version /
deprecation bumps G2 applies. They go GREEN once G2's swagger.yaml edits land;
until then they fail with messages naming the missing structure.

Run:
    uv run nosetests server/swagger_server/test/test_openapi_security.py
    uv run python -m pytest server/swagger_server/test/test_openapi_security.py
"""

from __future__ import absolute_import

import copy
import os


def _load_harness():
    """Import _harness_util resiliently (see test_auth_policy_drift for why)."""
    try:
        from swagger_server.test import _harness_util as h  # noqa: WPS433

        return h
    except Exception:  # pragma: no cover - env-dependent fallback
        import importlib.util
        import os

        path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "_harness_util.py"
        )
        spec = importlib.util.spec_from_file_location("_g3_harness_util", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


_h = _load_harness()

REMOVED_STUB_OPERATION_ID = _h.REMOVED_STUB_OPERATION_ID
iter_swagger_operations = _h.iter_swagger_operations
load_policy = _h.load_policy
load_swagger = _h.load_swagger
referenced_security_schemes = _h.referenced_security_schemes

_SPEC = load_swagger()

# Expected C4 securityScheme definitions (G2 fixes this vocabulary).
_EXPECTED_SCHEMES = {"VouchSession", "FabricBearer", "BastionBearer", "BastionSecret"}


def _security_schemes():
    return (_SPEC.get("components") or {}).get("securitySchemes") or {}


# ---------------------------------------------------------------------------
# Top-level document structure
# ---------------------------------------------------------------------------


def test_openapi_version_is_300():
    assert _SPEC.get("openapi") == "3.0.0", (
        "openapi version is %r, expected '3.0.0'" % _SPEC.get("openapi")
    )


def test_info_version_matches_api_version():
    """info.version must track __API_VERSION__.

    Previously pinned to the literal '1.10.0', which made every release bump
    look like a spec regression. The pin's own message always said the intent
    was to match __API_VERSION__ — assert that directly so the guard survives
    version bumps while still catching the drift it exists to catch.
    """
    from swagger_server import __API_VERSION__

    version = (_SPEC.get("info") or {}).get("version")
    assert version == __API_VERSION__, (
        "info.version is %r but __API_VERSION__ is %r — bump both together"
        % (version, __API_VERSION__)
    )


# ---------------------------------------------------------------------------
# securitySchemes vocabulary (C4)
# ---------------------------------------------------------------------------


def test_security_schemes_define_exactly_the_expected_set():
    schemes = _security_schemes()
    defined = set(schemes)
    assert defined == _EXPECTED_SCHEMES, (
        "components.securitySchemes defines %s, expected exactly %s "
        "(this fails until G2's spec edits land)"
        % (sorted(defined), sorted(_EXPECTED_SCHEMES))
    )


def test_vouch_session_scheme_shape():
    schemes = _security_schemes()
    vs = schemes.get("VouchSession")
    assert vs is not None, "VouchSession scheme is not defined"
    assert vs.get("type") == "apiKey", "VouchSession.type should be 'apiKey'"
    assert vs.get("in") == "cookie", "VouchSession.in should be 'cookie'"
    assert vs.get("x-env-name") == "VOUCH_COOKIE_NAME", (
        "VouchSession.x-env-name should be 'VOUCH_COOKIE_NAME', got %r"
        % vs.get("x-env-name")
    )
    assert vs.get("name"), "VouchSession must declare a cookie 'name'"


def test_fabric_bearer_scheme_shape():
    schemes = _security_schemes()
    fb = schemes.get("FabricBearer")
    assert fb is not None, "FabricBearer scheme is not defined"
    assert fb.get("type") == "http", "FabricBearer.type should be 'http'"
    assert fb.get("scheme") == "bearer", "FabricBearer.scheme should be 'bearer'"
    assert fb.get("bearerFormat") == "JWT", (
        "FabricBearer.bearerFormat should be 'JWT', got %r" % fb.get("bearerFormat")
    )


def test_bastion_secret_scheme_shape():
    schemes = _security_schemes()
    bs = schemes.get("BastionSecret")
    assert bs is not None, "BastionSecret scheme is not defined"
    assert bs.get("type") == "apiKey", "BastionSecret.type should be 'apiKey'"
    assert bs.get("in") == "query", "BastionSecret.in should be 'query'"
    assert bs.get("name") == "secret", (
        "BastionSecret.name should be 'secret', got %r" % bs.get("name")
    )
    # W1d: deprecated for the dual-accept window. OpenAPI 3.0 has no
    # `deprecated` on a Security Scheme Object, hence the extension.
    assert bs.get("x-deprecated") is True, "BastionSecret must be marked x-deprecated"
    assert "deprecated" not in bs, (
        "`deprecated` is not a Security Scheme Object field in OpenAPI 3.0"
    )
    assert str(bs.get("description", "")).startswith("Deprecated"), (
        "BastionSecret.description should say it is deprecated"
    )


def test_bastion_bearer_scheme_shape():
    schemes = _security_schemes()
    bb = schemes.get("BastionBearer")
    assert bb is not None, "BastionBearer scheme is not defined"
    assert bb.get("type") == "http", "BastionBearer.type should be 'http'"
    assert bb.get("scheme") == "bearer", "BastionBearer.scheme should be 'bearer'"
    assert bb.get("bearerFormat") == "fabt", (
        "BastionBearer.bearerFormat should be 'fabt', got %r" % bb.get("bearerFormat")
    )
    assert "x-deprecated" not in bb
    # Two deliberate behaviours a client author has to be told (both pinned
    # in test_bastion_bearer): the scheme is case-sensitive, and a fabt_
    # credential is decided on its own, never rescued by ?secret=.
    description = str(bb.get("description", ""))
    assert "exactly `Authorization: Bearer fabt_" in description, description
    assert "lowercase `bearer`" in description and "401" in description
    assert "`secret` query parameter" in description
    assert "not considered" in description


def test_no_header_secret_bastion_scheme():
    """Decision W1d-4: the window's transports are the managed bearer and the
    legacy query secret. No X-FABRIC-Bastion-Secret header, no BastionHeader."""
    for name, scheme in _security_schemes().items():
        assert name != "BastionHeader", "BastionHeader was dropped by W1d-4"
        assert not (scheme.get("type") == "apiKey" and scheme.get("in") == "header"), (
            "%s is a header api key; W1d-4 allows none" % name
        )


def _bastionkeys_get():
    for op_id, _path, _method, op in iter_swagger_operations(_SPEC):
        if op_id == "bastionkeys_get":
            return op
    raise AssertionError("bastionkeys_get is not in swagger.yaml")


def test_bastion_schemes_are_referenced_by_bastionkeys_get_only():
    """Bearer first, deprecated query secret second -- and nowhere else."""
    for op_id, _path, _method, op in iter_swagger_operations(_SPEC):
        names = [name for req in op.get("security") or [] for name in req]
        if op_id == "bastionkeys_get":
            assert names == ["BastionBearer", "BastionSecret"], names
        else:
            assert not {"BastionBearer", "BastionSecret"} & set(names), (
                "%s references a bastion scheme: %r" % (op_id, names)
            )


def test_bastion_secret_parameter_is_optional_and_deprecated_at_both_sites():
    """The `secret` query parameter is hand-maintained in two places: inline
    on bastionkeys_get (the one Connexion validates) and the reusable
    components/parameters/secret. A bearer-only request must pass parameter
    validation, so neither may be required; both are marked deprecated."""
    inline = [p for p in _bastionkeys_get()["parameters"] if p.get("name") == "secret"]
    assert len(inline) == 1, "bastionkeys_get should declare `secret` exactly once"
    component = ((_SPEC.get("components") or {}).get("parameters") or {}).get("secret")
    assert component is not None, "components/parameters/secret is missing"
    assert inline[0] == component, "the two `secret` parameter sites have diverged"
    for site in (inline[0], component):
        assert site.get("in") == "query"
        assert site.get("required") is False, "`secret` must be optional (W1d)"
        assert site.get("deprecated") is True, "`secret` must be marked deprecated"
    since = [p for p in _bastionkeys_get()["parameters"] if p["name"] == "since_date"]
    assert since and since[0].get("required") is True, "since_date stays required"


# ---------------------------------------------------------------------------
# Referential integrity: every referenced scheme is defined
# ---------------------------------------------------------------------------


def test_every_referenced_scheme_is_defined():
    defined = set(_security_schemes())
    referenced = referenced_security_schemes(_SPEC)
    undefined = referenced - defined
    assert not undefined, (
        "operation 'security' references undefined securitySchemes: %s"
        % sorted(undefined)
    )


def test_every_operation_has_a_security_block():
    """Every op must carry an explicit 'security' key (possibly [])."""
    missing = []
    for op_id, _path, _method, op in iter_swagger_operations(_SPEC):
        if op.get("security") is None:
            missing.append(op_id)
    assert not missing, (
        "operations missing an explicit 'security' block: %s "
        "(this fails until G2's spec edits land)" % sorted(missing)
    )


# ---------------------------------------------------------------------------
# Removed stub op stays out of the spec
# ---------------------------------------------------------------------------


def test_removed_stub_operation_absent_from_spec():
    op_ids = {op_id for op_id, _p, _m, _op in iter_swagger_operations(_SPEC)}
    assert REMOVED_STUB_OPERATION_ID not in op_ids, (
        "%s was removed from the contract but reappeared in swagger.yaml"
        % REMOVED_STUB_OPERATION_ID
    )
    assert "/people/{uuid}/project-lead-approved" not in load_swagger().get(
        "paths", {}
    ), "removed stub path reappeared in swagger.yaml"


def test_apply_openapi_security_transform_is_idempotent():
    """The step-2 generator must rerun cleanly on an already annotated spec."""
    import importlib.util

    repo_root = os.path.dirname(os.path.dirname(_h._SWAGGER_SERVER_DIR))
    script_path = os.path.join(repo_root, "helper_scripts", "apply_openapi_security.py")
    spec = importlib.util.spec_from_file_location(
        "_apply_openapi_security_for_test", script_path
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    original = load_swagger()
    working = copy.deepcopy(original)
    module.apply_transform(working, load_policy())
    module.fidelity_guard(original, working)


if __name__ == "__main__":
    import sys

    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("PASS %s" % name)
            except AssertionError as exc:
                failures += 1
                print("FAIL %s\n      %s" % (name, exc))
    sys.exit(1 if failures else 0)
