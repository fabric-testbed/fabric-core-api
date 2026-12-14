"""DB-free tests for step 13a status hygiene: the 409 Conflict vocabulary,
upsert conversions, and the active-operation 423 prechecks on local project
PATCHes (hoisted BEFORE the first local commit so a mixed request cannot
partially apply)."""

import ast
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask

from swagger_server.test._harness_util import load_swagger

_app = Flask(__name__)

_SERVER_DIR = Path(__file__).resolve().parents[1]
_PROJECTS_CONTROLLER = _SERVER_DIR / "response_code" / "projects_controller.py"
_TESTBED_INFO_CONTROLLER = _SERVER_DIR / "response_code" / "testbed_info_controller.py"
_TESTBED_INFO_UTILS = _SERVER_DIR / "response_code" / "testbed_info_utils.py"
_METRICS_UTILS = _SERVER_DIR / "response_code" / "metrics_utils.py"
_STORAGE_UTILS = _SERVER_DIR / "response_code" / "storage_utils.py"
_SSHKEYS_UTILS = _SERVER_DIR / "response_code" / "sshkeys_utils.py"
_COMANAGE_UTILS = _SERVER_DIR / "response_code" / "comanage_utils.py"

# the six operations whose duplicate/race conflicts speak 409 as of step 13a
CONFLICT_DECLARING_OPS = [
    ("/quotas", "post"),
    ("/quotas/{uuid}", "put"),
    ("/sshkeys", "put"),
    ("/storage", "post"),
    ("/storage/{uuid}", "patch"),
    ("/testbed-info", "post"),
]

# ops that declare 423 and precheck the active-operation index before any
# local commit (the four Wave-1 declarers plus the mixed project PATCH)
LOCAL_PATCH_423_OPS = [
    ("/projects/{uuid}/communities", "patch"),
    ("/projects/{uuid}/project-funding", "patch"),
    ("/projects/{uuid}/tags", "patch"),
    ("/projects/{uuid}/topics", "patch"),
    ("/projects/{uuid}", "patch"),
]


def _function_source(path: Path, name: str) -> str:
    text = path.read_text()
    tree = ast.parse(text)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.get_source_segment(text, node)
    raise AssertionError("{0} not found in {1}".format(name, path.name))


def _function_node(path: Path, name: str) -> ast.FunctionDef:
    tree = ast.parse(path.read_text())
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError("{0} not found in {1}".format(name, path.name))


# ---------------------------------------------------------------------------
# OpenAPI declaration pins
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path,method", CONFLICT_DECLARING_OPS)
def test_conflict_ops_declare_409(path, method):
    responses = load_swagger()["paths"][path][method]["responses"]
    assert "409" in responses, "{0} {1} must declare 409".format(method, path)
    schema = responses["409"]["content"]["application/json"]["schema"]
    assert schema["$ref"] == "#/components/schemas/status_409_conflict"


@pytest.mark.parametrize("path,method", LOCAL_PATCH_423_OPS)
def test_local_patch_ops_declare_423(path, method):
    responses = load_swagger()["paths"][path][method]["responses"]
    assert "423" in responses, "{0} {1} must declare 423".format(method, path)
    schema = responses["423"]["content"]["application/json"]["schema"]
    assert schema["$ref"] == "#/components/schemas/status_423_locked"


def test_status_409_components_exist():
    spec = load_swagger()
    schema = spec["components"]["schemas"]["status_409_conflict"]
    assert schema["properties"]["status"]["default"] == 409
    errors = spec["components"]["schemas"]["status_409_conflict_errors"]
    assert errors["properties"]["message"]["default"] == "Conflict"


# ---------------------------------------------------------------------------
# cors_409 / _error_response vocabulary
# ---------------------------------------------------------------------------


def test_cors_409_response_shape():
    from swagger_server.response_code.cors_response import cors_409

    with _app.test_request_context():
        response = cors_409(details="duplicate row")
    assert response.status_code == 409
    assert response.headers["X-Error"] == "duplicate row"
    body = json.loads(response.get_data(as_text=True))
    assert body["status"] == 409
    assert body["type"] == "error"
    assert body["errors"][0]["message"] == "Conflict"
    assert body["errors"][0]["details"] == "duplicate row"


def test_error_response_maps_409_to_cors_409():
    from swagger_server.response_code.quotas_operations import _error_response

    with _app.test_request_context():
        response = _error_response(409, "duplicate quota")
    assert response.status_code == 409
    assert response.headers["X-Error"] == "duplicate quota"


# ---------------------------------------------------------------------------
# project_locked_response (the 13a precheck helper)
# ---------------------------------------------------------------------------


def test_project_locked_response_none_when_no_active_operation(monkeypatch):
    from swagger_server.response_code import project_mutations

    monkeypatch.setattr(
        project_mutations, "get_active_operation", lambda *_args, **_kwargs: None
    )
    assert project_mutations.project_locked_response("project-1") is None


def test_project_locked_response_423_when_operation_active(monkeypatch):
    from swagger_server.response_code import project_mutations

    active = SimpleNamespace(
        uuid="operation-1",
        status=SimpleNamespace(name="running"),
    )
    monkeypatch.setattr(
        project_mutations, "get_active_operation", lambda *_args, **_kwargs: active
    )
    with _app.test_request_context():
        response = project_mutations.project_locked_response("project-1")
    assert response.status_code == 423
    assert "operation-1" in response.headers["X-Error"]
    assert "retry after it completes" in response.headers["X-Error"]


# ---------------------------------------------------------------------------
# handler behavior: the precheck refuses the WHOLE request before any commit
# ---------------------------------------------------------------------------


class _OneOrNoneQuery:
    def __init__(self, item):
        self.item = item
        self.filters = {}

    def filter_by(self, **kwargs):
        self.filters = kwargs
        return self

    def one_or_none(self):
        for key, value in self.filters.items():
            if str(getattr(self.item, key, None)) != str(value):
                return None
        return self.item


_LOCKED = SimpleNamespace(status_code=423)


def _forbidden(name):
    def _raise(*_args, **_kwargs):
        raise AssertionError(
            "{0} must not run while the project is locked".format(name)
        )

    return _raise


_STALE_423_HANDLERS = [
    (
        "projects_uuid_communities_patch",
        "update_projects_communities",
        {"communities": ["Other"]},
    ),
    (
        "projects_uuid_project_funding_patch",
        "update_projects_project_funding",
        {"project_funding": []},
    ),
    ("projects_uuid_tags_patch", "update_projects_tags", {"tags": []}),
    ("projects_uuid_topics_patch", "update_projects_topics", {"topics": []}),
]


@pytest.mark.parametrize("handler_name,mutator,body_kwargs", _STALE_423_HANDLERS)
def test_stale_423_handlers_refuse_when_locked(
    handler_name, mutator, body_kwargs, monkeypatch
):
    from swagger_server.response_code import projects_controller

    api_user = SimpleNamespace(
        active=True,
        display_name="user-1",
        uuid="user-1",
        is_facility_operator=lambda: True,
        is_project_admin=lambda: False,
    )
    project = SimpleNamespace(uuid="project-1")
    monkeypatch.setattr(
        projects_controller, "get_person_by_login_claims", lambda: (api_user, "cookie")
    )
    monkeypatch.setattr(
        projects_controller,
        "FabricProjects",
        SimpleNamespace(query=_OneOrNoneQuery(project)),
    )
    monkeypatch.setattr(
        projects_controller,
        "project_is_editable_by_api_user",
        lambda **_kwargs: (True, None),
    )
    monkeypatch.setattr(
        projects_controller, "project_locked_response", lambda *_a, **_k: _LOCKED
    )
    monkeypatch.setattr(projects_controller, mutator, _forbidden(mutator))

    handler = getattr(projects_controller, handler_name)
    with _app.test_request_context(json={}):
        response = handler.__wrapped__(
            uuid="project-1", body=SimpleNamespace(**body_kwargs)
        )
    assert response is _LOCKED


def test_projects_uuid_patch_precheck_precedes_inline_commits(monkeypatch):
    from swagger_server.response_code import projects_controller

    api_user = SimpleNamespace(
        active=True,
        display_name="user-1",
        uuid="user-1",
        is_facility_operator=lambda: False,
        is_project_admin=lambda: False,
    )
    project = SimpleNamespace(
        description="old description",
        name="Old Project",
        uuid="project-1",
    )
    body = SimpleNamespace(
        description="new description",
        is_public=None,
        name="New Project",
        preferences={},
        project_type="",
    )
    monkeypatch.setattr(
        projects_controller, "get_person_by_login_claims", lambda: (api_user, "cookie")
    )
    monkeypatch.setattr(
        projects_controller,
        "FabricProjects",
        SimpleNamespace(query=_OneOrNoneQuery(project)),
    )
    monkeypatch.setattr(
        projects_controller,
        "project_is_editable_by_api_user",
        lambda **_kwargs: (True, None),
    )
    monkeypatch.setattr(
        projects_controller,
        "replay_project_mutation_if_present",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        projects_controller, "project_locked_response", lambda *_a, **_k: _LOCKED
    )
    monkeypatch.setattr(
        projects_controller,
        "run_project_mutation",
        _forbidden("run_project_mutation"),
    )

    with _app.test_request_context(
        json={"name": "New Project", "description": "new description"}
    ):
        response = projects_controller.projects_uuid_patch.__wrapped__(
            uuid="project-1", body=body
        )

    assert response is _LOCKED
    assert project.description == "old description"


# ---------------------------------------------------------------------------
# structural pins (parse, don't import - controllers need deployment env)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "handler,mutator",
    [
        ("projects_uuid_communities_patch", "update_projects_communities"),
        ("projects_uuid_project_funding_patch", "update_projects_project_funding"),
        ("projects_uuid_tags_patch", "update_projects_tags"),
        ("projects_uuid_topics_patch", "update_projects_topics"),
    ],
)
def test_precheck_precedes_mutation_in_source(handler, mutator):
    src = _function_source(_PROJECTS_CONTROLLER, handler)
    assert "project_locked_response" in src
    assert src.index("project_locked_response") < src.index(mutator)


def test_projects_patch_order_replay_then_precheck_then_commit():
    src = _function_source(_PROJECTS_CONTROLLER, "projects_uuid_patch")
    replay = src.index("replay_project_mutation_if_present")
    precheck = src.index("project_locked_response")
    first_commit = src.index("db.session.commit")
    assert replay < precheck < first_commit


def test_testbed_info_get_is_a_pure_read():
    node = _function_node(_TESTBED_INFO_CONTROLLER, "testbed_info_get")
    names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
    attrs = {n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)}
    assert "FabricTestbedInfo" in names  # still reads the active row
    assert "commit" not in attrs
    assert "delete" not in attrs
    assert "add" not in attrs


def test_testbed_info_create_flushes_deactivate_before_insert():
    # SQLAlchemy flushes INSERTs before UPDATEs: without the explicit flush the
    # partial unique index rejects the happy path itself
    src = _function_source(_TESTBED_INFO_UTILS, "create_fabric_testbed_info_from_api")
    assert "db.session.flush" in src
    assert src.index("db.session.flush") < src.index("db.session.add")


def test_testbed_info_post_maps_integrity_error_to_409():
    src = _function_source(_TESTBED_INFO_CONTROLLER, "testbed_info_post")
    assert "except IntegrityError" in src
    assert "cors_409" in src


def test_metrics_overview_writer_is_an_upsert():
    src = _function_source(_METRICS_UTILS, "get_core_api_metrics_overview")
    assert "on_conflict_do_update" in src
    assert "uq_core_api_metrics_type" in src
    assert "session.delete" not in src


def test_check_then_insert_loops_use_on_conflict_do_nothing():
    for path, function in [
        (_STORAGE_UTILS, "update_storage_site_list"),
        (_COMANAGE_UTILS, "update_user_subject_identities"),
        (_COMANAGE_UTILS, "update_user_org_affiliations"),
    ]:
        src = _function_source(path, function)
        assert "on_conflict_do_nothing" in src, function


def test_put_sshkey_reraises_integrity_error():
    src = _function_source(_SSHKEYS_UTILS, "put_sshkey")
    assert "except IntegrityError" in src
    assert "raise" in src
    # the redundant in-memory precheck returned a cors_400 RESPONSE object the
    # controller then dereferenced into a 500; it must stay gone
    assert "cors_400" not in src


# ---------------------------------------------------------------------------
# model-level uniqueness pins (import the models; no DB connection needed)
# ---------------------------------------------------------------------------


def test_sshkeys_owner_fingerprint_index_is_unique():
    from swagger_server.database.models.sshkeys import FabricSshKeys

    index = {i.name: i for i in FabricSshKeys.__table__.indexes}[
        "idx_owner_fingerprint"
    ]
    assert index.unique
    assert [c.name for c in index.columns] == ["people_id", "fingerprint"]


def test_user_subject_identifiers_sub_is_globally_unique():
    from swagger_server.database.models.people import UserSubjectIdentifiers

    index = {i.name: i for i in UserSubjectIdentifiers.__table__.indexes}[
        "uq_user_subject_identifiers_sub"
    ]
    assert index.unique
    assert [c.name for c in index.columns] == ["sub"]


def test_core_api_metrics_type_is_unique():
    from sqlalchemy import UniqueConstraint

    from swagger_server.database.models.core_api_metrics import CoreApiMetrics

    names = {
        c.name
        for c in CoreApiMetrics.__table__.constraints
        if isinstance(c, UniqueConstraint)
    }
    assert "uq_core_api_metrics_type" in names


def test_testbed_info_single_active_partial_unique():
    from swagger_server.database.models.testbed_info import FabricTestbedInfo

    index = {i.name: i for i in FabricTestbedInfo.__table__.indexes}[
        "uq_testbed_info_single_active"
    ]
    assert index.unique
    assert "is_active" in str(index.dialect_options["postgresql"]["where"])
