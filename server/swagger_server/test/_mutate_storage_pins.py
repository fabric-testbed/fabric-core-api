"""Mutation runner for ``test_storage_policy_handler_signals`` (17e-0).

Not a pytest module (underscore-prefixed, never collected). Each mutation is
applied IN MEMORY by monkeypatching the test module's readers
(``_policy_ops`` / ``_read_handler_source``); the affected pin is run against
the real inputs first (baseline) and then against the mutated ones. Nothing
on disk is touched. A pin that stays green under a mutation prints
``NOT CAUGHT`` and the run exits 1, so "N/N red" is reproducible from the PR:

    PYTHONPATH=server uv run python server/swagger_server/test/_mutate_storage_pins.py

Every mutation expects "red" (baseline green, mutated red). The 17e-0 run
carried two XPASS expectations for the then-held drift pins (D1 policy leg,
D2); both drifts are corrected at 17e-1 (D1 in the policy, D2 on the write
side), so those mutations now REVERT a correction and must red the pin like
any other. The E-series mutations revert each of the five 17e-1 code
corrections one at a time.
"""

import copy
import importlib
import os
import sys
import traceback

_SERVER_DIR = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)
if _SERVER_DIR not in sys.path:
    sys.path.insert(0, _SERVER_DIR)

m = importlib.import_module("swagger_server.test.test_storage_policy_handler_signals")

CTRL = os.path.join(m._RESPONSE_CODE_DIR, "storage_controller.py")
UTILS = m._STORAGE_UTILS_PATH
MODEL = m._STORAGE_MODEL_PATH
REAL_CTRL = open(CTRL).read()
REAL_UTILS = open(UTILS).read()
REAL_MODEL = open(MODEL).read()
REAL_POLICY = copy.deepcopy(m._policy_ops())


def with_policy(mut):
    pol = copy.deepcopy(REAL_POLICY)
    mut(pol)
    m._policy_ops = lambda: pol


def with_source(ctrl=None, utils=None, model=None):
    def reader(path):
        if path == CTRL:
            return ctrl if ctrl is not None else REAL_CTRL
        if path == UTILS:
            return utils if utils is not None else REAL_UTILS
        if path == MODEL:
            return model if model is not None else REAL_MODEL
        return open(path).read()

    m._read_handler_source = reader


def restore():
    m._policy_ops = lambda: REAL_POLICY
    with_source()


def sub1(src, old, new):
    assert src.count(old) >= 1, "mutation anchor not found: %r" % old
    return src.replace(old, new, 1)


# ---- exact source anchors (storage_controller.py / storage_utils.py at 17e-1) --

WRITE_GUARD = "        if not is_storage_operator and (not api_user.active or not api_user.is_facility_operator()):\n"
UUID_GET_ACTIVE = (
    "        # check api_user active flag\n"
    "        if not api_user.active:\n"
    "            return cors_403(\n"
    "                details=\"User: '{0}' is not registered as an active FABRIC user\".format(api_user.display_name))\n"
    "        # get storage by uuid\n"
)
UUID_GET_PROMO = (
    "        reader_token_sources = (IdSourceEnum.READONLY.value, IdSourceEnum.SERVICES.value)\n"
    "        if not api_user.id and id_source in reader_token_sources:\n"
    "            fac_op_ids = [r.people_id for r in\n"
    "                          FabricRoles.query.filter_by(name=os.getenv('COU_NAME_FACILITY_OPERATORS'))]\n"
    "            if fac_op_ids:\n"
    "                facility_operator = FabricPeople.query.filter_by(id=fac_op_ids[0]).one_or_none()\n"
    "                if facility_operator:\n"
    "                    api_user = facility_operator\n"
) + UUID_GET_ACTIVE
GET_MEMBERSHIP = (
    "is_storage_operator or api_user.is_facility_operator() or api_user in prj.project_creators "
    "or api_user in prj.project_members or api_user in prj.project_owners"
)
UUID_GET_MEMBERSHIP = (
    "api_user.is_facility_operator() or api_user in fab_project.project_creators "
    "or api_user in fab_project.project_members or api_user in fab_project.project_owners"
)
PATCH_BIND = "        is_storage_operator = id_source == IdSourceEnum.STORAGE_OPERATOR.value\n        # check api_user active flag and verify facility-operator role\n        if not is_storage_operator and (not api_user.active or not api_user.is_facility_operator()):\n            return cors_403(\n                details=\"User: '{0}' is not registered as an active FABRIC user or not in group '{1}'\".format(\n                    api_user.display_name, os.getenv('COU_NAME_FACILITY_OPERATORS')))\n        _, actor_label = _actor_uuid_and_label(api_user, id_source)\n        # get storage allocation by uuid\n        fab_storage = FabricStorage.query.filter_by(uuid=uuid).one_or_none()\n        if not fab_storage:\n            return cors_404(details=\"No match for Storage allocation with uuid = '{0}'\".format(uuid))\n        # check for active\n"
POST_ACTOR = (
    "        actor_uuid, actor_label = _actor_uuid_and_label(api_user, id_source)\n"
)
POST_RETURN = "        return cors_200(response_body=_storage_one_from_row(fab_storage=fab_storage, fab_project=fab_project))\n"
POST_TAIL_CALL_17E0 = "        return storage_uuid_get(uuid=str(fab_storage.uuid))\n"
UUID_GET_BODY = "        response = _storage_one_from_row(fab_storage=fab_storage, fab_project=fab_project)\n"
DELETE_DETACH = (
    "            if fab_project and fab_storage in fab_project.project_storage:\n"
    "                fab_project.project_storage.remove(fab_storage)\n"
    "                db.session.commit()\n"
    "            else:\n"
    "                consoleLogger.info(\"storage_uuid_delete(): Storage: '{0}' is not held by its project\".format(uuid))\n"
)
DELETE_DETACH_17E0 = (
    "            fab_project.project_storage.remove(fab_storage)\n"
    "            db.session.commit()\n"
)
DELETE_LOG = (
    "            consoleLogger.error(\"storage_uuid_delete(): failed to detach Storage: '{0}' from its project - {1}\".format(\n"
    "                uuid, exc))\n"
)
DELETE_LOG_17E0 = "            consoleLogger(exc)\n"
UTILS_ACTOR = (
    "    if actor_label is None:\n"
    "        actor_uuid = str(storage_creator.uuid)\n"
    "        actor_label = 'usr:{0}'.format(storage_creator.uuid)\n"
)
UTILS_ACTOR_17E0 = (
    "    actor_uuid = actor_uuid if actor_uuid is not None else str(storage_creator.uuid)\n"
    "    actor_label = actor_label if actor_label is not None else 'usr:{0}'.format(storage_creator.uuid)\n"
)
UTILS_SITES = (
    "    site_list = body.site_list if body.site_list is not None else []\n"
    "    update_storage_site_list(fab_storage=fab_storage, site_list=site_list)\n"
)
UTILS_SITES_17E0 = (
    "    update_storage_site_list(fab_storage=fab_storage, site_list=body.site_list)\n"
)
ORDER_BY = "order_by(FabricStorage.volume_name, FabricStorage.id)"
ORDER_BY_17E0 = "order_by(FabricStorage.volume_name)"
MODEL_SITES_ORDER = "order_by='StorageSites.id'"


def subn(src, old, new, n):
    """Replace the n-th (1-based) occurrence of ``old``."""
    assert src.count(old) >= n, "mutation anchor %r occurs %d time(s), need %d" % (
        old[:40],
        src.count(old),
        n,
    )
    parts = src.split(old)
    return old.join(parts[:n]) + new + old.join(parts[n:])


def _delete_guard_ctrl(fn_anchor_after):
    """Drop `is_facility_operator()` from the write guard that precedes ``fn_anchor_after``."""
    before, after = REAL_CTRL.split(fn_anchor_after, 1)
    idx = before.rfind(WRITE_GUARD)
    assert idx >= 0
    before = (
        before[:idx]
        + "        if not is_storage_operator and (not api_user.active):\n"
        + before[idx + len(WRITE_GUARD) :]
    )
    return before + fn_anchor_after + after


# (label, apply, pin, op[, expectation])  expectation: RED (default) | XPASS
MUTATIONS = [
    # ---- policy mutations ----
    (
        "P1 policy: drop storage_operator from storage_post.token_classes",
        lambda: with_policy(
            lambda p: p["storage_post"]["token_classes"]["anyOf"].remove(
                "storage_operator"
            )
        ),
        m.test_token_classes_match_handler_id_source_signal,
        "storage_post",
    ),
    (
        "P2 policy: add facility-viewers to storage_post.roles",
        lambda: with_policy(
            lambda p: p["storage_post"]["roles"]["anyOf"].append("facility-viewers")
        ),
        m.test_roles_match_handler_role_helpers,
        "storage_post",
    ),
    (
        "P3 policy: storage_uuid_patch.side_effects.writes_database -> false",
        lambda: with_policy(
            lambda p: p["storage_uuid_patch"]["side_effects"].__setitem__(
                "writes_database", False
            )
        ),
        m.test_writes_database_matches_reachable_commit_count,
        "storage_uuid_patch",
    ),
    (
        "P4 policy: add readonly to storage_uuid_delete.token_classes (promotion block absent on a write)",
        lambda: with_policy(
            lambda p: p["storage_uuid_delete"]["token_classes"]["anyOf"].append(
                "readonly"
            )
        ),
        m.test_reader_token_promotion_block_matches_readonly_services_grant,
        "storage_uuid_delete",
    ),
    (
        "P5 policy: storage_get.ownership -> null",
        lambda: with_policy(lambda p: p["storage_get"].__setitem__("ownership", None)),
        m.test_ownership_project_member_matches_handler_membership_test,
        "storage_get",
    ),
    (
        "P6 policy: storage_post.side_effects.calls_comanage -> true",
        lambda: with_policy(
            lambda p: p["storage_post"]["side_effects"].__setitem__(
                "calls_comanage", True
            )
        ),
        m.test_no_storage_handler_reaches_comanage_events_or_smtp,
        "storage_post",
    ),
    (
        "P7 policy: D1 regressed (facility-viewers re-granted on storage_get.roles) -> policy leg red",
        lambda: with_policy(
            lambda p: p["storage_get"]["roles"]["anyOf"].append("facility-viewers")
        ),
        m.test_roles_match_handler_role_helpers,
        "storage_get",
    ),
    # ---- code mutations ----
    (
        "C1 code: storage_uuid_delete guard loses api_user.is_facility_operator()",
        lambda: with_source(ctrl=_delete_guard_ctrl("        # flush site_list\n")),
        m.test_roles_match_handler_role_helpers,
        "storage_uuid_delete",
    ),
    (
        "C2 code: storage_uuid_get loses the reader_token_sources promotion block",
        lambda: with_source(ctrl=sub1(REAL_CTRL, UUID_GET_PROMO, UUID_GET_ACTIVE)),
        m.test_reader_token_promotion_block_matches_readonly_services_grant,
        "storage_uuid_get",
    ),
    (
        "C2b same mutation, token_classes leg (READONLY/SERVICES references gone)",
        lambda: with_source(ctrl=sub1(REAL_CTRL, UUID_GET_PROMO, UUID_GET_ACTIVE)),
        m.test_token_classes_match_handler_id_source_signal,
        "storage_uuid_get",
    ),
    (
        "C3 code: a db.session.commit() added to storage_uuid_get (read op gains a write)",
        lambda: with_source(
            ctrl=sub1(
                REAL_CTRL,
                UUID_GET_BODY,
                UUID_GET_BODY + "        db.session.commit()\n",
            )
        ),
        m.test_writes_database_matches_reachable_commit_count,
        "storage_uuid_get",
    ),
    (
        "C4 code: update_storage_site_list loses its per-removed-site commit (helper count 2 -> 1)",
        lambda: with_source(
            utils=sub1(
                REAL_UTILS,
                "            db.session.delete(fab_site)\n            db.session.commit()\n",
                "            db.session.delete(fab_site)\n",
            )
        ),
        m.test_writes_database_matches_reachable_commit_count,
        "storage_post",
    ),
    (
        "C4b same mutation seen from storage_uuid_patch",
        lambda: with_source(
            utils=sub1(
                REAL_UTILS,
                "            db.session.delete(fab_site)\n            db.session.commit()\n",
                "            db.session.delete(fab_site)\n",
            )
        ),
        m.test_writes_database_matches_reachable_commit_count,
        "storage_uuid_patch",
    ),
    (
        "C5 code: emit_domain_event(...) added to storage_post after the create",
        lambda: with_source(
            ctrl=sub1(
                REAL_CTRL,
                "            fab_storage.active = True\n            db.session.commit()\n",
                "            fab_storage.active = True\n            emit_domain_event(event_type='storage.created', payload={})\n            db.session.commit()\n",
            )
        ),
        m.test_no_storage_handler_reaches_comanage_events_or_smtp,
        "storage_post",
    ),
    (
        "C5b code: SMTP reached from a HELPER (storage_utils.create_storage_allocation_from_api calls core_api_send_email)",
        lambda: with_source(
            utils=sub1(
                REAL_UTILS,
                "    metricsLogger.info(log_msg)\n\n    return fab_storage\n",
                "    metricsLogger.info(log_msg)\n    core_api_send_email(to=[], subject='x', body='y')\n\n    return fab_storage\n",
            )
        ),
        m.test_no_storage_handler_reaches_comanage_events_or_smtp,
        "storage_post",
    ),
    (
        "C6 code: storage_get drops project_members from the membership test",
        lambda: with_source(
            ctrl=sub1(
                REAL_CTRL,
                GET_MEMBERSHIP,
                GET_MEMBERSHIP.replace(" or api_user in prj.project_members", ""),
            )
        ),
        m.test_ownership_project_member_matches_handler_membership_test,
        "storage_get",
    ),
    (
        "C7 code: storage_uuid_patch guard loses `not is_storage_operator and` (token now 403'd)",
        lambda: with_source(
            ctrl=sub1(
                REAL_CTRL,
                PATCH_BIND,
                PATCH_BIND.replace(
                    "if not is_storage_operator and (not api_user.active",
                    "if (not api_user.active",
                ),
            )
        ),
        m.test_active_check_and_storage_operator_bypass,
        "storage_uuid_patch",
    ),
    (
        "C8 code: D2 regressed -- storage_post tail-calls the decorated storage_uuid_get again -> closure snapshot red",
        lambda: with_source(ctrl=sub1(REAL_CTRL, POST_RETURN, POST_TAIL_CALL_17E0)),
        m.test_closure_matches_snapshot,
        "storage_post",
    ),
    (
        "C8b same mutation -> the no-decorated-sibling pin red",
        lambda: with_source(ctrl=sub1(REAL_CTRL, POST_RETURN, POST_TAIL_CALL_17E0)),
        m.test_no_op_reenters_a_decorated_sibling,
        "storage_post",
    ),
    (
        "C8c same mutation -> the shared-body-builder pin red",
        lambda: with_source(ctrl=sub1(REAL_CTRL, POST_RETURN, POST_TAIL_CALL_17E0)),
        m.test_storage_post_and_uuid_get_share_the_body_builder,
        None,
    ),
    (
        "C9 code: same mutation -> the granted-class-survives-the-closure pin red (the 17e-0 D2 xfail, now a plain pin)",
        lambda: with_source(ctrl=sub1(REAL_CTRL, POST_RETURN, POST_TAIL_CALL_17E0)),
        m.test_granted_token_classes_survive_every_sibling_in_the_closure,
        "storage_post",
    ),
    (
        "C9b code: storage_uuid_get gains a storage_operator bypass (the D2 fix the plan REJECTED: new auth code in a read) -> snapshot red",
        lambda: with_source(
            ctrl=sub1(
                REAL_CTRL,
                UUID_GET_ACTIVE,
                "        is_storage_operator = id_source == IdSourceEnum.STORAGE_OPERATOR.value\n"
                "        # check api_user active flag\n"
                "        if not is_storage_operator and not api_user.active:\n"
                "            return cors_403(\n"
                "                details=\"User: '{0}' is not registered as an active FABRIC user\".format(api_user.display_name))\n"
                "        # get storage by uuid\n",
            )
        ),
        m.test_active_check_and_storage_operator_bypass,
        "storage_uuid_get",
    ),
    # ---- review round (coordinator): pins satisfiable by wrong handlers ----
    (
        "R1 code: storage_get :105 loses `is_storage_operator or` (token sees an empty page)",
        lambda: with_source(
            ctrl=sub1(
                REAL_CTRL,
                GET_MEMBERSHIP,
                GET_MEMBERSHIP.replace("is_storage_operator or ", ""),
            )
        ),
        m.test_active_check_and_storage_operator_bypass,
        "storage_get",
    ),
    (
        "R2 code: storage_uuid_patch rebinds `is_storage_operator = False` (enum still referenced via the guard name)",
        lambda: with_source(
            ctrl=sub1(
                REAL_CTRL,
                PATCH_BIND,
                PATCH_BIND.replace(
                    "is_storage_operator = id_source == IdSourceEnum.STORAGE_OPERATOR.value\n",
                    "is_storage_operator = False  # noqa\n        _unused = IdSourceEnum.STORAGE_OPERATOR.value\n",
                ),
            )
        ),
        m.test_active_check_and_storage_operator_bypass,
        "storage_uuid_patch",
    ),
    (
        "R3 code: storage_post gains a second UNGUARDED `if not api_user.active` after the guarded one",
        lambda: with_source(
            ctrl=sub1(
                REAL_CTRL,
                POST_ACTOR,
                "        if not api_user.active:\n            return cors_403(details='x')\n"
                + POST_ACTOR,
            )
        ),
        m.test_active_check_and_storage_operator_bypass,
        "storage_post",
    ),
    (
        "R4 code: a code-side viewer grant (is_facility_viewer() added at :105) -> policy leg red (policy dropped viewers at 17e-1) ...",
        lambda: with_source(
            ctrl=sub1(
                REAL_CTRL,
                GET_MEMBERSHIP,
                GET_MEMBERSHIP.replace(
                    "api_user.is_facility_operator() or",
                    "api_user.is_facility_operator() or api_user.is_facility_viewer() or",
                ),
            )
        ),
        m.test_roles_match_handler_role_helpers,
        "storage_get",
    ),
    (
        "R4b ... and the snapshot leg goes red until the table is updated",
        lambda: with_source(
            ctrl=sub1(
                REAL_CTRL,
                GET_MEMBERSHIP,
                GET_MEMBERSHIP.replace(
                    "api_user.is_facility_operator() or",
                    "api_user.is_facility_operator() or api_user.is_facility_viewer() or",
                ),
            )
        ),
        m.test_roles_match_snapshot,
        "storage_get",
    ),
    # ---- 17e-1: revert each correction (E = the five edits of 17e-1) ----
    (
        "E2 utils: site_list None guard removed (body.site_list passed raw -> the e orphan returns)",
        lambda: with_source(utils=sub1(REAL_UTILS, UTILS_SITES, UTILS_SITES_17E0)),
        m.test_create_allocation_treats_a_missing_site_list_as_empty,
        None,
    ),
    (
        "E2b utils: guard kept but a DIFFERENT value passed (site_list=body.site_list beside the guard)",
        lambda: with_source(
            utils=sub1(
                REAL_UTILS,
                UTILS_SITES,
                "    site_list = body.site_list if body.site_list is not None else []\n"
                "    update_storage_site_list(fab_storage=fab_storage, site_list=body.site_list)\n",
            )
        ),
        m.test_create_allocation_treats_a_missing_site_list_as_empty,
        None,
    ),
    (
        "E3 code: storage_uuid_delete except path calls the Logger object again (consoleLogger(exc))",
        lambda: with_source(ctrl=sub1(REAL_CTRL, DELETE_LOG, DELETE_LOG_17E0)),
        m.test_delete_detach_tolerates_a_missing_link_and_logs_errors,
        None,
    ),
    (
        "E3b code: storage_uuid_delete detach loses its membership guard (unconditional remove)",
        lambda: with_source(ctrl=sub1(REAL_CTRL, DELETE_DETACH, DELETE_DETACH_17E0)),
        m.test_delete_detach_tolerates_a_missing_link_and_logs_errors,
        None,
    ),
    (
        "E3c code: the error line no longer names the uuid",
        lambda: with_source(
            ctrl=sub1(
                REAL_CTRL,
                DELETE_LOG,
                "            consoleLogger.error('storage_uuid_delete(): detach failed - {0}'.format(exc))\n",
            )
        ),
        m.test_delete_detach_tolerates_a_missing_link_and_logs_errors,
        None,
    ),
    (
        "E4 utils: actor_uuid laundering restored (None -> str(storage_creator.uuid) == 'None')",
        lambda: with_source(utils=sub1(REAL_UTILS, UTILS_ACTOR, UTILS_ACTOR_17E0)),
        m.test_create_allocation_stores_the_actor_uuid_as_given,
        None,
    ),
    (
        "E4b utils: an unguarded `actor_uuid = str(actor_uuid)` added after the fallback",
        lambda: with_source(
            utils=sub1(
                REAL_UTILS,
                UTILS_ACTOR,
                UTILS_ACTOR + "    actor_uuid = str(actor_uuid)\n",
            )
        ),
        m.test_create_allocation_stores_the_actor_uuid_as_given,
        None,
    ),
    (
        "E5 code: storage_get project branch drops the id tie-break",
        lambda: with_source(ctrl=subn(REAL_CTRL, ORDER_BY, ORDER_BY_17E0, 1)),
        m.test_storage_get_orders_by_volume_name_then_id_in_both_branches,
        None,
    ),
    (
        "E5b code: storage_get active branch drops the id tie-break",
        lambda: with_source(ctrl=subn(REAL_CTRL, ORDER_BY, ORDER_BY_17E0, 2)),
        m.test_storage_get_orders_by_volume_name_then_id_in_both_branches,
        None,
    ),
    (
        "E5c code: storage_get orders by (id, volume_name) -- right columns, wrong order",
        lambda: with_source(
            ctrl=REAL_CTRL.replace(
                ORDER_BY, "order_by(FabricStorage.id, FabricStorage.volume_name)"
            )
        ),
        m.test_storage_get_orders_by_volume_name_then_id_in_both_branches,
        None,
    ),
    (
        "E5d model: FabricStorage.sites relationship order_by -> 'StorageSites.site'",
        lambda: with_source(
            model=sub1(REAL_MODEL, MODEL_SITES_ORDER, "order_by='StorageSites.site'")
        ),
        m.test_storage_sites_relationship_keeps_id_order,
        None,
    ),
    (
        "E5e model: FabricStorage.sites relationship loses order_by",
        lambda: with_source(
            model=sub1(
                REAL_MODEL,
                ",\n                            order_by='StorageSites.id')",
                ")",
            )
        ),
        m.test_storage_sites_relationship_keeps_id_order,
        None,
    ),
]


def run_pin(fn, op):
    if op is None:
        fn()
    else:
        fn(op)


def main():
    rows = []
    for entry in MUTATIONS:
        label, apply, fn, op = entry[:4]
        expect = entry[4] if len(entry) > 4 else "RED"
        restore()
        try:
            run_pin(fn, op)
            base = "green"
        except AssertionError:
            base = "red"
        restore()
        try:
            apply()
            run_pin(fn, op)
            outcome, detail = "PASSED", ""
        except AssertionError as exc:
            outcome, detail = "FAILED", str(exc).splitlines()[0][:150]
        except Exception:
            outcome, detail = "ERROR", traceback.format_exc().splitlines()[-1][:150]
        finally:
            restore()
        if expect == "RED":
            verdict = (
                "ok (red)" if outcome == "FAILED" and base == "green" else "NOT CAUGHT"
            )
        else:
            verdict = (
                "ok (xpass)" if outcome == "PASSED" and base == "red" else "NOT CAUGHT"
            )
        rows.append((label, base, outcome, verdict, detail))

    bad = 0
    for label, base, outcome, verdict, detail in rows:
        print("%-11s baseline=%-5s mutated=%-6s  %s" % (verdict, base, outcome, label))
        if detail:
            print("            " + detail)
        bad += verdict == "NOT CAUGHT"
    print("\n%d mutations, %d not caught" % (len(rows), bad))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
