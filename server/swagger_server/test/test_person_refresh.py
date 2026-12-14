"""DB-free tests for step 13c: the person_refresh job module, the
check-cookie/whoami conversions (local inspect + stale-enqueue + the whoami
bootstrap branch), and the AST pins proving the shared login helper and the
two converted GETs no longer run COmanage refreshes inline."""

import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask

from swagger_server import worker
from swagger_server.response_code import person_refresh

_app = Flask(__name__)

_RESPONSE_CODE = Path(__file__).resolve().parents[1] / "response_code"
_PERSON_REFRESH = Path(person_refresh.__file__)
_PEOPLE_UTILS = _RESPONSE_CODE / "people_utils.py"
_PEOPLE_CONTROLLER = _RESPONSE_CODE / "people_controller.py"
_WHOAMI_CONTROLLER = _RESPONSE_CODE / "whoami_controller.py"
_CHECK_COOKIE_CONTROLLER = _RESPONSE_CODE / "check_cookie_controller.py"

_UTC = timezone.utc


def _module_ast(path: Path) -> ast.Module:
    return ast.parse(path.read_text())


def _function_node(path: Path, name: str) -> ast.FunctionDef:
    for node in _module_ast(path).body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError("{0} not found in {1}".format(name, path.name))


def _names(node) -> set:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


# ---------------------------------------------------------------------------
# registration + module pins
# ---------------------------------------------------------------------------


def test_person_refresh_registered_with_worker():
    assert person_refresh.PERSON_REFRESH_JOB_TYPE == "person_refresh"
    assert (
        worker.JOB_HANDLERS["person_refresh"]
        is person_refresh.person_refresh_job_handler
    )


def test_person_refresh_module_is_import_lean():
    """MODULE-LEVEL imports only: the heavy chain (people_utils/comanage_utils
    constructs the COmanage client at import) is reached exclusively through
    the sanctioned CALL-TIME import inside the job handler, so worker boot
    never touches it."""
    forbidden = ("people_utils", "decorators", "vouch_utils", "comanage")
    for node in _module_ast(_PERSON_REFRESH).body:  # top level only, on purpose
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        else:
            continue
        for name in names:
            assert not any(marker in name for marker in forbidden), name


def test_handler_defers_heavy_imports_to_call_time():
    node = _function_node(_PERSON_REFRESH, "person_refresh_job_handler")
    lazy = [
        n.module for n in ast.walk(node) if isinstance(n, ast.ImportFrom) and n.module
    ]
    assert any("people_utils" in m for m in lazy)
    assert any("comanage_utils" in m for m in lazy)


# ---------------------------------------------------------------------------
# person_is_stale
# ---------------------------------------------------------------------------


def test_person_is_stale(monkeypatch):
    monkeypatch.setenv("CORE_API_USER_UPDATE_FREQUENCY_IN_SECONDS", "60")
    now = datetime.now(_UTC)
    fresh = SimpleNamespace(updated=now)
    old = SimpleNamespace(updated=now - timedelta(seconds=120))
    unset = SimpleNamespace(updated=None)
    assert person_refresh.person_is_stale(fresh) is False
    assert person_refresh.person_is_stale(old) is True
    # None updated is stale (one enqueue), NOT the legacy refresh-every-call
    assert person_refresh.person_is_stale(unset) is True


# ---------------------------------------------------------------------------
# enqueue_person_refresh
# ---------------------------------------------------------------------------


def test_enqueue_person_refresh_is_singleton_per_person(monkeypatch):
    calls = []

    def _fake_enqueue(job_type, payload_json=None, resource_key=None, **_kwargs):
        calls.append((job_type, payload_json, resource_key))
        return SimpleNamespace(uuid="job-1"), True

    monkeypatch.setattr(person_refresh, "enqueue_job", _fake_enqueue)
    # the dead-letter breaker is consulted first; closed here (see
    # test_person_refresh_treadmill for the open case)
    monkeypatch.setattr(
        person_refresh, "recent_dead_letter", lambda *_a, **_kw: None
    )
    job, created = person_refresh.enqueue_person_refresh("person-1", reason="whoami")
    assert created is True
    (job_type, payload, resource_key) = calls[0]
    assert job_type == "person_refresh"
    assert resource_key == "person-1"  # the singleton key: one active job per person
    assert payload["person_uuid"] == "person-1"
    assert payload["reason"] == "whoami"
    assert payload["lease_seconds"] == person_refresh.PERSON_REFRESH_LEASE_SECONDS


# ---------------------------------------------------------------------------
# the job handler (fakes; heavy chain patched at its module)
# ---------------------------------------------------------------------------


class _OneOrNoneQuery:
    def __init__(self, item):
        self.item = item

    def filter_by(self, **_kwargs):
        return self

    def one_or_none(self):
        return self.item


def _job(payload):
    return SimpleNamespace(uuid="job-1", payload_json=payload)


def test_handler_requires_person_uuid():
    with pytest.raises(ValueError):
        person_refresh.person_refresh_job_handler(None, _job({}))


def test_handler_skips_vanished_person(monkeypatch):
    monkeypatch.setattr(
        person_refresh, "FabricPeople", SimpleNamespace(query=_OneOrNoneQuery(None))
    )
    # benign skip: must NOT raise (a raise would retry a pointless job)
    person_refresh.person_refresh_job_handler(None, _job({"person_uuid": "gone"}))


def test_handler_raises_when_refresh_does_not_complete(monkeypatch):
    from swagger_server.response_code import people_utils

    stamp = datetime.now(_UTC)
    person = SimpleNamespace(
        id=1, uuid="person-1", co_person_id=42, updated=stamp, org_affiliation=1
    )
    monkeypatch.setattr(
        person_refresh, "FabricPeople", SimpleNamespace(query=_OneOrNoneQuery(person))
    )
    # update_fabric_person swallows failures; an unmoved stamp is the signal
    monkeypatch.setattr(people_utils, "update_fabric_person", lambda fab_person, **_kwargs: None)
    with pytest.raises(RuntimeError):
        person_refresh.person_refresh_job_handler(
            None, _job({"person_uuid": "person-1"})
        )


def test_handler_raises_when_refresh_reports_partial_failure(monkeypatch):
    from swagger_server.response_code import people_utils

    stamp = datetime.now(_UTC) - timedelta(hours=1)
    person = SimpleNamespace(
        id=1, uuid="person-1", co_person_id=42, updated=stamp, org_affiliation=1
    )
    monkeypatch.setattr(
        person_refresh, "FabricPeople", SimpleNamespace(query=_OneOrNoneQuery(person))
    )

    def _partial_refresh(fab_person, **_kwargs):
        fab_person.updated = datetime.now(_UTC)
        return False

    monkeypatch.setattr(people_utils, "update_fabric_person", _partial_refresh)
    with pytest.raises(RuntimeError):
        person_refresh.person_refresh_job_handler(
            None, _job({"person_uuid": "person-1"})
        )


def test_update_fabric_person_strict_raises_before_stamping_partial_refresh(monkeypatch):
    from swagger_server.response_code import people_utils

    stamp = datetime.now(_UTC) - timedelta(hours=1)
    person = SimpleNamespace(
        id=1,
        uuid="person-1",
        co_person_id=42,
        updated=stamp,
        roles=[],
    )
    monkeypatch.setattr(people_utils, "update_email_addresses", lambda **_kwargs: False)
    monkeypatch.setattr(people_utils, "update_people_roles", lambda **_kwargs: True)
    monkeypatch.setattr(
        people_utils, "update_user_subject_identities", lambda **_kwargs: True
    )
    monkeypatch.setattr(
        people_utils, "update_user_org_affiliations", lambda **_kwargs: True
    )
    monkeypatch.setattr(people_utils.db.session, "rollback", lambda: None)

    with pytest.raises(RuntimeError, match="update_email_addresses"):
        people_utils.update_fabric_person(fab_person=person, fail_on_partial=True)
    assert person.updated == stamp


def test_handler_backfills_org_affiliation_after_refresh(monkeypatch):
    from swagger_server.response_code import comanage_utils, people_utils

    person = SimpleNamespace(
        id=1,
        uuid="person-1",
        co_person_id=42,
        updated=datetime.now(_UTC) - timedelta(hours=1),
        org_affiliation=None,
    )
    monkeypatch.setattr(
        person_refresh, "FabricPeople", SimpleNamespace(query=_OneOrNoneQuery(person))
    )

    def _refresh(fab_person, **_kwargs):
        fab_person.updated = datetime.now(_UTC)
        return True

    backfills = []
    monkeypatch.setattr(people_utils, "update_fabric_person", _refresh)
    monkeypatch.setattr(
        comanage_utils,
        "update_org_affiliation",
        lambda fab_person_id, co_person_id: backfills.append(
            (fab_person_id, co_person_id)
        ),
    )
    person_refresh.person_refresh_job_handler(None, _job({"person_uuid": "person-1"}))
    assert backfills == [(1, 42)]


# ---------------------------------------------------------------------------
# whoami: bootstrap branch + stale-enqueue
# ---------------------------------------------------------------------------


def _whoami_user(co_person_id=42, updated=None):
    return SimpleNamespace(
        active=True,
        co_person_id=co_person_id,
        display_name="User One",
        preferred_email="one@example.com",
        updated=updated or datetime.now(_UTC),
        uuid="person-1",
    )


def _drive_whoami(monkeypatch, api_user, bootstrap=None, stale=False):
    from swagger_server.response_code import whoami_controller

    enqueues = []
    monkeypatch.setattr(
        whoami_controller, "get_person_by_login_claims", lambda: (api_user, "cookie")
    )
    monkeypatch.setattr(
        whoami_controller,
        "bootstrap_person_from_login_claims",
        lambda: (
            bootstrap if bootstrap is not None else SimpleNamespace(co_person_id=None)
        ),
    )
    monkeypatch.setattr(whoami_controller, "person_is_stale", lambda person: stale)
    monkeypatch.setattr(
        whoami_controller,
        "enqueue_person_refresh",
        lambda uuid, reason=None: enqueues.append((uuid, reason)),
    )
    monkeypatch.setattr(whoami_controller, "get_vouch_session_expiry", lambda: 0)
    with _app.test_request_context():
        response = whoami_controller.whoami_get.__wrapped__()
    return response, enqueues


def test_whoami_stale_user_enqueues_and_returns_local_state(monkeypatch):
    response, enqueues = _drive_whoami(monkeypatch, _whoami_user(), stale=True)
    assert response.status_code == 200
    assert enqueues == [("person-1", "whoami")]


def test_whoami_fresh_user_does_not_enqueue(monkeypatch):
    response, enqueues = _drive_whoami(monkeypatch, _whoami_user(), stale=False)
    assert response.status_code == 200
    assert enqueues == []


def test_whoami_bootstraps_first_login(monkeypatch):
    """The addendum High: with create-on-miss stripped from the helper, whoami
    itself must bootstrap - an enrolled first-login user gets 200, not a
    permanent 401."""
    empty = SimpleNamespace(co_person_id=None)
    enrolled = _whoami_user()
    response, enqueues = _drive_whoami(
        monkeypatch, empty, bootstrap=enrolled, stale=False
    )
    assert response.status_code == 200


def test_whoami_401_when_bootstrap_finds_no_coperson(monkeypatch):
    empty = SimpleNamespace(co_person_id=None)
    response, _enqueues = _drive_whoami(
        monkeypatch, empty, bootstrap=SimpleNamespace(co_person_id=None), stale=False
    )
    assert response.status_code == 401
    assert "Enrollment required" in response.headers["X-Error"]


# ---------------------------------------------------------------------------
# check-cookie: local inspect + stale-enqueue; bootstrap on miss
# ---------------------------------------------------------------------------


def _drive_check_cookie(
    monkeypatch, sub_identifier, person=None, stale=False, bootstrap=None
):
    from swagger_server.response_code import check_cookie_controller as ccc

    enqueues = []
    monkeypatch.setattr(
        ccc,
        "vouch_get_custom_claims",
        lambda: {"email": "one@example.com", "sub": "http://cilogon.org/sub/1"},
    )
    monkeypatch.setattr(
        ccc,
        "UserSubjectIdentifiers",
        SimpleNamespace(
            sub=None,  # the filter expression touches the class attribute
            query=SimpleNamespace(
                filter=lambda *_a: SimpleNamespace(one_or_none=lambda: sub_identifier)
            ),
        ),
    )
    monkeypatch.setattr(
        ccc, "FabricPeople", SimpleNamespace(query=_OneOrNoneQuery(person))
    )
    monkeypatch.setattr(ccc, "person_is_stale", lambda p: stale)
    monkeypatch.setattr(
        ccc,
        "enqueue_person_refresh",
        lambda uuid, reason=None: enqueues.append((uuid, reason)),
    )
    monkeypatch.setattr(
        ccc,
        "bootstrap_person_from_login_claims",
        lambda: bootstrap if bootstrap is not None else SimpleNamespace(id=None),
    )
    with _app.test_request_context():
        response = ccc.check_cookie_get()
    return response, enqueues


def _local_person():
    return SimpleNamespace(
        id=7,
        uuid="person-7",
        roles=[],
        user_org_affiliations=[],
        user_sub_identities=[],
    )


def test_check_cookie_stale_user_enqueues_only(monkeypatch):
    response, enqueues = _drive_check_cookie(
        monkeypatch, SimpleNamespace(people_id=7), person=_local_person(), stale=True
    )
    assert response.status_code == 200
    assert enqueues == [("person-7", "check_cookie")]


def test_check_cookie_fresh_user_no_enqueue(monkeypatch):
    response, enqueues = _drive_check_cookie(
        monkeypatch, SimpleNamespace(people_id=7), person=_local_person(), stale=False
    )
    assert response.status_code == 200
    assert enqueues == []


def test_check_cookie_unenrolled_user_gets_empty_fabric_attributes(monkeypatch):
    response, enqueues = _drive_check_cookie(monkeypatch, None, bootstrap=None)
    assert response.status_code == 200
    assert enqueues == []


# ---------------------------------------------------------------------------
# structural pins: the sync refresh and create-on-miss are gone
# ---------------------------------------------------------------------------


def test_whoami_no_longer_refreshes_inline():
    node = _function_node(_WHOAMI_CONTROLLER, "whoami_get")
    assert "update_fabric_person" not in _names(node)
    assert "enqueue_person_refresh" in _names(node)
    assert "bootstrap_person_from_login_claims" in _names(node)


def test_check_cookie_no_longer_refreshes_inline():
    node = _function_node(_CHECK_COOKIE_CONTROLLER, "get_fabric_attributes")
    names = _names(node)
    assert "update_fabric_person" not in names
    assert "create_fabric_person_from_login" not in names
    assert "enqueue_person_refresh" in names
    assert "bootstrap_person_from_login_claims" in names


def test_login_helper_is_local_only():
    node = _function_node(_PEOPLE_UTILS, "get_person_by_login_claims")
    names = _names(node)
    attrs = {n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)}
    assert "create_fabric_person_from_login" not in names
    assert "update_fabric_person" not in names
    assert "copeople_view_per_identifier" not in attrs  # no COmanage on this path


def test_people_uuid_get_no_longer_backfills_org_affiliation():
    node = _function_node(_PEOPLE_CONTROLLER, "people_uuid_get")
    assert "update_org_affiliation" not in _names(node)
    assert (
        "update_org_affiliation"
        not in _PEOPLE_CONTROLLER.read_text().split("def people_uuid_get")[0]
    )  # the import is gone too
