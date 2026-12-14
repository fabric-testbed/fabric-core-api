"""17e-1: the five storage corrections, pinned DB-free (step 17 domain 4).

Each test here was RED against the 17e-0 handler (storage_controller.py /
storage_utils.py at c4a6579) and is green after the 17e-1 edit. One group per
correction, in the order ``docs/step17-17e-plan.md`` §3 row 17e-1 lists them:

  1. D2 (§1.3, write side): ``storage_post`` answers with the detail body it
     builds from the row it just created, through the same module-level
     ``_storage_one_from_row`` that ``storage_uuid_get`` uses -- it no longer
     tail-calls the DECORATED read, which re-ran the decorator and 403'd the
     storage_operator token after the row was committed.
  2. §2.e: an omitted ``site_list`` on POST is an empty one; it used to raise
     ``TypeError`` in ``array_difference(None, ...)`` after the first commit
     and leave an orphan row (inactive, site-less, not held by the project).
  3. §2.f: DELETE of a row the project does not hold used to die on
     ``consoleLogger(exc)`` (a Logger is not callable) -- 500, row kept, no
     audit line. The detach now tolerates a missing link and the except
     path logs through ``consoleLogger.error`` naming the uuid.
  4. §2.k: the env storage_operator token stores ``created_by_uuid`` /
     ``modified_by_uuid`` as NULL, not the string ``'None'``; a managed token
     keeps its uuid; humans are unchanged.
  5. The #212 ordering rule: ``storage_get`` orders by ``(volume_name, id)``
     in both query branches (the port pins the same).

Mocking style follows ``test_storage_token_privilege``: the UNDECORATED
handler is driven under a Flask test request context with the model classes
and the ``cors_*`` helpers patched on the controller module, so nothing here
needs a database. The AST-level pins for the same five changes (mutation-
tested by ``_mutate_storage_pins.py``) live in
``test_storage_policy_handler_signals``.
"""

import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask, g

from swagger_server.models.storage import Storage
from swagger_server.response_code import storage_controller, storage_utils
from swagger_server.response_code.vouch_utils import IdSourceEnum

_APP = Flask(__name__)

_FACOP_UUID = "d0000000-0000-4000-8000-000000000006"
_PROJECT_UUID = "e5000000-0000-4000-8000-0000000000b1"
_PERSON_UUID = "d5000000-0000-4000-8000-000000000001"
_STORAGE_UUID = "f5000000-0000-4000-8000-0000000000aa"
_TOKEN_UUID = "e5000000-0000-4000-8000-0000000000c7"
_STAMP = datetime(2026, 10, 20, 12, 0, 0, tzinfo=timezone.utc)
_EXPIRES = datetime(2027, 3, 1, 0, 0, 0, tzinfo=timezone.utc)


def _facility_operator():
    return SimpleNamespace(
        id=42,
        uuid=_FACOP_UUID,
        active=True,
        display_name="Real Operator",
        is_facility_operator=lambda: True,
    )


def _empty_person():
    """What a storage_operator token resolves to: a bare FabricPeople."""
    return SimpleNamespace(
        id=None,
        uuid=None,
        active=None,
        display_name=None,
        is_facility_operator=lambda: False,
    )


def _project(**overrides):
    base = dict(
        id=7,
        uuid=_PROJECT_UUID,
        name="Storage Project One",
        expires_on=_EXPIRES,
        project_storage=[],
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _row(**overrides):
    base = dict(
        id=99,
        uuid=_STORAGE_UUID,
        active=True,
        created=_STAMP,
        expires_on=_EXPIRES,
        project_id=7,
        requested_by_id=3,
        sites=[SimpleNamespace(site="RENC"), SimpleNamespace(site="UKY")],
        volume_name="probe-vol",
        volume_size_gb=10,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _post_body(**overrides):
    base = dict(
        expires_on="2026-06-01T00:00:00+0000",
        project_uuid=_PROJECT_UUID,
        requested_by_uuid=_PERSON_UUID,
        site_list=["RENC", "UKY"],
        volume_name="probe-vol",
        volume_size_gb=10,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


class _Lines(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


@pytest.fixture
def metrics_lines():
    handler = _Lines()
    logger = logging.getLogger("metricsLogger")
    logger.addHandler(handler)
    try:
        yield handler.lines
    finally:
        logger.removeHandler(handler)


@pytest.fixture
def console_lines():
    handler = _Lines()
    logger = logging.getLogger("consoleLogger")
    logger.addHandler(handler)
    try:
        yield handler.lines
    finally:
        logger.removeHandler(handler)


def _patched_controller(api_user, id_source, *, project, row, person_uuid=_PERSON_UUID):
    """Patch the controller's model classes and response helpers for one call.

    Returns (context manager, mocks) -- the ``cors_*`` mocks return distinct
    sentinels so the test can say WHICH response path was taken.
    """
    mocks = {
        "cors_200": MagicMock(return_value=object()),
        "cors_400": MagicMock(return_value=object()),
        "cors_403": MagicMock(return_value=object()),
        "cors_404": MagicMock(return_value=object()),
        "cors_409": MagicMock(return_value=object()),
        "cors_500": MagicMock(return_value=object()),
    }
    fabric_projects = MagicMock()
    fabric_projects.query.filter_by.return_value.one_or_none.return_value = project
    fabric_people = MagicMock()
    fabric_people.query.filter_by.return_value.one_or_none.return_value = (
        SimpleNamespace(id=3, uuid=person_uuid)
    )
    fabric_storage = MagicMock()
    fabric_storage.query.filter_by.return_value.one_or_none.return_value = row
    fabric_storage.query.filter.return_value.first.return_value = None  # no duplicate
    mocks.update(
        FabricProjects=fabric_projects,
        FabricPeople=fabric_people,
        FabricStorage=fabric_storage,
        FabricRoles=MagicMock(),
        db=MagicMock(),
        get_person_by_login_claims=MagicMock(return_value=(api_user, id_source)),
        normalize_date_to_utc=MagicMock(return_value=_EXPIRES),
    )
    stack = patch.multiple(storage_controller, **mocks)
    return stack, mocks


# ---------------------------------------------------------------------------
# 1. D2 write side: storage_post answers with its own detail body
# ---------------------------------------------------------------------------


def test_storage_operator_post_answers_200_with_the_body_of_the_row_it_created():
    """A storage_operator POST is a 200 carrying the created row, and the
    decorated sibling read is never entered (so the decorator runs once)."""
    project = _project()
    row = _row()
    stack, mocks = _patched_controller(
        _empty_person(), IdSourceEnum.STORAGE_OPERATOR.value, project=project, row=row
    )
    sibling = MagicMock(name="decorated storage_uuid_get", return_value=object())
    with (
        stack,
        patch.object(storage_controller, "storage_uuid_get", sibling),
        patch.object(
            storage_controller, "create_storage_allocation_from_api", return_value=row
        ) as create,
        _APP.test_request_context("/storage"),
    ):
        g.fabric_service_token_uuid = _TOKEN_UUID
        response = storage_controller.storage_post.__wrapped__(body=_post_body())

    assert response is mocks["cors_200"].return_value, (
        "storage_post must answer 200 itself; it returned the sibling's response"
    )
    sibling.assert_not_called()
    mocks["cors_403"].assert_not_called()
    create.assert_called_once()
    body = mocks["cors_200"].call_args.kwargs["response_body"]
    assert isinstance(body, Storage)
    assert body.type == "storage.details"
    assert body.status == 200
    assert body.size == 1
    one = body.results[0]
    assert one.uuid == _STORAGE_UUID
    assert one.project_uuid == _PROJECT_UUID
    assert one.project_name == project.name
    assert one.requested_by_uuid == _PERSON_UUID
    assert one.site_list == ["RENC", "UKY"]
    assert one.volume_name == "probe-vol"
    assert one.volume_size_gb == 10
    assert one.created_on == str(_STAMP)
    assert one.expires_on == str(_EXPIRES)


def test_post_and_uuid_get_build_the_same_body_from_the_same_row():
    """Human callers keep a byte-identical POST 200: both handlers go through
    one module-level ``_storage_one_from_row`` and produce equal bodies."""
    project = _project()
    row = _row()
    assert callable(getattr(storage_controller, "_storage_one_from_row", None)), (
        "the shared body builder _storage_one_from_row is missing"
    )
    stack, mocks = _patched_controller(
        _facility_operator(), IdSourceEnum.COOKIE.value, project=project, row=row
    )
    with (
        stack,
        patch.object(
            storage_controller, "create_storage_allocation_from_api", return_value=row
        ),
        _APP.test_request_context("/storage"),
    ):
        storage_controller.storage_post.__wrapped__(body=_post_body())
        post_body = mocks["cors_200"].call_args.kwargs["response_body"]
        mocks["cors_200"].reset_mock()
        # the read's membership test: a facility operator passes without
        # touching the project collections
        project.project_creators = []
        project.project_members = []
        project.project_owners = []
        storage_controller.storage_uuid_get.__wrapped__(uuid=_STORAGE_UUID)
        get_body = mocks["cors_200"].call_args.kwargs["response_body"]
        direct = storage_controller._storage_one_from_row(
            fab_storage=row, fab_project=project
        )
    assert post_body.to_dict() == get_body.to_dict()
    assert post_body.to_dict() == direct.to_dict()


# ---------------------------------------------------------------------------
# 2. §2.e: an omitted site_list is an empty one, no orphan
# ---------------------------------------------------------------------------


def _patched_utils(project, row):
    fabric_projects = MagicMock()
    fabric_projects.query.filter_by.return_value.one_or_none.return_value = project
    fabric_people = MagicMock()
    fabric_people.query.filter_by.return_value.one_or_none.return_value = (
        SimpleNamespace(id=3, uuid=_PERSON_UUID)
    )
    return patch.multiple(
        storage_utils,
        FabricProjects=fabric_projects,
        FabricPeople=fabric_people,
        FabricStorage=MagicMock(return_value=row),
        db=MagicMock(),
    )


def test_create_allocation_with_site_list_omitted_ends_held_with_no_sites(
    metrics_lines,
):
    """``site_list`` None (omitted on the wire) behaves exactly as ``[]``: the
    real ``update_storage_site_list`` runs over an empty diff, the row is
    appended to the project and both audit lines are written."""
    project = _project()
    row = SimpleNamespace(sites=[])
    with _patched_utils(project, row), _APP.test_request_context("/storage"):
        created = storage_utils.create_storage_allocation_from_api(
            body=_post_body(site_list=None),
            storage_creator=_facility_operator(),
            actor_uuid=_FACOP_UUID,
            actor_label="usr:" + _FACOP_UUID,
        )
    assert created is row
    assert row in project.project_storage, "the row must be held by its project"
    assert row.sites == []
    storage_lines = [line for line in metrics_lines if line.startswith("Storage event")]
    project_lines = [line for line in metrics_lines if line.startswith("Project event")]
    assert (
        len(storage_lines) == 1 and " create by usr:" + _FACOP_UUID in storage_lines[0]
    )
    assert len(project_lines) == 1 and "modify-add storage" in project_lines[0]


# ---------------------------------------------------------------------------
# 3. §2.f: DELETE tolerates a row the project does not hold
# ---------------------------------------------------------------------------


def _run_delete(project, row, console_lines, metrics_lines):
    stack, mocks = _patched_controller(
        _facility_operator(), IdSourceEnum.COOKIE.value, project=project, row=row
    )
    with (
        stack,
        patch.object(storage_controller, "update_storage_site_list") as flush,
        _APP.test_request_context("/storage/" + _STORAGE_UUID),
    ):
        response = storage_controller.storage_uuid_delete.__wrapped__(
            uuid=_STORAGE_UUID
        )
    return response, mocks, flush


def test_delete_of_a_row_not_held_by_its_project_succeeds_with_an_audit_line(
    console_lines, metrics_lines
):
    project = _project(project_storage=[])  # the e orphan: nothing to remove
    row = _row(sites=[])
    response, mocks, flush = _run_delete(project, row, console_lines, metrics_lines)

    assert response is mocks["cors_200"].return_value, (
        "DELETE must not 500 on a missing link"
    )
    mocks["cors_500"].assert_not_called()
    flush.assert_called_once_with(fab_storage=row, site_list=[])
    mocks["db"].session.delete.assert_called_once_with(row)
    assert (
        "Storage event stg:%s delete by usr:%s" % (_STORAGE_UUID, _FACOP_UUID)
        in metrics_lines
    )
    assert not any("'Logger' object is not callable" in line for line in console_lines)


def test_delete_detach_failure_is_logged_as_an_error_naming_the_uuid(
    console_lines, metrics_lines
):
    """The except path around the detach: it must log through
    ``consoleLogger.error`` (not call the Logger) and name the uuid, and the
    delete still completes."""
    holding = MagicMock()
    holding.__contains__ = MagicMock(return_value=True)
    holding.remove.side_effect = RuntimeError("detach exploded")
    project = _project(project_storage=holding)
    row = _row(sites=[])
    with patch.object(storage_controller.consoleLogger, "error") as error:
        response, mocks, _flush = _run_delete(
            project, row, console_lines, metrics_lines
        )

    assert response is mocks["cors_200"].return_value
    mocks["cors_500"].assert_not_called()
    mocks["db"].session.delete.assert_called_once_with(row)
    assert error.called, "the detach failure must go through consoleLogger.error"
    message = " ".join(str(a) for call in error.call_args_list for a in call.args)
    assert _STORAGE_UUID in message
    assert "detach exploded" in message
    assert (
        "Storage event stg:%s delete by usr:%s" % (_STORAGE_UUID, _FACOP_UUID)
        in metrics_lines
    )


# ---------------------------------------------------------------------------
# 4. §2.k: the env storage_operator token stores NULL attribution
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "actor_uuid, actor_label, expected",
    [
        pytest.param(None, "tok:env-storage-operator", None, id="env-token-null"),
        pytest.param(
            _TOKEN_UUID, "tok:" + _TOKEN_UUID, _TOKEN_UUID, id="managed-token-uuid"
        ),
        pytest.param(
            _FACOP_UUID, "usr:" + _FACOP_UUID, _FACOP_UUID, id="human-unchanged"
        ),
    ],
)
def test_create_allocation_stores_the_actor_uuid_untouched(
    actor_uuid, actor_label, expected, metrics_lines
):
    project = _project()
    row = SimpleNamespace(sites=[])
    creator = (
        _empty_person() if actor_label.startswith("tok:") else _facility_operator()
    )
    with _patched_utils(project, row), _APP.test_request_context("/storage"):
        storage_utils.create_storage_allocation_from_api(
            body=_post_body(site_list=[]),
            storage_creator=creator,
            actor_uuid=actor_uuid,
            actor_label=actor_label,
        )
    assert row.created_by_uuid == expected, "created_by_uuid must be %r, not %r" % (
        expected,
        row.created_by_uuid,
    )
    assert row.modified_by_uuid == expected
    assert row.created_by_uuid != "None", (
        "the env token was laundered into the string 'None'"
    )
    assert any(" create by " + actor_label in line for line in metrics_lines)


def test_create_allocation_without_attribution_defaults_to_the_creator(metrics_lines):
    """The pre-17e-1 default survives for a caller that passes no attribution."""
    project = _project()
    row = SimpleNamespace(sites=[])
    with _patched_utils(project, row), _APP.test_request_context("/storage"):
        storage_utils.create_storage_allocation_from_api(
            body=_post_body(site_list=[]), storage_creator=_facility_operator()
        )
    assert row.created_by_uuid == _FACOP_UUID
    assert row.modified_by_uuid == _FACOP_UUID
    assert any(" create by usr:" + _FACOP_UUID in line for line in metrics_lines)


# ---------------------------------------------------------------------------
# 5. ordering: storage_get orders by (volume_name, id) in both branches
# ---------------------------------------------------------------------------


def _empty_page():
    return SimpleNamespace(items=[], pages=0, total=0, has_next=False, has_prev=False)


@pytest.mark.parametrize(
    "project_uuid", [None, _PROJECT_UUID], ids=["active-branch", "project-branch"]
)
def test_storage_get_orders_by_volume_name_then_id(project_uuid):
    stack, mocks = _patched_controller(
        _facility_operator(), IdSourceEnum.COOKIE.value, project=_project(), row=None
    )
    with stack, _APP.test_request_context("/storage"):
        fabric_storage = mocks["FabricStorage"]
        order_by = fabric_storage.query.filter.return_value.order_by
        order_by.return_value.paginate.return_value = _empty_page()
        response = storage_controller.storage_get.__wrapped__(
            offset=0, limit=5, project_uuid=project_uuid
        )
        assert response is mocks["cors_200"].return_value
        order_by.assert_called_once_with(fabric_storage.volume_name, fabric_storage.id)
