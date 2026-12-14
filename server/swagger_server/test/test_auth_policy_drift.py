"""Auth-policy drift tests (agent G3, Deployment step 3).

Pure file-parsing parity checks across the three governance artifacts:

  * swagger.yaml      (OpenAPI spec; per-op security + x-fabric-authz from G2)
  * auth_policy.yaml  (C2 policy, source of truth, from G1)
  * regenerated runtime inventory from current controllers/handlers
  * auth_inventory.json (committed C5 runtime inventory, checked for staleness)

These tests run with NO database and NO running app -- they only parse files.
They are written in plain ``assert`` style (module-level ``test_*`` functions)
so they execute under BOTH ``uv run nosetests`` and ``pytest``.

This is the wave's acceptance gate. The drift suite goes GREEN once all three
agents' outputs are in place. If G2's swagger.yaml security/x-fabric-authz
edits are not yet present, the security/x-fabric-authz assertions fail with a
clear message naming the offending operationId -- that is the intended signal,
not a reason to weaken the assertions.

Run:
    uv run nosetests server/swagger_server/test/test_auth_policy_drift.py
    uv run python -m pytest server/swagger_server/test/test_auth_policy_drift.py
"""

from __future__ import absolute_import


def _load_harness():
    """Import _harness_util resiliently.

    Prefer the normal package import; fall back to a direct file-path load when
    importing ``swagger_server.test`` fails (the package __init__ pulls in
    flask_testing, which is incompatible with the installed Flask in some
    environments). The drift suite is pure file parsing and must not depend on
    flask_testing being importable.
    """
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

EXPECTED_OPERATION_COUNT = _h.EXPECTED_OPERATION_COUNT
REMOVED_STUB_OPERATION_ID = _h.REMOVED_STUB_OPERATION_ID
expected_security = _h.expected_security
expected_x_fabric_authz = _h.expected_x_fabric_authz
build_runtime_inventory_from_code = _h.build_runtime_inventory_from_code
inventory_operations = _h.inventory_operations
iter_swagger_operations = _h.iter_swagger_operations
load_inventory = _h.load_inventory
load_policy = _h.load_policy
load_swagger = _h.load_swagger
policy_operations = _h.policy_operations
runtime_gate_from_inventory = _h.runtime_gate_from_inventory
swagger_operation_ids = _h.swagger_operation_ids
swagger_operation_map = _h.swagger_operation_map

# Loaded once at import; all artifacts are static files.
_SPEC = load_swagger()
_POLICY = load_policy()
_COMMITTED_INVENTORY = load_inventory()
_INVENTORY = build_runtime_inventory_from_code()

_SWAGGER_OPS = swagger_operation_map(_SPEC)
_POLICY_OPS = policy_operations(_POLICY)
_INVENTORY_OPS = inventory_operations(_INVENTORY)


# ---------------------------------------------------------------------------
# Coverage: identical operationId sets across all three artifacts, count == 70
# ---------------------------------------------------------------------------


def test_operation_count_is_70():
    swagger_ids = swagger_operation_ids(_SPEC)
    assert len(swagger_ids) == EXPECTED_OPERATION_COUNT, (
        "swagger.yaml has %d operationIds, expected %d"
        % (len(swagger_ids), EXPECTED_OPERATION_COUNT)
    )
    assert len(_POLICY_OPS) == EXPECTED_OPERATION_COUNT, (
        "auth_policy.yaml has %d operations, expected %d"
        % (len(_POLICY_OPS), EXPECTED_OPERATION_COUNT)
    )
    assert len(_INVENTORY_OPS) == EXPECTED_OPERATION_COUNT, (
        "regenerated runtime inventory has %d operations, expected %d"
        % (len(_INVENTORY_OPS), EXPECTED_OPERATION_COUNT)
    )
    declared = _INVENTORY.get("operation_count")
    assert declared == EXPECTED_OPERATION_COUNT, (
        "regenerated runtime inventory operation_count=%r, expected %d"
        % (declared, EXPECTED_OPERATION_COUNT)
    )


def test_committed_inventory_matches_regenerated_runtime_inventory():
    assert _COMMITTED_INVENTORY == _INVENTORY, (
        "auth_inventory.json is stale; run "
        "`uv run python helper_scripts/gen_auth_inventory.py` and review the diff"
    )


def test_operation_id_sets_are_identical():
    swagger_ids = swagger_operation_ids(_SPEC)
    policy_ids = set(_POLICY_OPS)
    inventory_ids = set(_INVENTORY_OPS)

    missing_in_policy = swagger_ids - policy_ids
    orphan_in_policy = policy_ids - swagger_ids
    assert not missing_in_policy, (
        "operationIds in swagger.yaml but missing from auth_policy.yaml: %s"
        % sorted(missing_in_policy)
    )
    assert not orphan_in_policy, (
        "operationIds in auth_policy.yaml but absent from swagger.yaml: %s"
        % sorted(orphan_in_policy)
    )

    missing_in_inventory = swagger_ids - inventory_ids
    orphan_in_inventory = inventory_ids - swagger_ids
    assert not missing_in_inventory, (
        "operationIds in swagger.yaml but missing from auth_inventory.json: %s"
        % sorted(missing_in_inventory)
    )
    assert not orphan_in_inventory, (
        "operationIds in auth_inventory.json but absent from swagger.yaml: %s"
        % sorted(orphan_in_inventory)
    )


def test_policy_path_and_method_match_swagger():
    for op_id, pol in _POLICY_OPS.items():
        sw_entry = None
        for s_id, path, method, _op in iter_swagger_operations(_SPEC):
            if s_id == op_id:
                sw_entry = (path, method)
                break
        assert sw_entry is not None, "policy op %r not found in swagger.yaml" % op_id
        sw_path, sw_method = sw_entry
        assert pol.get("path") == sw_path, "%s: policy path %r != swagger path %r" % (
            op_id,
            pol.get("path"),
            sw_path,
        )
        assert (pol.get("method") or "").lower() == sw_method, (
            "%s: policy method %r != swagger method %r"
            % (op_id, pol.get("method"), sw_method)
        )


# ---------------------------------------------------------------------------
# runtime_gate <-> inventory decorators
# ---------------------------------------------------------------------------


def test_runtime_gate_matches_inventory_decorator():
    for op_id, pol in _POLICY_OPS.items():
        inv = _INVENTORY_OPS.get(op_id)
        assert inv is not None, "policy op %r missing from inventory" % op_id

        policy_gate = pol.get("runtime_gate") or ""
        inventory_gate = runtime_gate_from_inventory(inv)
        assert policy_gate == inventory_gate, (
            "%s: policy.runtime_gate=%r != inventory decorator=%r (decorators=%r)"
            % (op_id, policy_gate, inventory_gate, inv.get("decorators"))
        )


def test_token_class_policy_has_runtime_signal():
    """Policy must not advertise a token class unless the handler checks for it.

    Generalized at W1b from the services-only rule: the storage_operator class
    is granted its five operations by an explicit in-body ``id_source`` branch,
    and a grant that exists only in the policy file is exactly the drift this
    suite is here to catch.
    """
    for op_id, pol in _POLICY_OPS.items():
        token_classes = (pol.get("token_classes") or {}).get("anyOf") or []
        for token_class in token_classes:
            inv = _INVENTORY_OPS.get(op_id) or {}
            signals = inv.get("inbody_signals") or []
            expected = "IdSourceEnum.%s" % token_class.upper()
            assert expected in signals, (
                "%s: policy advertises token_classes.%s but runtime inventory "
                "does not detect an %s authorization signal (signals=%r)"
                % (op_id, token_class, expected, signals)
            )


def test_empty_runtime_gate_is_documented():
    """Post-closure, an empty runtime_gate is legal only for anonymous-reachable ops.

    The INBODY gate-gaps were closed (all eight now carry a centralized
    decorator) and the deprecated stub was removed from the contract, so
    anonymous-reachability is the ONLY remaining justification for a handler with
    no centralized gate (public reads + optional-auth enrichment reads).
    """
    for op_id, pol in _POLICY_OPS.items():
        gate = pol.get("runtime_gate") or ""
        if gate:
            continue
        anonymous = bool(pol.get("anonymous"))
        assert anonymous, (
            "%s: runtime_gate is empty but op is not anonymous-reachable -- "
            "undocumented missing gate (notes=%r)" % (op_id, pol.get("notes"))
        )


# ---------------------------------------------------------------------------
# policy.accepts <-> OpenAPI security (frozen rule)
# ---------------------------------------------------------------------------


def test_policy_accepts_matches_openapi_security():
    for op_id, pol in _POLICY_OPS.items():
        op = _SWAGGER_OPS.get(op_id)
        assert op is not None, "policy op %r missing from swagger.yaml" % op_id

        want = expected_security(pol)
        got = op.get("security")
        # security is required for every op (explicit [] when public-anonymous).
        assert got is not None, (
            "%s: swagger.yaml operation has no 'security' block; expected %r "
            "(this fails until G2's spec edits land)" % (op_id, want)
        )
        assert got == want, (
            "%s: security mismatch.\n  expected (from accepts=%r, anonymous=%r): %r\n"
            "  got: %r" % (op_id, pol.get("accepts"), pol.get("anonymous"), want, got)
        )


# ---------------------------------------------------------------------------
# x-fabric-authz <-> policy (field-for-field, snake->camel)
# ---------------------------------------------------------------------------


def test_x_fabric_authz_present_on_every_non_public_op():
    """Every non-public op must carry x-fabric-authz.

    "public" == anonymous and accepts == [] (security: []). Anonymous ops that
    still accept credentials (optional-auth) are non-public and must carry the
    extension.
    """
    for op_id, pol in _POLICY_OPS.items():
        op = _SWAGGER_OPS.get(op_id)
        assert op is not None, "policy op %r missing from swagger.yaml" % op_id
        is_public = bool(pol.get("anonymous")) and not (pol.get("accepts") or [])
        if is_public:
            continue
        assert "x-fabric-authz" in op, (
            "%s: non-public op is missing 'x-fabric-authz' in swagger.yaml "
            "(this fails until G2's spec edits land)" % op_id
        )


def test_x_fabric_authz_matches_policy_field_for_field():
    for op_id, pol in _POLICY_OPS.items():
        op = _SWAGGER_OPS.get(op_id)
        assert op is not None, "policy op %r missing from swagger.yaml" % op_id
        if "x-fabric-authz" not in op:
            # Coverage is enforced separately; only compare when present.
            continue
        want = expected_x_fabric_authz(pol)
        got = op["x-fabric-authz"]
        assert got == want, (
            "%s: x-fabric-authz mismatch.\n  expected (from policy): %r\n  got: %r"
            % (op_id, want, got)
        )


# ---------------------------------------------------------------------------
# Removed stub op stays absent from every artifact (regression guard)
# ---------------------------------------------------------------------------


def test_removed_stub_operation_is_absent_everywhere():
    """The deprecated stub was removed from the contract; it must not reappear."""
    assert REMOVED_STUB_OPERATION_ID not in swagger_operation_ids(_SPEC), (
        "%s reappeared in swagger.yaml" % REMOVED_STUB_OPERATION_ID
    )
    assert REMOVED_STUB_OPERATION_ID not in _POLICY_OPS, (
        "%s reappeared in auth_policy.yaml" % REMOVED_STUB_OPERATION_ID
    )
    assert REMOVED_STUB_OPERATION_ID not in _INVENTORY_OPS, (
        "%s reappeared in the runtime inventory" % REMOVED_STUB_OPERATION_ID
    )


if __name__ == "__main__":
    # Allow direct invocation for a quick manual check.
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
