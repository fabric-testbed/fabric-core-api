"""DB-free tests for the step 12d project mutation saga scaffold."""

import json
from types import SimpleNamespace

from flask import Flask

from swagger_server.response_code import project_mutations

_app = Flask(__name__)


class _FlushOnlySession:
    def __init__(self):
        self.flushes = 0

    def flush(self):
        self.flushes += 1


def _person(uuid, owner=False):
    return SimpleNamespace(
        uuid=uuid,
        is_project_owner=lambda project_uuid=None: owner,
    )


def _api_user(uuid, facility_operator=False, project_admin=False):
    return SimpleNamespace(
        active=True,
        display_name=uuid,
        uuid=uuid,
        is_facility_operator=lambda: facility_operator,
        is_project_admin=lambda: project_admin,
    )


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


class _QuerySession:
    def __init__(self, item):
        self.item = item

    def query(self, _model):
        return _OneOrNoneQuery(self.item)


def _recorded_operation(requested_by_uuid="requester"):
    return SimpleNamespace(
        idempotency_key="key-1",
        operation_type=project_mutations.OP_MEMBERS,
        requested_by_uuid=requested_by_uuid,
        resource_uuid="project-1",
        result_json={
            "response_body": {
                "results": [{"details": "recorded outcome"}],
                "size": 1,
                "status": 200,
                "type": "no_content",
            },
        },
        status=project_mutations.EnumOperationStatus.succeeded,
        uuid="operation-1",
    )


def test_lead_step_emits_old_and_new_lead_email_with_requester_actor(monkeypatch):
    old_lead = _person("old-lead")
    new_lead = _person("new-lead", owner=True)
    actor = _person("actor")
    project = SimpleNamespace(uuid="project-1", project_lead=old_lead)
    emitted = []
    session = _FlushOnlySession()

    monkeypatch.setattr(
        project_mutations,
        "db",
        SimpleNamespace(session=session),
    )
    monkeypatch.setattr(project_mutations, "_get_project", lambda _payload: project)
    monkeypatch.setattr(
        project_mutations,
        "_get_person",
        lambda uuid: {
            "new-lead": new_lead,
            "actor": actor,
        }[uuid],
    )
    monkeypatch.setattr(
        project_mutations,
        "emit_project_email_event",
        lambda **kwargs: emitted.append(kwargs),
    )

    project_mutations._lead_step({
        "new_lead_uuid": "new-lead",
        "project_uuid": "project-1",
        "requested_by_uuid": "actor",
    })

    assert project.project_lead is new_lead
    assert session.flushes == 1
    assert emitted == [
        {
            "event_type": "project_remove_lead",
            "fab_project": project,
            "recipient": old_lead,
            "actor": actor,
        },
        {
            "event_type": "project_add_lead",
            "fab_project": project,
            "recipient": new_lead,
            "actor": actor,
        },
    ]


def test_retire_step_emits_project_lead_email_with_requester_actor(monkeypatch):
    lead = _person("lead")
    actor = _person("actor")
    project = SimpleNamespace(
        active=True,
        expires_on=None,
        is_locked=False,
        is_public=True,
        modified=None,
        modified_by_uuid=None,
        project_lead=lead,
        retired_date=None,
        review_required=True,
        uuid="project-1",
    )
    emitted = []
    session = _FlushOnlySession()

    monkeypatch.setattr(
        project_mutations,
        "db",
        SimpleNamespace(session=session),
    )
    monkeypatch.setattr(project_mutations, "_get_project", lambda _payload: project)
    monkeypatch.setattr(project_mutations, "_get_person", lambda uuid: {"actor": actor}[uuid])
    monkeypatch.setattr(
        project_mutations,
        "emit_project_email_event",
        lambda **kwargs: emitted.append(kwargs),
    )

    project_mutations._retire_step({
        "project_uuid": "project-1",
        "requested_by_uuid": "actor",
    })

    assert project.active is False
    assert project.is_locked is True
    assert project.review_required is False
    assert project.modified_by_uuid == "actor"
    assert project.retired_date is not None
    assert session.flushes == 1
    assert emitted == [
        {
            "event_type": "project_retire",
            "fab_project": project,
            "recipient": lead,
            "actor": actor,
        },
    ]


def test_replay_project_mutation_authorizes_requester_and_admins(monkeypatch):
    monkeypatch.setenv("NGINX_ACCESS_CONTROL_ALLOW_ORIGIN", "https://ui.test")
    operation = _recorded_operation()
    monkeypatch.setattr(
        project_mutations,
        "db",
        SimpleNamespace(session=_QuerySession(operation)),
    )

    for api_user in (
            _api_user("requester"),
            _api_user("facility", facility_operator=True),
            _api_user("project-admin", project_admin=True)):
        with _app.test_request_context(headers={"Idempotency-Key": "key-1"}):
            response = project_mutations.replay_project_mutation_if_present(
                project_mutations.OP_MEMBERS, "project-1", api_user=api_user)

        assert response.status_code == 200
        assert json.loads(response.data)["results"][0]["details"] == "recorded outcome"


def test_replay_project_mutation_forbids_non_requester(monkeypatch):
    monkeypatch.setenv("NGINX_ACCESS_CONTROL_ALLOW_ORIGIN", "https://ui.test")
    operation = _recorded_operation()
    monkeypatch.setattr(
        project_mutations,
        "db",
        SimpleNamespace(session=_QuerySession(operation)),
    )

    with _app.test_request_context(headers={"Idempotency-Key": "key-1"}):
        response = project_mutations.replay_project_mutation_if_present(
            project_mutations.OP_MEMBERS, "project-1", api_user=_api_user("stranger"))

    assert response.status_code == 403
    assert "operation requester" in json.loads(response.data)["errors"][0]["details"]


def test_run_project_mutation_replay_branch_forbids_non_requester(monkeypatch):
    monkeypatch.setenv("NGINX_ACCESS_CONTROL_ALLOW_ORIGIN", "https://ui.test")
    operation = _recorded_operation()
    monkeypatch.setattr(
        project_mutations,
        "begin_operation",
        lambda **_kwargs: (operation, False, False),
    )

    with _app.test_request_context(headers={"Idempotency-Key": "key-1"}):
        response = project_mutations.run_project_mutation(
            project_mutations.OP_MEMBERS,
            "project-1",
            "stranger",
            {"project_uuid": "project-1", "requested_by_uuid": "stranger"},
            api_user=_api_user("stranger"),
        )

    assert response.status_code == 403
    assert "operation requester" in json.loads(response.data)["errors"][0]["details"]


def test_retire_replay_precedes_editability_for_retired_project(monkeypatch):
    from swagger_server.response_code import projects_controller

    monkeypatch.setenv("CORE_API_DEPLOYMENT_TIER", "production")
    api_user = _api_user("requester")
    project = SimpleNamespace(
        name="Retired Project",
        retired_date="2026-07-12T12:00:00+00:00",
        uuid="project-1",
    )
    replay_response = SimpleNamespace(status_code=200)
    editability_calls = []

    monkeypatch.setattr(projects_controller, "get_person_by_login_claims", lambda: (api_user, "cookie"))
    monkeypatch.setattr(projects_controller, "FabricProjects", SimpleNamespace(query=_OneOrNoneQuery(project)))
    monkeypatch.setattr(
        projects_controller,
        "project_is_editable_by_api_user",
        lambda **kwargs: editability_calls.append(kwargs) or (False, "retired"),
    )
    monkeypatch.setattr(
        projects_controller,
        "replay_project_mutation_if_present",
        lambda operation_type, project_uuid, api_user=None: replay_response,
    )

    with _app.test_request_context(headers={"Idempotency-Key": "key-1"}):
        response = projects_controller.projects_uuid_delete.__wrapped__(uuid="project-1")

    assert response is replay_response
    assert editability_calls == []


def test_project_patch_rename_replay_precedes_inline_mutations(monkeypatch):
    from swagger_server.response_code import projects_controller

    api_user = _api_user("requester")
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
    replay_response = SimpleNamespace(status_code=200)

    monkeypatch.setattr(projects_controller, "get_person_by_login_claims", lambda: (api_user, "cookie"))
    monkeypatch.setattr(projects_controller, "FabricProjects", SimpleNamespace(query=_OneOrNoneQuery(project)))
    monkeypatch.setattr(projects_controller, "project_is_editable_by_api_user", lambda **_kwargs: (True, None))
    monkeypatch.setattr(
        projects_controller,
        "replay_project_mutation_if_present",
        lambda operation_type, project_uuid, api_user=None: replay_response,
    )
    monkeypatch.setattr(
        projects_controller,
        "run_project_mutation",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("rename operation should not be admitted on replay")),
    )

    with _app.test_request_context(json={"name": "New Project", "description": "new description"}):
        response = projects_controller.projects_uuid_patch.__wrapped__(uuid="project-1", body=body)

    assert response is replay_response
    assert project.description == "old description"


def test_project_patch_mixed_rename_forces_sync_despite_prefer_async(monkeypatch):
    from swagger_server.response_code import projects_controller

    api_user = _api_user("requester")
    project = SimpleNamespace(name="Old Project", uuid="project-1")
    body = SimpleNamespace(
        description=None,
        is_public=None,
        name="New Project",
        preferences={},
        project_type="",
    )
    calls = []

    monkeypatch.setattr(projects_controller, "get_person_by_login_claims", lambda: (api_user, "cookie"))
    monkeypatch.setattr(projects_controller, "FabricProjects", SimpleNamespace(query=_OneOrNoneQuery(project)))
    monkeypatch.setattr(projects_controller, "project_is_editable_by_api_user", lambda **_kwargs: (True, None))
    monkeypatch.setattr(projects_controller, "replay_project_mutation_if_present", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(projects_controller, "project_locked_response", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(projects_controller, "projects_set_active", lambda **_kwargs: None)

    def run_mutation(*_args, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr(projects_controller, "run_project_mutation", run_mutation)

    with _app.test_request_context(
            json={"name": "New Project", "preferences": {}},
            headers={"Prefer": "respond-async"}):
        response = projects_controller.projects_uuid_patch.__wrapped__(uuid="project-1", body=body)

    assert response.status_code == 200
    assert calls and calls[0]["honor_respond_async"] is False
    assert calls[0]["api_user"] is api_user


def test_combined_personnel_replay_precedes_editability_for_retired_project(monkeypatch):
    from swagger_server.response_code import projects_controller

    api_user = _api_user("requester")
    project = SimpleNamespace(
        name="Retired Project",
        retired_date="2026-07-12T12:00:00+00:00",
        uuid="project-1",
    )
    body = SimpleNamespace(project_members=["member-1"], project_owners=["owner-1"])
    member_replay_response = SimpleNamespace(status_code=200, name="members")
    owner_replay_response = SimpleNamespace(status_code=200, name="owners")
    editability_calls = []
    replay_calls = []

    monkeypatch.setattr(projects_controller, "get_person_by_login_claims", lambda: (api_user, "cookie"))
    monkeypatch.setattr(projects_controller, "FabricProjects", SimpleNamespace(query=_OneOrNoneQuery(project)))
    monkeypatch.setattr(
        projects_controller,
        "project_is_editable_by_api_user",
        lambda **kwargs: editability_calls.append(kwargs) or (False, "retired"),
    )

    def replay(operation_type, project_uuid, api_user=None):
        replay_calls.append(operation_type)
        return {
            projects_controller.OP_MEMBERS: member_replay_response,
            projects_controller.OP_OWNERS: owner_replay_response,
        }[operation_type]

    monkeypatch.setattr(
        projects_controller,
        "replay_project_mutation_if_present",
        replay,
    )

    with _app.test_request_context(headers={"Idempotency-Key": "key-1"}):
        response = projects_controller.projects_uuid_personnel_patch.__wrapped__(
            uuid="project-1", body=body)

    assert response is owner_replay_response
    assert replay_calls == [projects_controller.OP_MEMBERS, projects_controller.OP_OWNERS]
    assert editability_calls == []


def test_project_lead_declares_423_response():
    from swagger_server.test._harness_util import load_swagger

    responses = load_swagger()["paths"]["/projects/{uuid}/project-lead"]["patch"]["responses"]

    assert "423" in responses
    assert responses["423"]["content"]["application/json"]["schema"]["$ref"] == \
        "#/components/schemas/status_423_locked"
