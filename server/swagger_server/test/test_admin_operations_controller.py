"""DB-free tests for the step 11b /admin/operations response-code controller.

Real mapped models are never instantiated here (configuring one SQLAlchemy
mapper configures them all and dies on unimported models); fakes stand in,
per the step-9c test-infra rule. Behavior against a real Postgres (auth
contract, filters, the pending-only cancel CAS) lives in
test_admin_operations_api_live.py.
"""

import ast
import os

from datetime import datetime, timezone
from types import SimpleNamespace

from flask import Flask
from sqlalchemy.exc import IntegrityError

from swagger_server.database.models.operations import EnumOperationStatus
from swagger_server.response_code import admin_operations_controller as admin_operations

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_THIS_DIR)))
_ADMIN_OPERATIONS_PATH = os.path.join(
    os.path.dirname(_THIS_DIR), "response_code", "admin_operations_controller.py"
)
_OPERATIONS_MODEL_PATH = os.path.join(
    os.path.dirname(_THIS_DIR), "database", "models", "operations.py"
)
_OPERATIONS_11A_MIGRATION_PATH = os.path.join(
    _REPO_ROOT, "server", "versions", "v1_10_0_to_v2_0_0", "fabric_operations_alembic.py"
)
_OPERATIONS_UUID_MIGRATION_PATH = os.path.join(
    _REPO_ROOT, "server", "versions", "v1_10_0_to_v2_0_0", "fabric_operations_uuid_index_alembic.py"
)


def _fake_operation(**overrides):
    values = dict(
        created_at=datetime(2026, 7, 12, 12, 0, 0, tzinfo=timezone.utc),
        current_step=None,
        error_json=None,
        idempotency_key="idem-1",
        lock_expires_at=None,
        lock_owner=None,
        operation_type="quotas_update",
        request_json={"resource_type": "core", "resource_unit": "hours"},
        requested_by_uuid="people-uuid-1",
        resource_type="quotas",
        resource_uuid="quota-uuid-1",
        result_json=None,
        status=EnumOperationStatus.pending,
        updated_at=None,
        uuid="op-uuid-1",
    )
    values.update(overrides)
    return SimpleNamespace(**values)


# ---------------------------------------------------------------------------
# Row -> response mapping
# ---------------------------------------------------------------------------


def test_admin_operations_one_maps_row_fields():
    item = _fake_operation(
        status=EnumOperationStatus.needs_reconciliation,
        error_json={"reason": "execution lease expired (executor died mid-flight)"},
        lock_expires_at=datetime(2026, 7, 12, 12, 5, 0, tzinfo=timezone.utc),
        lock_owner="worker-1:123",
        updated_at=datetime(2026, 7, 12, 12, 6, 0, tzinfo=timezone.utc),
    )

    mapped = admin_operations._admin_operations_one(item)

    assert mapped.status == "needs_reconciliation"
    assert mapped.created_at == item.created_at.isoformat()
    assert mapped.lock_expires_at == item.lock_expires_at.isoformat()
    assert mapped.updated_at == item.updated_at.isoformat()
    assert mapped.lock_owner == "worker-1:123"
    assert mapped.operation_type == "quotas_update"
    assert mapped.resource_type == "quotas"
    assert mapped.resource_uuid == "quota-uuid-1"
    assert mapped.requested_by_uuid == "people-uuid-1"
    assert mapped.idempotency_key == "idem-1"
    # JSON documents were redacted/size-capped at write time; passed through
    assert mapped.request_json == item.request_json
    assert mapped.error_json == item.error_json
    assert mapped.uuid == "op-uuid-1"


def test_admin_operations_one_handles_null_fields():
    item = _fake_operation(
        created_at=None,
        idempotency_key=None,
        request_json=None,
        requested_by_uuid=None,
        resource_uuid=None,
        status=None,
    )

    mapped = admin_operations._admin_operations_one(item)

    assert mapped.status is None
    assert mapped.created_at is None
    assert mapped.updated_at is None
    assert mapped.request_json is None
    assert mapped.resource_uuid is None


def test_retry_endpoint_maps_retry_flush_conflict_to_400(monkeypatch):
    """For resource mutations, failed -> pending can hit the active-operation
    index before enqueue_job runs; the endpoint must still return the
    controlled re-admission conflict response, not the outer 500."""
    operation = _fake_operation(
        id=7,
        status=EnumOperationStatus.failed,
        operation_type="quotas_update",
        uuid="op-retry-conflict",
    )
    rollbacks = []

    class _Query:
        def filter_by(self, **_filters):
            return self

        def one_or_none(self):
            return operation

    api_user = SimpleNamespace(
        uuid="user-1",
        is_facility_operator=lambda: False,
    )
    monkeypatch.setattr(
        admin_operations,
        "FabricOperation",
        SimpleNamespace(query=_Query()),
    )
    monkeypatch.setattr(
        admin_operations,
        "get_person_by_login_claims",
        lambda: (api_user, admin_operations.IdSourceEnum.SERVICES.value),
    )
    monkeypatch.setattr(
        admin_operations,
        "retry_operation",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            IntegrityError("UPDATE fabric_operations", {}, Exception("uq_fabric_operations_active"))
        ),
    )
    monkeypatch.setattr(
        admin_operations,
        "db",
        SimpleNamespace(session=SimpleNamespace(rollback=lambda: rollbacks.append(True))),
    )

    app = Flask(__name__)
    with app.test_request_context("/admin/operations/op-retry-conflict/retry"):
        response = admin_operations.admin_operations_uuid_retry_post.__wrapped__(
            "op-retry-conflict")

    assert response.status_code == 400
    assert "could not be re-admitted" in response.get_data(as_text=True)
    assert rollbacks == [True]


def test_details_lookup_errors_return_500(monkeypatch, caplog):
    """The details endpoint's FabricOperation read stays inside the handler
    try/except, matching the neighboring admin operations endpoints."""

    class _Query:
        def filter_by(self, **_filters):
            raise RuntimeError("database unavailable")

    api_user = SimpleNamespace(
        uuid=None,
        is_facility_operator=lambda: False,
    )
    monkeypatch.setattr(
        admin_operations,
        "FabricOperation",
        SimpleNamespace(query=_Query()),
    )
    monkeypatch.setattr(
        admin_operations,
        "get_person_by_login_claims",
        lambda: (api_user, admin_operations.IdSourceEnum.SERVICES.value),
    )

    app = Flask(__name__)
    with app.test_request_context("/admin/operations/op-db-down"):
        response = admin_operations.admin_operations_uuid_get.__wrapped__(
            "op-db-down")

    assert response.status_code == 500
    body = response.get_data(as_text=True)
    assert "An internal server error occurred." in body
    assert "admin_operations_uuid_get" not in body
    assert "admin_operations_uuid_get" in caplog.text
    assert "database unavailable" in caplog.text


# ---------------------------------------------------------------------------
# Spec <-> model parity
# ---------------------------------------------------------------------------


def test_spec_status_enum_matches_model_enum():
    """The admin_operations_one status enum in swagger.yaml must track
    EnumOperationStatus member-for-member, in declaration order."""
    from swagger_server.test import _harness_util as h

    spec = h.load_swagger()
    schema = spec["components"]["schemas"]["admin_operations_one"]
    assert schema["properties"]["status"]["enum"] == [
        member.name for member in EnumOperationStatus
    ]


def test_spec_marks_nullable_operation_fields_nullable():
    """The response contract must allow the nulls the operation table stores."""
    from swagger_server.test import _harness_util as h

    spec = h.load_swagger()
    properties = spec["components"]["schemas"]["admin_operations_one"]["properties"]
    nullable = {
        "current_step",
        "error_json",
        "idempotency_key",
        "lock_expires_at",
        "lock_owner",
        "request_json",
        "requested_by_uuid",
        "resource_uuid",
        "result_json",
        "updated_at",
    }
    for field in nullable:
        assert properties[field]["nullable"] is True, field


# ---------------------------------------------------------------------------
# AST pins (cancel goes through the ONE engine CAS; handlers stay gated)
# ---------------------------------------------------------------------------


def _file_ast(path):
    with open(path) as fh:
        return ast.parse(fh.read())


def _module_ast():
    return _file_ast(_ADMIN_OPERATIONS_PATH)


def _function(tree, name):
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == name
        ):
            return node
    raise AssertionError("function {0} not found".format(name))


def test_cancel_goes_through_the_engine_cas():
    """Cancel must be the operations_utils.cancel_operation guarded CAS
    (pending-only, confirmed decision 4) - the handler itself never assigns
    a status, or a lost race could overwrite a concurrent transition."""
    cancel = _function(_module_ast(), "admin_operations_uuid_cancel_post")
    cas_calls = [
        node
        for node in ast.walk(cancel)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "cancel_operation"
    ]
    assert len(cas_calls) == 1
    status_assignments = [
        node
        for node in ast.walk(cancel)
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Attribute) and target.attr == "status"
    ]
    assert status_assignments == []


def test_handlers_are_login_gated():
    tree = _module_ast()
    for handler in (
        "admin_operations_get",
        "admin_operations_uuid_get",
        "admin_operations_uuid_cancel_post",
    ):
        func = _function(tree, handler)
        decorators = [
            node.id for node in func.decorator_list if isinstance(node, ast.Name)
        ]
        assert "login_or_token_required" in decorators, handler


def test_list_pagination_links_carry_all_filters():
    """links.next/prev must round-trip every active filter (the 10d rule:
    filter values go through _page_base's urlencode, never string concat)."""
    list_handler = _function(_module_ast(), "admin_operations_get")
    page_base_calls = [
        node
        for node in ast.walk(list_handler)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_page_base"
    ]
    assert len(page_base_calls) == 1
    (call,) = page_base_calls
    filters = call.args[1]
    assert isinstance(filters, ast.Dict)
    keys = {key.value for key in filters.keys if isinstance(key, ast.Constant)}
    assert keys == {"status", "operation_type", "resource_uuid"}


def _has_unique_uuid_index(tree, call_name):
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr != call_name:
            continue
        if not node.args or not isinstance(node.args[0], ast.Constant):
            continue
        if node.args[0].value != "uq_fabric_operations_uuid":
            continue
        return any(
            keyword.arg == "unique"
            and isinstance(keyword.value, ast.Constant)
            and keyword.value.value is True
            for keyword in node.keywords
        )
    return False


def test_operation_uuid_lookup_handle_is_unique_indexed():
    """The public /admin/operations/{uuid} handle must be unique and indexed."""
    assert _has_unique_uuid_index(_file_ast(_OPERATIONS_MODEL_PATH), "Index")
    assert _has_unique_uuid_index(_file_ast(_OPERATIONS_11A_MIGRATION_PATH), "create_index")
    assert _has_unique_uuid_index(_file_ast(_OPERATIONS_UUID_MIGRATION_PATH), "create_index")
