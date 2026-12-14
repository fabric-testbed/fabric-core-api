"""Spec-truth pins for the RFC3339 / nullable cleanup (post step 11).

The 11b review established two contract rules the older admin surfaces and
the quotas family violated until this cleanup:

* ``format: date-time`` fields must serialize via ``datetime.isoformat()``
  (RFC3339) - ``str(datetime)`` emits a space separator RFC3339 forbids;
* fields the database can hand back as NULL must carry ``nullable: true``,
  because cors_200's indent mode retains nulls in response bodies.

These tests pin the spec sets, exercise every mapper against fake rows, and
AST-pin that no ``str(<datetime field>)`` call creeps back into the mappers.
"""

import ast
import os

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from swagger_server.database.models.quotas import EnumResourceTypes, EnumResourceUnits
from swagger_server.response_code import admin_email_controller as admin_email
from swagger_server.response_code import admin_tasks_controller as admin_tasks
from swagger_server.response_code import quotas_core
from swagger_server.test import _harness_util as _h

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_RESPONSE_CODE_DIR = os.path.join(os.path.dirname(_THIS_DIR), "response_code")

_SPEC = _h.load_swagger()

_NOW = datetime(2026, 7, 12, 12, 0, 0, tzinfo=timezone.utc)
_LATER = datetime(2026, 7, 12, 12, 5, 0, tzinfo=timezone.utc)

# schema -> fields the DB can hand back as NULL (model-derived, 11b rule)
EXPECTED_NULLABLE = {
    "admin_tasks_one": {
        "description",
        "last_run_at",
        "max_runtime",
        "modified",
        "next_run_at",
    },
    "admin_task_runs_one": {
        "error_json",
        "finished_at",
        "result_json",
        "task",
        "worker_id",
    },
    "admin_email_templates_one": {"modified"},
    "admin_email_outbox_one": {
        "dedupe_key",
        "error_json",
        "provider_msg_id",
        "recipient_email",
        "recipient_people_uuid",
        "rendered_body",
        "rendered_subject",
        "sent_at",
    },
    "quotas_one": set(),  # every FabricQuotas column is NOT NULL
}

# schema -> format: date-time fields (the mapper tests below cover each)
EXPECTED_DATE_TIME = {
    "admin_tasks_one": {"created", "last_run_at", "modified", "next_run_at"},
    "admin_task_runs_one": {"finished_at", "started_at"},
    "admin_email_templates_one": {"created", "modified"},
    "admin_email_outbox_one": {"created_at", "next_attempt_at", "sent_at"},
    "quotas_one": {"created_at", "updated_at"},
}


def _schema_properties(name):
    return _SPEC["components"]["schemas"][name]["properties"]


# ---------------------------------------------------------------------------
# Spec pins
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("schema", sorted(EXPECTED_NULLABLE))
def test_spec_nullable_fields_match_models(schema):
    properties = _schema_properties(schema)
    marked = {
        field
        for field, prop in properties.items()
        if isinstance(prop, dict) and prop.get("nullable") is True
    }
    assert marked == EXPECTED_NULLABLE[schema]


@pytest.mark.parametrize("schema", sorted(EXPECTED_DATE_TIME))
def test_spec_date_time_fields_are_pinned(schema):
    properties = _schema_properties(schema)
    declared = {
        field
        for field, prop in properties.items()
        if isinstance(prop, dict) and prop.get("format") == "date-time"
    }
    assert declared == EXPECTED_DATE_TIME[schema]


def test_quotas_post_200_declares_the_details_shape():
    """The handler has returned quotas.details since 1.x; the spec said the
    paginated list shape."""
    responses = _SPEC["paths"]["/quotas"]["post"]["responses"]
    ref = responses["200"]["content"]["application/json"]["schema"]["$ref"]
    assert ref == "#/components/schemas/quotas_details"


def test_quotas_put_declares_its_404():
    """PUT 404s on a missing quota (and a missing target project)."""
    responses = _SPEC["paths"]["/quotas/{uuid}"]["put"]["responses"]
    assert "404" in responses


# ---------------------------------------------------------------------------
# Mapper behavior (fake rows; real mapped models never instantiated DB-free)
# ---------------------------------------------------------------------------


def test_admin_tasks_mapper_emits_rfc3339():
    task = admin_tasks._admin_tasks_one(
        SimpleNamespace(
            created=_NOW,
            description=None,
            enabled=True,
            last_run_at=_LATER,
            max_runtime=None,
            modified=None,
            name="task",
            next_run_at=None,
            schedule_expr="3600",
            schedule_kind=SimpleNamespace(name="interval"),
            singleton_key="task",
            uuid="task-uuid",
        )
    )
    assert task.created == _NOW.isoformat()
    assert task.last_run_at == _LATER.isoformat()
    assert task.modified is None
    assert task.next_run_at is None


def test_admin_task_runs_mapper_emits_rfc3339():
    run = admin_tasks._admin_task_runs_one(
        SimpleNamespace(
            error_json=None,
            finished_at=_LATER,
            result_json={"ok": True},
            started_at=_NOW,
            status=SimpleNamespace(name="succeeded"),
            task_definition=SimpleNamespace(singleton_key="task"),
            uuid="run-uuid",
            worker_id=None,
        )
    )
    assert run.started_at == _NOW.isoformat()
    assert run.finished_at == _LATER.isoformat()
    assert run.worker_id is None


def test_admin_email_templates_mapper_emits_rfc3339():
    template = admin_email._admin_email_templates_one(
        SimpleNamespace(
            body_text="body",
            created=_NOW,
            enabled=True,
            key="project_create",
            modified=None,
            subject="subject",
            uuid="tmpl-uuid",
            version=1,
        )
    )
    assert template.created == _NOW.isoformat()
    assert template.modified is None


def test_admin_email_outbox_mapper_emits_rfc3339():
    row = admin_email._admin_email_outbox_one(
        SimpleNamespace(
            attempts=0,
            created_at=_NOW,
            dedupe_key=None,
            domain_event=SimpleNamespace(event_type="project_create", uuid="ev-uuid"),
            error_json=None,
            next_attempt_at=_LATER,
            provider_msg_id=None,
            recipient_email="user@example.com",
            recipient_people_uuid=None,
            rendered_body="body",
            rendered_subject="subject",
            sent_at=None,
            status=SimpleNamespace(name="pending"),
            uuid="row-uuid",
        )
    )
    assert row.created_at == _NOW.isoformat()
    assert row.next_attempt_at == _LATER.isoformat()
    assert row.sent_at is None


def test_quota_details_dict_emits_rfc3339():
    body = quotas_core.quota_details_dict(
        SimpleNamespace(
            created_at=_NOW,
            project_uuid="proj-uuid",
            quota_limit=100.0,
            quota_used=0.0,
            resource_type=EnumResourceTypes.core,
            resource_unit=EnumResourceUnits.hours,
            updated_at=_LATER,
            uuid="quota-uuid",
        )
    )
    (quota,) = body["results"]
    assert quota["created_at"] == _NOW.isoformat()
    assert quota["updated_at"] == _LATER.isoformat()


# ---------------------------------------------------------------------------
# AST regression pin: str(<datetime field>) must not creep back
# ---------------------------------------------------------------------------

_DATETIME_ATTRS = {
    "created",
    "modified",
    "created_at",
    "updated_at",
    "last_run_at",
    "next_run_at",
    "finished_at",
    "started_at",
    "next_attempt_at",
    "sent_at",
    "lock_expires_at",
    "dispatched_at",
}

_MAPPER_FILES = (
    "admin_email_controller.py",
    "admin_operations_controller.py",
    "admin_tasks_controller.py",
    "quotas_controller.py",
    "quotas_core.py",
)


@pytest.mark.parametrize("filename", _MAPPER_FILES)
def test_no_str_datetime_serialization(filename):
    with open(os.path.join(_RESPONSE_CODE_DIR, filename)) as fh:
        tree = ast.parse(fh.read())
    offenders = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "str"
        and node.args
        and isinstance(node.args[0], ast.Attribute)
        and node.args[0].attr in _DATETIME_ATTRS
    ]
    assert offenders == [], "str(datetime) at lines {0} in {1}".format(
        offenders, filename
    )
