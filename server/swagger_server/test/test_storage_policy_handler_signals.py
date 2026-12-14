"""Storage policy <-> handler signal pins (step 17e-0).

17e-0 scopes the six storage operations for the FastAPI port -- the first
step-17 domain with writes (``storage_post``, ``storage_uuid_patch``,
``storage_uuid_delete``). ``test_people_policy_handler_signals`` made
"policy <=> code" mechanical for the seven people reads; this module does the
same for storage, and adds the two signals a write domain needs that a read
domain never did:

  * ``side_effects.writes_database``  <=>  the COUNT of ``db.session.commit()``
    call sites reachable from the handler -- the handler body plus every
    ``storage_utils`` helper it calls (``create_storage_allocation_from_api``
    commits twice itself and calls ``update_storage_site_list``, which commits
    once per added and once per removed site). A policy ``true`` with zero
    reachable commits, or a ``false`` with any, fails; the count itself is
    frozen so a commit added or removed anywhere in the closure is a visible
    change, not a silent one.
  * the W7 seam rule (``docs/step17-w7-evidence.md`` §2: no remote I/O
    interleaved with session writes) does not bite literally here: NO storage
    handler, nor any helper in its MODULE-LOCAL closure (bare-name calls into
    ``storage_controller`` siblings and ``storage_utils``; calls into other
    modules such as ``people_utils.get_person_by_login_claims`` are not
    walked), calls COmanage, the domain-event producer, the job queue or SMTP.
    Pinned by name over that closure, and by import over the two modules, so
    the first remote call added to the write path fails this before it
    reaches a tier.

Per op, by walking the AST of the handler named in the policy entry's
``handler:`` field (the ``gen_auth_inventory.py`` approach, re-derived):

  * ``roles`` facility-operators / facility-viewers  <=>  ``.is_facility_operator()``
    / ``.is_facility_viewer()`` in the body
  * ``token_classes`` storage_operator / readonly / services  <=>
    ``IdSourceEnum.STORAGE_OPERATOR`` / ``READONLY`` / ``SERVICES`` (or the
    literal id-source string) in the body
  * ``ownership`` project-member  <=>  ``api_user in <prj>.project_creators |
    project_members | project_owners`` membership tests (the exact collection
    set is pinned: the policy word "member" covers all three)
  * ``token_classes`` readonly / services on a READ  <=>  the
    ``reader_token_sources`` promotion block (first facility operator stands
    in for the token) -- and its ABSENCE on every write (the step-13 / W1b
    privilege fix, ``test_storage_token_privilege``)
  * the ``api_user.active`` check, and whether ``is_storage_operator`` bypasses
    it: the one place the six ops disagree is ``storage_uuid_get``, which has
    no storage_operator branch. At 17e-0 ``storage_post`` tail-called it for
    its 200 body (drift D2); 17e-1 corrected that on the WRITE side --
    ``storage_post`` builds the body itself through the module-level
    ``_storage_one_from_row`` -- so no op's closure may reach a decorated
    sibling (pinned below), and ``storage_uuid_get`` keeps no bypass.
  * the per-op CLOSURE (every module-local function reached by a bare-name
    call) is a snapshot fact, so a tail call into a sibling handler, a new
    helper or a dropped one is a visible change.
  * the five 17e-1 corrections, as AST facts (last section): the shared body
    builder, ``site_list`` None -> ``[]``, the tolerant detach that logs
    through ``consoleLogger.error``, the actor uuid stored as given, and the
    ``(volume_name, id)`` ordering plus the ``StorageSites.id`` relationship
    order. ``test_storage_write_fixes`` pins the same five behaviourally.

``runtime_gate`` <=> decorator is NOT repeated (the drift suite pins it).

Like the other governance pins this needs no database and boots no Flask app:
it parses ``auth_policy.yaml``, ``storage_controller.py`` and
``storage_utils.py`` and nothing else. The readers are module-level so a
mutation check can feed a modified source string or policy dict.

Run:
    uv run pytest -q server/swagger_server/test/test_storage_policy_handler_signals.py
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
        spec = importlib.util.spec_from_file_location("_17e_harness_util", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


_h = _load_harness()

# .../server/swagger_server/test -> .../server/swagger_server
_SWAGGER_SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_RESPONSE_CODE_DIR = os.path.join(_SWAGGER_SERVER_DIR, "response_code")
_STORAGE_UTILS_PATH = os.path.join(_RESPONSE_CODE_DIR, "storage_utils.py")
_STORAGE_MODEL_PATH = os.path.join(
    _SWAGGER_SERVER_DIR, "database", "models", "storage.py"
)

# ---------------------------------------------------------------------------
# Vocabulary: handler signal -> policy word
# ---------------------------------------------------------------------------

ROLE_HELPER_TO_ROLE = {
    "is_facility_operator": "facility-operators",
    "is_facility_viewer": "facility-viewers",
}

TOKEN_CLASS_MEMBER_TO_CLASS = {
    "STORAGE_OPERATOR": "storage_operator",
    "READONLY": "readonly",
    "SERVICES": "services",
}
TOKEN_CLASS_LITERAL_TO_CLASS = {
    "token-storage-operator": "storage_operator",
    "token-readonly": "readonly",
    "token-services": "services",
}

# the three project collections a "project-member" test may range over
PROJECT_MEMBERSHIP_COLLECTIONS = {
    "project_creators",
    "project_members",
    "project_owners",
}

# the promotion block: `reader_token_sources = (...)` then a FabricRoles query
# for the facility-operators COU
PROMOTION_BLOCK_NAME = "reader_token_sources"

# remote I/O and side-effect producers that must never appear in the storage
# closure (the W7 seam rule has nothing to cut here, and must stay that way)
FORBIDDEN_CALL_NAMES = {
    "emit_domain_event",
    "emit_domain_event_idempotent",
    "enqueue_job",
    "core_api_send_email",
    "send_message",
    "sendmail",
    "create_comanage_role",
    "delete_comanage_role",
    "update_comanage_role",
    "run_comanage_saga",
}
FORBIDDEN_IMPORT_MODULES = {
    "swagger_server.response_code.comanage_utils",
    "swagger_server.response_code.events_utils",
    "swagger_server.response_code.email_outbox_utils",
    "swagger_server.response_code.job_queue_utils",
    "swagger_server.response_code.registry_client",
    "swagger_server.response_code.operations_utils",
    "smtplib",
    "requests",
    "httpx",
    "urllib.request",
}

# ---------------------------------------------------------------------------
# The 17e-0 reading of the code. A policy edit that disagrees with the code
# fails the policy<->code leg; a code edit that disagrees with this table
# fails the snapshot leg, so a deliberate change has to touch all three.
#
# Line numbers are storage_controller.py / storage_utils.py at 17e-0.
# ---------------------------------------------------------------------------

STORAGE_SNAPSHOT = {
    "storage_get": {
        "roles": {"facility-operators"},  # :136 -- NO viewer call (policy drift, 17e-0)
        "token_classes": {"readonly", "services", "storage_operator"},  # :97, :101
        "membership_collections": PROJECT_MEMBERSHIP_COLLECTIONS,  # :136
        "promotion_block": True,  # :101-108
        "active_check": True,  # :110
        "storage_operator_bypasses_active_check": True,  # :110, bound at :97
        "storage_operator_bypasses_membership_test": True,  # :136 `is_storage_operator or ...`
        "db_access": True,
        "direct_commits": 0,
        "helper_commits": {},
        "closure": ["storage_get"],
    },
    "storage_post": {
        "roles": {"facility-operators"},  # :208
        "token_classes": {"storage_operator"},  # :206
        "membership_collections": set(),
        "promotion_block": False,  # removed by the step-13 privilege fix
        "active_check": True,  # :208
        "storage_operator_bypasses_active_check": True,  # :208, bound at :206
        "storage_operator_bypasses_membership_test": False,  # no membership test
        "db_access": True,
        "direct_commits": 1,  # :237
        # storage_utils.py :102 :107 and, via update_storage_site_list, :133 :141
        "helper_commits": {
            "create_storage_allocation_from_api": 2,
            "update_storage_site_list": 2,
        },
        # 17e-1: _storage_one_from_row replaced the tail call to storage_uuid_get
        "closure": [
            "_actor_uuid_and_label",
            "_storage_one_from_row",
            "create_storage_allocation_from_api",
            "storage_post",
            "update_storage_site_list",
        ],
    },
    "storage_sites_get": {
        "roles": set(),
        "token_classes": set(),
        "membership_collections": set(),
        "promotion_block": False,
        "active_check": False,  # no person is resolved at all
        # vacuous for this op (False == False): nothing here to bypass
        "storage_operator_bypasses_active_check": False,
        "storage_operator_bypasses_membership_test": False,
        "db_access": False,  # STORAGE_SITES is a static option list
        "direct_commits": 0,
        "helper_commits": {},
        "closure": ["storage_sites_get"],
    },
    "storage_uuid_delete": {
        "roles": {"facility-operators"},  # :307
        "token_classes": {"storage_operator"},  # :305
        "membership_collections": set(),
        "promotion_block": False,
        "active_check": True,  # :307
        "storage_operator_bypasses_active_check": True,  # :307, bound at :305
        "storage_operator_bypasses_membership_test": False,
        "db_access": True,
        "direct_commits": 2,  # :322 (project unlink), :329 (delete)
        "helper_commits": {"update_storage_site_list": 2},  # :317 flushes the site list
        "closure": [
            "_actor_uuid_and_label",
            "storage_uuid_delete",
            "update_storage_site_list",
        ],
    },
    "storage_uuid_get": {
        "roles": {"facility-operators"},  # :390 -- NO viewer call (policy drift, 17e-0)
        "token_classes": {"readonly", "services"},  # :368 -- no STORAGE_OPERATOR branch
        "membership_collections": PROJECT_MEMBERSHIP_COLLECTIONS,  # :390
        "promotion_block": True,  # :368-375
        "active_check": True,  # :377
        # no bypass, and none wanted: D2 was corrected on the write side at
        # 17e-1 (storage_post no longer tail-calls this op), so the token's
        # empty FabricPeople (active=None) is still 403'd on a direct GET
        "storage_operator_bypasses_active_check": False,
        # :390 has the membership `or` but no is_storage_operator Name in it
        "storage_operator_bypasses_membership_test": False,
        "db_access": True,
        "direct_commits": 0,
        "helper_commits": {},
        "closure": [
            "_storage_one_from_row",
            "storage_uuid_get",
        ],  # 17e-1 shared builder
    },
    "storage_uuid_patch": {
        "roles": {"facility-operators"},  # :445
        "token_classes": {"storage_operator"},  # :443
        "membership_collections": set(),
        "promotion_block": False,
        "active_check": True,  # :445
        "storage_operator_bypasses_active_check": True,  # :445, bound at :443
        "storage_operator_bypasses_membership_test": False,
        "db_access": True,
        "direct_commits": 5,  # :461 active, :483 expires_on, :501 site_list, :517 volume_name, :539 volume_size_gb
        "helper_commits": {"update_storage_site_list": 2},  # :500
        "closure": [
            "_actor_uuid_and_label",
            "storage_uuid_patch",
            "update_storage_site_list",
        ],
    },
}

STORAGE_OPS = sorted(STORAGE_SNAPSHOT)
STORAGE_READ_OPS = ["storage_get", "storage_sites_get", "storage_uuid_get"]
STORAGE_WRITE_OPS = ["storage_post", "storage_uuid_delete", "storage_uuid_patch"]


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


def _module_functions(tree):
    return {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _module_imports(tree):
    """Every module name an ``import`` / ``from ... import`` names."""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def _is_api_user_attr(node, attr):
    return (
        isinstance(node, ast.Attribute)
        and node.attr == attr
        and isinstance(node.value, ast.Name)
        and node.value.id == "api_user"
    )


def _is_db_session_commit(call):
    return ast.unparse(call.func) == "db.session.commit"


BYPASS_NAME = "is_storage_operator"
_STORAGE_OPERATOR_VALUE = "IdSourceEnum.STORAGE_OPERATOR.value"


def _is_storage_operator_compare(node):
    """``id_source == IdSourceEnum.STORAGE_OPERATOR.value`` (either side)."""
    if not (
        isinstance(node, ast.Compare)
        and len(node.ops) == 1
        and isinstance(node.ops[0], ast.Eq)
    ):
        return False
    rendered = {ast.unparse(node.left), ast.unparse(node.comparators[0])}
    return rendered == {"id_source", _STORAGE_OPERATOR_VALUE}


def _is_not_storage_operator(node):
    return (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.Not)
        and isinstance(node.operand, ast.Name)
        and node.operand.id == BYPASS_NAME
    )


def _body_signals(fn):
    """The authz signals of one function body (no call-following)."""
    roles = set()
    token_classes = set()
    membership = set()
    promotion_block = False
    db_access = False
    direct_commits = 0
    active_nodes = []  # every `not api_user.active` in the body
    guarded_active_nodes = set()  # ids of those beside `not is_storage_operator`
    bypass_bound = (
        None  # is_storage_operator bound to the enum Compare (None: never assigned)
    )
    membership_bypass_or = False

    for node in ast.walk(fn):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute):
                role = ROLE_HELPER_TO_ROLE.get(node.func.attr)
                if role:
                    roles.add(role)
            if _is_db_session_commit(node):
                direct_commits += 1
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
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == PROMOTION_BLOCK_NAME
            for t in node.targets
        ):
            promotion_block = True
        if isinstance(node, ast.Compare):
            # api_user in <x>.project_{creators,members,owners}
            if (
                isinstance(node.left, ast.Name)
                and node.left.id == "api_user"
                and any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops)
            ):
                for comp in node.comparators:
                    if (
                        isinstance(comp, ast.Attribute)
                        and comp.attr in PROJECT_MEMBERSHIP_COLLECTIONS
                    ):
                        membership.add(comp.attr)
        # `is_storage_operator = id_source == IdSourceEnum.STORAGE_OPERATOR.value`
        # -- the Name is a bypass signal ONLY when bound to that Compare; a
        # rebinding (`is_storage_operator = False`) with the enum still
        # referenced elsewhere is not a bypass
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == BYPASS_NAME
        ):
            bound = _is_storage_operator_compare(node.value)
            bypass_bound = bypass_bound and bound if bypass_bound is not None else bound
        # every `not api_user.active` test, and whether a `not is_storage_operator`
        # guard sits beside it in an `and`
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            if _is_api_user_attr(node.operand, "active"):
                active_nodes.append(node)
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
            if any(_is_not_storage_operator(v) for v in node.values):
                for v in node.values:
                    for n in ast.walk(v):
                        if (
                            isinstance(n, ast.UnaryOp)
                            and isinstance(n.op, ast.Not)
                            and _is_api_user_attr(n.operand, "active")
                        ):
                            guarded_active_nodes.add(id(n))
        # `is_storage_operator or ... api_user in prj.project_*` -- the
        # membership test is bypassed for the class only by the bare Name
        # inside the SAME `or`
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
            has_name = any(
                isinstance(v, ast.Name) and v.id == BYPASS_NAME for v in node.values
            )
            has_membership = any(
                isinstance(v, ast.Compare)
                and isinstance(v.left, ast.Name)
                and v.left.id == "api_user"
                and any(
                    isinstance(c, ast.Attribute)
                    and c.attr in PROJECT_MEMBERSHIP_COLLECTIONS
                    for c in v.comparators
                )
                for v in node.values
            )
            if has_name and has_membership:
                membership_bypass_or = True

    active_check = bool(active_nodes)
    all_guarded = bool(active_nodes) and all(
        id(n) in guarded_active_nodes for n in active_nodes
    )
    bound = bool(bypass_bound)
    return {
        "roles": roles,
        "token_classes": token_classes,
        "membership_collections": membership,
        "promotion_block": promotion_block,
        "active_check": active_check,
        # every active test guarded, AND the guard Name bound to the Compare
        "storage_operator_bypasses_active_check": all_guarded and bound,
        # the bare Name in the membership `or`, AND bound
        "storage_operator_bypasses_membership_test": membership_bypass_or and bound,
        "db_access": db_access,
        "direct_commits": direct_commits,
    }


def _closure(controller_tree, utils_tree, fn_name):
    """Every function reachable from ``fn_name`` by a bare-name call, in the
    controller module (siblings) or storage_utils (helpers imported by name).

    Returns ``{name: (node, module_label)}`` including the handler itself.
    """
    controller_fns = _module_functions(controller_tree)
    utils_fns = _module_functions(utils_tree)
    assert fn_name in controller_fns, "handler %r not found in source" % fn_name
    seen = {}
    stack = [(fn_name, "controller")]
    while stack:
        name, where = stack.pop()
        if name in seen:
            continue
        node = (controller_fns if where == "controller" else utils_fns)[name]
        seen[name] = (node, where)
        for call in (n for n in ast.walk(node) if isinstance(n, ast.Call)):
            if not isinstance(call.func, ast.Name):
                continue
            callee = call.func.id
            if callee in utils_fns and callee not in seen:
                stack.append((callee, "utils"))
            elif callee in controller_fns and callee not in seen:
                stack.append((callee, "controller"))
    return seen


def _forbidden_calls(nodes):
    """Rendered call targets in ``nodes`` whose last component is forbidden."""
    hits = []
    for node in nodes:
        for call in (n for n in ast.walk(node) if isinstance(n, ast.Call)):
            rendered = ast.unparse(call.func)
            if rendered.rsplit(".", 1)[-1] in FORBIDDEN_CALL_NAMES:
                hits.append(rendered)
    return hits


def _handler_signals(controller_source, utils_source, fn_name):
    """AST-derive the storage signals of ``fn_name``.

    Same keys as ``STORAGE_SNAPSHOT`` entries, plus ``forbidden_calls`` (the
    seam pin) and ``closure`` (the helper names reached).
    """
    controller_tree = ast.parse(controller_source)
    utils_tree = ast.parse(utils_source)
    closure = _closure(controller_tree, utils_tree, fn_name)
    handler_node = closure[fn_name][0]

    signals = _body_signals(handler_node)
    helper_commits = {}
    for name, (node, where) in closure.items():
        if where == "utils":
            helper_commits[name] = _body_signals(node)["direct_commits"]
    signals["helper_commits"] = helper_commits
    signals["forbidden_calls"] = _forbidden_calls(n for n, _ in closure.values())
    signals["closure"] = sorted(closure)
    return signals


def _signals_for(op_id):
    """(policy entry, AST-derived handler signals) for ``op_id``."""
    pol = _policy_ops().get(op_id)
    assert pol is not None, "%s: missing from auth_policy.yaml" % op_id
    module_path, fn_name = _handler_location(pol)
    return pol, _handler_signals(
        _read_handler_source(module_path),
        _read_handler_source(_STORAGE_UTILS_PATH),
        fn_name,
    )


def _policy_any_of(policy_entry, field):
    return set((policy_entry.get(field) or {}).get("anyOf") or [])


def _total_commits(found):
    return found["direct_commits"] + sum(found["helper_commits"].values())


# ---------------------------------------------------------------------------
# Pins
# ---------------------------------------------------------------------------


def test_the_six_storage_ops_are_the_policy_storage_ops():
    """Every policy op routed to storage_controller is in the snapshot, and
    nothing else: a seventh storage op would otherwise be unpinned."""
    routed = sorted(
        op_id
        for op_id, pol in _policy_ops().items()
        if (pol.get("handler") or "").startswith("response_code.storage_controller.")
    )
    assert routed == STORAGE_OPS, (
        "policy routes %r to storage_controller; the 17e-0 snapshot pins %r"
        % (routed, STORAGE_OPS)
    )


@pytest.mark.parametrize("op_id", STORAGE_OPS)
def test_accepts_is_cookie_or_bearer(op_id):
    """All six are @login_or_token_required: accepts == [VouchSession, FabricBearer].

    No storage op is cookie-only (unlike the people option lists), so a port
    must wire the bearer path on every arm, including the static site list.
    """
    pol = _policy_ops()[op_id]
    assert list(pol.get("accepts") or []) == ["VouchSession", "FabricBearer"], (
        "%s: policy.accepts=%r, expected [VouchSession, FabricBearer]"
        % (op_id, pol.get("accepts"))
    )


# 17e-0 DRIFT D1, CORRECTED at 17e-1 (policy to code, the 17d-0 precedent):
# auth_policy.yaml used to grant facility-viewers on the two storage reads,
# but neither handler calls is_facility_viewer() -- a viewer who is not a
# project member is 403'd on /storage/{uuid} (:359) and sees an empty page on
# /storage (:105). The grant was dropped from both entries and the two
# x-fabric-authz blocks regenerated; this leg now holds on every op. The
# snapshot leg (test_roles_match_snapshot) stays separate so a later
# code-side grant to viewers reds it until the table gains the role.
_DRIFT_D1_VIEWERS_CLAIMED = set()  # emptied at 17e-1; kept for the record


@pytest.mark.parametrize("op_id", STORAGE_OPS)
def test_roles_match_handler_role_helpers(op_id):
    """policy.roles facop/viewer <=> .is_facility_operator()/.is_facility_viewer() in the body (policy leg)."""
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


@pytest.mark.parametrize("op_id", STORAGE_OPS)
def test_roles_match_snapshot(op_id):
    """The handler's role helpers as read at 17e-0 (snapshot leg, no xfail)."""
    _pol, found = _signals_for(op_id)
    assert found["roles"] == STORAGE_SNAPSHOT[op_id]["roles"], (
        "%s: handler role helpers %r differ from the 17e-0 snapshot %r"
        % (op_id, sorted(found["roles"]), sorted(STORAGE_SNAPSHOT[op_id]["roles"]))
    )


@pytest.mark.parametrize("op_id", STORAGE_OPS)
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
    assert found["token_classes"] == STORAGE_SNAPSHOT[op_id]["token_classes"], (
        "%s: handler token-class signals %r differ from the 17e-0 snapshot %r"
        % (
            op_id,
            sorted(found["token_classes"]),
            sorted(STORAGE_SNAPSHOT[op_id]["token_classes"]),
        )
    )


@pytest.mark.parametrize("op_id", STORAGE_OPS)
def test_reader_token_promotion_block_matches_readonly_services_grant(op_id):
    """readonly/services in policy.token_classes <=> the reader_token_sources
    promotion block in the body; on every write the block must be ABSENT
    (the privilege fix test_storage_token_privilege pins behaviourally)."""
    pol, found = _signals_for(op_id)
    policy_reader = bool(
        _policy_any_of(pol, "token_classes") & {"readonly", "services"}
    )
    assert policy_reader == found["promotion_block"], (
        "%s: policy grants readonly/services=%r but handler %s %s the "
        "reader_token_sources promotion block"
        % (
            op_id,
            policy_reader,
            pol.get("handler"),
            "has" if found["promotion_block"] else "lacks",
        )
    )
    assert found["promotion_block"] == STORAGE_SNAPSHOT[op_id]["promotion_block"], (
        "%s: promotion block present=%r differs from the 17e-0 snapshot"
        % (op_id, found["promotion_block"])
    )
    if op_id in STORAGE_WRITE_OPS:
        assert not found["promotion_block"], (
            "%s: a write handler carries the facility-operator promotion block "
            "(the step-13 privilege escalation)" % op_id
        )


@pytest.mark.parametrize("op_id", STORAGE_OPS)
def test_ownership_project_member_matches_handler_membership_test(op_id):
    """policy.ownership project-member <=> api_user in prj.project_{creators,members,owners}.

    The policy word is "member"; the code tests all three collections, so a
    port that checks ``project_members`` alone would deny creators and owners
    -- the full set is pinned.
    """
    pol, found = _signals_for(op_id)
    policy_member = "project-member" in _policy_any_of(pol, "ownership")
    handler_member = bool(found["membership_collections"])
    assert policy_member == handler_member, (
        "%s: policy.ownership project-member=%r but handler %s %s a project "
        "membership test (collections found=%r)"
        % (
            op_id,
            policy_member,
            pol.get("handler"),
            "contains" if handler_member else "lacks",
            sorted(found["membership_collections"]),
        )
    )
    if handler_member:
        assert found["membership_collections"] == PROJECT_MEMBERSHIP_COLLECTIONS, (
            "%s: membership test ranges over %r, not all of creators/members/owners"
            % (op_id, sorted(found["membership_collections"]))
        )
    assert (
        found["membership_collections"]
        == STORAGE_SNAPSHOT[op_id]["membership_collections"]
    ), "%s: membership collections %r differ from the 17e-0 snapshot %r" % (
        op_id,
        sorted(found["membership_collections"]),
        sorted(STORAGE_SNAPSHOT[op_id]["membership_collections"]),
    )


@pytest.mark.parametrize("op_id", STORAGE_OPS)
def test_active_check_and_storage_operator_bypass(op_id):
    """Every op that resolves a person checks api_user.active; the
    storage_operator branch bypasses it everywhere the class is granted --
    and NOWHERE else. storage_uuid_get is the op storage_post tail-calls for
    its 200 body and has no bypass: that pair is the 17e-0 drift finding, held
    here as a fact until the orchestrator corrects policy or code."""
    pol, found = _signals_for(op_id)
    snap = STORAGE_SNAPSHOT[op_id]
    assert found["active_check"] == snap["active_check"], (
        "%s: active check present=%r, snapshot says %r"
        % (op_id, found["active_check"], snap["active_check"])
    )
    assert (
        found["storage_operator_bypasses_active_check"]
        == snap["storage_operator_bypasses_active_check"]
    ), (
        "%s: storage_operator bypass of the active check present=%r, snapshot says %r"
        % (
            op_id,
            found["storage_operator_bypasses_active_check"],
            snap["storage_operator_bypasses_active_check"],
        )
    )
    granted = "storage_operator" in _policy_any_of(pol, "token_classes")
    # NOTE: vacuous for storage_sites_get (granted False == bypass False with
    # no active check at all); real for the other five
    assert granted == found["storage_operator_bypasses_active_check"], (
        "%s: policy grants storage_operator=%r but the handler %s the "
        "is_storage_operator bypass of EVERY active check (an empty token person "
        "has active=None and is 403'd without it; the Name must be bound to "
        "`id_source == IdSourceEnum.STORAGE_OPERATOR.value`)"
        % (
            op_id,
            granted,
            "has" if found["storage_operator_bypasses_active_check"] else "lacks",
        )
    )
    # the membership test: bypassed by the bare Name in the same `or` exactly
    # where the class is granted AND a membership test exists (storage_get :105)
    assert (
        found["storage_operator_bypasses_membership_test"]
        == snap["storage_operator_bypasses_membership_test"]
    ), "%s: `is_storage_operator or <membership>` present=%r, snapshot says %r" % (
        op_id,
        found["storage_operator_bypasses_membership_test"],
        snap["storage_operator_bypasses_membership_test"],
    )
    expect_membership_bypass = granted and bool(found["membership_collections"])
    assert (
        expect_membership_bypass == found["storage_operator_bypasses_membership_test"]
    ), (
        "%s: policy grants storage_operator=%r and the handler has a membership "
        "test=%r, but the `is_storage_operator or ...` bypass present=%r"
        % (
            op_id,
            granted,
            bool(found["membership_collections"]),
            found["storage_operator_bypasses_membership_test"],
        )
    )


@pytest.mark.parametrize("op_id", STORAGE_OPS)
def test_writes_database_matches_reachable_commit_count(op_id):
    """policy.side_effects.writes_database <=> db.session.commit() reachable
    from the handler (body + storage_utils helpers), and the exact count."""
    pol, found = _signals_for(op_id)
    declared = bool((pol.get("side_effects") or {}).get("writes_database"))
    total = _total_commits(found)
    assert declared == (total > 0), (
        "%s: policy writes_database=%r but %d commit site(s) are reachable from "
        "handler %s (direct=%d, helpers=%r)"
        % (
            op_id,
            declared,
            total,
            pol.get("handler"),
            found["direct_commits"],
            found["helper_commits"],
        )
    )
    snap = STORAGE_SNAPSHOT[op_id]
    assert found["direct_commits"] == snap["direct_commits"], (
        "%s: %d direct db.session.commit() sites in the handler body, snapshot "
        "says %d" % (op_id, found["direct_commits"], snap["direct_commits"])
    )
    assert found["helper_commits"] == snap["helper_commits"], (
        "%s: storage_utils helpers reached and their commit sites %r differ "
        "from the snapshot %r"
        % (op_id, found["helper_commits"], snap["helper_commits"])
    )
    if op_id in STORAGE_WRITE_OPS:
        assert declared and total > 0, "%s is a write op with no commit" % op_id
    else:
        assert not declared and total == 0, "%s is a read op with a commit" % op_id


@pytest.mark.parametrize("op_id", STORAGE_OPS)
def test_db_access_matches_static_or_query(op_id):
    """storage_sites_get is the one static option list (no .query); every
    other op reads the database."""
    pol, found = _signals_for(op_id)
    assert found["db_access"] == STORAGE_SNAPSHOT[op_id]["db_access"], (
        "%s: handler %s %s a .query attribute; snapshot says db_access=%r"
        % (
            op_id,
            pol.get("handler"),
            "touches" if found["db_access"] else "never touches",
            STORAGE_SNAPSHOT[op_id]["db_access"],
        )
    )


@pytest.mark.parametrize("op_id", STORAGE_OPS)
def test_no_storage_handler_reaches_comanage_events_or_smtp(op_id):
    """The W7 seam rule does not bite literally: nothing in the handler's
    MODULE-LOCAL closure (storage_controller siblings + storage_utils helpers;
    cross-module callees such as get_person_by_login_claims are not walked)
    calls COmanage, the domain-event producer, the job queue or SMTP, and the
    policy declares calls_comanage / sends_email false."""
    pol, found = _signals_for(op_id)
    side_effects = pol.get("side_effects") or {}
    assert side_effects.get("calls_comanage") is False, (
        "%s: policy calls_comanage must be false" % op_id
    )
    assert side_effects.get("sends_email") is False, (
        "%s: policy sends_email must be false" % op_id
    )
    assert found["forbidden_calls"] == [], (
        "%s: a remote-I/O or side-effect producer is reachable from handler %s "
        "(closure %r): %r -- the W7 seam rule now applies to this domain"
        % (op_id, pol.get("handler"), found["closure"], found["forbidden_calls"])
    )


def test_storage_modules_import_no_remote_io():
    """The import leg of the seam pin: neither storage module imports a
    COmanage, events, outbox, job-queue, registry or HTTP/SMTP module.

    storage_controller imports people_utils (for get_person_by_login_claims),
    which itself imports comanage_utils at module import -- that is the
    fabric_api import fence's concern and the reason the port re-homes
    storage_utils rather than importing it; it is not a call in the closure.
    """
    for path in (
        os.path.join(_RESPONSE_CODE_DIR, "storage_controller.py"),
        _STORAGE_UTILS_PATH,
    ):
        imports = _module_imports(ast.parse(_read_handler_source(path)))
        offenders = sorted(imports & FORBIDDEN_IMPORT_MODULES)
        assert offenders == [], "%s imports %r" % (os.path.basename(path), offenders)


_GATE_DECORATORS = {"login_required", "login_or_token_required", "secret_required"}


def _decorator_name(d):
    return getattr(d, "id", None) or getattr(getattr(d, "func", None), "id", None)


def _decorated_functions(tree):
    """Names of the module-level functions carrying an auth-gate decorator
    (the handlers) -- not any decorator, so a future @lru_cache helper is
    not mistaken for a re-entered handler."""
    return {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(_decorator_name(d) in _GATE_DECORATORS for d in node.decorator_list)
    }


@pytest.mark.parametrize("op_id", STORAGE_OPS)
def test_closure_matches_snapshot(op_id):
    """The module-local closure of every op is a snapshot fact (17e-1): a
    tail call into a sibling, a new helper or a dropped one is visible."""
    _pol, found = _signals_for(op_id)
    assert found["closure"] == STORAGE_SNAPSHOT[op_id]["closure"], (
        "%s: closure %r differs from the snapshot %r"
        % (op_id, found["closure"], STORAGE_SNAPSHOT[op_id]["closure"])
    )


@pytest.mark.parametrize("op_id", STORAGE_OPS)
def test_no_op_reenters_a_decorated_sibling(op_id):
    """D2's mechanism, pinned structurally: no op's closure contains another
    DECORATED function. storage_post used to tail-call storage_uuid_get
    (:219 at 17e-0), which ran @login_or_token_required a second time (4
    last_used_at stamps per POST instead of 2) and applied the read's guard
    to the write's success path. Since 17e-1 both build the body through the
    undecorated _storage_one_from_row."""
    pol, found = _signals_for(op_id)
    module_path, fn_name = _handler_location(pol)
    decorated = _decorated_functions(ast.parse(_read_handler_source(module_path)))
    reentered = sorted((set(found["closure"]) & decorated) - {fn_name})
    assert reentered == [], (
        "%s re-enters decorated sibling(s) %r: the decorator runs twice and the "
        "sibling's guard governs this op's success path" % (op_id, reentered)
    )


def test_storage_post_and_uuid_get_share_the_body_builder():
    """The POST 200 body for a human caller stays byte-identical to the GET
    because both reach the same undecorated builder."""
    _pol, post = _signals_for("storage_post")
    _pol, get = _signals_for("storage_uuid_get")
    assert "_storage_one_from_row" in post["closure"], post["closure"]
    assert "_storage_one_from_row" in get["closure"], get["closure"]
    assert "storage_uuid_get" not in post["closure"], (
        "storage_post tail-calls storage_uuid_get again (D2 regressed)"
    )


# 17e-0 DRIFT D2, CORRECTED at 17e-1 on the write side: storage_post granted
# storage_operator and tail-called storage_uuid_get (:219) for its 200 body;
# storage_uuid_get has no storage_operator branch (:337-348), so the token's
# POST committed the volume (storage_utils :71 :76, controller :206) and then
# returned the 403 "User: 'None' is not registered as an active FABRIC user"
# (proved in-process at 17e-0, measured by the probe). storage_post now builds
# its own body, so this pin holds on every op; the strict xfail came off with
# the fix. No read grant was widened (the W1b five-operation surface stands).
@pytest.mark.parametrize("op_id", STORAGE_OPS)
def test_granted_token_classes_survive_every_sibling_in_the_closure(op_id):
    """Every sibling handler reached from an op that grants storage_operator
    must bypass its own active check for the class, or the grant is void on
    that op's success path.

    For the record: since 17e-1 NO op's module-local closure contains a
    sibling handler (storage_post built its body through the decorated
    storage_uuid_get until then -- the D2 mechanism), so every run asserts
    over an empty list and the test is vacuous at baseline. It stays as the
    regression guard: restoring the tail call (mutation C9) reds it.
    sites_get and uuid_get skip (no grant).
    """
    pol, found = _signals_for(op_id)
    if "storage_operator" not in _policy_any_of(pol, "token_classes"):
        pytest.skip("%s does not grant storage_operator" % op_id)
    controller_source = _read_handler_source(_handler_location(pol)[0])
    utils_source = _read_handler_source(_STORAGE_UTILS_PATH)
    controller_fns = _module_functions(ast.parse(controller_source))
    offenders = []
    for sibling in found["closure"]:
        # only sibling HANDLERS resolve a person; storage_utils helpers and
        # the attribution helper take the already-authorised caller
        if sibling == _handler_location(pol)[1] or sibling not in controller_fns:
            continue
        sig = _handler_signals(controller_source, utils_source, sibling)
        if sig["active_check"] and not sig["storage_operator_bypasses_active_check"]:
            offenders.append(sibling)
    assert offenders == [], (
        "%s grants storage_operator but reaches %r, which checks api_user.active "
        "with no storage_operator bypass: the token is denied on this op's own "
        "success path" % (op_id, offenders)
    )


# ---------------------------------------------------------------------------
# 17e-1 correction pins (AST facts; test_storage_write_fixes drives the same
# five behaviourally). Each is mutation-tested by _mutate_storage_pins.py.
# ---------------------------------------------------------------------------


def _controller_fn(name):
    tree = ast.parse(
        _read_handler_source(os.path.join(_RESPONSE_CODE_DIR, "storage_controller.py"))
    )
    return _module_functions(tree)[name]


def _utils_fn(name):
    return _module_functions(ast.parse(_read_handler_source(_STORAGE_UTILS_PATH)))[name]


def _calls_to(node, rendered_func):
    return [
        call
        for call in ast.walk(node)
        if isinstance(call, ast.Call) and ast.unparse(call.func) == rendered_func
    ]


def test_storage_get_orders_by_volume_name_then_id_in_both_branches():
    """The #212 ordering rule: volume_name is unique only within a project,
    so both query branches (project filter, active filter) tie-break on id.
    The port pins the same pair."""
    fn = _controller_fn("storage_get")
    order_by_calls = [
        call
        for call in ast.walk(fn)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == "order_by"
    ]
    assert len(order_by_calls) == 2, (
        "storage_get has %d order_by calls, expected 2 (one per branch)"
        % len(order_by_calls)
    )
    for call in order_by_calls:
        rendered = [ast.unparse(a) for a in call.args]
        assert rendered == ["FabricStorage.volume_name", "FabricStorage.id"], (
            "storage_get orders by %r; the pin is (volume_name, id)" % rendered
        )


def test_storage_sites_relationship_keeps_id_order():
    """FabricStorage.sites keeps order_by='StorageSites.id' (models/storage.py),
    which fixes the site_list order every body and audit line carries."""
    tree = ast.parse(_read_handler_source(_STORAGE_MODEL_PATH))
    classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
    assert "FabricStorage" in classes
    sites = [
        n
        for n in classes["FabricStorage"].body
        if isinstance(n, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "sites" for t in n.targets)
    ]
    assert len(sites) == 1, "FabricStorage.sites assignment not found exactly once"
    call = sites[0].value
    assert isinstance(call, ast.Call) and ast.unparse(call.func) == "db.relationship"
    order_by = {k.arg: k.value for k in call.keywords}.get("order_by")
    assert order_by is not None and isinstance(order_by, ast.Constant), (
        "FabricStorage.sites relationship has no literal order_by"
    )
    assert order_by.value == "StorageSites.id", (
        "FabricStorage.sites order_by is %r, pinned 'StorageSites.id'" % order_by.value
    )


def test_create_allocation_treats_a_missing_site_list_as_empty():
    """§2.e: the site-list helper receives [] for a None body.site_list, so no
    POST leaves an inactive, unheld orphan behind a 500."""
    fn = _utils_fn("create_storage_allocation_from_api")
    calls = _calls_to(fn, "update_storage_site_list")
    assert len(calls) == 1, "expected exactly one update_storage_site_list call"
    passed = {k.arg: ast.unparse(k.value) for k in calls[0].keywords}.get("site_list")
    assert passed is not None and passed != "body.site_list", (
        "site_list=%r reaches update_storage_site_list unguarded (None -> TypeError "
        "after the first commit)" % passed
    )
    guards = [
        n
        for n in ast.walk(fn)
        if isinstance(n, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "site_list" for t in n.targets)
        and ast.unparse(n.value)
        == "body.site_list if body.site_list is not None else []"
    ]
    assert len(guards) == 1 and passed == "site_list", (
        "the None -> [] guard on body.site_list is missing or not what is passed"
    )


def test_delete_detach_tolerates_a_missing_link_and_logs_errors():
    """§2.f: the detach is membership-guarded (a row absent from
    projects_storage is not removed, not raised on), its except path logs
    through consoleLogger.error naming the uuid, and NO storage op calls the
    Logger object itself (the 17e-0 500: 'Logger' object is not callable)."""
    fn = _controller_fn("storage_uuid_delete")
    guard = [
        n
        for n in ast.walk(fn)
        if isinstance(n, ast.Compare)
        and ast.unparse(n) == "fab_storage in fab_project.project_storage"
    ]
    assert guard, (
        "storage_uuid_delete has no `fab_storage in fab_project.project_storage` guard"
    )
    handlers = [n for n in ast.walk(fn) if isinstance(n, ast.ExceptHandler)]
    error_calls = [
        call
        for handler in handlers
        for call in _calls_to(handler, "consoleLogger.error")
        if "uuid" in {ast.unparse(a) for arg in call.args for a in ast.walk(arg)}
    ]
    assert error_calls, (
        "no except handler in storage_uuid_delete logs via consoleLogger.error "
        "with the uuid in the message"
    )
    for op_id in STORAGE_OPS:
        _pol, found = _signals_for(op_id)
        for name in found["closure"]:
            node = (
                _controller_fn(name)
                if name
                in _module_functions(
                    ast.parse(
                        _read_handler_source(
                            os.path.join(_RESPONSE_CODE_DIR, "storage_controller.py")
                        )
                    )
                )
                else _utils_fn(name)
            )
            bare = [
                c
                for c in ast.walk(node)
                if isinstance(c, ast.Call)
                and isinstance(c.func, ast.Name)
                and c.func.id in ("consoleLogger", "metricsLogger")
            ]
            assert bare == [], "%s: %s calls the Logger object directly" % (op_id, name)


def test_create_allocation_stores_the_actor_uuid_as_given():
    """§2.k: actor_uuid is stored untouched -- None (the env storage_operator
    token) lands as NULL. The only fallback assignment to actor_uuid sits
    under `if actor_label is None:` (a caller that names no actor), and no
    `actor_uuid if actor_uuid is not None else ...` laundering remains."""
    fn = _utils_fn("create_storage_allocation_from_api")
    fallback_assigns = set()
    for n in ast.walk(fn):
        if isinstance(n, ast.If) and ast.unparse(n.test) == "actor_label is None":
            for inner in ast.walk(n):
                if isinstance(inner, ast.Assign):
                    fallback_assigns.add(id(inner))
    actor_assigns = [
        n
        for n in ast.walk(fn)
        if isinstance(n, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "actor_uuid" for t in n.targets)
    ]
    assert actor_assigns, "no fallback assignment to actor_uuid at all"
    unguarded = [ast.unparse(n) for n in actor_assigns if id(n) not in fallback_assigns]
    assert unguarded == [], (
        "actor_uuid is rewritten outside the `actor_label is None` fallback: %r "
        "(the env token's None becomes the string 'None')" % unguarded
    )
    launder = [
        ast.unparse(n)
        for n in ast.walk(fn)
        if isinstance(n, ast.IfExp) and "actor_uuid" in ast.unparse(n.test)
    ]
    assert launder == [], launder
