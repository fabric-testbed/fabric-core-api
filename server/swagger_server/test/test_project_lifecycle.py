"""DB-free tests for the step 13b project lifecycle sweep: registration pins,
DB-clock + silence pins, the fake-session sweep contract, and the AST purity
pin proving projects_uuid_get no longer recomputes lifecycle state."""

import ast
from pathlib import Path
from types import SimpleNamespace

from swagger_server.response_code import project_lifecycle, run_now, task_monitor

_MODULE_PATH = Path(project_lifecycle.__file__)
_PROJECTS_CONTROLLER = (
    Path(__file__).resolve().parents[1] / "response_code" / "projects_controller.py"
)

# the four mutation-path handlers that KEEP the per-project recompute
_KEEP_RECOMPUTE_HANDLERS = {
    "projects_uuid_expires_on_patch",
    "projects_uuid_project_lead_patch",
    "projects_uuid_patch",
    "projects_uuid_review_required_patch",
}


def _module_ast(path: Path) -> ast.Module:
    return ast.parse(path.read_text())


def _function_node(path: Path, name: str) -> ast.FunctionDef:
    for node in _module_ast(path).body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError("{0} not found in {1}".format(name, path.name))


# ---------------------------------------------------------------------------
# registration pins
# ---------------------------------------------------------------------------


def test_singleton_key_agrees_across_modules():
    assert project_lifecycle.PROJECT_LIFECYCLE_SINGLETON_KEY == "project_lifecycle"
    assert task_monitor.PROJECT_LIFECYCLE_SINGLETON_KEY == "project_lifecycle"


def test_registered_for_run_now_and_periodic_scheduling():
    key = task_monitor.PROJECT_LIFECYCLE_SINGLETON_KEY
    assert run_now.TASK_EXECUTORS[key] is task_monitor.run_project_lifecycle_task
    assert (
        task_monitor.PERIODIC_TASK_EXECUTORS[key]
        is task_monitor.run_project_lifecycle_task
    )


def test_retire_post_expiry_days_env_knob(monkeypatch):
    monkeypatch.delenv("PROJECTS_RETIRE_POST_EXPIRY_IN_DAYS", raising=False)
    assert project_lifecycle.retire_post_expiry_days() == 365.0
    monkeypatch.setenv("PROJECTS_RETIRE_POST_EXPIRY_IN_DAYS", "14.5")
    assert project_lifecycle.retire_post_expiry_days() == 14.5


# ---------------------------------------------------------------------------
# sweep contract against a fake session (no DB)
# ---------------------------------------------------------------------------


class _FakeSession:
    def __init__(self, rowcounts):
        self.rowcounts = list(rowcounts)
        self.statements = []
        self.commits = 0

    def execute(self, statement):
        self.statements.append(statement)
        return SimpleNamespace(rowcount=self.rowcounts.pop(0))

    def commit(self):
        self.commits += 1


def test_sweep_reports_transition_counts_and_commits_once(monkeypatch):
    fake = _FakeSession([1, 2, 3, 4])
    monkeypatch.setattr(project_lifecycle, "db", SimpleNamespace(session=fake))

    report = project_lifecycle.project_lifecycle_sweep()

    assert report["summary"] == {
        "review_flagged": 1,
        "locked_after_retire": 2,
        "auto_retired": 3,
        "active_recomputed": 4,
    }
    assert "swept_at" in report
    assert len(fake.statements) == 4  # the four set-based UPDATEs
    assert fake.commits == 1  # one transaction for the whole sweep


# ---------------------------------------------------------------------------
# structural pins on the sweep module
# ---------------------------------------------------------------------------


def test_sweep_uses_the_db_clock():
    node = _function_node(_MODULE_PATH, "project_lifecycle_sweep")
    src = ast.get_source_segment(_MODULE_PATH.read_text(), node)
    assert "func.now()" in src  # every comparison is DB-clock
    # the only wall-clock read is the swept_at report stamp
    assert src.count("datetime.now") == 1


def test_lifecycle_module_stays_lean_and_silent():
    # lean: no COmanage-client-at-import chain; silent: no email/event emission
    forbidden = (
        "people_utils",
        "decorators",
        "vouch_utils",
        "comanage",
        "events_utils",
        "core_api_utils",
        "email",
    )
    for node in ast.walk(_module_ast(_MODULE_PATH)):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        else:
            continue
        for name in names:
            assert not any(marker in name for marker in forbidden), name


# ---------------------------------------------------------------------------
# projects_uuid_get purity + the four KEEP sites
# ---------------------------------------------------------------------------


def test_projects_uuid_get_no_longer_recomputes_lifecycle():
    node = _function_node(_PROJECTS_CONTROLLER, "projects_uuid_get")
    names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
    attrs = {n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)}
    assert "projects_set_active" not in names
    assert "commit" not in attrs  # the GET is now a pure read
    assert "delete" not in attrs


def test_mutation_paths_keep_the_recompute():
    callers = set()
    for node in _module_ast(_PROJECTS_CONTROLLER).body:
        if not isinstance(node, ast.FunctionDef):
            continue
        names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
        if "projects_set_active" in names:
            callers.add(node.name)
    assert callers == _KEEP_RECOMPUTE_HANDLERS
