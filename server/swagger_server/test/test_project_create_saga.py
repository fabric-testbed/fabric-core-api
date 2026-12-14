"""DB-free tests for the step 12b project-create saga: runner resume/failure
semantics with fakes, and AST pins for the structural rules. End-to-end
behavior (real DB + fake registry) lives in test_project_create_saga_live.py.
"""

import ast
import os

from types import SimpleNamespace

import pytest

from swagger_server.response_code import project_create_saga as saga

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_RESPONSE_CODE_DIR = os.path.join(os.path.dirname(_THIS_DIR), "response_code")
_SAGA_PATH = os.path.join(_RESPONSE_CODE_DIR, "project_create_saga.py")
_PROJECTS_CONTROLLER_PATH = os.path.join(_RESPONSE_CODE_DIR, "projects_controller.py")
_ADMIN_OPERATIONS_PATH = os.path.join(
    _RESPONSE_CODE_DIR, "admin_operations_controller.py"
)
_OPERATIONS_UTILS_PATH = os.path.join(_RESPONSE_CODE_DIR, "operations_utils.py")


def test_step_vocabulary_is_pinned():
    """current_step values are a persisted contract (resume reads them)."""
    assert [name for name, _fn in saga.SAGA_STEPS] == [
        "local:project",
        "cou:pm",
        "cou:po",
        "cou:tk",
        "local:placeholders",
        "role:creator",
        "role:owner-lead",
    ]


def test_retry_job_specs_cover_every_producer():
    from swagger_server.response_code import admin_operations_controller as admin_ops

    assert set(admin_ops.RETRY_JOB_SPECS) == {
        "quotas_create",
        "quotas_update",
        "quotas_delete",
        "project_create",
        # 12d part 2: every project mutation saga is retryable
        "project_members_update",
        "project_owners_update",
        "project_creators_update",
        "project_token_holders_update",
        "project_lead_update",
        "project_rename",
        "project_retire",
    }


def test_project_create_replay_uses_idempotency_key(monkeypatch):
    operation = SimpleNamespace(
        uuid="op-1",
        status=saga.EnumOperationStatus.succeeded,
        result_json={"project_uuid": "proj-original"},
    )

    class _Query:
        filters = None

        def filter_by(self, **filters):
            self.filters = filters
            return self

        def one_or_none(self):
            return operation

    query = _Query()
    monkeypatch.setattr(saga, "read_operation_headers", lambda: ("key-1", False))
    monkeypatch.setattr(saga, "FabricOperation", SimpleNamespace(query=query))

    outcome = saga.replay_project_create_operation_if_present()

    assert outcome == (saga.RENDER_PROJECT, "proj-original")
    assert query.filters == {
        "operation_type": "project_create",
        "resource_uuid": None,
        "idempotency_key": "key-1",
    }


def test_projects_post_replays_before_project_lead_lookup(monkeypatch):
    from swagger_server.response_code import projects_controller

    api_user = SimpleNamespace(
        uuid="creator-1",
        active=True,
        display_name="Creator",
        is_project_admin=lambda: True,
        is_facility_operator=lambda: False,
    )

    class _ForbiddenQuery:
        def filter_by(self, **_filters):
            raise AssertionError("project_lead lookup should not run on replay")

    monkeypatch.setattr(
        projects_controller,
        "get_person_by_login_claims",
        lambda: (api_user, "cookie-vouch-proxy"),
    )
    monkeypatch.setattr(
        projects_controller,
        "replay_project_create_operation_if_present",
        lambda: (projects_controller.RENDER_PROJECT, "proj-original"),
    )
    monkeypatch.setattr(
        projects_controller,
        "projects_uuid_get",
        lambda uuid: ("rendered", uuid),
    )
    monkeypatch.setattr(
        projects_controller,
        "FabricPeople",
        SimpleNamespace(query=_ForbiddenQuery()),
    )

    response = projects_controller.projects_post.__wrapped__(
        body=SimpleNamespace(
            description="ignored",
            is_public=True,
            name="ignored",
            project_lead="missing-lead",
        )
    )

    assert response == ("rendered", "proj-original")


# ---------------------------------------------------------------------------
# Runner semantics (fake steps, fake engine)
# ---------------------------------------------------------------------------


def _fake_operation(current_step=None):
    return SimpleNamespace(
        id=1,
        uuid="op-1",
        current_step=current_step,
        request_json={
            "project_uuid": "proj-1",
            "created_by_uuid": "usr-1",
            "project_lead": "usr-2",
        },
    )


def _wire_runner(monkeypatch, ran, advance=lambda *a, **k: object()):
    steps = [
        ("s:one", lambda payload: ran.append("s:one")),
        ("s:two", lambda payload: ran.append("s:two")),
        ("s:three", lambda payload: ran.append("s:three")),
    ]
    monkeypatch.setattr(saga, "SAGA_STEPS", steps)
    monkeypatch.setattr(saga, "_STEP_INDEX", {n: i for i, (n, _f) in enumerate(steps)})
    monkeypatch.setattr(
        saga,
        "db",
        SimpleNamespace(
            session=SimpleNamespace(commit=lambda: None, rollback=lambda: None)
        ),
    )
    monkeypatch.setattr(saga, "advance_operation_step", advance)
    monkeypatch.setattr(saga, "_analytics_events", lambda payload: None)


def test_runner_executes_all_steps_and_completes(monkeypatch):
    ran, completed = [], []
    _wire_runner(monkeypatch, ran)
    monkeypatch.setattr(
        saga,
        "complete_operation",
        lambda *a, **k: completed.append(k.get("result_json")) or object(),
    )

    status, body = saga.run_project_create_saga(_fake_operation(), "api:test:1")

    assert status == 200
    assert ran == ["s:one", "s:two", "s:three"]
    assert body == {"http_status": 200, "project_uuid": "proj-1"}
    assert completed and completed[0]["project_uuid"] == "proj-1"


def test_runner_resumes_after_recorded_cursor(monkeypatch):
    ran = []
    _wire_runner(monkeypatch, ran)
    monkeypatch.setattr(saga, "complete_operation", lambda *a, **k: object())

    status, _body = saga.run_project_create_saga(
        _fake_operation(current_step="s:two"), "api:test:1"
    )

    assert status == 200
    assert ran == ["s:three"]  # steps at/before the cursor are skipped


def test_runner_records_deterministic_step_failure(monkeypatch):
    ran, failures = [], []

    def _boom(payload):
        raise saga.SagaStepError(404, "no such lead")

    _wire_runner(monkeypatch, ran)
    steps = [("s:one", lambda p: ran.append("s:one")), ("s:boom", _boom)]
    monkeypatch.setattr(saga, "SAGA_STEPS", steps)
    monkeypatch.setattr(saga, "_STEP_INDEX", {n: i for i, (n, _f) in enumerate(steps)})
    monkeypatch.setattr(
        saga,
        "fail_operation",
        lambda *a, **k: failures.append(k.get("error_json")) or object(),
    )

    status, details = saga.run_project_create_saga(_fake_operation(), "api:test:1")

    assert status == 404
    assert "no such lead" in details
    (error_json,) = failures
    assert error_json["failed_step"] == "s:boom"
    assert error_json["http_status"] == 404


def test_runner_raises_on_lost_cursor_guard(monkeypatch):
    ran = []
    _wire_runner(monkeypatch, ran, advance=lambda *a, **k: None)

    with pytest.raises(saga.SagaTerminalTransitionError):
        saga.run_project_create_saga(_fake_operation(), "api:test:1")
    assert ran == ["s:one"]  # stopped at the first lost guard


# ---------------------------------------------------------------------------
# AST pins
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


def test_saga_module_stays_lean():
    forbidden = ("people_utils", "decorators", "vouch_utils", "comanage_utils")
    for node in ast.walk(_file_ast(_SAGA_PATH)):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        else:
            continue
        for name in names:
            assert not any(marker in name for marker in forbidden), name


def test_projects_post_mutates_only_through_the_saga():
    tree = _file_ast(_PROJECTS_CONTROLLER_PATH)
    calls = _call_names(_function(tree, "projects_post"))
    assert calls.count("run_project_create_operation") == 1
    assert "create_fabric_project_from_api" not in calls
    assert "commit" not in calls


def test_retry_endpoint_uses_engine_cas_and_reenqueues():
    tree = _file_ast(_ADMIN_OPERATIONS_PATH)
    calls = _call_names(_function(tree, "admin_operations_uuid_retry_post"))
    assert calls.count("retry_operation") == 1
    assert calls.count("enqueue_job") == 1


def test_retry_operation_is_guarded_failed_only():
    advance = _function(_file_ast(_OPERATIONS_UTILS_PATH), "retry_operation")
    guarded = [
        node
        for node in ast.walk(advance)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_guarded_select"
    ]
    assert len(guarded) == 1
    assert guarded[0].args[1].attr == "failed"
