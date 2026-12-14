"""DB-free structural pins for the step-14 FastAPI pilot (server/fabric_api/).

These run in the DEFAULT dev env — the pilot dependency group is opt-in, so
nothing here imports fabric_api or fastapi. All pins parse source with
ast/read_text (the codex rule from the step-14 plan review).

Pinned invariants:
  * the `pilot` dependency group exists with the async stack (incl. greenlet,
    whose SQLAlchemy conditional dep skips macOS arm64);
  * the ported routers preserve the Connexion operationIds and paths;
  * DoD #8: every op in PORTED_OPERATION_IDS declares x-fabric-authz
    sideEffects all-false in swagger.yaml, and the legacy handlers behind
    them make no direct write/email/COmanage-mutation call (17c-0);
  * A3 (17e-3): every op in PORTED_WRITE_OPERATION_IDS declares
    writesDatabase TRUE with the remote-I/O flags false, is a POST/PUT/
    PATCH/DELETE, and its legacy handler names no remote-I/O call -- the
    write set carries A3's assertions, the read set keeps its own unchanged;
  * A4(f) (17f-3): PORTED_ENQUEUE_OPERATION_IDS is a subset of the write set
    holding only the three quotas writes; its members keep every write-set
    assertion, are the only routes that may be PUT, and are the only
    handlers exempt from the ``enqueue_job`` name -- and only while
    test_quotas_policy_handler_signals pins the single async-branch site;
  * every test module touching fabric_api guards collection with
    pytest.importorskip("fastapi") BEFORE the first such import;
  * fabric_api never imports the Flask-bound response_code/controllers
    chain — only swagger_server root, database.*, and api_logger;
  * the wire-parity constants survive refactors (constant 400 details string
    with its trailing space; the delete_none/indent serialization fork);
  * 16b: the fastapi-server compose service ships correctly wired (shared
    image, run_fastapi arm, no published ports);
  * 16c: the nginx routing map ships exactly the three rehearsed pilot GET
    arms — anything more is a deliberate cutover decision, and per-tier
    enablement still happens in the bind-mounted rendered copy.
"""

import ast
import os
import re
import tomllib

import yaml

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_SERVER_DIR = os.path.dirname(os.path.dirname(_THIS_DIR))
_REPO_ROOT = os.path.dirname(_SERVER_DIR)
_FABRIC_API_DIR = os.path.join(_SERVER_DIR, "fabric_api")
_RESPONSE_CODE_DIR = os.path.join(_SERVER_DIR, "swagger_server", "response_code")

# operationId -> (method, path). Method-aware since 17e-3 (A3 clause (d)):
# GET and POST on /storage are two operations on one path, and a non-GET
# route is no longer "unnamed" -- it must be registered here with its method
# AND belong to PORTED_WRITE_OPERATION_IDS.
EXPECTED_ROUTES = {
    "version_get": ("get", "/version"),
    "announcements_get": ("get", "/announcements"),
    "announcements_uuid_get": ("get", "/announcements/{uuid}"),
    "projects_uuid_get": ("get", "/projects/{uuid}"),
    # step 17 domain 1 -- core-api-metrics
    "core_api_metrics_overview_get": ("get", "/core-api-metrics/overview"),
    "core_api_metrics_events_get": ("get", "/core-api-metrics/events"),
    "core_api_metrics_events_people_membership_uuid_get": (
        "get",
        "/core-api-metrics/events/people-membership/{uuid}",
    ),
    "core_api_metrics_events_projects_membership_uuid_get": (
        "get",
        "/core-api-metrics/events/projects-membership/{uuid}",
    ),
    "core_api_metrics_people_get": ("get", "/core-api-metrics/people"),
    "core_api_metrics_people_details_uuid_get": (
        "get",
        "/core-api-metrics/people-details/{uuid}",
    ),
    "core_api_metrics_projects_get": ("get", "/core-api-metrics/projects"),
    "core_api_metrics_projects_details_uuid_get": (
        "get",
        "/core-api-metrics/projects-details/{uuid}",
    ),
    # step 17 domain 2 -- journey-tracker
    "journey_tracker_people_get": ("get", "/journey-tracker/people"),
    # step 17 domain 3 -- people reads
    "people_get": ("get", "/people"),
    "people_uuid_get": ("get", "/people/{uuid}"),
    "people_preferences_get": ("get", "/people/preferences"),
    "people_profile_otheridentity_types_get": ("get", "/people/profile/otheridentity-types"),
    "people_profile_personalpage_types_get": ("get", "/people/profile/personalpage-types"),
    "people_profile_preferences_get": ("get", "/people/profile/preferences"),
    "people_services_auth_get": ("get", "/people/services-auth"),
    # step 17 domain 4 -- storage: three reads and the first three writes
    "storage_get": ("get", "/storage"),
    "storage_post": ("post", "/storage"),
    "storage_sites_get": ("get", "/storage/sites"),
    "storage_uuid_get": ("get", "/storage/{uuid}"),
    "storage_uuid_delete": ("delete", "/storage/{uuid}"),
    "storage_uuid_patch": ("patch", "/storage/{uuid}"),
    # step 17 domain 5 -- quotas (17f-3): two reads, three writes, the first
    # PUT; the writes are PORTED_ENQUEUE_OPERATION_IDS (A4(f))
    "quotas_get": ("get", "/quotas"),
    "quotas_post": ("post", "/quotas"),
    "quotas_uuid_get": ("get", "/quotas/{uuid}"),
    "quotas_uuid_put": ("put", "/quotas/{uuid}"),
    "quotas_uuid_delete": ("delete", "/quotas/{uuid}"),
}
# put since 17f-3 (A4(f)), for the enqueue set's quotas_uuid_put only:
# test_ported_enqueue_operation_ids_are_the_a4_quotas_writes
WRITE_METHODS = {"post", "put", "patch", "delete"}
# A4 admits domain 5's enqueue and nothing else (box (g), 2b's enqueue, is
# unticked): the enqueue set may never hold an op outside these three.
A4_QUOTAS_WRITES = {"quotas_post", "quotas_uuid_put", "quotas_uuid_delete"}

_CANONICAL_SPEC = os.path.join(_SERVER_DIR, "swagger_server", "swagger", "swagger.yaml")


def _read(*parts):
    with open(os.path.join(*parts)) as fh:
        return fh.read()


def _fabric_api_py_files():
    out = []
    for dirpath, _dirs, files in os.walk(_FABRIC_API_DIR):
        for name in files:
            if name.endswith(".py"):
                out.append(os.path.join(dirpath, name))
    return sorted(out)


def test_pilot_dependency_group_declared():
    with open(os.path.join(_REPO_ROOT, "pyproject.toml"), "rb") as fh:
        pyproject = tomllib.load(fh)
    groups = pyproject.get("dependency-groups") or {}
    assert "pilot" in groups, "pyproject must declare the opt-in pilot dependency group"
    joined = " ".join(groups["pilot"])
    for dep in ("fastapi", "uvicorn", "pydantic", "asyncpg", "greenlet"):
        assert dep in joined, "pilot group must include %s" % dep
    dev_joined = " ".join(groups.get("dev") or [])
    assert "fastapi" not in dev_joined, "pilot deps must stay out of the dev group"


def test_router_operation_ids_and_paths_preserved():
    found = {}
    unnamed = []
    # Every router module, not a hand-kept list: a new domain's router that
    # nobody added here would otherwise never be checked (domain 1's was not).
    routers_dir = os.path.join(_FABRIC_API_DIR, "routers")
    route_methods = {"get", "post", "put", "patch", "delete", "head", "options",
                     "api_route", "add_api_route"}
    for name in sorted(os.listdir(routers_dir)):
        if not name.endswith(".py") or name == "__init__.py":
            continue
        tree = ast.parse(_read(routers_dir, name))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not (isinstance(func, ast.Attribute) and func.attr in route_methods):
                continue
            if not (isinstance(func.value, ast.Name) and func.value.id == "router"):
                continue
            path = None
            op_id = None
            if node.args and isinstance(node.args[0], ast.Constant):
                path = node.args[0].value
            for kw in node.keywords:
                if kw.arg == "operation_id" and isinstance(kw.value, ast.Constant):
                    op_id = kw.value.value
            if op_id is None or func.attr not in {"get"} | WRITE_METHODS:
                # a route with no literal operationId, or an unregistered
                # method, escapes both the registry and the DoD #8 / A3 pins
                unnamed.append("%s: router.%s(%r)" % (name, func.attr, path))
                continue
            found[op_id] = (func.attr, path)
    assert not unnamed, (
        "router routes must be GET/POST/PUT/PATCH/DELETE with a literal "
        "operation_id: %s" % unnamed
    )
    assert found == EXPECTED_ROUTES, (
        "ported routes must preserve Connexion operationIds/methods/paths: %s" % found
    )
    # DB-free half of the registry tie (the pilot-group openapi test holds the
    # other): a routed op missing from both sets would skip the DoD #8 / A3
    # declaration pins on a default run -- and a GET in the write set (or a
    # write in the read set) would be pinned against the wrong invariants.
    reads, writes = _ported_operation_ids(), _ported_write_operation_ids()
    assert set(found) == reads | writes, (
        "router operationIds and the ported sets diverge: routed-only %s,"
        " registry-only %s"
        % (sorted(set(found) - (reads | writes)), sorted((reads | writes) - set(found)))
    )
    assert not reads & writes, "an op in both ported sets: %s" % sorted(reads & writes)
    assert {op for op, (m, _p) in found.items() if m == "get"} == reads
    assert {op for op, (m, _p) in found.items() if m in WRITE_METHODS} == writes


def _main_py_name_set(name):
    """A module-level ``name = {...}`` of fabric_api/main.py as a set, read by
    AST (DB-free and pilot-group-free: this module must not import
    fabric_api); None when the name is not assigned."""
    tree = ast.parse(_read(_FABRIC_API_DIR, "main.py"))
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == name
        ):
            return set(ast.literal_eval(node.value))
    return None


def _ported_operation_ids():
    """PORTED_OPERATION_IDS from fabric_api/main.py: the READ set, whose
    invariants (writesDatabase false, GET) are unchanged by A3."""
    found = _main_py_name_set("PORTED_OPERATION_IDS")
    assert found is not None, "fabric_api/main.py lost PORTED_OPERATION_IDS"
    return found


def _ported_write_operation_ids():
    """PORTED_WRITE_OPERATION_IDS from fabric_api/main.py: the WRITE set A3
    clause (d) created at 17e-3 (empty if the name ever goes away)."""
    return _main_py_name_set("PORTED_WRITE_OPERATION_IDS") or set()


def _ported_enqueue_operation_ids():
    """PORTED_ENQUEUE_OPERATION_IDS from fabric_api/main.py: the A4(f) subset
    of the write set whose writes also enqueue a job (empty if absent)."""
    return _main_py_name_set("PORTED_ENQUEUE_OPERATION_IDS") or set()


def _enqueue_site_problems():
    """A4(f)'s condition, read from the domain signals test itself: it
    declares the single async-branch site (module, function, branch) and its
    checker finds that site and nothing else in today's legacy closure.
    Returns a list of problems (empty = the site is pinned)."""
    from swagger_server.test import test_quotas_policy_handler_signals as signals

    problems = []
    if getattr(signals, "ENQUEUE_SITE", None) != (
        "response_code.quotas_operations",
        "run_quota_operation",
        "respond_async",
    ):
        problems.append("ENQUEUE_SITE is %r" % (getattr(signals, "ENQUEUE_SITE", None),))
    if not callable(getattr(signals, "test_enqueue_is_only_on_the_async_branch", None)):
        problems.append("test_enqueue_is_only_on_the_async_branch is gone")
    problems.extend(signals.enqueue_site_problems())
    return problems


def _ported_spec_operations(ported=None):
    """{operationId: (method, path, operation)} for every op in ``ported``
    (default: the read set), from the canonical swagger.yaml (D6: it stays
    authoritative until step 18)."""
    with open(_CANONICAL_SPEC) as fh:
        spec = yaml.safe_load(fh)
    ported = _ported_operation_ids() if ported is None else ported
    out = {}
    for path, item in spec["paths"].items():
        for method, op in item.items():
            if isinstance(op, dict) and op.get("operationId") in ported:
                out[op["operationId"]] = (method, path, op)
    missing = ported - set(out)
    assert not missing, "ported ops absent from swagger.yaml: %s" % sorted(missing)
    return out


def test_ported_operations_declare_no_side_effects():
    """DoD #8 made mechanical: an async read endpoint exists only where
    side-effect-free behaviour is proven (core-api-plan.md, DoD #8).

    The declaration is swagger.yaml's x-fabric-authz.sideEffects, generated
    from auth_policy.yaml. Every ported READ must declare all three false; an
    op whose policy still says it calls COmanage or writes the database
    (whoami, check-cookie -- domain 2b) cannot join PORTED_OPERATION_IDS
    until the policy changes, and the policy may only change once the handler
    does. Do not weaken this to admit an "enqueue-only" write -- that is a
    plan amendment, not a test edit. Amendment A3 (docs/step15-gate-decision.md
    §A3, clause (d)) is that amendment for WRITE domains: it did not weaken
    this pin, it split the registry -- the write ports carry their own
    assertions in test_ported_write_operations_declare_local_writes_only.
    """
    offenders = {}
    for op_id, (method, path, op) in sorted(_ported_spec_operations().items()):
        side_effects = (op.get("x-fabric-authz") or {}).get("sideEffects")
        if side_effects != {
            "callsComanage": False,
            "writesDatabase": False,
            "sendsEmail": False,
        }:
            offenders[op_id] = side_effects
        assert method == "get", "%s is %s %s: only GETs join PORTED_OPERATION_IDS" % (
            op_id,
            method.upper(),
            path,
        )
    assert not offenders, "ported ops declaring side effects: %s" % offenders


def test_ported_write_operations_declare_local_writes_only():
    """A3 clause (c)+(d) (docs/step15-gate-decision.md §A3): a write port is
    declared honestly -- writesDatabase TRUE, callsComanage and sendsEmail
    FALSE in the generated x-fabric-authz block -- and is a POST, PUT, PATCH
    or DELETE. A write op whose policy says it calls COmanage or sends mail
    (admin, projects and 2b reach sagas and COmanage) is OUTSIDE A3 and needs
    its own ruling before it can join this set. The quotas writes emit no
    domain event: their one job enqueue is admitted by A4 (signed
    2026-11-19), and since their port (17f-3) PUT is in the method set for
    them alone. The first members were the three storage writes (17e-3)."""
    writes = _ported_write_operation_ids()
    assert writes, "the write set exists and is non-empty since 17e-3"
    offenders = {}
    for op_id, (method, path, op) in sorted(_ported_spec_operations(writes).items()):
        side_effects = (op.get("x-fabric-authz") or {}).get("sideEffects")
        if side_effects != {
            "callsComanage": False,
            "writesDatabase": True,
            "sendsEmail": False,
        }:
            offenders[op_id] = side_effects
        assert method in WRITE_METHODS, "%s is %s %s: the write set is POST/PUT/PATCH/DELETE" % (
            op_id,
            method.upper(),
            path,
        )
    assert not offenders, "write ports declaring remote I/O (or no write): %s" % offenders


def test_ported_enqueue_operation_ids_are_the_a4_quotas_writes():
    """A4(f) (docs/step15-gate-decision.md §A4): PORTED_ENQUEUE_OPERATION_IDS
    is a subset of PORTED_WRITE_OPERATION_IDS, never of the read set, and
    holds only A4's quotas writes -- and all of them once any is ported.
    Its members keep every write-set assertion (re-checked here, not
    inherited by reference): writesDatabase true, callsComanage/sendsEmail
    false, a write method. PUT is admitted for members only."""
    reads, writes = _ported_operation_ids(), _ported_write_operation_ids()
    enqueue = _ported_enqueue_operation_ids()
    assert enqueue <= writes, "enqueue ops outside the write set: %s" % sorted(enqueue - writes)
    assert not enqueue & reads, sorted(enqueue & reads)
    assert enqueue <= A4_QUOTAS_WRITES, (
        "A4 admits the quotas writes' enqueue only; %s need their own ruling"
        % sorted(enqueue - A4_QUOTAS_WRITES)
    )
    # a ported quotas write IS an enqueue write: it cannot sit in the write
    # set without the enqueue set naming it (that would hide the exemption's
    # subject from the A4 pins)
    assert writes & A4_QUOTAS_WRITES == enqueue, (
        sorted(writes & A4_QUOTAS_WRITES),
        sorted(enqueue),
    )
    for op_id, (method, path, op) in sorted(_ported_spec_operations(enqueue).items()):
        assert (op.get("x-fabric-authz") or {}).get("sideEffects") == {
            "callsComanage": False,
            "writesDatabase": True,
            "sendsEmail": False,
        }, op_id
        assert method in WRITE_METHODS, (op_id, method, path)
    # "only for listed ops": the one registered PUT is an A4 quotas write,
    # and once ported it is an enqueue member (EXPECTED_ROUTES is what the
    # router must equal: test_router_operation_ids_and_paths_preserved)
    puts = {op for op, (m, _p) in EXPECTED_ROUTES.items() if m == "put"}
    assert puts == {"quotas_uuid_put"} and puts <= A4_QUOTAS_WRITES, puts
    assert puts & (reads | writes) <= enqueue, (
        "ported PUT routes outside PORTED_ENQUEUE_OPERATION_IDS: %s"
        % sorted((puts & (reads | writes)) - enqueue)
    )


def test_ported_legacy_get_handlers_have_no_direct_side_effect_calls():
    """Pin the direct runtime half of the side-effect-free gate declaration.

    Policy/OpenAPI drift tests pin the declared metadata to the exported
    contract; this AST guard separately prevents a ported legacy GET from
    acquiring an obvious DB write, lifecycle recompute, email send, or direct
    COmanage mutation without failing the pilot gate.

    A3 clause (a)+(d) (17e-3): the handlers behind PORTED_WRITE_OPERATION_IDS
    are exempt from the ``db.session.*`` half -- writing their own rows is
    what they are for -- and keep the remote-I/O-name half in full: no
    ``emit_domain_event``, ``enqueue_job``, ``core_api_send_email`` or
    COmanage mutation may appear in a ported write handler. (The closure
    beyond the handler body is the per-domain signals test's job:
    test_storage_policy_handler_signals for domain 4,
    test_quotas_policy_handler_signals for domain 5.)

    A4(f) (17f-3): members of PORTED_ENQUEUE_OPERATION_IDS -- and only they
    -- are exempt from the ``enqueue_job`` name, and only while the quotas
    signals test pins the single async-branch site
    (quotas_operations.run_quota_operation, inside ``if respond_async:``).
    The condition is mechanical: a non-empty enqueue set requires
    _enqueue_site_problems() to be empty, and the exemption is granted from
    that same check. The legacy handler BODIES name no enqueue_job today
    (it lives in quotas_operations), so this half passes them vacuously;
    the closure check is the signals test's.
    """
    # Derived from both ported sets via each op's
    # x-openapi-router-controller, so a newly ported domain is covered the
    # moment it joins a registry (the old hand-kept map stopped at the four
    # pre-17 ops and never learned about metrics).
    writes = _ported_write_operation_ids()
    enqueue = _ported_enqueue_operation_ids()
    site_problems = _enqueue_site_problems() if enqueue else []
    assert not site_problems, (
        "PORTED_ENQUEUE_OPERATION_IDS is non-empty but the quotas signals "
        "test no longer pins the single async-branch enqueue site, so the "
        "A4(f) exemption lapses: %s" % site_problems
    )
    enqueue_exempt = enqueue if enqueue and not site_problems else set()
    handlers = {}
    for op_id, (_method, _path, op) in sorted(
        _ported_spec_operations(_ported_operation_ids() | writes).items()
    ):
        module = op["x-openapi-router-controller"].rsplit(".", 1)[-1]
        handlers.setdefault(module + ".py", []).append(op_id)
    forbidden_names = {
        # committed writes by another route: the whoami/check-cookie
        # person_refresh enqueue and the email outbox producer (plan §7.2)
        "enqueue_job",
        "emit_domain_event",
        "projects_set_active",
        "core_api_send_email",
        "create_comanage_role",
        "delete_comanage_role",
        "update_comanage_role",
    }
    offenders = []
    for filename, function_names in handlers.items():
        tree = ast.parse(_read(_RESPONSE_CODE_DIR, filename))
        functions = {
            node.name: node
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for function_name in function_names:
            node = functions[function_name]
            for call in (n for n in ast.walk(node) if isinstance(n, ast.Call)):
                rendered = ast.unparse(call.func)
                direct_db_write = function_name not in writes and rendered in {
                    "db.session.add",
                    "db.session.delete",
                    "db.session.flush",
                    "db.session.commit",
                }
                name = rendered.rsplit(".", 1)[-1]
                named_side_effect = name in forbidden_names and not (
                    name == "enqueue_job" and function_name in enqueue_exempt
                )
                if direct_db_write or named_side_effect:
                    offenders.append(
                        "%s:%s calls %s" % (filename, function_name, rendered)
                    )
    assert not offenders, offenders


def test_pilot_test_modules_guard_fastapi_import():
    """importorskip('fastapi') must appear BEFORE any fabric_api/fastapi import
    in every collected test module, or the default env breaks at collection."""
    offenders = []
    for name in sorted(os.listdir(_THIS_DIR)):
        if not (name.startswith("test_") and name.endswith(".py")):
            continue
        source = _read(_THIS_DIR, name)
        uses = re.search(
            r"^\s*(from\s+(fabric_api|fastapi)[.\s]|import\s+(fabric_api|fastapi)\b)",
            source,
            re.MULTILINE,
        )
        if not uses:
            continue
        guard = source.find('importorskip("fastapi")')
        if guard == -1 or guard > uses.start():
            offenders.append(name)
    assert not offenders, (
        "test modules importing fabric_api/fastapi must call "
        "pytest.importorskip('fastapi') before that import: %s" % offenders
    )


def test_fabric_api_import_fence():
    """The pilot may import swagger_server root (version consts),
    database.* (shared table catalog), and api_logger (lean logging config;
    allowed at 16a so the ported auth stack writes byte-identical AUTHN
    audit lines into the same metrics sink) — never the
    response_code/controllers chain, which is Flask-bound and historically
    instantiated the COmanage client at import time."""
    offenders = []
    for path in _fabric_api_py_files():
        tree = ast.parse(_read(path))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for name in names:
                if not name.startswith("swagger_server"):
                    continue
                if name in ("swagger_server", "swagger_server.api_logger") or (
                    name.startswith("swagger_server.database")
                ):
                    continue
                offenders.append(
                    "%s imports %s" % (os.path.relpath(path, _SERVER_DIR), name)
                )
    assert not offenders, offenders


def test_wire_parity_constants_pinned():
    validation = _read(_FABRIC_API_DIR, "validation.py")
    # the constant every request-shape failure renders — trailing space included
    # Bug-compat verdict: FROZEN, permanent contract (step-15 gate decision
    # D7 item 1). Do not "fix" the empty str(BadRequestProblem) rendering or
    # the trailing space without amending docs/step15-gate-decision.md Part D.
    assert '"Validation error or other malformed request type: "' in validation

    responses = _read(_FABRIC_API_DIR, "responses.py")
    assert "def delete_none" in responses
    assert 'INTERNAL_ERROR_DETAILS = "An internal server error occurred."' in responses
    assert "details = INTERNAL_ERROR_DETAILS" in responses
    # the env-coupled serialization fork: indent!=0 skips delete_none for
    # success bodies but errors delete_none in both branches
    assert "json.dumps(body, indent=indent, sort_keys=True)" in responses
    assert "json.dumps(delete_none(body), sort_keys=True)" in responses

    legacy_responses = _read(_RESPONSE_CODE_DIR, "cors_response.py")
    assert "INTERNAL_ERROR_DETAILS = 'An internal server error occurred.'" in (
        legacy_responses
    )
    assert "errors.details = INTERNAL_ERROR_DETAILS" in legacy_responses
    assert "x_error=INTERNAL_ERROR_DETAILS" in legacy_responses


def test_fastapi_service_wiring():
    """16b deliberately replaces the step-14 "pilot is local-only" pin: the
    FastAPI service now ships in compose, deployable with ZERO routed traffic
    (test_fastapi_routing_template pins the zero-traffic half). Structural
    pins via the YAML parse, not whitespace."""
    compose = yaml.safe_load(_read(_REPO_ROOT, "docker-compose.yml.template"))
    services = compose["services"]
    assert "fastapi-server" in services, "16b ships a fastapi-server service"
    service = services["fastapi-server"]
    assert service["image"] == services["flask-server"]["image"], (
        "fastapi-server must reuse the flask-server image — one build, the "
        "entrypoint arm selects the stack"
    )
    assert service["command"] == ["run_fastapi"]
    assert service["container_name"] == "api-fastapi-server"
    assert "ports" not in service, (
        "fastapi-server must publish NO ports: it is reachable only from "
        "nginx on the compose network"
    )
    volumes = [str(v) for v in service.get("volumes", [])]
    assert any(v.startswith("./logs/metrics:/code/logs/metrics") for v in volumes), (
        "fastapi-server must mount the shared metrics sink (AUTHN audit "
        "continuity with flask-server)"
    )
    healthcheck_cmd = " ".join(
        map(str, (service.get("healthcheck") or {}).get("test", []))
    )
    assert "/version" in healthcheck_cmd, "healthcheck must probe /version"

    entrypoint = _read(_REPO_ROOT, "docker-entrypoint.sh")
    assert "'run_fastapi'" in entrypoint, "entrypoint must gain the run_fastapi arm"
    assert "uvicorn --factory fabric_api.main:create_app" in entrypoint
    assert "${FASTAPI_WORKERS:-4}" in entrypoint, (
        "worker count comes from FASTAPI_WORKERS with a working default"
    )
    assert re.search(
        r"^export FASTAPI_WORKERS=", _read(_REPO_ROOT, "env.template"), re.M
    )

    dockerfile = _read(_REPO_ROOT, "Dockerfile")
    assert "--group pilot" in dockerfile, (
        "the shared image must bake the pilot dependency group so the "
        "run_fastapi arm has uvicorn/fastapi available"
    )


def test_fastapi_routing_template():
    """16c: the template ships the three rehearsed pilot arms ACTIVE — exactly
    those, nothing else (a tier still flips only when its bind-mounted
    rendered copy is updated per the runbook). Pins the traps the step-14c
    rehearsal caught: auth_request_set re-bindings and limit_req do not
    inherit into a named location, and OPTIONS must terminate before the 418
    selector."""
    template = _read(_REPO_ROOT, "nginx", "default.conf.template")
    code = "\n".join(raw.split("#", 1)[0] for raw in template.splitlines())

    # the map exists and carries EXACTLY the default + the 3 pilot GET arms
    map_pattern = r'map "\$request_method:\$uri" \$fastapi_route \{(.*?)\}'
    active_map = re.search(map_pattern, code, re.S)
    assert active_map, "the $fastapi_route map must exist at http scope"
    arms = []
    for line in active_map.group(1).splitlines():
        if not line.strip():
            continue
        parts = line.strip().rstrip(";").split()
        arms.append((" ".join(parts[:-1]), parts[-1]))
    assert arms == [
        ("default", "0"),
        ('"GET:/version"', "1"),
        ('"GET:/announcements"', "1"),
        ("~^GET:/announcements/[^/]+$", "1"),
    ], (
        "the shipped map must route exactly the three step-16c pilot reads "
        "(GET-only, D5) and default everything else to Connexion — any new "
        "arm is a deliberate cutover decision with its own evidence: %r" % arms
    )

    # arms — active or commented — may only ever name a step-17 arm method:
    # GET/POST/PUT/PATCH/DELETE (A3 admits the storage writes; 17e-5 ships
    # their commented arms; A4(f) adds PUT at 17f-3 for quotas_uuid_put
    # only). HEAD/OPTIONS stay on Connexion/nginx (D5), so a key naming
    # either fails here. The method set is the routing-arms grammar's, not
    # a second copy.
    # The method set the routing-arm checks use (tests/ops/scripts/
    # test_step17_routing_arms.py). Kept literal: that module is operations
    # tooling and is not published, so this published test cannot import it.
    _ARM_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")

    assert set(_ARM_METHODS) == {"GET", "POST", "PUT", "PATCH", "DELETE"}
    arm_method = re.compile(r'^("|~\^)(%s):' % "|".join(_ARM_METHODS))
    raw_map = re.search(map_pattern, template, re.S).group(1)
    for line in raw_map.splitlines():
        arm = line.strip().lstrip("#").strip()
        if arm.startswith("default") or not arm.endswith("1;"):
            continue
        assert arm_method.match(arm), (
            "only GET/POST/PUT/PATCH/DELETE arms may ever be listed in the "
            "routing map (never HEAD/OPTIONS, D5): %r" % arm
        )
    for refused in ('"HEAD:/storage" 1;', '"OPTIONS:/storage" 1;',
                    '~^HEAD:/quotas/[^/]+$ 1;', '"get:/storage" 1;'):
        assert not arm_method.match(refused), refused
    for admitted in ('"POST:/storage" 1;', '~^PATCH:/storage/[^/]+$ 1;',
                     '~^DELETE:/storage/[^/]+$ 1;', '"GET:/storage" 1;',
                     '~^PUT:/quotas/[^/]+$ 1;'):
        assert arm_method.match(admitted), admitted
    # the projects probe arm is runbook-only (16c step 5) — never shipped,
    # even commented: its authenticated tiers are exactly the risk under test
    assert "GET:/projects" not in raw_map

    # 418 is the internal transfer, selected AFTER the OPTIONS preflight block
    assert re.search(r"error_page\s+418\s*=\s*@fastapi\s*;", code)
    root_location = code[code.index("location / {") : code.index("location @fastapi")]
    assert "return 418;" in root_location
    assert root_location.index(
        "if ($request_method = 'OPTIONS')"
    ) < root_location.index("if ($fastapi_route_vetted = 1)"), (
        "the OPTIONS preflight block must precede the 418 selector: "
        "preflights terminate at nginx (D5) whatever the map says"
    )
    # 17d: the selector reads the raw-path veto, never $fastapi_route
    # directly, and the veto map can only take a request OFF an arm: its
    # default is the route verdict and every other value is 0
    assert "if ($fastapi_route = 1)" not in code
    # (read from the raw template: a key may carry a `#`, which `code` cuts)
    veto = re.search(r"map \$request_uri \$fastapi_route_vetted \{(.*?)\n\}", template, re.S)
    assert veto, "the raw-path veto map must exist at http scope"
    entries = [line.split() for line in veto.group(1).splitlines() if line.strip()]
    assert entries[0] == ["default", "$fastapi_route;"], entries
    assert len(entries) > 1 and all(e[-1] == "0;" for e in entries[1:]), entries

    # the named location: upstream, all four re-bindings, both limit_req lines
    fastapi_block = code[code.index("location @fastapi") :]
    fastapi_block = fastapi_block[: fastapi_block.index("}")]
    # The upstream must resolve at REQUEST time, not config-load time: a literal
    # proxy_pass host is cached by nginx at load, so recreating an app container
    # can hand its freed address to the other arm and silently cross the two
    # stacks - wrong backend, valid response, nothing in the error log (observed
    # on alpha-6 2026-08-31; fixed by #213/#214/#215). So pin the variable form.
    assert "set $fastapi_upstream fastapi-server;" in fastapi_block, (
        "the @fastapi upstream must go through a variable so `resolver` applies; "
        "a literal host is resolved once at config load and can cross upstreams"
    )
    assert "proxy_pass http://$fastapi_upstream:6000$request_uri;" in fastapi_block, (
        "a variable proxy_pass URI is NOT re-escaped by nginx, so it must be "
        "$request_uri - $uri is percent-decoded and an encoded space becomes a "
        "malformed upstream request line (caught on beta-3, never reached uis)"
    )
    assert "$uri$is_args$args" not in fastapi_block, (
        "$uri$is_args$args in a variable proxy_pass is the #214 defect"
    )
    for var in (
        "x_vouch_user",
        "x_vouch_idp_idtoken",
        "x_vouch_idp_accesstoken",
        "x_vouch_idp_refreshtoken",
    ):
        assert (
            "auth_request_set $auth_resp_%s $upstream_http_%s;" % (var, var)
        ) in fastapi_block, (
            "auth_request_set must be re-bound in @fastapi (vouch-proxy#26) — "
            "without it the upstream silently sees anonymous requests on "
            "exactly the routed endpoints"
        )

    # identity headers and rate limits reach BOTH upstream locations
    assert len(re.findall(r"proxy_set_header X-Vouch-User\b", code)) == 2
    for zone in ("fabt_token", "bastion_path"):
        assert len(re.findall(r"limit_req\s+zone=%s\b" % zone, code)) == 2, (
            "limit_req does not inherit into named locations (the W1c trap): "
            "zone %s must be applied in BOTH location / and @fastapi" % zone
        )

    # the baseline log format: rt= appended at line END so every left-anchored
    # positional parser (429 alert, measure-request-rates) is unaffected
    assert re.search(r"log_format\s+core_api_timed", code)
    assert "rt=$request_time';" in code, (
        "rt=$request_time must terminate the log_format line — parsers read "
        "left-anchored fields and capture-cutover-baseline.sh reads the suffix"
    )
    assert len(re.findall(r"access_log\s+\S+\s+core_api_timed;", code)) == 2, (
        "both server blocks must select core_api_timed: server-level "
        "access_log REPLACES the http-level main, while an http-level "
        "addition would double-log every request"
    )


def test_identity_shim_is_gone():
    """The step-16 D3 gate: the dev identity shim must not reach a deployed
    configuration. 16a satisfies it maximally — the shim is DELETED, and this
    pin asserts its env gate and header appear nowhere in fabric_api source
    or in any deployable artifact. Real identity resolution is deps/auth.py,
    which only ever decodes the vouch cookie or a bearer credential."""
    assert not os.path.exists(os.path.join(_FABRIC_API_DIR, "deps", "identity.py"))
    shim_markers = ("FASTAPI_PILOT_IDENTITY_SHIM", "X-Pilot-Sub")
    offenders = []
    sources = {
        os.path.relpath(p, _SERVER_DIR): _read(p) for p in _fabric_api_py_files()
    }
    for artifact in (
        "env.template",
        "docker-compose.yml.template",
        "docker-entrypoint.sh",
    ):
        sources[artifact] = _read(_REPO_ROOT, artifact)
    for name, source in sources.items():
        for marker in shim_markers:
            if marker in source:
                offenders.append("%s contains %s" % (name, marker))
    assert not offenders, offenders


def test_people_one_defaults_match_the_legacy_model():
    """17d-4: the port's other view starts from every PeopleOne attribute at
    its codegen default, because legacy's to_dict() emits them all and the
    indent-2 branch of cors_200 keeps the nulls. A field added to the model
    (or a default changed) must move the port too, or indent-2 bytes diverge
    while every indent-0 A/B stays green."""
    import ast

    from swagger_server.models.people_one import PeopleOne

    # read by AST: importing the service configures ORM mappers DB-free runs
    # never finish wiring
    src = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "..", "fabric_api", "services", "people.py"
    )
    with open(src, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    defaults = [
        ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign)
        and [t.id for t in node.targets if isinstance(t, ast.Name)] == ["_PEOPLE_ONE_DEFAULTS"]
    ]
    assert len(defaults) == 1, "fabric_api/services/people.py must assign _PEOPLE_ONE_DEFAULTS once"
    assert defaults[0] == PeopleOne().to_dict()
