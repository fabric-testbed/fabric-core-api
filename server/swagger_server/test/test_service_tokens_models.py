"""DB-free tests for W1a: the service_tokens model and the reference Alembic
migration that ships it.

Three concerns, all no-DB:
  * Model shape — column set, the token-class enum (env vocabulary plus the
    reserved 'bastion' member so W1b needs no second enum migration), the
    hashed-credential columns, the scope check, and the two unique constraints
    (uuid, token_id).
  * Migration ↔ model parity — the hand-authored reference migration's
    op.create_table columns/nullability and constraints must match the model,
    so the per-deployment migration can't silently drift from the ORM.

Pure-stdlib + import, so these run in the default ``uv run pytest`` invocation.
"""

import ast
from pathlib import Path

from swagger_server.database.models.service_tokens import (
    EnumServiceTokenClass,
    ServiceToken,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_MIGRATION = (
    _REPO_ROOT
    / "server"
    / "versions"
    / "v1_10_0_to_v2_0_0"
    / "service_tokens_alembic.py"
)

_EXPECTED_COLUMNS = {
    "id",
    "created",
    "modified",
    "created_by_uuid",
    "modified_by_uuid",
    "allowed_operations",
    "expires_on",
    "last_used_at",
    "name",
    "revoked_at",
    "revoked_by_uuid",
    "token_class",
    "token_hash",
    "token_id",
    "uuid",
}

_REQUIRED_COLUMNS = ("name", "token_class", "token_hash", "token_id", "uuid")


# ---------------------------------------------------------------------------
# Model shape
# ---------------------------------------------------------------------------


def test_tablename():
    assert ServiceToken.__tablename__ == "service_tokens"


def test_columns():
    assert set(ServiceToken.__table__.columns.keys()) == _EXPECTED_COLUMNS


def test_token_class_enum_labels_and_order():
    # Env static-token vocabulary first, then the reserved bastion member.
    assert [m.name for m in EnumServiceTokenClass] == [
        "storage_operator",
        "readonly",
        "services",
        "bastion",
    ]


def test_required_columns_are_not_null():
    for name in _REQUIRED_COLUMNS:
        assert ServiceToken.__table__.columns[name].nullable is False, name


def test_lifecycle_columns_are_nullable():
    # NULL revoked_at means active; NULL expires_on means non-expiring; NULL
    # allowed_operations means class-default privileges.
    for name in (
        "allowed_operations",
        "expires_on",
        "last_used_at",
        "revoked_at",
        "revoked_by_uuid",
    ):
        assert ServiceToken.__table__.columns[name].nullable is True, name


def test_unique_constraints():
    unique = {
        constraint.name: [c.name for c in constraint.columns]
        for constraint in ServiceToken.__table__.constraints
        if constraint.__class__.__name__ == "UniqueConstraint"
    }
    assert unique == {
        "constraint_service_tokens_uuid": ["uuid"],
        "constraint_service_tokens_token_id": ["token_id"],
    }


def _model_check_constraints():
    return {
        constraint.name: str(constraint.sqltext)
        for constraint in ServiceToken.__table__.constraints
        if constraint.__class__.__name__ == "CheckConstraint"
    }


def test_allowed_operations_check_constraint():
    checks = _model_check_constraints()
    assert set(checks) == {"check_service_tokens_allowed_operations"}
    normalized = " ".join(checks["check_service_tokens_allowed_operations"].split())
    assert "allowed_operations IS NULL" in normalized
    assert "jsonb_typeof(allowed_operations) = 'array'" in normalized
    assert "jsonb_array_length(allowed_operations) > 0" in normalized


def test_allowed_operations_none_is_persisted_as_sql_null():
    column_type = ServiceToken.__table__.columns["allowed_operations"].type
    assert column_type.none_as_null is True


# ---------------------------------------------------------------------------
# Migration ↔ model parity
# ---------------------------------------------------------------------------


def _migration_source():
    return _MIGRATION.read_text()


def _create_table_call(source):
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Call)
            and getattr(node.func, "attr", None) == "create_table"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == "service_tokens"
        ):
            return node
    raise AssertionError("op.create_table('service_tokens') not found in migration")


def _migration_columns(call):
    columns = {}
    for arg in call.args[1:]:
        if not (
            isinstance(arg, ast.Call) and getattr(arg.func, "attr", None) == "Column"
        ):
            continue
        if not (arg.args and isinstance(arg.args[0], ast.Constant)):
            continue
        nullable = None
        for keyword in arg.keywords:
            if keyword.arg == "nullable" and isinstance(keyword.value, ast.Constant):
                nullable = keyword.value.value
        columns[arg.args[0].value] = nullable
    return columns


def _migration_unique_constraints(call):
    unique = {}
    for arg in call.args[1:]:
        if not (
            isinstance(arg, ast.Call)
            and getattr(arg.func, "attr", None) == "UniqueConstraint"
        ):
            continue
        cols = [a.value for a in arg.args if isinstance(a, ast.Constant)]
        name = None
        for keyword in arg.keywords:
            if keyword.arg == "name" and isinstance(keyword.value, ast.Constant):
                name = keyword.value.value
        unique[name] = cols
    return unique


def _migration_check_constraints(call):
    checks = {}
    for arg in call.args[1:]:
        if not (
            isinstance(arg, ast.Call)
            and getattr(arg.func, "attr", None) == "CheckConstraint"
        ):
            continue
        sqltext = (
            arg.args[0].value
            if arg.args and isinstance(arg.args[0], ast.Constant)
            else None
        )
        name = None
        for keyword in arg.keywords:
            if keyword.arg == "name" and isinstance(keyword.value, ast.Constant):
                name = keyword.value.value
        checks[name] = sqltext
    return checks


def test_migration_columns_match_model():
    call = _create_table_call(_migration_source())
    assert set(_migration_columns(call)) == _EXPECTED_COLUMNS


def test_migration_nullability_matches_model():
    call = _create_table_call(_migration_source())
    for column, nullable in _migration_columns(call).items():
        assert ServiceToken.__table__.columns[column].nullable is nullable, column


def test_migration_unique_constraints_match_model():
    call = _create_table_call(_migration_source())
    assert _migration_unique_constraints(call) == {
        "constraint_service_tokens_uuid": ["uuid"],
        "constraint_service_tokens_token_id": ["token_id"],
    }


def test_migration_check_constraints_match_model():
    call = _create_table_call(_migration_source())
    assert _migration_check_constraints(call) == _model_check_constraints()


def test_migration_enum_labels_match_model():
    source = _migration_source()
    call = _create_table_call(source)
    for arg in ast.walk(call):
        if (
            isinstance(arg, ast.Call)
            and getattr(arg.func, "attr", None) == "Enum"
            and any(
                keyword.arg == "name"
                and isinstance(keyword.value, ast.Constant)
                and keyword.value.value == "enumservicetokenclass"
                for keyword in arg.keywords
            )
        ):
            labels = [a.value for a in arg.args if isinstance(a, ast.Constant)]
            assert labels == [m.name for m in EnumServiceTokenClass]
            return
    raise AssertionError("enumservicetokenclass Enum not found in migration")
