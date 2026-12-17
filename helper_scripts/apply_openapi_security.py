#!/usr/bin/env python3
"""Apply OpenAPI security documentation to swagger.yaml, derived mechanically
from auth_policy.yaml.

This is Deployment-Order step 2 of the FABRIC Core API governance spine wave
(agent G2). It is a *spec-only* transform — no runtime code is touched. The
output is deterministic and idempotent, and the spec and policy agree by
construction (a sibling drift test enforces this).

What it does
------------
1. Loads swagger.yaml and auth_policy.yaml (PyYAML).
2. Inserts components.securitySchemes (C4 block).
3. Bumps info.version -> 2.0.0-beta.2 (to match code __API_VERSION__).
4. For each operation whose operationId is in the policy:
     - sets `security` per the accepts->security rule (C4),
     - sets `x-fabric-authz` per the policy->extension mapping (C3),
     - sets `deprecated: true` on the deprecated stub op.
5. Dumps back to swagger.yaml.
6. Fidelity guard: reloads the new file, strips the intentional additions from
   both the original and regenerated specs, and deep-compares the remainder.
   Asserts they are identical (no existing path/schema/content lost or altered).

Run with:
    uv run python helper_scripts/apply_openapi_security.py
"""

from __future__ import annotations

import copy
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SWAGGER_PATH = REPO_ROOT / "server" / "swagger_server" / "swagger" / "swagger.yaml"
POLICY_PATH = REPO_ROOT / "server" / "swagger_server" / "auth_policy.yaml"

API_VERSION = "2.0.0-beta.2"

HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "options", "trace"}

# C4 — securitySchemes block (FROZEN). Modeled with plain dicts so it round-trips
# cleanly through yaml.safe_dump; x-env-name is a vendor extension annotation.
SECURITY_SCHEMES = {
    "VouchSession": {
        "type": "apiKey",
        "in": "cookie",
        "name": "VouchCookie",
        "x-env-name": "VOUCH_COOKIE_NAME",
    },
    "FabricBearer": {
        "type": "http",
        "scheme": "bearer",
        "bearerFormat": "JWT",
    },
    # W1d dual-accept window (decision W1d-4): a managed `bastion`-class
    # service token as a bearer, beside the legacy query secret. There is no
    # header-secret transport. OpenAPI 3.0 has no `deprecated` field on a
    # Security Scheme Object, so the deprecation is the `x-deprecated`
    # extension plus the description; the `secret` parameter itself carries the
    # native `deprecated: true`. BastionSecret goes at the removal release.
    "BastionBearer": {
        "type": "http",
        "scheme": "bearer",
        "bearerFormat": "fabt",
        "description": (
            "Managed service token of class `bastion` "
            "(`fabt_<token_id>_<secret>`). Accepted on `bastionkeys_get` only. "
            "The header must be exactly `Authorization: Bearer fabt_...`, "
            "with that capitalisation: a lowercase `bearer` scheme, or any "
            "other variation, is a 401. A `fabt_` credential is decided on "
            "its own, so a `secret` query parameter on the same request is "
            "not considered: a rejected token is a 401 even beside a correct "
            "secret."
        ),
    },
    "BastionSecret": {
        "type": "apiKey",
        "in": "query",
        "name": "secret",
        "description": (
            "Deprecated: legacy bastion shared secret in the query string. "
            "Use BastionBearer. Removed once no client sends it."
        ),
        "x-deprecated": True,
    },
}

# Operation keys this transform is allowed to add/modify. The fidelity guard
# strips exactly these from the regenerated doc before comparing to the
# original, proving nothing else changed.
ADDED_OP_KEYS = ("security", "x-fabric-authz", "deprecated")


def load_yaml(path: Path):
    with path.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def iter_operations(doc):
    """Yield (path, method, operation_dict) for every real operation."""
    for path, item in doc.get("paths", {}).items():
        if not isinstance(item, dict):
            continue
        for method, op in item.items():
            if method in HTTP_METHODS and isinstance(op, dict) and "operationId" in op:
                yield path, method, op


def build_security(policy_op):
    """accepts -> security per the FROZEN C4 rule.

    - anonymous and accepts == []            -> []                       (pure public)
    - anonymous and accepts non-empty        -> [{}, {s1: []}, {s2: []}] (optional auth)
    - not anonymous                          -> [{s1: []}, {s2: []}]     (required, OR-fallthrough)

    accepts order is preserved verbatim.
    """
    anonymous = bool(policy_op.get("anonymous"))
    accepts = list(policy_op.get("accepts") or [])

    scheme_reqs = [{scheme: []} for scheme in accepts]

    if anonymous and not accepts:
        return []
    if anonymous and accepts:
        return [{}] + scheme_reqs
    # not anonymous
    return scheme_reqs


def build_x_fabric_authz(policy_op):
    """policy -> x-fabric-authz per the FROZEN C3 mapping (snake_case -> camelCase).

    roles/ownership/tokenClasses are OMITTED entirely when null in the policy,
    and keep their {anyOf: [...]} shape verbatim otherwise.
    """
    ext = {"anonymous": bool(policy_op.get("anonymous"))}

    roles = policy_op.get("roles")
    if roles is not None:
        ext["roles"] = copy.deepcopy(roles)

    ownership = policy_op.get("ownership")
    if ownership is not None:
        ext["ownership"] = copy.deepcopy(ownership)

    token_classes = policy_op.get("token_classes")
    if token_classes is not None:
        ext["tokenClasses"] = copy.deepcopy(token_classes)

    side_effects = policy_op.get("side_effects") or {}
    ext["sideEffects"] = {
        "callsComanage": bool(side_effects.get("calls_comanage")),
        "writesDatabase": bool(side_effects.get("writes_database")),
        "sendsEmail": bool(side_effects.get("sends_email")),
    }
    return ext


def reorder_components(components):
    """Place securitySchemes first within components for readability, while
    keeping the relative order of the original keys stable."""
    ordered = {}
    if "securitySchemes" in components:
        ordered["securitySchemes"] = components["securitySchemes"]
    for key, value in components.items():
        if key == "securitySchemes":
            continue
        ordered[key] = value
    return ordered


def apply_transform(doc, policy):
    policy_ops = policy["operations"]

    # 1. securitySchemes
    components = doc.setdefault("components", {})
    components["securitySchemes"] = copy.deepcopy(SECURITY_SCHEMES)
    doc["components"] = reorder_components(components)

    # 2. bump info.version (only info.version — server URLs are left untouched)
    doc["info"]["version"] = API_VERSION

    # 3. per-operation security + x-fabric-authz + deprecated
    applied = 0
    deprecated_ops = []
    for _path, _method, op in iter_operations(doc):
        op_id = op["operationId"]
        policy_op = policy_ops.get(op_id)
        if policy_op is None:
            raise SystemExit(
                f"operationId {op_id!r} present in swagger.yaml has no auth_policy.yaml entry"
            )
        op["security"] = build_security(policy_op)
        op["x-fabric-authz"] = build_x_fabric_authz(policy_op)
        if policy_op.get("deprecated"):
            op["deprecated"] = True
            deprecated_ops.append(op_id)
        applied += 1

    return applied, deprecated_ops


def dump_yaml(doc, path: Path):
    text = yaml.safe_dump(
        doc,
        sort_keys=False,
        default_flow_style=False,
        allow_unicode=True,
        width=4096,
    )
    with path.open("w", encoding="utf-8") as fh:
        fh.write(text)


def strip_additions(doc):
    """Return a deep copy of `doc` with all intentional additions removed, so
    the remainder can be compared against the pristine original."""
    stripped = copy.deepcopy(doc)

    # remove securitySchemes (and components entirely if it becomes empty)
    components = stripped.get("components")
    if isinstance(components, dict):
        components.pop("securitySchemes", None)
        if not components:
            stripped.pop("components", None)

    # restore original version sentinel handled by caller (compare uses original)
    # strip per-op additions
    for _path, _method, op in iter_operations(stripped):
        for key in ADDED_OP_KEYS:
            op.pop(key, None)

    return stripped


def fidelity_guard(original_doc, new_doc):
    """Assert the transform changes only the generated governance additions.

    The committed spec may already contain the generated additions, so strip
    them from both sides. This keeps the transform idempotent while still
    proving no path/schema/content changed beyond the intended governance keys.
    """
    stripped_original = strip_additions(original_doc)
    stripped_new = strip_additions(new_doc)

    # Account for the one knowing scalar change: info.version.
    original_for_compare = copy.deepcopy(stripped_original)
    original_for_compare["info"]["version"] = API_VERSION

    if stripped_new != original_for_compare:
        # Produce a focused diff to aid debugging.
        diffs = _deep_diff(original_for_compare, stripped_new)
        raise SystemExit(
            "FIDELITY GUARD FAILED — semantic content changed beyond the intended additions:\n"
            + "\n".join(diffs[:50])
        )


def _deep_diff(a, b, path="$"):
    """Best-effort structural diff for human-readable failure output."""
    diffs = []
    if type(a) is not type(b):
        diffs.append(f"{path}: type {type(a).__name__} != {type(b).__name__}")
        return diffs
    if isinstance(a, dict):
        for key in a.keys() | b.keys():
            if key not in a:
                diffs.append(f"{path}.{key}: only in new")
            elif key not in b:
                diffs.append(f"{path}.{key}: only in original")
            else:
                diffs.extend(_deep_diff(a[key], b[key], f"{path}.{key}"))
    elif isinstance(a, list):
        if len(a) != len(b):
            diffs.append(f"{path}: list len {len(a)} != {len(b)}")
        else:
            for i, (x, y) in enumerate(zip(a, b)):
                diffs.extend(_deep_diff(x, y, f"{path}[{i}]"))
    elif a != b:
        diffs.append(f"{path}: {a!r} != {b!r}")
    return diffs


def validate(new_doc, original_doc):
    """Structural OpenAPI 3.0.0 validation + invariant counts."""
    errors = []

    if new_doc.get("openapi") != "3.0.0":
        errors.append(f"openapi != 3.0.0 (got {new_doc.get('openapi')!r})")
    if new_doc["info"]["version"] != API_VERSION:
        errors.append(f"info.version != {API_VERSION}")

    schemes = new_doc.get("components", {}).get("securitySchemes", {})
    if set(schemes) != {"VouchSession", "FabricBearer", "BastionBearer", "BastionSecret"}:
        errors.append(f"securitySchemes mismatch: {sorted(schemes)}")

    # counts unchanged
    orig_paths = len(original_doc.get("paths", {}))
    new_paths = len(new_doc.get("paths", {}))
    if orig_paths != new_paths:
        errors.append(f"path count changed {orig_paths} -> {new_paths}")

    orig_schemas = len(original_doc.get("components", {}).get("schemas", {}))
    new_schemas = len(new_doc.get("components", {}).get("schemas", {}))
    if orig_schemas != new_schemas:
        errors.append(f"schema count changed {orig_schemas} -> {new_schemas}")

    ops = list(iter_operations(new_doc))
    orig_ops = list(iter_operations(original_doc))
    if len(ops) != len(orig_ops):
        errors.append(f"op count changed {len(orig_ops)} -> {len(ops)}")

    missing = [
        op["operationId"]
        for _p, _m, op in ops
        if "security" not in op or "x-fabric-authz" not in op
    ]
    if missing:
        errors.append(f"ops missing security/x-fabric-authz: {missing}")

    # Optional: external validator if available.
    try:
        from openapi_spec_validator import validate_spec  # type: ignore

        validate_spec(copy.deepcopy(new_doc))
        validator_note = "openapi_spec_validator: PASS"
    except ImportError:
        try:
            import prance  # type: ignore  # noqa: F401

            prance.BaseParser(spec_string=yaml.safe_dump(new_doc))
            validator_note = "prance: PASS"
        except ImportError:
            validator_note = (
                "external validator: not installed (structural checks only)"
            )
        except Exception as exc:  # pragma: no cover
            validator_note = f"prance: FAIL ({exc})"
    except Exception as exc:  # pragma: no cover
        errors.append(f"openapi_spec_validator FAILED: {exc}")
        validator_note = "openapi_spec_validator: FAIL"

    if errors:
        raise SystemExit("VALIDATION FAILED:\n" + "\n".join(errors))

    return validator_note, len(new_doc["paths"]), len(ops), new_schemas


def main():
    original_doc = load_yaml(SWAGGER_PATH)
    policy = load_yaml(POLICY_PATH)

    # Keep a pristine snapshot for the fidelity guard before mutation.
    pristine = copy.deepcopy(original_doc)

    working = copy.deepcopy(original_doc)
    applied, deprecated_ops = apply_transform(working, policy)

    # Fidelity guard on the in-memory transform, then again after round-trip.
    fidelity_guard(pristine, working)

    dump_yaml(working, SWAGGER_PATH)

    # Reload from disk and re-run the fidelity guard on the persisted file.
    reloaded = load_yaml(SWAGGER_PATH)
    fidelity_guard(pristine, reloaded)

    validator_note, n_paths, n_ops, n_schemas = validate(reloaded, pristine)

    print("apply_openapi_security: OK")
    print(f"  operations annotated : {applied}")
    print(f"  deprecated ops       : {deprecated_ops}")
    print(f"  info.version         : {reloaded['info']['version']}")
    print(f"  paths / ops / schemas: {n_paths} / {n_ops} / {n_schemas}")
    print("  fidelity guard       : PASS (no semantic loss)")
    print(f"  {validator_note}")
    print(f"  wrote                : {SWAGGER_PATH}")


if __name__ == "__main__":
    sys.exit(main())
