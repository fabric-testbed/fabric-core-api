"""DB-free tests for step 8b: the task_definitions / task_runs models and the
reference Alembic migration that ships them.

Two concerns, both no-DB:
  * Model shape — column sets, enums, FK, JSONB, and the deliberate mixin
    choices (TaskRun has NO TimestampMixin; started_at carries a real
    server_default instead of the import-time-frozen TimestampMixin default).
  * Migration ↔ model parity — the hand-authored reference migration's
    op.create_table column sets must match the models, so the per-deployment
    migration can't silently drift from the ORM.

Pure-stdlib + import, so these run in the default ``uv run pytest`` invocation.
"""

import ast
from pathlib import Path

from swagger_server.database.models.tasks import (
    EnumTaskRunStatus,
    EnumTaskScheduleKind,
    TaskDefinition,
    TaskRun,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_MIGRATION = (
    _REPO_ROOT / "server" / "versions" / "v1_10_0_to_v2_0_0" / "task_models_alembic.py"
)

_EXPECTED_DEFINITION_COLUMNS = {
    "id",
    "created",
    "modified",
    "created_by_uuid",
    "modified_by_uuid",
    "description",
    "enabled",
    "last_run_at",
    "max_runtime",
    "metadata_json",
    "name",
    "next_run_at",
    "schedule_expr",
    "schedule_kind",
    "singleton_key",
    "uuid",
}
_EXPECTED_RUN_COLUMNS = {
    "id",
    "error_json",
    "finished_at",
    "result_json",
    "started_at",
    "status",
    "task_definition_id",
    "uuid",
    "worker_id",
}


# ---------------------------------------------------------------------------
# Model shape
# ---------------------------------------------------------------------------


def test_tablenames():
    assert TaskDefinition.__tablename__ == "task_definitions"
    assert TaskRun.__tablename__ == "task_runs"


def test_definition_columns():
    assert set(TaskDefinition.__table__.columns.keys()) == _EXPECTED_DEFINITION_COLUMNS
    # 'metadata' is reserved on declarative classes — must be metadata_json.
    assert "metadata" not in TaskDefinition.__table__.columns


def test_run_columns():
    assert set(TaskRun.__table__.columns.keys()) == _EXPECTED_RUN_COLUMNS


def test_run_has_no_timestamp_mixin_columns():
    # Intentional: TimestampMixin.created/modified are frozen at import time, wrong
    # for a high-churn run table. started_at uses a real per-row server_default.
    assert "created" not in TaskRun.__table__.columns
    assert "modified" not in TaskRun.__table__.columns
    assert TaskRun.__table__.columns["started_at"].server_default is not None


def test_enums():
    assert [m.name for m in EnumTaskScheduleKind] == ["interval", "cron"]
    assert [m.name for m in EnumTaskRunStatus] == [
        "running",
        "succeeded",
        "failed",
        "skipped",
    ]


def test_run_foreign_key_targets_task_definitions():
    fks = list(TaskRun.__table__.columns["task_definition_id"].foreign_keys)
    assert len(fks) == 1
    assert fks[0].target_fullname == "task_definitions.id"


def test_definition_runtime_identity_constraints():
    constraints = {c.name for c in TaskDefinition.__table__.constraints if c.name}
    assert "constraint_task_definitions_name" in constraints
    assert "constraint_task_definitions_singleton_key" in constraints
    assert TaskDefinition.__table__.columns["singleton_key"].nullable is False


# ---------------------------------------------------------------------------
# Migration ↔ model parity
# ---------------------------------------------------------------------------


def _create_table_columns(source):
    """Map table name -> set of column names from each op.create_table() call."""
    tables = {}
    for node in ast.walk(ast.parse(source)):
        if not (
            isinstance(node, ast.Call)
            and getattr(node.func, "attr", None) == "create_table"
        ):
            continue
        table = node.args[0].value
        cols = set()
        for arg in node.args[1:]:
            if (
                isinstance(arg, ast.Call)
                and getattr(arg.func, "attr", None) == "Column"
            ):
                if arg.args and isinstance(arg.args[0], ast.Constant):
                    cols.add(arg.args[0].value)
        tables[table] = cols
    return tables


def _create_table_unique_constraints(source):
    """Map table name -> unique constraint name -> constrained columns."""
    tables = {}
    for node in ast.walk(ast.parse(source)):
        if not (
            isinstance(node, ast.Call)
            and getattr(node.func, "attr", None) == "create_table"
        ):
            continue
        table = node.args[0].value
        constraints = {}
        for arg in node.args[1:]:
            if not (
                isinstance(arg, ast.Call)
                and getattr(arg.func, "attr", None) == "UniqueConstraint"
            ):
                continue
            cols = tuple(a.value for a in arg.args if isinstance(a, ast.Constant))
            name = None
            for keyword in arg.keywords:
                if keyword.arg == "name" and isinstance(keyword.value, ast.Constant):
                    name = keyword.value.value
            constraints[name] = cols
        tables[table] = constraints
    return tables


def _create_table_nullable_columns(source):
    """Map table name -> column name -> nullable flag from op.create_table()."""
    tables = {}
    for node in ast.walk(ast.parse(source)):
        if not (
            isinstance(node, ast.Call)
            and getattr(node.func, "attr", None) == "create_table"
        ):
            continue
        table = node.args[0].value
        columns = {}
        for arg in node.args[1:]:
            if not (
                isinstance(arg, ast.Call)
                and getattr(arg.func, "attr", None) == "Column"
            ):
                continue
            if not (arg.args and isinstance(arg.args[0], ast.Constant)):
                continue
            column = arg.args[0].value
            nullable = None
            for keyword in arg.keywords:
                if keyword.arg == "nullable" and isinstance(keyword.value, ast.Constant):
                    nullable = keyword.value.value
            columns[column] = nullable
        tables[table] = columns
    return tables


def test_reference_migration_matches_models():
    migration_tables = _create_table_columns(_MIGRATION.read_text())
    assert migration_tables.get("task_definitions") == set(
        TaskDefinition.__table__.columns.keys()
    )
    assert migration_tables.get("task_runs") == set(TaskRun.__table__.columns.keys())


def test_reference_migration_keeps_runtime_identity_unique():
    migration_constraints = _create_table_unique_constraints(_MIGRATION.read_text())
    task_definition_constraints = migration_constraints["task_definitions"]
    assert task_definition_constraints["constraint_task_definitions_name"] == ("name",)
    assert task_definition_constraints[
        "constraint_task_definitions_singleton_key"
    ] == ("singleton_key",)
    migration_nullability = _create_table_nullable_columns(_MIGRATION.read_text())
    assert migration_nullability["task_definitions"]["singleton_key"] is False
