"""DB-free tests for step 8c-1: the job_queue model and the reference Alembic
migration that ships it.

Two concerns, both no-DB:
  * Model shape — column set, the status enum, JSONB columns, the deliberate
    mixin choice (JobQueue has NO TimestampMixin; enqueued_at/run_after carry
    real server_defaults instead of the import-time-frozen TimestampMixin
    default), and the three indexes (the partial-unique singleton guard, the
    claim index, and the partial dead-letter lookup index).
  * Migration ↔ model parity — the hand-authored reference migration's
    op.create_table columns/nullability and its op.create_index calls must match
    the model, so the per-deployment migration can't silently drift from the ORM.

Pure-stdlib + import, so these run in the default ``uv run pytest`` invocation.
"""

import ast
from pathlib import Path

from swagger_server.database.models.job_queue import EnumJobStatus, JobQueue

_REPO_ROOT = Path(__file__).resolve().parents[3]
_MIGRATION = (
    _REPO_ROOT / "server" / "versions" / "v1_10_0_to_v2_0_0" / "job_queue_alembic.py"
)

_EXPECTED_COLUMNS = {
    "id",
    "attempts",
    "enqueued_at",
    "finished_at",
    "job_type",
    "last_error_json",
    "locked_by",
    "locked_until",
    "max_attempts",
    "payload_json",
    "priority",
    "resource_key",
    "run_after",
    "status",
    "uuid",
}

_CLAIM_INDEX = "ix_job_queue_claim"
_SINGLETON_INDEX = "uq_job_queue_singleton"
_DEAD_LETTER_INDEX = "ix_job_queue_dead_letter_resource"


# ---------------------------------------------------------------------------
# Model shape
# ---------------------------------------------------------------------------


def test_tablename():
    assert JobQueue.__tablename__ == "job_queue"


def test_columns():
    assert set(JobQueue.__table__.columns.keys()) == _EXPECTED_COLUMNS


def test_has_no_timestamp_mixin_columns():
    # Intentional: TimestampMixin.created/modified are frozen at import time, wrong
    # for a high-churn queue table. enqueued_at/run_after use real server_defaults.
    assert "created" not in JobQueue.__table__.columns
    assert "modified" not in JobQueue.__table__.columns
    assert JobQueue.__table__.columns["enqueued_at"].server_default is not None
    assert JobQueue.__table__.columns["run_after"].server_default is not None


def test_counter_columns_are_not_null_with_server_defaults():
    for name in ("attempts", "max_attempts", "priority"):
        column = JobQueue.__table__.columns[name]
        assert column.nullable is False, name
        assert column.server_default is not None, name


def test_status_enum_labels_and_order():
    assert [m.name for m in EnumJobStatus] == [
        "queued",
        "claimed",
        "succeeded",
        "failed",
        "dead_letter",
    ]


def test_required_columns_are_not_null():
    for name in ("job_type", "status", "uuid", "enqueued_at", "run_after"):
        assert JobQueue.__table__.columns[name].nullable is False, name


def test_resource_key_is_nullable():
    # NULL resource_key rows are distinct under the partial unique index, so
    # non-singleton jobs must be allowed to omit it.
    assert JobQueue.__table__.columns["resource_key"].nullable is True


def _orm_index(name):
    for index in JobQueue.__table__.indexes:
        if index.name == name:
            return index
    raise AssertionError("index {0} not found on job_queue".format(name))


def test_claim_index_shape():
    index = _orm_index(_CLAIM_INDEX)
    assert index.unique is False
    assert [c.name for c in index.columns] == ["status", "priority", "run_after"]


def test_singleton_index_is_partial_unique():
    index = _orm_index(_SINGLETON_INDEX)
    assert index.unique is True
    assert [c.name for c in index.columns] == ["job_type", "resource_key"]
    # Partial predicate: only active jobs collide.
    assert index.dialect_options["postgresql"].get("where") is not None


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
                if keyword.arg == "nullable" and isinstance(
                    keyword.value, ast.Constant
                ):
                    nullable = keyword.value.value
            columns[column] = nullable
        tables[table] = columns
    return tables


def _create_index_calls(source):
    """Map index name -> {table, cols, unique, has_where} from op.create_index()."""
    indexes = {}
    for node in ast.walk(ast.parse(source)):
        if not (
            isinstance(node, ast.Call)
            and getattr(node.func, "attr", None) == "create_index"
        ):
            continue
        name = node.args[0].value
        table = node.args[1].value
        cols = [e.value for e in node.args[2].elts if isinstance(e, ast.Constant)]
        unique = False
        has_where = False
        for keyword in node.keywords:
            if keyword.arg == "unique" and isinstance(keyword.value, ast.Constant):
                unique = keyword.value.value
            if keyword.arg == "postgresql_where":
                has_where = True
        indexes[name] = {
            "table": table,
            "cols": cols,
            "unique": unique,
            "has_where": has_where,
        }
    return indexes


def test_reference_migration_columns_match_model():
    migration_tables = _create_table_columns(_MIGRATION.read_text())
    assert migration_tables.get("job_queue") == set(JobQueue.__table__.columns.keys())


def test_reference_migration_nullability_matches_model():
    migration_nullable = _create_table_nullable_columns(_MIGRATION.read_text())[
        "job_queue"
    ]
    orm_nullable = {c.name: c.nullable for c in JobQueue.__table__.columns}
    assert migration_nullable == orm_nullable


def test_dead_letter_index_is_partial_on_dead_letter():
    """Serves the producer-side breaker (job_queue_ops.recent_dead_letter).

    The singleton index is partial on ('queued', 'claimed'), so it cannot
    answer "did this resource just dead-letter?" -- without this index that
    lookup is a seq scan on the login path, over a table that keeps terminal
    rows for 30 days.
    """
    index = _orm_index(_DEAD_LETTER_INDEX)
    assert index.unique is False
    assert [c.name for c in index.columns] == [
        "job_type",
        "resource_key",
        "finished_at",
    ]
    assert index.dialect_options["postgresql"].get("where") is not None


def test_reference_migration_index_set_matches_the_model():
    """Set equality, not a spot-check.

    The file's parity claim is that the migration's create_index calls match
    the ORM. Naming each index individually let a THIRD index exist on the
    model and in neither this test nor the migration -- which is how
    ix_job_queue_dead_letter_resource was nearly shipped ORM-only.
    """
    migration_names = set(_create_index_calls(_MIGRATION.read_text()))
    orm_names = {index.name for index in JobQueue.__table__.indexes}
    assert migration_names == orm_names


def test_reference_migration_creates_every_index():
    indexes = _create_index_calls(_MIGRATION.read_text())

    dead_letter = indexes[_DEAD_LETTER_INDEX]
    assert dead_letter["table"] == "job_queue"
    assert dead_letter["cols"] == ["job_type", "resource_key", "finished_at"]
    assert dead_letter["unique"] is False
    # Partial on dead_letter alone: the index exists to stay small.
    assert dead_letter["has_where"] is True

    claim = indexes[_CLAIM_INDEX]
    assert claim["table"] == "job_queue"
    assert claim["cols"] == ["status", "priority", "run_after"]
    assert claim["unique"] is False

    singleton = indexes[_SINGLETON_INDEX]
    assert singleton["table"] == "job_queue"
    assert singleton["cols"] == ["job_type", "resource_key"]
    assert singleton["unique"] is True
    # The singleton guard must stay partial or it would block terminal-status
    # re-enqueues of the same (job_type, resource_key).
    assert singleton["has_where"] is True
