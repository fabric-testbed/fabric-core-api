"""Step 8c-3 wiring pins for the backup scripts.

db_export.py / db_restore.py import ``swagger_server.__main__`` (a live app +
DB) at import time, so these tests parse them with ``ast`` instead of importing
them. They pin that:

* every v2 job-model table (job_queue, task_definitions, task_runs) has a dump
  and a restore function, and each is invoked from the script's __main__ block;
* restore order respects the task_runs -> task_definitions FK;
* no dump/restore function is defined but left out of the __main__ block (a
  new table wired into the functions but not the entrypoint would silently
  vanish from backups).
"""

import ast
from pathlib import Path

_UTILS = Path(__file__).resolve().parents[1] / "backup" / "utils"
_EXPORT = _UTILS / "db_export.py"
_RESTORE = _UTILS / "db_restore.py"
_FULL_BACKUP = Path(__file__).resolve().parents[3] / "full-backup.sh"
_FULL_RESTORE = Path(__file__).resolve().parents[3] / "full-restore.sh"

V2_JOB_MODEL_TABLES = ("job_queue", "task_definitions", "task_runs")

# W1a managed service tokens: no FK dependencies, but the table must never
# silently vanish from backups (same pin as the job-model tables).
V2_SERVICE_TOKEN_TABLES = ("service_tokens",)

# W5a worker heartbeats: deliberately NOT backed up. The rows describe worker
# processes that exist right now, so restoring them into a fresh cluster would
# make a DEAD replica look alive to the probe and the admin read -- strictly
# worse than having no row, which readers already handle. Pinned as a negative
# so the omission reads as a decision rather than an oversight to be "fixed".
V2_EPHEMERAL_TABLES = ("worker_heartbeats",)

# Deliberately defined but not wired: restoring alembic_version is a manual,
# commented-out step in db_restore.py's __main__ block.
_RESTORE_UNWIRED_OK = {"restore_alembic_version_data"}


def _tree(path):
    return ast.parse(path.read_text())


def _function_source(path, name):
    source = path.read_text()
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.get_source_segment(source, node)
    raise AssertionError("function {0} not found in {1}".format(name, path))


def _function_names(tree):
    return {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}


def _main_block(tree, path):
    for node in tree.body:
        test = getattr(node, "test", None)
        if (
            isinstance(node, ast.If)
            and isinstance(test, ast.Compare)
            and isinstance(test.left, ast.Name)
            and test.left.id == "__name__"
        ):
            return node
    raise AssertionError("no __main__ block found in {0}".format(path))


def _main_call_names(tree, path):
    return [
        node.func.id
        for node in ast.walk(_main_block(tree, path))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    ]


def test_export_covers_v2_job_model_tables():
    tree = _tree(_EXPORT)
    defined = _function_names(tree)
    called = _main_call_names(tree, _EXPORT)
    for table in V2_JOB_MODEL_TABLES + V2_SERVICE_TOKEN_TABLES:
        fn = "dump_{0}_data".format(table)
        assert fn in defined, "{0} not defined in db_export.py".format(fn)
        assert fn in called, "{0} not invoked from db_export.py __main__".format(fn)


def test_restore_covers_v2_job_model_tables():
    tree = _tree(_RESTORE)
    defined = _function_names(tree)
    called = _main_call_names(tree, _RESTORE)
    for table in V2_JOB_MODEL_TABLES + V2_SERVICE_TOKEN_TABLES:
        fn = "restore_{0}_data".format(table)
        assert fn in defined, "{0} not defined in db_restore.py".format(fn)
        assert fn in called, "{0} not invoked from db_restore.py __main__".format(fn)


def test_restore_order_respects_task_runs_fk():
    called = _main_call_names(_tree(_RESTORE), _RESTORE)
    assert called.index("restore_task_definitions_data") < called.index(
        "restore_task_runs_data"
    ), "task_runs.task_definition_id FK requires task_definitions to restore first"


def test_restore_defaults_to_export_api_version_with_override():
    source = _RESTORE.read_text()
    tree = ast.parse(source)
    assigns = [
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "api_version" for t in node.targets)
    ]
    assert len(assigns) == 1
    value_source = ast.get_source_segment(source, assigns[0].value)
    assert "__API_VERSION__" in value_source
    assert "RESTORE_API_VERSION" in value_source


def _restore_quotas_insert_values():
    fn = ast.parse(_function_source(_RESTORE, "restore_quotas_data"))
    for node in ast.walk(fn):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "values"
        ):
            return {kw.arg: kw.value for kw in node.keywords}
    raise AssertionError("no .values(...) call found in restore_quotas_data")


def test_restore_quotas_matches_exported_shapes():
    values = _restore_quotas_insert_values()
    # project_uuid is a string in the export -- regression pin against the old
    # int(q.get('project_uuid')) cast that aborted every real quotas restore
    project_uuid = values["project_uuid"]
    assert isinstance(project_uuid, ast.Call)
    assert isinstance(project_uuid.func, ast.Attribute)
    assert project_uuid.func.attr == "get"
    # the enum columns must be normalized from the exported dict/value shapes
    for column in ("resource_type", "resource_unit"):
        node = values[column]
        assert isinstance(node, ast.Call) and isinstance(node.func, ast.Name), column
        assert node.func.id == "_enum_name_from_backup", column
    # regression pin: the old body referenced an undefined name `k`
    body_names = {
        node.id
        for node in ast.walk(
            ast.parse(_function_source(_RESTORE, "restore_quotas_data"))
        )
        if isinstance(node, ast.Name)
    }
    assert "k" not in body_names


def test_enum_name_from_backup_behavior():
    """Drive the helper against every shape the exporter emits.

    db_restore.py cannot be imported (live app + DB at import time), so the
    helper is exec'd out of its AST-extracted source; it uses only builtins.
    """
    import pytest

    from swagger_server.database.models.quotas import (
        EnumResourceTypes,
        EnumResourceUnits,
    )

    namespace = {}
    exec(_function_source(_RESTORE, "_enum_name_from_backup"), namespace)
    fn = namespace["_enum_name_from_backup"]

    # resource_type export shape: {'name': ..., 'value': ...}
    assert (
        fn(
            {"name": "smartnic_connectx_7_100", "value": "SmartNIC ConnectX 7 - 100"},
            EnumResourceTypes,
        )
        == "smartnic_connectx_7_100"
    )
    # resource_unit export shape: the bare enum value
    assert fn("Hours", EnumResourceUnits) == "hours"
    # already a member name passes through
    assert fn("core", EnumResourceTypes) == "core"
    # a bare value maps back to its member name
    assert (
        fn("SmartNIC ConnectX 7 - 400", EnumResourceTypes) == "smartnic_connectx_7_400"
    )
    assert fn(None, EnumResourceTypes) is None
    # unmappable values raise a clear error instead of dying at the DB layer
    with pytest.raises(ValueError, match="not-a-resource"):
        fn("not-a-resource", EnumResourceTypes)


def test_every_dump_function_is_wired_into_main():
    tree = _tree(_EXPORT)
    dump_fns = {n for n in _function_names(tree) if n.startswith("dump_")}
    unwired = dump_fns - set(_main_call_names(tree, _EXPORT))
    assert unwired == set(), "dump functions missing from __main__: {0}".format(
        sorted(unwired)
    )


def test_every_restore_function_is_wired_into_main():
    tree = _tree(_RESTORE)
    restore_fns = {n for n in _function_names(tree) if n.startswith("restore_")}
    unwired = restore_fns - set(_main_call_names(tree, _RESTORE)) - _RESTORE_UNWIRED_OK
    assert unwired == set(), "restore functions missing from __main__: {0}".format(
        sorted(unwired)
    )


def test_ephemeral_tables_are_deliberately_absent_from_backups():
    """W5a: worker_heartbeats must stay OUT of export and restore.

    The inverse of the pins above, and load-bearing for the same reason: a
    restored heartbeat is not stale data, it is a false statement that a dead
    replica is alive -- and the probe and admin read both trust freshness.
    """
    export_source = _EXPORT.read_text()
    restore_source = _RESTORE.read_text()
    for table in V2_EPHEMERAL_TABLES:
        assert table not in export_source, "{0} must not be exported".format(table)
        assert table not in restore_source, "{0} must not be restored".format(table)


def test_ephemeral_table_data_is_excluded_from_every_full_dump():
    """The primary pg_dump path must honor the same exclusion as JSON export."""
    source = _FULL_BACKUP.read_text()
    for table in V2_EPHEMERAL_TABLES:
        option = "--exclude-table-data={0}".format(table)
        # Docker/host x custom/plain SQL = four pg_dump invocations.
        assert source.count(option) == 4, "{0} must be excluded from every dump".format(
            table
        )


def test_full_restore_clears_ephemeral_rows_from_older_archives():
    """Old archives predate the dump exclusion, so restore is defensive too."""
    source = _FULL_RESTORE.read_text()
    for table in V2_EPHEMERAL_TABLES:
        assert "TRUNCATE TABLE public.{0}".format(table) in source
