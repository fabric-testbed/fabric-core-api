"""DB-free tests for the step 11a fabric_operations control plane.

Real mapped models are never instantiated here (configuring one SQLAlchemy
mapper configures them all and dies on unimported models); behavior that
needs rows lives in test_operations_live.py. These tests cover the pure
helpers (sanitize_json, advisory keys, env knobs), the status-vocabulary
pins, and AST pins on the locking/guard shape.
"""

import ast
import os

from types import SimpleNamespace

from swagger_server.database.models.operations import EnumOperationStatus
from swagger_server.database import retention
from swagger_server.response_code import operations_utils

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_SWAGGER_SERVER_DIR = os.path.dirname(_THIS_DIR)
_OPERATIONS_UTILS_PATH = os.path.join(
    _SWAGGER_SERVER_DIR, "response_code", "operations_utils.py"
)
_WORKER_PATH = os.path.join(_SWAGGER_SERVER_DIR, "worker.py")
_MAIN_PATH = os.path.join(_SWAGGER_SERVER_DIR, "__main__.py")


# ---------------------------------------------------------------------------
# sanitize_json (redaction + size cap)
# ---------------------------------------------------------------------------


def test_sanitize_redacts_secret_bearing_keys_recursively():
    value = {
        "quota_limit": 10,
        "Authorization": "Bearer abc",
        "nested": {"api_token": "xyz", "ok": 1},
        "items": [{"cookie": "c", "keep": True}],
    }

    sanitized = operations_utils.sanitize_json(value)

    assert sanitized["quota_limit"] == 10
    assert sanitized["Authorization"] == operations_utils.REDACTED
    assert sanitized["nested"]["api_token"] == operations_utils.REDACTED
    assert sanitized["nested"]["ok"] == 1
    assert sanitized["items"][0]["cookie"] == operations_utils.REDACTED
    assert sanitized["items"][0]["keep"] is True


def test_sanitize_replaces_oversize_payload_with_marker(monkeypatch):
    monkeypatch.setenv("FABRIC_OPERATIONS_JSON_MAX_BYTES", "64")

    sanitized = operations_utils.sanitize_json({"blob": "x" * 200})

    assert sanitized["truncated"] is True
    assert "size_bytes" in sanitized
    assert "blob" not in sanitized  # replaced, never string-cut


def test_sanitize_none_passthrough_and_defaults(monkeypatch):
    assert operations_utils.sanitize_json(None) is None
    monkeypatch.delenv("FABRIC_OPERATIONS_JSON_MAX_BYTES", raising=False)
    assert operations_utils.operations_json_max_bytes() == 65536
    monkeypatch.delenv("FABRIC_OPERATIONS_PENDING_TTL_SECONDS", raising=False)
    assert operations_utils.operations_pending_ttl_seconds() == 3600


# ---------------------------------------------------------------------------
# advisory keys + status vocabulary pins
# ---------------------------------------------------------------------------


def test_active_operation_advisory_key_is_stable_and_scoped():
    key_a = operations_utils.active_operation_advisory_key("quotas", "u-1")
    assert key_a == operations_utils.active_operation_advisory_key("quotas", "u-1")
    assert key_a != operations_utils.active_operation_advisory_key("quotas", "u-2")
    assert key_a != operations_utils.active_operation_advisory_key("projects", "u-1")


def test_status_vocabulary_is_pinned():
    assert {s.name for s in EnumOperationStatus} == {
        "pending",
        "running",
        "succeeded",
        "failed",
        "needs_reconciliation",
        "cancelled",
    }
    assert operations_utils.ACTIVE_STATUSES == (
        EnumOperationStatus.pending,
        EnumOperationStatus.running,
    )
    assert operations_utils.TERMINAL_STATUSES == (
        EnumOperationStatus.succeeded,
        EnumOperationStatus.failed,
        EnumOperationStatus.cancelled,
    )


def test_complete_operation_clears_stale_error_json(monkeypatch):
    operation = SimpleNamespace(
        status=EnumOperationStatus.running,
        result_json=None,
        error_json={"http_status": 500, "details": "old failure"},
        lock_owner="api:test:1",
        lock_expires_at="later",
        updated_at=None,
    )
    flushed = []
    session = SimpleNamespace(flush=lambda: flushed.append(True))
    monkeypatch.setattr(operations_utils, "_first_scalar", lambda _session, _stmt: operation)
    monkeypatch.setattr(operations_utils, "_guarded_select", lambda *args: object())

    completed = operations_utils.complete_operation(
        1, "api:test:1", result_json={"ok": True}, session=session, commit=False)

    assert completed is operation
    assert operation.status is EnumOperationStatus.succeeded
    assert operation.result_json == {"ok": True}
    assert operation.error_json is None
    assert flushed == [True]


def test_retention_never_collects_needs_reconciliation():
    """needs_reconciliation rows are unresolved operator work: they must be
    excluded from the terminal set the retention GC deletes."""
    assert EnumOperationStatus.needs_reconciliation not in (
        retention.TERMINAL_OPERATION_STATUSES
    )
    assert set(retention.TERMINAL_OPERATION_STATUSES) == set(
        operations_utils.TERMINAL_STATUSES
    )


# ---------------------------------------------------------------------------
# AST pins (admission serialization, guard shape, sweep wiring)
# ---------------------------------------------------------------------------


def _module_ast(path):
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


def _calls(func_node, name):
    found = []
    for node in ast.walk(func_node):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == name:
                found.append(node)
            elif isinstance(node.func, ast.Attribute) and node.func.attr == name:
                found.append(node)
    return found


def test_begin_operation_serializes_admission_with_xact_advisory_lock():
    """The active-operation check must run under pg_advisory_xact_lock so two
    concurrent begins on one resource see each other deterministically (423)
    instead of racing to an IntegrityError."""
    begin = _function(_module_ast(_OPERATIONS_UTILS_PATH), "begin_operation")
    sources = [
        node.value
        for node in ast.walk(begin)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]
    assert any("pg_advisory_xact_lock" in value for value in sources)


def test_executor_transitions_are_owner_guarded():
    """complete/fail must pass lock_owner into the guarded select (CAS on
    status + owner); start/cancel guard on pending without an owner."""
    tree = _module_ast(_OPERATIONS_UTILS_PATH)
    for name in ("complete_operation", "fail_operation"):
        func = _function(tree, name)
        (call,) = _calls(func, "_guarded_select")
        assert len(call.args) == 3, name  # operation_id, status, lock_owner
    for name in ("start_operation", "cancel_operation"):
        func = _function(tree, name)
        (call,) = _calls(func, "_guarded_select")
        assert len(call.args) == 2, name


def test_recovery_selects_claim_with_skip_locked():
    tree = _module_ast(_OPERATIONS_UTILS_PATH)
    for name in ("_expired_running_select", "_expired_pending_select"):
        func = _function(tree, name)
        (call,) = _calls(func, "with_for_update")
        assert any(
            kw.arg == "skip_locked"
            and isinstance(kw.value, ast.Constant)
            and kw.value.value is True
            for kw in call.keywords
        ), name


def test_worker_sweeps_are_wired():
    """The leader stale-lease sweep must also recover operations, and the
    retention sweep must purge terminal operation rows."""
    tree = _module_ast(_WORKER_PATH)
    stale = _function(tree, "run_stale_lease_sweep")
    assert _calls(stale, "recover_expired_operations")
    gc = _function(tree, "run_retention_sweep")
    assert _calls(gc, "purge_expired_operations")


def test_model_is_in_the_alembic_import_fence():
    with open(_MAIN_PATH) as fh:
        source = fh.read()
    assert (
        "from swagger_server.database.models.operations import FabricOperation"
        in source
    )
