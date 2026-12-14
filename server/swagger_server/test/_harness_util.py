"""Shared helpers for the auth-governance test harness (agent G3).

Pure-stdlib + PyYAML loaders for the three governance artifacts that the drift
and structural suites cross-check:

  * server/swagger_server/swagger/swagger.yaml   (OpenAPI 3.0.0 spec, G2)
  * server/swagger_server/auth_policy.yaml        (C2 policy, G1)
  * server/swagger_server/auth_inventory.json     (C5 inventory, G1)

These helpers import cleanly with NO database and NO running app, so they are
safe to use from both nose (``uv run nosetests``) and pytest, and from the
golden / schemathesis harnesses for path discovery.
"""

from __future__ import absolute_import

import importlib.util
import json
import os

import yaml

# ---------------------------------------------------------------------------
# Paths (resolved relative to this file so they work regardless of cwd)
# ---------------------------------------------------------------------------

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
# .../server/swagger_server/test -> .../server/swagger_server
_SWAGGER_SERVER_DIR = os.path.dirname(_THIS_DIR)
# .../server/swagger_server -> repo root
_REPO_ROOT = os.path.dirname(os.path.dirname(_SWAGGER_SERVER_DIR))

SWAGGER_YAML_PATH = os.path.join(_SWAGGER_SERVER_DIR, "swagger", "swagger.yaml")
AUTH_POLICY_PATH = os.path.join(_SWAGGER_SERVER_DIR, "auth_policy.yaml")
AUTH_INVENTORY_PATH = os.path.join(_SWAGGER_SERVER_DIR, "auth_inventory.json")
GOLDEN_DIR = os.path.join(_THIS_DIR, "golden")

# HTTP methods recognized as operations inside an OpenAPI path item.
_HTTP_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")

# The single auth decorator names that count as a runtime gate. Anything else
# applied to a handler is not an authentication gate for drift purposes.
AUTH_DECORATORS = ("login_required", "login_or_token_required", "secret_required")

# Expected operation count: 85 after the /admin/email/templates +
# /admin/email/outbox wave (step 10d) added 9 operations; was 76 after the
# /admin/tasks + /admin/task-runs wave (step 8c-2) added 6; was 70 after the
# deprecated stub was removed from the contract in the INBODY-closure
# behavior wave (was 71).
EXPECTED_OPERATION_COUNT = 99

# The deprecated stub operationId removed from the contract; tracked so the
# drift suite can assert it never reappears.
REMOVED_STUB_OPERATION_ID = "people_uuid_project_lead_approved_patch"


# ---------------------------------------------------------------------------
# Loaders
# ---------------------------------------------------------------------------


def load_swagger():
    """Return the parsed OpenAPI spec dict from swagger.yaml."""
    with open(SWAGGER_YAML_PATH, "r") as fh:
        return yaml.safe_load(fh)


def load_policy():
    """Return the parsed auth_policy.yaml dict."""
    with open(AUTH_POLICY_PATH, "r") as fh:
        return yaml.safe_load(fh)


def load_inventory():
    """Return the parsed auth_inventory.json dict."""
    with open(AUTH_INVENTORY_PATH, "r") as fh:
        return json.load(fh)


def build_runtime_inventory_from_code():
    """Regenerate the auth inventory from swagger/controllers/handlers.

    This imports the generator by file path so the drift suite compares policy
    against current runtime source, not only against the committed JSON artifact.
    The generator itself does pure file/AST parsing and imports no app code.
    """
    path = os.path.join(_REPO_ROOT, "helper_scripts", "gen_auth_inventory.py")
    spec = importlib.util.spec_from_file_location("_gen_auth_inventory_for_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.build_inventory()


# ---------------------------------------------------------------------------
# Swagger introspection
# ---------------------------------------------------------------------------


def iter_swagger_operations(spec=None):
    """Yield (operation_id, path, method, operation_dict) for every operation.

    Walks paths -> {method: operation} and skips any path-item that is not an
    HTTP method (e.g. ``parameters``). Only operations carrying an
    ``operationId`` are yielded.
    """
    if spec is None:
        spec = load_swagger()
    for path, path_item in (spec.get("paths") or {}).items():
        if not isinstance(path_item, dict):
            continue
        for method, op in path_item.items():
            if method.lower() not in _HTTP_METHODS:
                continue
            if not isinstance(op, dict):
                continue
            op_id = op.get("operationId")
            if op_id:
                yield op_id, path, method.lower(), op


def swagger_operation_map(spec=None):
    """Return {operationId: operation_dict} for every operation in the spec."""
    return {op_id: op for op_id, _p, _m, op in iter_swagger_operations(spec)}


def swagger_operation_ids(spec=None):
    """Return the set of operationIds present in the spec."""
    return {op_id for op_id, _p, _m, _op in iter_swagger_operations(spec)}


def required_path_params(path):
    """Return the list of templated path parameters (``{name}``) in a path."""
    out = []
    buf = None
    for ch in path:
        if ch == "{":
            buf = ""
        elif ch == "}" and buf is not None:
            out.append(buf)
            buf = None
        elif buf is not None:
            buf += ch
    return out


# ---------------------------------------------------------------------------
# Policy / inventory introspection
# ---------------------------------------------------------------------------


def policy_operations(policy=None):
    """Return the {operationId: entry} mapping from auth_policy.yaml."""
    if policy is None:
        policy = load_policy()
    return policy.get("operations") or {}


def inventory_operations(inventory=None):
    """Return the {operationId: entry} mapping from auth_inventory.json."""
    if inventory is None:
        inventory = load_inventory()
    return inventory.get("operations") or {}


def runtime_gate_from_inventory(inv_entry):
    """Return the single auth decorator applied, or "" when none.

    Looks for any of AUTH_DECORATORS in the inventory ``decorators`` list. The
    inventory records at most one such gate per operation; if more than one
    were present this returns the first matched (deterministic by decl order).
    """
    for dec in inv_entry.get("decorators", []) or []:
        if dec in AUTH_DECORATORS:
            return dec
    return ""


def is_inbody_gap(policy_entry):
    """True when the policy entry's notes flag it as a documented INBODY gap."""
    notes = policy_entry.get("notes") or ""
    return "INBODY" in notes.upper()


# ---------------------------------------------------------------------------
# Expected OpenAPI security block from a policy entry (frozen rule, mirrors G2)
# ---------------------------------------------------------------------------


def expected_security(policy_entry):
    """Compute the OpenAPI ``security`` array a policy entry implies.

    Frozen rule (identical to how G2 generated the spec):

      anonymous==true  & accepts==[]        -> []
      anonymous==true  & accepts non-empty  -> [{}] + [{s: []} for s in accepts]
      anonymous==false                      -> [{s: []} for s in accepts]

    Order of ``accepts`` is preserved.
    """
    accepts = policy_entry.get("accepts") or []
    anonymous = bool(policy_entry.get("anonymous"))
    schemes = [{s: []} for s in accepts]
    if anonymous:
        if not accepts:
            return []
        return [{}] + schemes
    return schemes


# ---------------------------------------------------------------------------
# Expected x-fabric-authz from a policy entry (snake -> camel, frozen mapping)
# ---------------------------------------------------------------------------


def expected_x_fabric_authz(policy_entry):
    """Compute the ``x-fabric-authz`` block a policy entry implies.

    Field mapping (snake_case policy -> camelCase extension):
      anonymous       -> anonymous
      roles           -> roles            (present iff policy.roles is non-null)
      ownership       -> ownership        (present iff policy.ownership non-null)
      token_classes   -> tokenClasses     (present iff non-null)
      side_effects.calls_comanage  -> sideEffects.callsComanage
      side_effects.writes_database  -> sideEffects.writesDatabase
      side_effects.sends_email      -> sideEffects.sendsEmail
    """
    out = {"anonymous": bool(policy_entry.get("anonymous"))}
    roles = policy_entry.get("roles")
    if roles is not None:
        out["roles"] = roles
    ownership = policy_entry.get("ownership")
    if ownership is not None:
        out["ownership"] = ownership
    token_classes = policy_entry.get("token_classes")
    if token_classes is not None:
        out["tokenClasses"] = token_classes
    se = policy_entry.get("side_effects") or {}
    out["sideEffects"] = {
        "callsComanage": bool(se.get("calls_comanage")),
        "writesDatabase": bool(se.get("writes_database")),
        "sendsEmail": bool(se.get("sends_email")),
    }
    return out


def referenced_security_schemes(spec=None):
    """Return the set of securityScheme names referenced by any op's security."""
    names = set()
    for _op_id, _p, _m, op in iter_swagger_operations(spec):
        for requirement in op.get("security") or []:
            for scheme_name in requirement.keys():
                names.add(scheme_name)
    return names
