"""W1b — the storage_operator token authorizes as itself, not as a person.

Before W1b the storage-provisioning credential (class ``ansible``) borrowed a
real human's identity: ``token_get_custom_claims`` called
``first_valid_facility_operator()``, so every volume created by a ticket-driven
Ansible run was audited to an arbitrary facility operator and the token
inherited that person's entire privilege set. The class never appeared in
``auth_policy.yaml`` at all, because impersonation is what let it skip ever
declaring a grant.

What is pinned here:

* claims are synthetic — ``sub`` is None, the source is
  ``token-storage-operator``, and no person lookup happens;
* the five granted operations authorize the class explicitly by ``id_source``,
  and no more than those five advertise the grant;
* ``people_get`` is narrowed to exact-match lookup (the role reads
  ``results[0]['uuid']`` and nothing else), so the token cannot enumerate the
  directory;
* a write is attributed to the *credential* — a managed token to its own uuid,
  the env bootstrap token to nothing, never to a borrowed human.

DB-free: ``ServiceToken.query`` is shadowed with a fake and the model layers are
patched, so these run in the default ``uv run pytest`` invocation.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml
from flask import Flask, g

from swagger_server.database.models.service_tokens import (
    EnumServiceTokenClass,
    ServiceToken,
)
from swagger_server.response_code import (
    people_controller,
    storage_controller,
    vouch_utils,
)
from swagger_server.response_code.static_tokens import token_sha256
from swagger_server.response_code.vouch_utils import IdSourceEnum

_TOKEN_ID = "abcdef0123456789"
_TOKEN = "fabt_{0}_{1}".format(_TOKEN_ID, "s" * 43)
_TOKEN_UUID = "99999999-8888-7777-6666-555555555555"
_SOURCE = IdSourceEnum.STORAGE_OPERATOR.value

_APP = Flask(__name__)

_GRANTED_OPERATIONS = {
    "people_get",
    "storage_get",
    "storage_post",
    "storage_uuid_delete",
    "storage_uuid_patch",
}


class _FakeQuery:
    def __init__(self, record):
        self._record = record
        self._filter = {}

    def filter_by(self, **kwargs):
        self._filter = kwargs
        return self

    def one_or_none(self):
        if self._record is not None and self._filter.get("token_id") == (
            self._record.token_id
        ):
            return self._record
        return None


@pytest.fixture
def managed_token():
    """An active managed storage_operator row behind a fake ServiceToken.query."""
    row = SimpleNamespace()
    row.id = 1
    row.allowed_operations = None
    row.expires_on = None
    row.last_used_at = None
    row.name = "storage provisioning"
    row.revoked_at = None
    row.token_class = EnumServiceTokenClass.storage_operator
    row.token_hash = token_sha256(_TOKEN)
    row.token_id = _TOKEN_ID
    row.uuid = _TOKEN_UUID
    ServiceToken.query = _FakeQuery(row)
    yield row
    del ServiceToken.query


def _no_person():
    """What get_person_by_login_claims returns for a token with no local person."""
    return SimpleNamespace(
        id=None,
        active=None,
        uuid=None,
        display_name=None,
        is_facility_operator=lambda: False,
        is_facility_viewer=lambda: False,
    )


def _empty_page():
    return SimpleNamespace(items=[], pages=0, total=0, has_next=False, has_prev=False)


# ---------------------------------------------------------------------------
# Claims: synthetic identity, no impersonation
# ---------------------------------------------------------------------------


def test_impersonation_helper_is_gone():
    """The structural pin: the borrowed-identity path no longer exists."""
    assert not hasattr(vouch_utils, "first_valid_facility_operator")


def test_managed_token_yields_synthetic_claims(managed_token, monkeypatch):
    monkeypatch.setattr(vouch_utils, "record_managed_token_use", lambda _record: None)
    with _APP.test_request_context("/storage"):
        claims = vouch_utils.token_get_custom_claims(_TOKEN)

    assert claims["source"] == _SOURCE
    assert claims["sub"] is None, "a sub would resolve the token to a real person"
    assert claims["email"] is None
    assert claims["name"] == "FABRIC Storage Operator"


def test_managed_token_records_its_own_uuid_for_attribution(managed_token, monkeypatch):
    monkeypatch.setattr(vouch_utils, "record_managed_token_use", lambda _record: None)
    with _APP.test_request_context("/storage"):
        vouch_utils.token_get_custom_claims(_TOKEN)
        assert vouch_utils.service_token_actor_uuid() == _TOKEN_UUID


def test_env_token_has_no_record_to_attribute_to(monkeypatch):
    monkeypatch.setenv("ANSIBLE_AUTHORIZATION_TOKEN", "env-secret")
    with _APP.test_request_context("/storage"):
        claims = vouch_utils.token_get_custom_claims("env-secret")
        assert claims["source"] == _SOURCE
        assert vouch_utils.service_token_actor_uuid() is None


def test_actor_uuid_is_none_without_a_service_token():
    with _APP.test_request_context("/storage"):
        assert vouch_utils.service_token_actor_uuid() is None


# ---------------------------------------------------------------------------
# Write attribution: the credential is the actor
# ---------------------------------------------------------------------------


def test_managed_token_write_is_attributed_to_the_token():
    with _APP.test_request_context("/storage"):
        g.fabric_service_token_uuid = _TOKEN_UUID
        actor_uuid, actor_label = storage_controller._actor_uuid_and_label(
            _no_person(), _SOURCE
        )
    assert actor_uuid == _TOKEN_UUID
    assert actor_label == "tok:{0}".format(_TOKEN_UUID)


def test_env_token_write_is_attributed_to_no_one():
    with _APP.test_request_context("/storage"):
        actor_uuid, actor_label = storage_controller._actor_uuid_and_label(
            _no_person(), _SOURCE
        )
    assert actor_uuid is None, "the env token must not be laundered into a uuid"
    assert actor_label == "tok:env-storage-operator"


def test_human_write_attribution_is_unchanged():
    person = SimpleNamespace(uuid="00000000-1111-2222-3333-444444444444")
    with _APP.test_request_context("/storage"):
        actor_uuid, actor_label = storage_controller._actor_uuid_and_label(
            person, IdSourceEnum.COOKIE.value
        )
    assert actor_uuid == str(person.uuid)
    assert actor_label == "usr:{0}".format(person.uuid)


# ---------------------------------------------------------------------------
# people_get: exact-match lookup only
# ---------------------------------------------------------------------------


def _call_people_get(**kwargs):
    sentinel_403 = object()
    sentinel_200 = object()
    with (
        patch.object(
            people_controller,
            "get_person_by_login_claims",
            return_value=(_no_person(), _SOURCE),
        ),
        patch.object(people_controller, "FabricPeople") as fabric_people,
        patch.object(
            people_controller, "cors_403", return_value=sentinel_403
        ) as cors_403,
        patch.object(people_controller, "cors_200", return_value=sentinel_200),
        patch.object(people_controller, "cors_500", return_value=object()) as cors_500,
    ):
        chain = fabric_people.query.filter.return_value.order_by.return_value
        chain.paginate.return_value = _empty_page()
        handler = people_controller.people_get.__wrapped__
        with _APP.test_request_context("/people"):
            response = handler(offset=0, limit=5, **kwargs)
    return response, sentinel_403, sentinel_200, cors_403, cors_500


def test_open_search_is_refused():
    response, sentinel_403, _ok, cors_403, _cors_500 = _call_people_get(
        search=None, exact_match=False
    )
    assert response is sentinel_403
    cors_403.assert_called_once()


def test_substring_search_is_refused():
    """A substring search over the directory is enumeration, not a lookup."""
    response, sentinel_403, _ok, cors_403, _cors_500 = _call_people_get(
        search="@", exact_match=False
    )
    assert response is sentinel_403
    cors_403.assert_called_once()


def test_exact_match_lookup_is_allowed():
    response, _denied, sentinel_200, cors_403, cors_500 = _call_people_get(
        search="operator@example.org", exact_match=True
    )
    cors_403.assert_not_called()
    cors_500.assert_not_called()
    assert response is sentinel_200


# ---------------------------------------------------------------------------
# storage_get: reads as itself, promoted to nobody
# ---------------------------------------------------------------------------


def test_storage_get_authorizes_without_borrowing_an_operator():
    sentinel_403 = object()
    with (
        patch.object(
            storage_controller,
            "get_person_by_login_claims",
            return_value=(_no_person(), _SOURCE),
        ),
        patch.object(storage_controller, "FabricRoles") as fabric_roles,
        patch.object(storage_controller, "FabricPeople") as fabric_people,
        patch.object(storage_controller, "FabricProjects"),
        patch.object(storage_controller, "FabricStorage") as fabric_storage,
        patch.object(
            storage_controller, "cors_403", return_value=sentinel_403
        ) as cors_403,
        patch.object(storage_controller, "cors_404", return_value=object()),
        patch.object(storage_controller, "cors_500", return_value=object()) as cors_500,
        patch.object(storage_controller, "cors_200", return_value=object()),
    ):
        chain = fabric_storage.query.filter.return_value.order_by.return_value
        chain.paginate.return_value = _empty_page()
        handler = storage_controller.storage_get.__wrapped__
        with _APP.test_request_context("/storage"):
            handler(offset=0, limit=5, project_uuid=None)

    cors_403.assert_not_called()
    cors_500.assert_not_called()
    fabric_roles.query.filter_by.assert_not_called()
    fabric_people.query.filter_by.assert_not_called()


# ---------------------------------------------------------------------------
# The grant surface stays exactly five operations
# ---------------------------------------------------------------------------


def test_policy_grants_storage_operator_exactly_five_operations():
    policy_path = Path(__file__).resolve().parents[1] / "auth_policy.yaml"
    with policy_path.open() as fh:
        policy = yaml.safe_load(fh)
    granted = {
        op_id
        for op_id, op in policy["operations"].items()
        if "storage_operator" in ((op.get("token_classes") or {}).get("anyOf") or [])
    }
    assert granted == _GRANTED_OPERATIONS


def test_spec_advertises_the_same_five_operations():
    spec_path = Path(__file__).resolve().parents[1] / "swagger" / "swagger.yaml"
    with spec_path.open() as fh:
        spec = yaml.safe_load(fh)
    granted = set()
    for path_item in (spec.get("paths") or {}).values():
        for operation in path_item.values():
            if not isinstance(operation, dict):
                continue
            authz = operation.get("x-fabric-authz") or {}
            classes = (authz.get("tokenClasses") or {}).get("anyOf") or []
            if "storage_operator" in classes:
                granted.add(operation.get("operationId"))
    assert granted == _GRANTED_OPERATIONS


def test_token_class_vocabulary_has_no_ansible_member():
    assert "ansible" not in [m.name for m in EnumServiceTokenClass]
    assert "storage_operator" in [m.name for m in EnumServiceTokenClass]


def test_id_source_vocabulary_has_no_ansible_member():
    assert not hasattr(IdSourceEnum, "ANSIBLE")
    assert IdSourceEnum.STORAGE_OPERATOR.value == "token-storage-operator"


def test_bearer_paths_accept_the_renamed_class():
    from swagger_server.response_code.static_tokens import _BEARER_TOKEN_CLASSES

    assert "storage_operator" in _BEARER_TOKEN_CLASSES
    assert "ansible" not in _BEARER_TOKEN_CLASSES
    assert "bastion" not in _BEARER_TOKEN_CLASSES
