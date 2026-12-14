"""DB-free tests for the step 11c quotas operations producer and its lean
mutation core.

Covers header parsing, the Idempotency-Key replay response mapping, the
enum validators, and AST pins for the structural rules (handlers mutate only
through the control plane; the core never commits; the worker-imported
modules stay lean). Everything that needs Postgres (execution, replay,
423, the async worker path) lives in test_quotas_operations_live.py.
"""

import ast
import json
import os

from types import SimpleNamespace

import pytest
import yaml
from flask import Flask

from swagger_server.database.models.operations import EnumOperationStatus
from swagger_server.response_code import quotas_core, quotas_operations

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_RESPONSE_CODE_DIR = os.path.join(os.path.dirname(_THIS_DIR), "response_code")
_QUOTAS_CONTROLLER_PATH = os.path.join(_RESPONSE_CODE_DIR, "quotas_controller.py")
_QUOTAS_CORE_PATH = os.path.join(_RESPONSE_CODE_DIR, "quotas_core.py")
_QUOTAS_OPERATIONS_PATH = os.path.join(_RESPONSE_CODE_DIR, "quotas_operations.py")
_SWAGGER_PATH = os.path.join(os.path.dirname(_THIS_DIR), "swagger", "swagger.yaml")

_app = Flask(__name__)


def _ctx(headers=None):
    return _app.test_request_context(headers=headers or {})


def _fake_operation(status, **overrides):
    values = dict(
        uuid="op-uuid-1",
        status=status,
        operation_type="quotas_update",
        resource_uuid="quota-uuid-1",
        result_json=None,
        error_json=None,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _body(response):
    return json.loads(response.data)


# ---------------------------------------------------------------------------
# Header parsing (flask.request.headers - no spec header params by design)
# ---------------------------------------------------------------------------


def test_read_operation_headers_defaults():
    with _ctx():
        assert quotas_operations.read_operation_headers() == (None, False)


def test_read_operation_headers_idempotency_key():
    with _ctx({"Idempotency-Key": "  key-1  "}):
        assert quotas_operations.read_operation_headers() == ("key-1", False)
    with _ctx({"Idempotency-Key": "   "}):
        assert quotas_operations.read_operation_headers() == (None, False)


def test_read_operation_headers_prefer_respond_async():
    with _ctx({"Prefer": "respond-async"}):
        assert quotas_operations.read_operation_headers() == (None, True)
    with _ctx({"Prefer": "wait=1, RESPOND-ASYNC"}):
        assert quotas_operations.read_operation_headers() == (None, True)
    with _ctx({"Prefer": "wait=1"}):
        assert quotas_operations.read_operation_headers() == (None, False)


# ---------------------------------------------------------------------------
# Replay response mapping (recorded outcome -> HTTP)
# ---------------------------------------------------------------------------


def test_replay_succeeded_returns_captured_body():
    captured = {
        "results": [{"uuid": "q-1"}],
        "size": 1,
        "status": 200,
        "type": "quotas.details",
    }
    operation = _fake_operation(
        EnumOperationStatus.succeeded,
        result_json={"http_status": 200, "response_body": captured},
    )
    with _ctx():
        response = quotas_operations._replay_response(operation)
    assert response.status_code == 200
    assert _body(response) == captured


def test_replay_succeeded_without_body_points_at_operation():
    operation = _fake_operation(
        EnumOperationStatus.succeeded,
        result_json={"truncated": True},
    )
    with _ctx():
        response = quotas_operations._replay_response(operation)
    assert response.status_code == 200
    assert "op-uuid-1" in _body(response)["results"][0]["details"]


@pytest.mark.parametrize(
    "status", [EnumOperationStatus.pending, EnumOperationStatus.running]
)
def test_replay_in_flight_returns_202_with_location(status):
    operation = _fake_operation(status)
    with _ctx():
        response = quotas_operations._replay_response(operation)
    assert response.status_code == 202
    assert response.headers["Location"].endswith("/admin/operations/op-uuid-1")


def test_replay_failed_returns_recorded_status_and_details():
    operation = _fake_operation(
        EnumOperationStatus.failed,
        error_json={"http_status": 400, "details": "Quotas: already exists"},
    )
    with _ctx():
        response = quotas_operations._replay_response(operation)
    assert response.status_code == 400
    assert "already exists" in _body(response)["errors"][0]["details"]


def test_replay_failed_without_record_defaults_to_500():
    operation = _fake_operation(EnumOperationStatus.failed, error_json=None)
    with _ctx():
        response = quotas_operations._replay_response(operation)
    assert response.status_code == 500


def test_replay_cancelled_requires_new_key():
    operation = _fake_operation(EnumOperationStatus.cancelled)
    with _ctx():
        response = quotas_operations._replay_response(operation)
    assert response.status_code == 400
    assert "new Idempotency-Key" in _body(response)["errors"][0]["details"]


def test_replay_needs_reconciliation_is_unknown_outcome(caplog):
    operation = _fake_operation(EnumOperationStatus.needs_reconciliation)
    with _ctx():
        response = quotas_operations._replay_response(operation)
    assert response.status_code == 500
    assert _body(response)["errors"][0]["details"] == (
        "An internal server error occurred."
    )
    assert "op-uuid-1" in caplog.text


def test_accepted_response_carries_location_header():
    operation = _fake_operation(EnumOperationStatus.pending)
    with _ctx():
        response = quotas_operations._accepted_response(operation)
    assert response.status_code == 202
    assert response.headers["Location"].endswith("/admin/operations/op-uuid-1")
    body = _body(response)
    assert body["status"] == 202
    assert "op-uuid-1" in body["results"][0]["details"]


# ---------------------------------------------------------------------------
# Guarded terminal transition loss
# ---------------------------------------------------------------------------


def test_execute_rolls_back_and_raises_when_complete_guard_is_lost(monkeypatch):
    rolled_back = []
    committed = []
    fake_db = SimpleNamespace(
        session=SimpleNamespace(
            rollback=lambda: rolled_back.append(True),
            commit=lambda: committed.append(True),
        )
    )
    operation = _fake_operation(
        EnumOperationStatus.running,
        id=42,
        operation_type=quotas_operations.OPERATION_TYPE_UPDATE,
        request_json={"quota_limit": 2.0},
        requested_by_uuid="usr-1",
    )
    monkeypatch.setattr(quotas_operations, "db", fake_db)
    monkeypatch.setitem(
        quotas_operations._EXECUTORS,
        quotas_operations.OPERATION_TYPE_UPDATE,
        lambda _resource_uuid, _payload: {"status": 200},
    )
    monkeypatch.setattr(quotas_operations, "complete_operation", lambda *a, **k: None)

    with pytest.raises(quotas_operations.QuotaOperationTerminalTransitionError) as exc:
        quotas_operations.execute_quota_operation(operation, "api:test:1")

    assert "lost its execution lease" in str(exc.value)
    assert rolled_back == [True]
    assert committed == []


def test_run_quota_operation_maps_terminal_transition_loss_to_500(
    monkeypatch, caplog
):
    operation = _fake_operation(
        EnumOperationStatus.pending,
        id=43,
        operation_type=quotas_operations.OPERATION_TYPE_UPDATE,
        request_json={"quota_limit": 2.0},
    )
    monkeypatch.setattr(
        quotas_operations,
        "begin_operation",
        lambda **_kwargs: (operation, True, False),
    )
    monkeypatch.setattr(
        quotas_operations,
        "start_operation",
        lambda *_args, **_kwargs: operation,
    )

    def _lost_transition(*_args, **_kwargs):
        raise quotas_operations.QuotaOperationTerminalTransitionError("lost lease")

    monkeypatch.setattr(quotas_operations, "execute_quota_operation", _lost_transition)

    with _ctx():
        response = quotas_operations.run_quota_operation(
            quotas_operations.OPERATION_TYPE_UPDATE,
            "quota-uuid-1",
            "usr-1",
            {"quota_limit": 2.0},
        )

    assert response.status_code == 500
    assert _body(response)["errors"][0]["details"] == (
        "An internal server error occurred."
    )
    assert "lost lease" in caplog.text


# ---------------------------------------------------------------------------
# Core validators + error vocabulary
# ---------------------------------------------------------------------------


def test_enum_validators_casefold_and_return_members():
    # members, not name strings: a staged row must hold the enum member so the
    # response mapper can read .name/.value before any DB round-trip
    from swagger_server.database.models.quotas import (
        EnumResourceTypes,
        EnumResourceUnits,
    )

    assert quotas_core._validate_resource_type("CORE") is EnumResourceTypes.core
    assert quotas_core._validate_resource_unit("Hours") is EnumResourceUnits.hours
    with pytest.raises(quotas_core.QuotaValidationError):
        quotas_core._validate_resource_type("warp-drive")
    with pytest.raises(quotas_core.QuotaValidationError):
        quotas_core._validate_resource_unit("parsecs")


def test_error_vocabulary_maps_to_legacy_statuses():
    assert quotas_core.QuotaValidationError.http_status == 400
    assert quotas_core.QuotaNotFoundError.http_status == 404
    assert (
        quotas_core.QuotaConflictError.http_status == 409
    )  # was a 500 via bare except, then a 400 while the spec had no 409
    assert quotas_core.QuotaOperationError.http_status == 500


# ---------------------------------------------------------------------------
# OpenAPI response contract
# ---------------------------------------------------------------------------


def test_delete_quota_contract_declares_cancelled_replay_400():
    with open(_SWAGGER_PATH) as fh:
        spec = yaml.safe_load(fh)

    responses = spec["paths"]["/quotas/{uuid}"]["delete"]["responses"]

    assert responses["400"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/status_400_bad_request"
    }


# ---------------------------------------------------------------------------
# AST pins (structure the tests above cannot see)
# ---------------------------------------------------------------------------


def _file_ast(path):
    with open(path) as fh:
        return ast.parse(fh.read())


def _function(tree, name):
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == name
        ):
            return node
    raise AssertionError("function {0} not found".format(name))


def _call_names(func_node):
    names = []
    for node in ast.walk(func_node):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute):
                names.append(node.func.attr)
            elif isinstance(node.func, ast.Name):
                names.append(node.func.id)
    return names


def test_quotas_handlers_mutate_only_through_the_control_plane():
    """POST/PUT/DELETE each admit exactly one operation and never commit
    directly - the mutation and its record land through quotas_operations."""
    tree = _file_ast(_QUOTAS_CONTROLLER_PATH)
    for handler in ("quotas_post", "quotas_uuid_put", "quotas_uuid_delete"):
        calls = _call_names(_function(tree, handler))
        assert calls.count("run_quota_operation") == 1, handler
        assert "commit" not in calls, handler


def test_quotas_core_never_commits():
    """Core executors stage + flush only; the producer owns the commit that
    lands the mutation together with the operation's terminal transition."""
    tree = _file_ast(_QUOTAS_CORE_PATH)
    for func in (
        "execute_quota_create",
        "execute_quota_update",
        "execute_quota_delete",
    ):
        calls = _call_names(_function(tree, func))
        assert "commit" not in calls, func
        assert "flush" in calls, func


def test_async_admit_and_enqueue_share_one_commit():
    """begin_operation must pass commit=not respond_async so the admitted
    operation and its job_queue job persist atomically on the async path."""
    tree = _file_ast(_QUOTAS_OPERATIONS_PATH)
    run = _function(tree, "run_quota_operation")
    begin_calls = [
        node
        for node in ast.walk(run)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "begin_operation"
    ]
    assert len(begin_calls) == 1
    (call,) = begin_calls
    commit_kw = [kw for kw in call.keywords if kw.arg == "commit"]
    assert len(commit_kw) == 1
    assert isinstance(commit_kw[0].value, ast.UnaryOp)


_FORBIDDEN_IMPORT_MARKERS = ("people_utils", "decorators", "vouch_utils", "comanage")


@pytest.mark.parametrize("path", [_QUOTAS_CORE_PATH, _QUOTAS_OPERATIONS_PATH])
def test_worker_imported_modules_stay_lean(path):
    """worker.py imports quotas_operations (-> quotas_core) to register the
    job handler; neither may pull the COmanage-client-at-import chain."""
    for node in ast.walk(_file_ast(path)):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        else:
            continue
        for name in names:
            assert not any(marker in name for marker in _FORBIDDEN_IMPORT_MARKERS), name


# ---------------------------------------------------------------------------
# Step 17f-1: legacy fixes pinned before the port (parity-cases Q1/Q4/Q5/Q19)
# ---------------------------------------------------------------------------


def _order_by_targets(func_node):
    """The dotted argument names of every ``.order_by(...)`` call."""
    found = []
    for node in ast.walk(func_node):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "order_by"
        ):
            found.append([ast.unparse(arg) for arg in node.args])
    return found


def test_q1_both_list_queries_order_by_type_then_id():
    """The TARGET, not the presence: ``order_by(resource_type)`` alone leaves
    ties across projects to the heap, and a pager can skip or repeat a row."""
    handler = _function(_file_ast(_QUOTAS_CONTROLLER_PATH), "quotas_get")
    assert _order_by_targets(handler) == [
        ["FabricQuotas.resource_type", "FabricQuotas.id"],
        ["FabricQuotas.resource_type", "FabricQuotas.id"],
    ]


@pytest.mark.parametrize("model_name", ["QuotasPut", "QuotasPost"])
def test_q4_codegen_model_coerces_integer_numbers_to_float(model_name):
    """The coercion the executor's isinstance(float) test depends on happens
    in the generated controller, through this call. A port must coerce at the
    same point or it silently drops every integer the broker sends."""
    import swagger_server.models as models

    model = getattr(models, model_name).from_dict(
        {"quota_used": 7, "quota_limit": 250}
    )
    payload = model.to_dict()
    assert (payload["quota_used"], payload["quota_limit"]) == (7.0, 250.0)
    assert isinstance(payload["quota_used"], float)
    assert isinstance(payload["quota_limit"], float)


@pytest.mark.parametrize("model_name", ["QuotasPut", "QuotasPost"])
def test_q19_codegen_model_overflows_on_an_integer_past_float_range(model_name):
    """Still true of the model: swagger-codegen emits no range guard for a
    ``number`` (a regen against the bounded spec is byte-identical). What
    keeps this from being reached over HTTP is the schema bound pinned by
    test_q19_request_number_fields_are_bounded_below_the_repr_switch."""
    import swagger_server.models as models

    with pytest.raises(OverflowError):
        getattr(models, model_name).from_dict({"quota_used": 10**400})


@pytest.mark.parametrize("schema", ["quotas_post", "quotas_put"])
@pytest.mark.parametrize("field", ["quota_limit", "quota_used"])
def test_q19_request_number_fields_are_bounded_below_the_repr_switch(schema, field):
    """Q19 ruling: every request number is bounded, symmetrically, so that
    Connexion refuses an out-of-range value before the codegen model's
    float() can overflow. The bound must stay below 1e16: from there up
    Python writes an integral float without a ".0", JSONB returns an int,
    and the executor's isinstance(float) test drops the field (Q20)."""
    with open(_SWAGGER_PATH) as fh:
        spec = yaml.safe_load(fh)
    prop = spec["components"]["schemas"][schema]["properties"][field]
    assert prop["type"] == "number"
    assert prop["maximum"] == 10**15
    assert prop["minimum"] == -(10**15)
    # integers, not 1.0e+15: jsonschema prints the bound into the 400 text
    assert type(prop["maximum"]) is int and type(prop["minimum"]) is int
    assert "exclusiveMaximum" not in prop and "exclusiveMinimum" not in prop
    for bound in (prop["maximum"], prop["minimum"]):
        assert json.dumps(float(bound)).endswith(".0")
    assert not json.dumps(1e16).endswith(".0")


@pytest.mark.parametrize("respond_async", [False, True])
def test_q5_oversized_key_is_refused_before_admission(monkeypatch, respond_async):
    def _must_not_run(*args, **kwargs):
        raise AssertionError("admission or enqueue reached with an oversized key")

    monkeypatch.setattr(quotas_operations, "begin_operation", _must_not_run)
    monkeypatch.setattr(quotas_operations, "enqueue_job", _must_not_run)
    limit = quotas_operations.MAX_IDEMPOTENCY_KEY_LENGTH
    assert limit == 255
    headers = {"Idempotency-Key": "  " + "k" * (limit + 1) + "  "}
    if respond_async:
        headers["Prefer"] = "respond-async"
    with _ctx(headers):
        response = quotas_operations.run_quota_operation(
            "quotas_update", "quota-uuid-1", None, {"quota_used": 1.5}
        )
    assert response.status_code == 400
    assert _body(response)["errors"][0]["details"] == (
        "Quotas: Idempotency-Key exceeds 255 characters"
    )


def test_q5_cap_counts_the_stripped_key(monkeypatch):
    seen = {}

    def _admit(**kwargs):
        seen.update(kwargs)
        raise RuntimeError("stop after admission")

    monkeypatch.setattr(quotas_operations, "begin_operation", _admit)
    with _ctx({"Idempotency-Key": "  " + "k" * 255 + "  "}):
        with pytest.raises(RuntimeError, match="stop after admission"):
            quotas_operations.run_quota_operation(
                "quotas_update", "quota-uuid-1", None, {}
            )
    assert seen["idempotency_key"] == "k" * 255
