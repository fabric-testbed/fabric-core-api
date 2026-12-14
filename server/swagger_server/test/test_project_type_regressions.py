"""Focused regression tests for project-type behavior.

These tests use only the standard-library unittest runner so they remain runnable
on Python 3.12 while the generated legacy nose suite awaits migration.
"""

import os
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


# comanage_utils creates its client at import time.
os.environ.setdefault("COMANAGE_API_URL", "http://example.invalid")
os.environ.setdefault("COMANAGE_API_USER", "test-user")
os.environ.setdefault("COMANAGE_API_PASS", "test-pass")
os.environ.setdefault("COMANAGE_API_CO_ID", "1")
os.environ.setdefault("COMANAGE_API_CO_NAME", "test-co")
os.environ.setdefault("COMANAGE_API_SSH_KEY_AUTHENTICATOR_ID", "1")
os.environ.setdefault("CORE_API_DEFAULT_FACILITY", "FABRIC")
os.environ.setdefault("COU_ID_PROJECTS", "1")
os.environ.setdefault("COU_NAME_JUPYTERHUB", "JupyterHub")
os.environ.setdefault("PROJECTS_RENEWAL_PERIOD_IN_DAYS", "365")

from swagger_server.database.models.projects import EnumProjectTypes
from swagger_server.models.projects_patch import ProjectsPatch
from swagger_server.models.projects_post import ProjectsPost
from swagger_server.response_code import (
    people_utils,
    project_create_saga,
    projects_controller,
    projects_utils,
)


class TestProjectTypeRegressions(unittest.TestCase):
    def test_project_type_options_include_infrastructure(self):
        with patch.object(
            projects_controller,
            "cors_200",
            side_effect=lambda response_body: response_body,
        ):
            response = projects_controller.projects_project_types_get()

        self.assertIn("infrastructure", response.results)

    def test_saga_honors_requested_infrastructure_type(self):
        """A requested type must reach the created row.

        v2 replaced create_fabric_project_from_api with the step-12b create
        saga, so the contract this test guards now lives in the saga's row
        builder reading payload['project_type'].
        """
        captured = SimpleNamespace(project_type=None)

        with (
            patch.object(project_create_saga, "_get_project", return_value=None),
            patch.object(
                project_create_saga, "_get_person", return_value=SimpleNamespace(uuid="u")
            ),
            patch.object(project_create_saga, "FabricProjects", return_value=captured),
            patch.object(project_create_saga, "emit_project_email_event"),
            patch.object(project_create_saga, "db"),
        ):
            project_create_saga._step_local_project({
                "created_by_uuid": "creator-uuid",
                "project_lead": "lead-uuid",
                "project_uuid": "project-uuid",
                "name": "Infrastructure",
                "description": "Infrastructure project",
                "is_public": False,
                "project_type": "infrastructure",
            })

        self.assertIs(captured.project_type, EnumProjectTypes.infrastructure)

    def test_saga_defaults_to_research_when_payload_predates_project_type(self):
        """Operation rows persisted before project_type joined the payload
        replay through this same path and must not KeyError mid-saga."""
        captured = SimpleNamespace(project_type=None)

        with (
            patch.object(project_create_saga, "_get_project", return_value=None),
            patch.object(
                project_create_saga, "_get_person", return_value=SimpleNamespace(uuid="u")
            ),
            patch.object(project_create_saga, "FabricProjects", return_value=captured),
            patch.object(project_create_saga, "emit_project_email_event"),
            patch.object(project_create_saga, "db"),
        ):
            project_create_saga._step_local_project({
                "created_by_uuid": "creator-uuid",
                "project_lead": "lead-uuid",
                "project_uuid": "project-uuid",
                "name": "Legacy",
                "description": "no project_type key",
                "is_public": False,
            })

        self.assertIs(captured.project_type, EnumProjectTypes.research)

    def test_project_admin_cannot_create_infrastructure_project(self):
        body = ProjectsPost(project_type="infrastructure")
        api_user = MagicMock(active=True, display_name="Project Admin")
        api_user.is_project_admin.return_value = True
        api_user.is_facility_operator.return_value = False
        denied = object()

        with (
            patch.object(
                projects_controller,
                "get_person_by_login_claims",
                return_value=(api_user, None),
            ),
            # v2 routes creation through the operations control plane; the
            # replay short-circuit sits ahead of this guard.
            patch.object(
                projects_controller,
                "replay_project_create_operation_if_present",
                return_value=None,
            ),
            patch.object(
                projects_controller, "cors_400", return_value=denied
            ) as cors_400,
        ):
            response = projects_controller.projects_post.__wrapped__(body=body)

        self.assertIs(response, denied)
        cors_400.assert_called_once()

    def test_facility_operator_can_create_infrastructure_project(self):
        """The operator's create succeeds AND the type reaches the saga.

        v2 routes creation through the operations control plane, so the
        assertion moved from create_fabric_project_from_api's arguments to
        the payload handed to run_project_create_operation. Without the
        payload assertion the guard could pass while the type is dropped.
        """
        body = ProjectsPost(project_lead="lead-uuid", project_type="infrastructure")
        api_user = MagicMock(active=True, uuid="operator-uuid")
        api_user.is_project_admin.return_value = False
        api_user.is_facility_operator.return_value = True
        project_lead = object()
        expected = object()

        with (
            patch.object(
                projects_controller,
                "get_person_by_login_claims",
                return_value=(api_user, None),
            ),
            patch.object(projects_controller, "FabricPeople") as fabric_people,
            patch.object(
                projects_controller,
                "replay_project_create_operation_if_present",
                return_value=None,
            ),
            patch.object(
                projects_controller,
                "run_project_create_operation",
                return_value=(projects_controller.RENDER_PROJECT, "project-uuid"),
            ) as run_op,
            patch.object(
                projects_controller, "projects_uuid_get", return_value=expected
            ),
        ):
            fabric_people.query.filter_by.return_value.first.return_value = project_lead
            response = projects_controller.projects_post.__wrapped__(body=body)

        self.assertIs(response, expected)
        run_op.assert_called_once()
        self.assertEqual(
            run_op.call_args.kwargs["payload"]["project_type"], "infrastructure"
        )

    def test_project_admin_cannot_patch_project_to_infrastructure(self):
        body = ProjectsPatch(
            description="", name="", preferences={}, project_type="infrastructure"
        )
        api_user = MagicMock(uuid="admin-uuid")
        api_user.is_facility_operator.return_value = False
        fab_project = SimpleNamespace(
            description="description",
            name="name",
            project_type=EnumProjectTypes.research,
            uuid="project-uuid",
        )
        denied = object()

        with (
            patch.object(
                projects_controller,
                "get_person_by_login_claims",
                return_value=(api_user, None),
            ),
            patch.object(projects_controller, "FabricProjects") as fabric_projects,
            patch.object(
                projects_controller,
                "project_is_editable_by_api_user",
                return_value=(True, None),
            ),
            # v2 step-13a: projects_uuid_patch refuses local edits while an
            # operation holds the project. Not what these tests are about.
            patch.object(
                projects_controller, "project_locked_response", return_value=None
            ),
            patch.object(projects_controller, "cors_400", return_value=denied),
        ):
            fabric_projects.query.filter_by.return_value.one_or_none.return_value = (
                fab_project
            )
            response = projects_controller.projects_uuid_patch.__wrapped__(
                uuid="project-uuid", body=body
            )

        self.assertIs(response, denied)
        self.assertIs(fab_project.project_type, EnumProjectTypes.research)

    def test_facility_operator_can_patch_project_to_infrastructure(self):
        body = ProjectsPatch(
            description="", name="", preferences={}, project_type="infrastructure"
        )
        api_user = MagicMock(uuid="operator-uuid")
        api_user.is_facility_operator.return_value = True
        fab_project = SimpleNamespace(
            description="description",
            name="name",
            project_type=EnumProjectTypes.research,
            uuid="project-uuid",
        )
        expected = object()

        with (
            patch.object(
                projects_controller,
                "get_person_by_login_claims",
                return_value=(api_user, None),
            ),
            patch.object(projects_controller, "FabricProjects") as fabric_projects,
            patch.object(
                projects_controller,
                "project_is_editable_by_api_user",
                return_value=(True, None),
            ),
            # v2 step-13a: projects_uuid_patch refuses local edits while an
            # operation holds the project. Not what these tests are about.
            patch.object(
                projects_controller, "project_locked_response", return_value=None
            ),
            patch.object(projects_controller, "projects_set_active"),
            patch.object(projects_controller, "cors_200", return_value=expected),
            patch.object(projects_controller, "db"),
        ):
            fabric_projects.query.filter_by.return_value.one_or_none.return_value = (
                fab_project
            )
            response = projects_controller.projects_uuid_patch.__wrapped__(
                uuid="project-uuid", body=body
            )

        self.assertIs(response, expected)
        self.assertIs(fab_project.project_type, EnumProjectTypes.infrastructure)

    def test_patch_without_project_type_leaves_type_unchanged(self):
        # PATCH bodies must not default project_type: an omitted field used to
        # deserialize as 'research' and silently reset the project's type.
        body = ProjectsPatch(description="", name="", preferences={})
        api_user = MagicMock(uuid="owner-uuid")
        api_user.is_facility_operator.return_value = False
        fab_project = SimpleNamespace(
            description="description",
            name="name",
            project_type=EnumProjectTypes.infrastructure,
            uuid="project-uuid",
        )
        expected = object()

        with (
            patch.object(
                projects_controller,
                "get_person_by_login_claims",
                return_value=(api_user, None),
            ),
            patch.object(projects_controller, "FabricProjects") as fabric_projects,
            patch.object(
                projects_controller,
                "project_is_editable_by_api_user",
                return_value=(True, None),
            ),
            # v2 step-13a: projects_uuid_patch refuses local edits while an
            # operation holds the project. Not what these tests are about.
            patch.object(
                projects_controller, "project_locked_response", return_value=None
            ),
            patch.object(projects_controller, "projects_set_active"),
            patch.object(projects_controller, "cors_200", return_value=expected),
            patch.object(projects_controller, "db"),
        ):
            fabric_projects.query.filter_by.return_value.one_or_none.return_value = (
                fab_project
            )
            response = projects_controller.projects_uuid_patch.__wrapped__(
                uuid="project-uuid", body=body
            )

        self.assertIsNone(body.project_type)
        self.assertIs(response, expected)
        self.assertIs(fab_project.project_type, EnumProjectTypes.infrastructure)

    def test_infrastructure_project_grants_jupyterhub_access(self):
        fab_person = SimpleNamespace(
            id=1,
            roles=[SimpleNamespace(name="project-uuid-pm")],
            uuid="person-uuid",
        )
        fab_project = SimpleNamespace(
            is_active=lambda: True,
            project_type=EnumProjectTypes.infrastructure,
        )

        with (
            patch.object(people_utils, "is_valid_uuid", return_value=True),
            patch.object(people_utils, "FabricGroups") as fabric_groups,
            patch.object(people_utils, "FabricProjects") as fabric_projects,
            patch.object(people_utils, "create_comanage_role") as create_role,
        ):
            jupyterhub_group = object()
            fabric_groups.query.filter_by.return_value.one_or_none.return_value = (
                jupyterhub_group
            )
            fabric_projects.query.filter_by.return_value.one_or_none.return_value = (
                fab_project
            )

            people_utils.set_jupyterhub_role(fab_person)

        create_role.assert_called_once_with(
            fab_person=fab_person, fab_group=jupyterhub_group
        )


if __name__ == "__main__":
    unittest.main()
