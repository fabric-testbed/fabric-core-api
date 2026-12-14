"""DB-free tests for the step 12c report-only reconciler: drift logic with
fakes and AST pins for the report-only + lean rules. Real-DB behavior lives
in test_operation_reconciler_live.py.
"""

import ast
import os

from types import SimpleNamespace

from swagger_server.response_code import operation_reconciler as reconciler

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_RECONCILER_PATH = os.path.join(
    os.path.dirname(_THIS_DIR), "response_code", "operation_reconciler.py"
)


class _FakeQuery:
    def __init__(self, rows):
        self.rows = rows

    def filter_by(self, **filters):
        return _FakeQuery(
            [
                r
                for r in self.rows
                if all(getattr(r, k) == v for k, v in filters.items())
            ]
        )

    def filter(self, *_args):
        return self

    def order_by(self, *_args):
        return self

    def all(self):
        return self.rows

    def one_or_none(self):
        return self.rows[0] if self.rows else None


class _FakeColumn:
    def asc(self):
        return None

    def is_(self, _other):
        return None

    def in_(self, _values):
        return None


def _fake_model(rows):
    return SimpleNamespace(
        query=_FakeQuery(rows),
        id=_FakeColumn(),
        uuid=_FakeColumn(),
        retired_date=_FakeColumn(),
    )


def test_cou_drift_detects_all_four_shapes(monkeypatch):
    project_uuid = "12345678-1234-1234-1234-123456789abc"
    monkeypatch.setattr(
        reconciler,
        "FabricGroups",
        _fake_model(
            [
                SimpleNamespace(co_cou_id=1, name="{0}-pm".format(project_uuid)),  # ok
                SimpleNamespace(
                    co_cou_id=2, name="{0}-po".format(project_uuid)
                ),  # gone in registry
                SimpleNamespace(co_cou_id=3, name="old-name"),  # renamed
            ]
        ),
    )
    monkeypatch.setattr(
        reconciler,
        "FabricProjects",
        _fake_model(
            [
                SimpleNamespace(
                    uuid=project_uuid,
                    retired_date=None,
                    co_cou_id_pm=1,
                    co_cou_id_po=2,
                    co_cou_id_tk=None,
                ),
            ]
        ),
    )
    registry = [
        {"co_cou_id": 1, "name": "{0}-pm".format(project_uuid), "deleted": False},
        {"co_cou_id": 3, "name": "new-name", "deleted": False},
        # orphan: project-suffixed registry COU with no mirror row
        {"co_cou_id": 9, "name": "{0}-tk".format(project_uuid), "deleted": False},
        # non-project COU with no mirror row: NOT flagged
        {"co_cou_id": 10, "name": "facility-operators", "deleted": False},
    ]

    drift = reconciler._cou_drift(registry)

    assert drift["registry_missing"] == [
        {"co_cou_id": 2, "name": "{0}-po".format(project_uuid)}
    ]
    assert drift["mirror_missing"] == [
        {"co_cou_id": 9, "name": "{0}-tk".format(project_uuid)}
    ]
    assert drift["name_mismatch"] == [
        {"co_cou_id": 3, "mirror_name": "old-name", "registry_name": "new-name"}
    ]
    assert drift["project_link_broken"] == [
        {"project_uuid": project_uuid, "attr": "co_cou_id_po", "co_cou_id": 2}
    ]


def test_orphan_project_cous_are_implicated_for_role_scan(monkeypatch):
    monkeypatch.setattr(reconciler, "FabricProjects", _fake_model([]))
    drift = {
        "registry_missing": [{"co_cou_id": 2, "name": "missing"}],
        "name_mismatch": [],
        "mirror_missing": [{"co_cou_id": 9, "name": "12345678-1234-1234-1234-123456789abc-tk"}],
        "project_link_broken": [{"project_uuid": "p", "attr": "co_cou_id_po", "co_cou_id": 2}],
    }

    assert reconciler._implicated_cou_ids([], drift) == [2, 9]


def test_role_drift_diffs_by_role_id_and_respects_limit(monkeypatch):
    monkeypatch.setenv("RECONCILER_ROLE_SCAN_LIMIT", "1")
    monkeypatch.setattr(
        reconciler,
        "list_cou_person_roles",
        lambda co_cou_id: [
            {"co_person_role_id": 11, "co_person_id": 5, "status": "Active"}
        ],
    )
    monkeypatch.setattr(
        reconciler,
        "FabricRoles",
        _fake_model(
            [
                SimpleNamespace(co_cou_id=1, co_person_role_id=12),
            ]
        ),
    )

    drift = reconciler._role_drift([1, 2])  # second COU truncated by limit

    assert drift["scanned_cous"] == 1
    assert drift["skipped_cous"] == 1
    assert drift["mirror_missing"] == [{"co_cou_id": 1, "co_person_role_id": 11}]
    assert drift["registry_missing"] == [{"co_cou_id": 1, "co_person_role_id": 12}]


def test_singleton_key_is_pinned():
    from swagger_server.response_code import task_monitor

    assert reconciler.RECONCILER_SINGLETON_KEY == "operation_reconciler"
    assert task_monitor.RECONCILER_SINGLETON_KEY == "operation_reconciler"


# ---------------------------------------------------------------------------
# AST pins
# ---------------------------------------------------------------------------


def _module_ast():
    with open(_RECONCILER_PATH) as fh:
        return ast.parse(fh.read())


def test_reconciler_stays_lean():
    forbidden = ("people_utils", "decorators", "vouch_utils", "comanage_utils")
    for node in ast.walk(_module_ast()):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        else:
            continue
        for name in names:
            assert not any(marker in name for marker in forbidden), name


def test_reconciler_is_report_only():
    """No registry writes, no local adds/deletes; the ONLY session mutation
    is the error_json report marker in _annotate_inbox."""
    tree = _module_ast()
    registry_writes = {
        "cous_add",
        "cous_edit",
        "cous_delete",
        "coperson_roles_add",
        "coperson_roles_delete",
        "ensure_cou",
        "ensure_person_role",
        "remove_person_role",
        "rename_cou",
    }
    session_mutations = {"add", "delete", "add_all"}
    commits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in registry_writes, node.func.attr
            assert node.func.attr not in session_mutations or not (
                isinstance(node.func.value, ast.Attribute)
                and node.func.value.attr == "session"
            ), "session mutation at line {0}".format(node.lineno)
            if node.func.attr == "commit":
                commits.append(node.lineno)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in registry_writes, node.func.id
    # exactly one commit: the report-marker write in _annotate_inbox
    assert len(commits) == 1
    annotate = next(
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "_annotate_inbox"
    )
    assert annotate.lineno <= commits[0] <= annotate.end_lineno
