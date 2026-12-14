"""People-read policy <-> handler signal pins (step 17d-0).

17d-0 scoped the seven people reads for the FastAPI port and found that
``auth_policy.yaml`` claimed grants the handlers do not have (a
facility-operator/viewer arm on ``people_services_auth_get`` that has no
branch in the code) and omitted role helpers the handlers do call (the
ENRICH-not-gate ``is_facility_operator()``/``is_facility_viewer()`` reads on
``people_get`` and ``people_uuid_get``, which the ``projects_get`` convention
records under ``roles``). The policy was corrected to the code; this module
makes "policy <=> code" mechanical for those seven ops so it cannot drift
back silently in either direction.

What is pinned, per op, by walking the AST of the handler named in the policy
entry's ``handler:`` field (the same approach ``gen_auth_inventory.py`` uses,
re-derived here rather than read from its output so this pin does not depend on
the committed inventory being fresh):

  * ``roles`` facility-operators / facility-viewers  <=>  a call to
    ``.is_facility_operator()`` / ``.is_facility_viewer()`` in the body
  * ``token_classes`` storage_operator / services   <=>  a reference to
    ``IdSourceEnum.STORAGE_OPERATOR`` / ``IdSourceEnum.SERVICES`` or to the
    literal id-source string (``'token-storage-operator'`` / ``'token-services'``)
  * ``ownership`` self  <=>  a comparison of the caller with the requested
    identity: ``api_user.uuid == <name>`` or ``<name> [not] in api_user_subs``
    (the exact shape each op uses is pinned too)
  * for the four cookie-only option lists: ``accepts == [VouchSession]`` and no
    ``.query`` attribute access in the body (what makes them trivially portable)

``runtime_gate`` <=> decorator is deliberately NOT repeated here; the drift
suite already pins it for every op (``test_runtime_gate_matches_inventory_decorator``).

Like the other governance pins this needs no database and boots no Flask app:
it parses ``auth_policy.yaml`` and ``people_controller.py`` and nothing else.
The source and policy readers are module-level functions so a mutation check
can feed a modified source string or policy dict without touching the real
files.

Run:
    uv run pytest -q server/swagger_server/test/test_people_policy_handler_signals.py
"""

from __future__ import absolute_import

import ast
import functools
import os

import pytest


def _load_harness():
    """Import _harness_util resiliently (same fallback as the drift suite)."""
    try:
        from swagger_server.test import _harness_util as h  # noqa: WPS433

        return h
    except Exception:  # pragma: no cover - env-dependent fallback
        import importlib.util

        path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "_harness_util.py"
        )
        spec = importlib.util.spec_from_file_location("_17d_harness_util", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


_h = _load_harness()

# .../server/swagger_server/test -> .../server/swagger_server
_SWAGGER_SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# ---------------------------------------------------------------------------
# The seven people reads scoped at 17d-0, with the reading of the code that
# the corrected policy was written to. A policy edit that disagrees with the
# code fails the policy<->code leg; a code edit that disagrees with this table
# fails the snapshot leg, so a deliberate change has to touch all three.
# ---------------------------------------------------------------------------

ROLE_HELPER_TO_ROLE = {
    "is_facility_operator": "facility-operators",
    "is_facility_viewer": "facility-viewers",
}

# IdSourceEnum member -> policy token class, plus the literal enum values
# (vouch_utils.IdSourceEnum) so a handler comparing against the string is
# detected the same as one comparing against the enum attribute.
TOKEN_CLASS_MEMBER_TO_CLASS = {
    "STORAGE_OPERATOR": "storage_operator",
    "SERVICES": "services",
}
TOKEN_CLASS_LITERAL_TO_CLASS = {
    "token-storage-operator": "storage_operator",
    "token-services": "services",
}

OWNERSHIP_SHAPE_UUID_EQ = "api_user.uuid == uuid"
OWNERSHIP_SHAPE_SUB_MEMBERSHIP = "sub not in api_user_subs"

PEOPLE_READ_SNAPSHOT = {
    "people_get": {
        "roles": {"facility-operators", "facility-viewers"},  # :108, ENRICH
        "token_classes": {"storage_operator"},  # :64, W1b exact-match arm
        "ownership_shapes": set(),  # 17d-0: no self arm
        "cookie_only_option_list": False,
    },
    "people_uuid_get": {
        "roles": {"facility-operators", "facility-viewers"},  # :343, ENRICH
        "token_classes": set(),
        "ownership_shapes": {OWNERSHIP_SHAPE_UUID_EQ},  # :343, as_self arm
        "cookie_only_option_list": False,
    },
    "people_preferences_get": {
        "roles": set(),
        "token_classes": set(),
        "ownership_shapes": set(),
        "cookie_only_option_list": True,
    },
    "people_profile_otheridentity_types_get": {
        "roles": set(),
        "token_classes": set(),
        "ownership_shapes": set(),
        "cookie_only_option_list": True,
    },
    "people_profile_preferences_get": {
        "roles": set(),
        "token_classes": set(),
        "ownership_shapes": set(),
        "cookie_only_option_list": True,
    },
    "people_profile_personalpage_types_get": {
        "roles": set(),
        "token_classes": set(),
        "ownership_shapes": set(),
        "cookie_only_option_list": True,
    },
    "people_services_auth_get": {
        "roles": set(),  # 17d-0: the facop/viewer grant was removed, :266-270
        "token_classes": {"services"},  # :268
        "ownership_shapes": {OWNERSHIP_SHAPE_SUB_MEMBERSHIP},  # :268
        "cookie_only_option_list": False,
    },
}

PEOPLE_READ_OPS = sorted(PEOPLE_READ_SNAPSHOT)


# ---------------------------------------------------------------------------
# Readers (module-level so a mutation check can monkeypatch them)
# ---------------------------------------------------------------------------


@functools.lru_cache(maxsize=None)
def _policy_ops():
    return _h.policy_operations(_h.load_policy())


def _read_handler_source(module_path):
    """Return the source text of the response_code module at ``module_path``."""
    with open(module_path, "r") as fh:
        return fh.read()


def _handler_location(policy_entry):
    """Resolve ``handler: response_code.<module>.<fn>`` to (file path, fn name)."""
    handler = policy_entry.get("handler") or ""
    parts = handler.split(".")
    assert len(parts) == 3 and parts[0] == "response_code", (
        "handler %r is not of the form response_code.<module>.<fn>" % handler
    )
    module_path = os.path.join(_SWAGGER_SERVER_DIR, parts[0], parts[1] + ".py")
    return module_path, parts[2]


def _find_function(tree, name):
    for node in tree.body:
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == name
        ):
            return node
    return None


def _is_api_user_uuid(node):
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "uuid"
        and isinstance(node.value, ast.Name)
        and node.value.id == "api_user"
    )


def _handler_signals(source_text, fn_name):
    """AST-derive the authz signals of ``fn_name`` from ``source_text``.

    Returns a dict with the same keys as ``PEOPLE_READ_SNAPSHOT`` entries,
    except ``cookie_only_option_list`` is replaced by ``db_access`` (whether
    the body touches a ``.query`` attribute).
    """
    tree = ast.parse(source_text)
    fn = _find_function(tree, fn_name)
    assert fn is not None, "handler %r not found in source" % fn_name

    roles = set()
    token_classes = set()
    ownership_shapes = set()
    db_access = False

    for node in ast.walk(fn):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            role = ROLE_HELPER_TO_ROLE.get(node.func.attr)
            if role:
                roles.add(role)
        if isinstance(node, ast.Attribute):
            if node.attr == "query":
                db_access = True
            if (
                node.attr in TOKEN_CLASS_MEMBER_TO_CLASS
                and isinstance(node.value, ast.Name)
                and node.value.id == "IdSourceEnum"
            ):
                token_classes.add(TOKEN_CLASS_MEMBER_TO_CLASS[node.attr])
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            literal_class = TOKEN_CLASS_LITERAL_TO_CLASS.get(node.value)
            if literal_class:
                token_classes.add(literal_class)
        if isinstance(node, ast.Compare):
            operands = [node.left] + list(node.comparators)
            # api_user.uuid == <name>  (either side)
            if any(_is_api_user_uuid(o) for o in operands) and any(
                isinstance(o, ast.Name) for o in operands
            ):
                if any(isinstance(op, (ast.Eq, ast.NotEq)) for op in node.ops):
                    ownership_shapes.add(OWNERSHIP_SHAPE_UUID_EQ)
            # <name> [not] in api_user_subs
            if any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops) and any(
                isinstance(o, ast.Name) and o.id == "api_user_subs"
                for o in node.comparators
            ):
                ownership_shapes.add(OWNERSHIP_SHAPE_SUB_MEMBERSHIP)

    return {
        "roles": roles,
        "token_classes": token_classes,
        "ownership_shapes": ownership_shapes,
        "db_access": db_access,
    }


def _signals_for(op_id):
    """(policy entry, AST-derived handler signals) for ``op_id``."""
    pol = _policy_ops().get(op_id)
    assert pol is not None, "%s: missing from auth_policy.yaml" % op_id
    module_path, fn_name = _handler_location(pol)
    return pol, _handler_signals(_read_handler_source(module_path), fn_name)


def _policy_any_of(policy_entry, field):
    return set((policy_entry.get(field) or {}).get("anyOf") or [])


# ---------------------------------------------------------------------------
# Pins
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("op_id", PEOPLE_READ_OPS)
def test_roles_match_handler_role_helpers(op_id):
    """policy.roles facop/viewer <=> .is_facility_operator()/.is_facility_viewer() in the body."""
    pol, found = _signals_for(op_id)
    policy_roles = _policy_any_of(pol, "roles") & set(ROLE_HELPER_TO_ROLE.values())
    assert policy_roles == found["roles"], (
        "%s: policy.roles=%r but handler %s calls role helpers for %r "
        "(claimed-but-absent=%r, present-but-unrecorded=%r)"
        % (
            op_id,
            sorted(policy_roles),
            pol.get("handler"),
            sorted(found["roles"]),
            sorted(policy_roles - found["roles"]),
            sorted(found["roles"] - policy_roles),
        )
    )
    assert found["roles"] == PEOPLE_READ_SNAPSHOT[op_id]["roles"], (
        "%s: handler role helpers %r differ from the 17d-0 snapshot %r"
        % (op_id, sorted(found["roles"]), sorted(PEOPLE_READ_SNAPSHOT[op_id]["roles"]))
    )


@pytest.mark.parametrize("op_id", PEOPLE_READ_OPS)
def test_token_classes_match_handler_id_source_signal(op_id):
    """policy.token_classes <=> IdSourceEnum.<MEMBER> / literal id-source in the body."""
    pol, found = _signals_for(op_id)
    policy_classes = _policy_any_of(pol, "token_classes")
    assert policy_classes == found["token_classes"], (
        "%s: policy.token_classes=%r but handler %s references id-source signals "
        "for %r (claimed-but-absent=%r, present-but-unrecorded=%r)"
        % (
            op_id,
            sorted(policy_classes),
            pol.get("handler"),
            sorted(found["token_classes"]),
            sorted(policy_classes - found["token_classes"]),
            sorted(found["token_classes"] - policy_classes),
        )
    )
    assert found["token_classes"] == PEOPLE_READ_SNAPSHOT[op_id]["token_classes"], (
        "%s: handler token-class signals %r differ from the 17d-0 snapshot %r"
        % (
            op_id,
            sorted(found["token_classes"]),
            sorted(PEOPLE_READ_SNAPSHOT[op_id]["token_classes"]),
        )
    )


@pytest.mark.parametrize("op_id", PEOPLE_READ_OPS)
def test_ownership_self_matches_handler_identity_comparison(op_id):
    """policy.ownership self <=> api_user.uuid == uuid / sub in api_user_subs in the body."""
    pol, found = _signals_for(op_id)
    policy_self = "self" in _policy_any_of(pol, "ownership")
    handler_self = bool(found["ownership_shapes"])
    assert policy_self == handler_self, (
        "%s: policy.ownership self=%r but handler %s %s a caller-identity comparison "
        "(shapes found=%r)"
        % (
            op_id,
            policy_self,
            pol.get("handler"),
            "contains" if handler_self else "lacks",
            sorted(found["ownership_shapes"]),
        )
    )
    assert (
        found["ownership_shapes"] == PEOPLE_READ_SNAPSHOT[op_id]["ownership_shapes"]
    ), "%s: handler ownership shapes %r differ from the 17d-0 snapshot %r" % (
        op_id,
        sorted(found["ownership_shapes"]),
        sorted(PEOPLE_READ_SNAPSHOT[op_id]["ownership_shapes"]),
    )


@pytest.mark.parametrize("op_id", PEOPLE_READ_OPS)
def test_cookie_only_option_lists_are_static(op_id):
    """The four option lists: accepts == [VouchSession] and no .query in the body.

    Everything else in the slice accepts a bearer and reads the database; that
    split is what makes the option lists trivially portable, so it is pinned
    in both directions.
    """
    pol, found = _signals_for(op_id)
    is_option_list = PEOPLE_READ_SNAPSHOT[op_id]["cookie_only_option_list"]
    accepts = list(pol.get("accepts") or [])
    if is_option_list:
        assert accepts == ["VouchSession"], (
            "%s: policy.accepts=%r, expected the cookie-only [VouchSession] for a "
            "static option list" % (op_id, accepts)
        )
        assert not found["db_access"], (
            "%s: handler %s touches a .query attribute; a static option list must "
            "make no DB access" % (op_id, pol.get("handler"))
        )
    else:
        assert accepts == ["VouchSession", "FabricBearer"], (
            "%s: policy.accepts=%r, expected [VouchSession, FabricBearer] for a "
            "cookie-or-bearer people read" % (op_id, accepts)
        )
        assert found["db_access"], (
            "%s: handler %s makes no .query access; a people read is expected to "
            "hit the database (did the handler move to a helper?)"
            % (op_id, pol.get("handler"))
        )
