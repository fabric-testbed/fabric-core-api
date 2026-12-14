#!/usr/bin/env python3
"""
gen_auth_inventory.py — Generate the FABRIC Core API auth route inventory.

Produces a deterministic mapping of every OpenAPI ``operationId`` to its thin
Connexion controller, the delegated ``response_code`` handler, the centralized
auth decorator(s) applied to that handler, and any in-body authorization signals
(FabricPeople role-helper calls or token-class comparisons).

This is a *governance* artifact: it documents the CURRENT runtime reality and
introduces no behavior change. It is consumed by the auth-policy drift tests and
seeds ``auth_policy.yaml``.

Run:
    uv run python helper_scripts/gen_auth_inventory.py

Outputs (deterministic; re-running on a clean tree yields no diff):
    server/swagger_server/auth_inventory.json   (machine contract — C5 shape)
    server/swagger_server/auth_inventory.md     (human-readable table)

The generator imports NO application code (the app needs a live DB). It works
purely by parsing ``swagger.yaml`` (PyYAML) and the controller/response_code
source (Python ``ast``).
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from pathlib import Path

import yaml

# ---------------------------------------------------------------------------
# Paths (resolved relative to the repo root, independent of the cwd).
# ---------------------------------------------------------------------------
REPO_ROOT = Path(__file__).resolve().parent.parent
SWAGGER_DIR = REPO_ROOT / "server" / "swagger_server"
SWAGGER_YAML = SWAGGER_DIR / "swagger" / "swagger.yaml"
CONTROLLERS_DIR = SWAGGER_DIR / "controllers"
RESPONSE_CODE_DIR = SWAGGER_DIR / "response_code"
JSON_OUT = SWAGGER_DIR / "auth_inventory.json"
MD_OUT = SWAGGER_DIR / "auth_inventory.md"

SCHEMA_VERSION = 1

# The three centralized auth decorators defined in response_code/decorators.py.
AUTH_DECORATORS = {
    "login_required",
    "login_or_token_required",
    "secret_required",
}

# FabricPeople role-check helper methods (database/models/people.py:116-144).
ROLE_HELPERS = {
    "is_active",
    "is_project_admin",
    "is_portal_admin",
    "is_facility_operator",
    "is_facility_viewer",
    "is_project_creator",
    "is_project_member",
    "is_project_owner",
    "is_token_holder",
}

# Additional in-body authorization predicates used outside FabricPeople (e.g.
# projects_utils.project_is_editable_by_api_user). Detected as bare/attr calls.
EXTRA_AUTHZ_CALLS = {
    "project_is_editable_by_api_user",
}

# IdSourceEnum token-class members (vouch_utils.py:28-33). An in-body comparison
# against one of these (e.g. ``id_source is IdSourceEnum.SERVICES.value``) is a
# token-class authorization signal.
TOKEN_CLASS_MEMBERS = {
    "COOKIE",
    "READONLY",
    "SERVICES",
    "STORAGE_OPERATOR",
    "USER",
}

HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "options"}

# The deprecated stub: dead handler that returns a literal string with no auth.
STUB_RETURN_LITERAL = "do some magic!"


# ---------------------------------------------------------------------------
# Swagger parsing
# ---------------------------------------------------------------------------
def parse_operations(swagger_path: Path) -> list[dict]:
    """Return [{operationId, path, method}] for every operation in the spec."""
    with swagger_path.open() as fh:
        spec = yaml.safe_load(fh)
    operations = []
    for path, path_item in (spec.get("paths") or {}).items():
        for method, op in path_item.items():
            if method.lower() not in HTTP_METHODS:
                continue
            if not isinstance(op, dict):
                continue
            op_id = op.get("operationId")
            if not op_id:
                continue
            operations.append(
                {"operationId": op_id, "path": path, "method": method.lower()}
            )
    return operations


# ---------------------------------------------------------------------------
# AST helpers
# ---------------------------------------------------------------------------
def _module_ast(py_path: Path) -> ast.Module:
    return ast.parse(py_path.read_text(), filename=str(py_path))


def _find_function(tree: ast.Module, name: str) -> ast.FunctionDef | None:
    for node in tree.body:
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == name
        ):
            return node
    return None


def _rc_import_module(tree: ast.Module) -> str | None:
    """Find the alias the thin controller uses for its response_code module.

    Pattern: ``from swagger_server.response_code import X as rc``.
    Returns the submodule name ``X`` (e.g. ``quotas_controller``).
    """
    for node in tree.body:
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "swagger_server.response_code"
        ):
            for alias in node.names:
                if alias.asname == "rc":
                    return alias.name
            # Fall back to first imported name if no explicit ``as rc``.
            if node.names:
                return node.names[0].name
    return None


def _resolve_delegation(
    controller_fn: ast.FunctionDef,
) -> tuple[str | None, str | None]:
    """Inspect a thin controller fn body for a ``rc.<target>(...)`` call.

    Returns (rc_alias, target_fn_name). ``rc_alias`` is the attribute root used
    in the call (typically ``rc``); ``target_fn_name`` is the delegated function.
    """
    for node in ast.walk(controller_fn):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            value = node.func.value
            if isinstance(value, ast.Name):
                return value.id, node.func.attr
    return None, None


def _decorator_names(fn: ast.FunctionDef) -> list[str]:
    """Return the simple names of decorators applied to ``fn``."""
    names = []
    for dec in fn.decorator_list:
        if isinstance(dec, ast.Name):
            names.append(dec.id)
        elif isinstance(dec, ast.Attribute):
            names.append(dec.attr)
        elif isinstance(dec, ast.Call):
            target = dec.func
            if isinstance(target, ast.Name):
                names.append(target.id)
            elif isinstance(target, ast.Attribute):
                names.append(target.attr)
    return names


def _inbody_signals(fn: ast.FunctionDef) -> list[str]:
    """Scan a handler body for in-body authorization signals.

    Detects:
      * calls to FabricPeople role helpers (``x.is_facility_operator()``)
      * calls to known extra authz predicates (``project_is_editable_by_api_user``)
      * comparisons against IdSourceEnum token-class members
    Returns a sorted, de-duplicated list of signal labels.
    """
    signals: set[str] = set()
    for node in ast.walk(fn):
        # Method/function calls.
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr in ROLE_HELPERS:
                signals.add(func.attr)
            elif isinstance(func, ast.Name) and func.id in ROLE_HELPERS:
                signals.add(func.id)
            elif isinstance(func, ast.Attribute) and func.attr in EXTRA_AUTHZ_CALLS:
                signals.add(func.attr)
            elif isinstance(func, ast.Name) and func.id in EXTRA_AUTHZ_CALLS:
                signals.add(func.id)
        # IdSourceEnum.<MEMBER> attribute access -> token-class comparison.
        if isinstance(node, ast.Attribute) and node.attr in TOKEN_CLASS_MEMBERS:
            val = node.value
            if isinstance(val, ast.Name) and val.id == "IdSourceEnum":
                signals.add("IdSourceEnum.{0}".format(node.attr))
            elif isinstance(val, ast.Attribute) and val.attr == "IdSourceEnum":
                signals.add("IdSourceEnum.{0}".format(node.attr))
    return sorted(signals)


def _is_stub(fn: ast.FunctionDef) -> bool:
    """True when the function body is just ``return "<literal>"`` (dead stub)."""
    body = [
        n
        for n in fn.body
        if not isinstance(n, ast.Expr)
        or not isinstance(getattr(n, "value", None), ast.Constant)
        or not isinstance(n.value.value, str)
    ]
    # Strip a leading docstring expression.
    real = list(fn.body)
    if (
        real
        and isinstance(real[0], ast.Expr)
        and isinstance(real[0].value, ast.Constant)
        and isinstance(real[0].value.value, str)
    ):
        real = real[1:]
    if len(real) == 1 and isinstance(real[0], ast.Return):
        ret = real[0].value
        if isinstance(ret, ast.Constant) and isinstance(ret.value, str):
            return ret.value == STUB_RETURN_LITERAL
    return False


# ---------------------------------------------------------------------------
# Controller / handler resolution
# ---------------------------------------------------------------------------
def _controller_file_for(op_id: str) -> Path | None:
    """Locate the thin controller file that defines ``op_id``.

    The codegen convention is one ``<domain>_controller.py`` per tag; the fn
    name equals the operationId. We scan every controller file for a top-level
    function of that name (cheap; 14 files).
    """
    for py in sorted(CONTROLLERS_DIR.glob("*_controller.py")):
        tree = _module_ast(py)
        if _find_function(tree, op_id) is not None:
            return py
    return None


def build_entry(op: dict) -> dict:
    """Resolve one operation into the C5 inventory entry shape."""
    op_id = op["operationId"]
    entry = {
        "path": op["path"],
        "method": op["method"],
        "controller": None,
        "handler": None,
        "decorators": [],
        "inbody_role_check": False,
        "inbody_signals": [],
        "deprecated_stub": False,
    }

    controller_file = _controller_file_for(op_id)
    if controller_file is None:
        entry["controller"] = None
        entry["handler"] = None
        entry["notes"] = "controller function not found"
        return entry

    controller_module = "controllers.{0}".format(controller_file.stem)
    entry["controller"] = "{0}.{1}".format(controller_module, op_id)

    controller_tree = _module_ast(controller_file)
    controller_fn = _find_function(controller_tree, op_id)

    # Resolve the delegated response_code module + target function.
    rc_module = _rc_import_module(controller_tree)
    _, target_fn = _resolve_delegation(controller_fn)
    if target_fn is None:
        # Convention fallback: same-named fn in same-named response_code module.
        target_fn = op_id
    if rc_module is None:
        rc_module = controller_file.stem

    rc_file = RESPONSE_CODE_DIR / "{0}.py".format(rc_module)
    if not rc_file.exists():
        entry["handler"] = None
        entry["notes"] = "response_code module '{0}' not found".format(rc_module)
        return entry

    entry["handler"] = "response_code.{0}.{1}".format(rc_module, target_fn)

    rc_tree = _module_ast(rc_file)
    handler_fn = _find_function(rc_tree, target_fn)
    if handler_fn is None:
        entry["notes"] = "handler '{0}' not found in {1}".format(
            target_fn, rc_file.name
        )
        return entry

    # Centralized auth decorators (filtered to the known set).
    all_decorators = _decorator_names(handler_fn)
    entry["decorators"] = [d for d in all_decorators if d in AUTH_DECORATORS]

    # In-body authorization signals.
    signals = _inbody_signals(handler_fn)
    entry["inbody_signals"] = signals
    entry["inbody_role_check"] = bool(signals)

    # Deprecated dead stub.
    entry["deprecated_stub"] = _is_stub(handler_fn)

    return entry


# ---------------------------------------------------------------------------
# Output emitters
# ---------------------------------------------------------------------------
def build_inventory() -> dict:
    operations = parse_operations(SWAGGER_YAML)
    entries: dict[str, dict] = {}
    for op in operations:
        entries[op["operationId"]] = build_entry(op)

    # Deterministic ordering by operationId.
    ordered = {op_id: entries[op_id] for op_id in sorted(entries)}

    rel_source = SWAGGER_YAML.relative_to(REPO_ROOT).as_posix()
    return {
        "schema_version": SCHEMA_VERSION,
        "source": rel_source,
        "operation_count": len(ordered),
        "operations": ordered,
    }


def write_json(inventory: dict) -> None:
    JSON_OUT.write_text(
        json.dumps(inventory, indent=2, sort_keys=False, ensure_ascii=False) + "\n"
    )


def write_markdown(inventory: dict) -> None:
    lines: list[str] = []
    lines.append("# FABRIC Core API — Auth Route Inventory")
    lines.append("")
    lines.append(
        "Generated by `helper_scripts/gen_auth_inventory.py` from "
        "`{0}`. Do not hand-edit — re-run the generator.".format(inventory["source"])
    )
    lines.append("")
    lines.append(
        "This documents the **current** runtime reality (post INBODY-closure: "
        "all former INBODY gate-gaps now carry a centralized decorator). "
        "`decorators` lists the centralized auth gate(s) applied to the "
        "`response_code` handler; an empty `decorators` column with "
        "`inbody_role_check = yes` now marks an optional-auth read that uses "
        "role helpers only to enrich the response. `auth_policy.yaml` is the "
        "semantic split."
    )
    lines.append("")

    # Summary counts.
    ops = inventory["operations"]
    gated = [k for k, v in ops.items() if v["decorators"]]
    detected_inbody = [
        k
        for k, v in ops.items()
        if not v["decorators"] and v["inbody_role_check"] and not v["deprecated_stub"]
    ]
    inbody = [k for k in detected_inbody if k not in KNOWN_OPTIONAL_AUTH_ENRICH]
    optional_auth_enrich = [
        k for k in detected_inbody if k in KNOWN_OPTIONAL_AUTH_ENRICH
    ]
    public = [
        k
        for k, v in ops.items()
        if not v["decorators"]
        and not v["inbody_role_check"]
        and not v["deprecated_stub"]
    ]
    stubs = [k for k, v in ops.items() if v["deprecated_stub"]]
    lines.append("## Summary")
    lines.append("")
    lines.append("- Operations: **{0}**".format(inventory["operation_count"]))
    lines.append("- Centralized gate (decorator present): **{0}**".format(len(gated)))
    lines.append(
        "- INBODY gate gaps (no decorator, in-body authz only): **{0}**".format(
            len(inbody)
        )
    )
    lines.append(
        "- Optional-auth enrichment reads (anonymous success, richer if authed): "
        "**{0}**".format(len(optional_auth_enrich))
    )
    lines.append(
        "- No decorator and no in-body check (public/anonymous-reachable): "
        "**{0}**".format(len(public))
    )
    lines.append("- Deprecated stub(s): **{0}**".format(len(stubs)))
    lines.append("")
    if inbody:
        lines.append(
            "**INBODY gate-gap set:** "
            + ", ".join("`{0}`".format(o) for o in sorted(inbody))
        )
        lines.append("")
    if optional_auth_enrich:
        lines.append(
            "**Optional-auth enrichment reads:** "
            + ", ".join("`{0}`".format(o) for o in sorted(optional_auth_enrich))
        )
        lines.append("")
    if stubs:
        lines.append(
            "**Stub(s):** " + ", ".join("`{0}`".format(o) for o in sorted(stubs))
        )
        lines.append("")

    # Detail table.
    lines.append("## Operations")
    lines.append("")
    header = (
        "| operationId | method | path | handler | decorators | "
        "inbody_role_check | inbody_signals | deprecated_stub |"
    )
    sep = "| --- | --- | --- | --- | --- | --- | --- | --- |"
    lines.append(header)
    lines.append(sep)
    for op_id in ops:
        v = ops[op_id]
        decs = ", ".join("`{0}`".format(d) for d in v["decorators"]) or "—"
        sigs = ", ".join("`{0}`".format(s) for s in v["inbody_signals"]) or "—"
        handler = "`{0}`".format(v["handler"]) if v["handler"] else "—"
        lines.append(
            "| `{op}` | {method} | `{path}` | {handler} | {decs} | {inbody} | "
            "{sigs} | {stub} |".format(
                op=op_id,
                method=v["method"],
                path=v["path"],
                handler=handler,
                decs=decs,
                inbody="yes" if v["inbody_role_check"] else "no",
                sigs=sigs,
                stub="yes" if v["deprecated_stub"] else "no",
            )
        )
    lines.append("")
    MD_OUT.write_text("\n".join(lines))


# ---------------------------------------------------------------------------
# Self-verification against the known ground truth.
# ---------------------------------------------------------------------------
# INBODY gate-gaps: CLOSED in the behavior wave. The eight formerly-ungated ops
# (4x quotas, testbed_info_post, 3x projects_uuid_*_patch) now carry a centralized
# @login_or_token_required gate, so the detected INBODY set must be EMPTY. A
# non-empty detected_inbody now signals a regression (a gate was dropped).
KNOWN_INBODY: set[str] = set()
KNOWN_GATED_EXAMPLE = ("quotas_get", "login_or_token_required")

# Optional-auth reads: no centralized decorator, reachable anonymously with a
# SUCCESSFUL public response, but they call FabricPeople role helpers to ENRICH
# the response for authenticated callers (not to gate access). The raw AST scan
# cannot distinguish "enrich" from "gate", so these surface as ungated +
# inbody_role_check=true. They are NOT INBODY gate-gaps (those eight were closed
# in the behavior wave by adding @login_or_token_required); these stay
# optional-auth — anonymous-reachable with a SUCCESSFUL public response. The
# semantic split lives in auth_policy.yaml via the `anonymous`/`accepts` fields.
# Documented here so the self-check does not flag them as surprises.
KNOWN_OPTIONAL_AUTH_ENRICH = {
    "projects_get",
    "projects_uuid_get",
}


def self_check(inventory: dict) -> list[str]:
    """Return a list of discrepancy strings (empty == all known truth matched)."""
    problems: list[str] = []
    ops = inventory["operations"]

    if inventory["operation_count"] != 99:
        problems.append(
            "operation_count is {0}, expected 99".format(inventory["operation_count"])
        )

    # Gated example.
    gex_id, gex_dec = KNOWN_GATED_EXAMPLE
    if gex_id in ops:
        if gex_dec not in ops[gex_id]["decorators"]:
            problems.append(
                "{0} missing expected decorator {1} (got {2})".format(
                    gex_id, gex_dec, ops[gex_id]["decorators"]
                )
            )
    else:
        problems.append("{0} not in inventory".format(gex_id))

    # INBODY set: detected = ungated + in-body role check + not a stub.
    # The optional-auth enrich reads are excluded — they have in-body role
    # helpers but are anonymous-reachable with a successful response, so they
    # are not part of the plan's INBODY gate-gap set.
    detected_inbody = {
        k
        for k, v in ops.items()
        if not v["decorators"]
        and v["inbody_role_check"]
        and not v["deprecated_stub"]
        and k not in KNOWN_OPTIONAL_AUTH_ENRICH
    }
    missing = KNOWN_INBODY - detected_inbody
    extra = detected_inbody - KNOWN_INBODY
    if missing:
        problems.append(
            "INBODY: expected but not detected: {0}".format(sorted(missing))
        )
    if extra:
        problems.append("INBODY: detected but unexpected: {0}".format(sorted(extra)))

    # Confirm the optional-auth enrich reads were actually detected as ungated
    # with in-body role helpers (guards against silent regressions in either
    # the spec or the handler bodies).
    for k in sorted(KNOWN_OPTIONAL_AUTH_ENRICH):
        if k not in ops:
            problems.append("optional-auth read {0} not in inventory".format(k))
        elif ops[k]["decorators"]:
            problems.append(
                "optional-auth read {0} unexpectedly gated by {1}".format(
                    k, ops[k]["decorators"]
                )
            )

    # Stub: removed from the contract in the behavior wave. Guard against a
    # regression that reintroduces a deprecated stub handler.
    stubs = [k for k, v in ops.items() if v["deprecated_stub"]]
    if stubs:
        problems.append("unexpected deprecated stub(s): {0}".format(sorted(stubs)))

    return problems


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Run self-verification only; do not write output files.",
    )
    args = parser.parse_args()

    inventory = build_inventory()
    problems = self_check(inventory)

    if args.check:
        if problems:
            print("SELF-CHECK FAILED:")
            for p in problems:
                print("  - {0}".format(p))
            return 1
        print(
            (
                "SELF-CHECK PASSED: {0} ops, no INBODY gaps + gated example + "
                "no stubs all match."
            ).format(
                inventory["operation_count"]
            )
        )
        return 0

    write_json(inventory)
    write_markdown(inventory)
    print("Wrote {0}".format(JSON_OUT.relative_to(REPO_ROOT).as_posix()))
    print("Wrote {0}".format(MD_OUT.relative_to(REPO_ROOT).as_posix()))
    print("Operations: {0}".format(inventory["operation_count"]))

    if problems:
        print("WARNING — self-check discrepancies (inspect before trusting):")
        for p in problems:
            print("  - {0}".format(p))
        return 2
    print(
        "Self-check: known ground truth reproduced (no INBODY gaps, gated example, no stubs)."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
