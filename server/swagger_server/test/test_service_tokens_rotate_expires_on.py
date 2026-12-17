"""Rotate can set a new expiry on a managed service token (18-1, W1d-6).

W1d-6 gives every token an ``expires_on`` one year out and renews it through
``POST /admin/service-tokens/{uuid}/rotate``. Rotate used to replace the
credential and leave ``expires_on`` alone, and no operation updated it, so a
token could not be renewed at all. Rotate now takes an optional body with
``expires_on``.

What is pinned here, DB-free (the handler is driven directly, with the row,
the caller and the guarded UPDATE replaced by fakes):

  * no body, or a body without ``expires_on``: the credential is replaced and
    ``expires_on`` is not in the UPDATE at all;
  * a valid ``expires_on``: it is written in the SAME guarded UPDATE as the
    new hash and token_id, so there is no state with one and not the other;
  * a past or malformed ``expires_on``: 400, no UPDATE, no commit;
  * the rule is the one create applies: one function, given the raw JSON
    string by both generated models, so both reach the same verdict on every
    value. It is a strict RFC 3339 date-time with an explicit offset, in the
    future and inside the bound; anything else is a 400 on both;
  * 403 for a non-operator human and for every token id_source, 404 and the
    revoked 400, all decided before the body is looked at;
  * an expired token: rotates as before without ``expires_on`` (and stays
    expired), and is renewed by one with a future ``expires_on`` (owner
    ruling, 2026-12-15);
  * rotate reads nothing but ``expires_on``: the body schema has no other
    property and refuses additional ones, so ``allowed_operations`` cannot
    be sent, and the stored list is never validated or written.

The same cases run through the real Connexion app and a real database, with
the old and new credentials actually presented, in
``test_admin_service_tokens_api_live.py``.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import flask
import pytest
from jsonschema import Draft4Validator

from swagger_server.response_code import admin_service_tokens_controller as controller
from swagger_server.response_code.vouch_utils import IdSourceEnum

from ._harness_util import load_swagger, swagger_operation_map

_UUID = "11111111-2222-3333-4444-555555555555"
_OLD_TOKEN_ID = "0ld0ld0ld0ld0ld0"
_OLD_HASH = "old-hash"
_NOW = datetime.now(timezone.utc)
_OLD_EXPIRY = _NOW + timedelta(days=30)
_NEW_EXPIRY = _NOW + timedelta(days=365)
_DAY = (_NOW + timedelta(days=400)).date().isoformat()  # a day inside the bound


@pytest.fixture(autouse=True)
def _database_clock(monkeypatch):
    """expires_on is checked against now() on the database; here that is a
    fixed instant, so the edges of the bound can be hit exactly."""
    monkeypatch.setattr(controller, "_db_now", lambda: _NOW)


class _Column:
    """Stands in for an ORM column: only its name matters to these tests."""

    def __init__(self, name):
        self.name = name

    def __repr__(self):
        return "ServiceToken.{0}".format(self.name)


class _Harness:
    """The rotate handler's collaborators, faked, with every write recorded."""

    def __init__(self, monkeypatch, row, operator=True, id_source=None):
        self.row = row
        self.updates = []
        self.commits = 0
        self.rollbacks = 0
        harness = self

        class _Query:
            @staticmethod
            def filter_by(uuid):
                return SimpleNamespace(
                    one_or_none=lambda: harness.row if uuid == _UUID else None
                )

        class _ServiceToken:
            query = _Query()

        for name in (
            "expires_on",
            "last_used_at",
            "modified",
            "modified_by_uuid",
            "token_hash",
            "token_id",
        ):
            setattr(_ServiceToken, name, _Column(name))

        def _update(item, values):
            assert item is harness.row
            harness.updates.append({col.name: value for col, value in values.items()})
            for col, value in values.items():
                setattr(harness.row, col.name, value)
            return True

        def _commit():
            harness.commits += 1

        def _rollback():
            harness.rollbacks += 1

        api_user = SimpleNamespace(
            uuid="operator-uuid", is_facility_operator=lambda: operator
        )
        monkeypatch.setattr(controller, "ServiceToken", _ServiceToken)
        monkeypatch.setattr(controller, "_guarded_service_token_update", _update)
        monkeypatch.setattr(
            controller, "_reload_service_token", lambda _id: harness.row
        )
        monkeypatch.setattr(
            controller,
            "db",
            SimpleNamespace(
                session=SimpleNamespace(commit=_commit, rollback=_rollback)
            ),
        )
        monkeypatch.setattr(
            controller,
            "get_person_by_login_claims",
            lambda: (api_user, id_source or IdSourceEnum.COOKIE.value),
        )

    def rotate(self, *args, uuid=_UUID, request=None):
        """Call the handler under the auth decorator: (uuid) or (uuid, body).

        ``request`` is the raw request the handler sees (test_request_context
        keywords); by default one with no body at all."""
        handler = controller.admin_service_tokens_uuid_rotate_post.__wrapped__
        with flask.Flask(__name__).test_request_context(method="POST", **(request or {})):
            return handler(uuid, *args)


def _row(expires_on=_OLD_EXPIRY, revoked_at=None, allowed_operations=None):
    return SimpleNamespace(
        id=7,
        uuid=_UUID,
        name="probe",
        token_class=SimpleNamespace(name="services"),
        token_id=_OLD_TOKEN_ID,
        token_hash=_OLD_HASH,
        allowed_operations=allowed_operations,
        created=_NOW - timedelta(days=300),
        created_by_uuid="operator-uuid",
        expires_on=expires_on,
        last_used_at=_NOW - timedelta(hours=2),
        modified=_NOW - timedelta(days=300),
        modified_by_uuid="operator-uuid",
        revoked_at=revoked_at,
        revoked_by_uuid=None,
    )


def _body(**fields):
    """What the generated controller hands the handler for a JSON body."""
    return SimpleNamespace(expires_on=fields.get("expires_on"))


def _assert_untouched(harness, row_before):
    assert harness.updates == []
    assert harness.commits == 0
    assert vars(harness.row) == row_before


def _assert_credential_replaced(harness, response):
    assert response.status_code == 200, response.get_data(as_text=True)
    (update,) = harness.updates
    assert harness.commits == 1
    assert update["token_id"] != _OLD_TOKEN_ID
    assert update["token_hash"] != _OLD_HASH
    assert update["last_used_at"] is None
    result = response.get_json()["results"][0]
    assert result["token"].startswith("fabt_{0}_".format(update["token_id"]))
    assert update["token_hash"] == controller.token_sha256(result["token"])
    return update, result


# ---------------------------------------------------------------------------
# Body omitted, or expires_on omitted: exactly as before
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "args", [(), (None,), (_body(),)], ids=["no-arg", "none", "{}"]
)
def test_without_expires_on_the_credential_is_replaced_and_expiry_is_not_written(
    monkeypatch, args
):
    harness = _Harness(monkeypatch, _row())
    update, result = _assert_credential_replaced(harness, harness.rotate(*args))
    assert "expires_on" not in update
    assert harness.row.expires_on == _OLD_EXPIRY
    assert result["expires_on"] == _OLD_EXPIRY.isoformat()


def test_without_expires_on_a_token_with_no_expiry_keeps_none(monkeypatch):
    harness = _Harness(monkeypatch, _row(expires_on=None))
    update, result = _assert_credential_replaced(harness, harness.rotate(_body()))
    assert "expires_on" not in update
    assert result.get("expires_on") is None  # a null field is left out


# ---------------------------------------------------------------------------
# A valid new expires_on: one UPDATE carries the hash and the expiry
# ---------------------------------------------------------------------------


def test_new_expires_on_is_written_in_the_same_update_as_the_new_hash(monkeypatch):
    harness = _Harness(monkeypatch, _row())
    response = harness.rotate(_body(expires_on=_NEW_EXPIRY.isoformat()))
    update, result = _assert_credential_replaced(harness, response)
    # one guarded UPDATE, holding both: no state with one and not the other
    assert set(update) == {
        "expires_on",
        "last_used_at",
        "modified",
        "modified_by_uuid",
        "token_hash",
        "token_id",
    }
    assert update["expires_on"] == _NEW_EXPIRY
    assert result["expires_on"] == _NEW_EXPIRY.isoformat()


def test_new_expires_on_may_be_sooner_than_the_stored_one(monkeypatch):
    """Create has no upper or lower bound beyond 'in the future'; nor has rotate."""
    sooner = _NOW + timedelta(days=1)
    harness = _Harness(monkeypatch, _row())
    update, _ = _assert_credential_replaced(
        harness, harness.rotate(_body(expires_on=sooner.isoformat()))
    )
    assert update["expires_on"] == sooner


def test_a_naive_expires_on_is_refused_not_read_as_utc(monkeypatch):
    """It used to be read as UTC, on both endpoints. An expiry without an
    offset does not say when, so it is a 400 now."""
    naive = (_NOW + timedelta(days=90)).replace(tzinfo=None)
    harness = _Harness(monkeypatch, _row())
    before = dict(vars(harness.row))
    response = harness.rotate(_body(expires_on=naive.isoformat()))
    assert response.status_code == 400
    assert _NOT_A_DATE in response.get_data(as_text=True)
    _assert_untouched(harness, before)
    assert _create_validates(naive.isoformat()) == _NOT_A_DATE


def test_a_token_with_no_expiry_can_be_given_one(monkeypatch):
    harness = _Harness(monkeypatch, _row(expires_on=None))
    update, _ = _assert_credential_replaced(
        harness, harness.rotate(_body(expires_on=_NEW_EXPIRY.isoformat()))
    )
    assert update["expires_on"] == _NEW_EXPIRY


# ---------------------------------------------------------------------------
# A bad expires_on: 400 and nothing changes, the credential included
# ---------------------------------------------------------------------------

# Both generated models hand the handler the raw JSON string (expires_on is
# declared without format: date-time for exactly this reason).
_NOT_A_DATE = controller._EXPIRES_ON_FORM
_NOT_FUTURE = "'expires_on' must be in the future"
_TOO_FAR = "'expires_on' must be no more than 730 days from now"
_BAD_EXPIRES_ON = {
    "past": ((_NOW - timedelta(seconds=1)).isoformat(), _NOT_FUTURE),
    "long-past": ("2020-01-01T00:00:00Z", _NOT_FUTURE),
    "long-past-naive": ("2020-01-01T00:00:00", _NOT_A_DATE),
    "malformed": ("not-a-date", _NOT_A_DATE),
    "year-out-of-range": ("10000-01-01T00:00:00Z", _NOT_A_DATE),
    "no-such-day": ("2031-02-30T00:00:00Z", _NOT_A_DATE),
    "empty-string": ("", _NOT_A_DATE),
    "blank": ("   ", _NOT_A_DATE),
    "huge-number": ("9" * 400, _NOT_A_DATE),
}


@pytest.mark.parametrize("case", sorted(_BAD_EXPIRES_ON))
def test_bad_expires_on_is_a_400_and_nothing_changes(monkeypatch, case):
    value, message = _BAD_EXPIRES_ON[case]
    harness = _Harness(monkeypatch, _row())
    before = dict(vars(harness.row))
    response = harness.rotate(_body(expires_on=value))
    assert response.status_code == 400
    assert message in response.get_data(as_text=True)
    _assert_untouched(harness, before)


def _create_validates(expires_on):
    body = SimpleNamespace(
        name="probe",
        token_class="services",
        allowed_operations=None,
        expires_on=expires_on,
    )
    return controller._validate_post_body(body)


@pytest.mark.parametrize(
    "value",
    [7, 7.5, True, [], {}, _NEW_EXPIRY, _NEW_EXPIRY.date(), b"2027-01-01T00:00:00Z"],
)
def test_anything_but_a_string_is_refused_not_raised(value):
    """Unreachable over HTTP (the schema says string); held anyway. A datetime
    is refused too: nothing hands the validator one any more."""
    assert controller._validate_expires_on(value) == _NOT_A_DATE
    assert _create_validates(value) == _NOT_A_DATE


@pytest.mark.parametrize(
    "string",
    [
        _DAY + "T00:00:00Z",
        _DAY + "T00:00:00+00:00",
        _DAY + "T05:30:00+05:30",
        _DAY + "T00:00:00.123456Z",
        _DAY + "T00:00:00",
        _DAY,
        "2020-01-01T00:00:00Z",
        "2099-01-01T00:00:00Z",
        "not-a-date",
        "",
        "2030",
    ],
)
def test_rotate_and_create_reach_the_same_verdict_on_every_string(string):
    """Neither generated model parses the value: each hands the handler the
    string that was sent, and one function decides."""
    from swagger_server.models.admin_service_tokens_post import AdminServiceTokensPost
    from swagger_server.models.admin_service_tokens_rotate_post import (
        AdminServiceTokensRotatePost,
    )

    from_create = AdminServiceTokensPost.from_dict(
        {"name": "probe", "token_class": "services", "expires_on": string}
    ).expires_on
    from_rotate = AdminServiceTokensRotatePost.from_dict({"expires_on": string}).expires_on
    assert from_create == from_rotate == string
    create = _create_validates(from_create)
    rotate = controller._validate_expires_on(from_rotate)
    if isinstance(rotate, str):
        assert create == rotate
        assert rotate in (_NOT_A_DATE, _NOT_FUTURE, _TOO_FAR)
    else:
        assert create[3] == rotate
        assert rotate.tzinfo is timezone.utc


@pytest.mark.parametrize(
    "value",
    [None, _NEW_EXPIRY.isoformat(), "not-a-date"],
    ids=["none", "valid", "malformed"],
)
def test_create_goes_through_the_same_function(value, monkeypatch):
    seen = []
    real = controller._validate_expires_on

    def _spy(expires_on):
        seen.append(expires_on)
        return real(expires_on)

    monkeypatch.setattr(controller, "_validate_expires_on", _spy)
    result = _create_validates(value)
    assert seen == [value]
    assert (result if isinstance(result, str) else result[3]) == real(value)


def test_create_still_refuses_a_past_expiry_with_the_same_words():
    assert _create_validates("2020-01-01T00:00:00Z") == _NOT_FUTURE
    assert _create_validates("not-a-date") == _NOT_A_DATE


# ---------------------------------------------------------------------------
# Who may rotate, and which tokens: unchanged, and decided before the body
# ---------------------------------------------------------------------------

_ANY_BODY = [
    None,
    _body(),
    _body(expires_on=_NEW_EXPIRY.isoformat()),
    _body(expires_on="not-a-date"),
]
_BODY_IDS = ["none", "{}", "valid", "malformed"]


@pytest.mark.parametrize("body", _ANY_BODY, ids=_BODY_IDS)
@pytest.mark.parametrize(
    "id_source",
    [
        IdSourceEnum.SERVICES.value,
        IdSourceEnum.READONLY.value,
        IdSourceEnum.STORAGE_OPERATOR.value,
    ],
)
def test_every_token_id_source_is_403_whatever_the_body(monkeypatch, id_source, body):
    # operator=True: even a token that resolved to a facility operator is refused
    harness = _Harness(monkeypatch, _row(), operator=True, id_source=id_source)
    before = dict(vars(harness.row))
    assert harness.rotate(body).status_code == 403
    _assert_untouched(harness, before)


@pytest.mark.parametrize("body", _ANY_BODY, ids=_BODY_IDS)
@pytest.mark.parametrize(
    "id_source", [IdSourceEnum.COOKIE.value, IdSourceEnum.USER.value]
)
def test_a_human_who_is_not_a_facility_operator_is_403(monkeypatch, id_source, body):
    harness = _Harness(monkeypatch, _row(), operator=False, id_source=id_source)
    before = dict(vars(harness.row))
    assert harness.rotate(body).status_code == 403
    _assert_untouched(harness, before)


def test_every_id_source_is_covered():
    assert {member.value for member in IdSourceEnum} == {
        IdSourceEnum.COOKIE.value,
        IdSourceEnum.USER.value,
        IdSourceEnum.SERVICES.value,
        IdSourceEnum.READONLY.value,
        IdSourceEnum.STORAGE_OPERATOR.value,
    }


@pytest.mark.parametrize("body", _ANY_BODY, ids=_BODY_IDS)
def test_unknown_uuid_is_404_whatever_the_body(monkeypatch, body):
    harness = _Harness(monkeypatch, _row())
    before = dict(vars(harness.row))
    assert harness.rotate(body, uuid="no-such-uuid").status_code == 404
    _assert_untouched(harness, before)


@pytest.mark.parametrize("body", _ANY_BODY, ids=_BODY_IDS)
def test_a_revoked_token_cannot_be_rotated_whatever_the_body(monkeypatch, body):
    """As before: revoked is final. A new expires_on does not bring it back."""
    harness = _Harness(monkeypatch, _row(revoked_at=_NOW - timedelta(days=1)))
    before = dict(vars(harness.row))
    response = harness.rotate(body)
    assert response.status_code == 400
    assert "is revoked and cannot be rotated" in response.get_data(as_text=True)
    _assert_untouched(harness, before)


def test_an_expired_token_rotates_without_a_body_and_stays_expired(monkeypatch):
    """As before: rotate never looked at expires_on, so an expired token gets a
    new credential that still does not verify (the expiry is unchanged)."""
    expired = _NOW - timedelta(days=3)
    harness = _Harness(monkeypatch, _row(expires_on=expired))
    update, result = _assert_credential_replaced(harness, harness.rotate())
    assert "expires_on" not in update
    assert result["expires_on"] == expired.isoformat()


def test_an_expired_token_is_renewed_by_a_rotate_with_a_new_expires_on(monkeypatch):
    """Owner ruling, 2026-12-15: allowed. An expired, unrevoked token comes
    back with a future expires_on (a missed renewal is recovered by the same
    call that renews on time). Revocation stays the only permanent stop."""
    harness = _Harness(monkeypatch, _row(expires_on=_NOW - timedelta(days=3)))
    update, result = _assert_credential_replaced(
        harness, harness.rotate(_body(expires_on=_NEW_EXPIRY.isoformat()))
    )
    assert update["expires_on"] == _NEW_EXPIRY
    assert result["expires_on"] == _NEW_EXPIRY.isoformat()


# ---------------------------------------------------------------------------
# Rotate reads nothing but expires_on
# ---------------------------------------------------------------------------


def test_the_stored_allowed_operations_is_neither_validated_nor_written(monkeypatch):
    """A list create would now refuse survives a rotate untouched."""
    stale = ["quotas_gte", "admin_service_tokens_get"]
    harness = _Harness(monkeypatch, _row(allowed_operations=stale))
    monkeypatch.setattr(
        controller,
        "allowed_operations_violations",
        lambda *a, **k: pytest.fail("rotate validated allowed_operations"),
    )
    update, result = _assert_credential_replaced(
        harness, harness.rotate(_body(expires_on=_NEW_EXPIRY.isoformat()))
    )
    assert "allowed_operations" not in update
    assert result["allowed_operations"] == stale


def _rotate_body_schema():
    spec = load_swagger()
    rotate = swagger_operation_map(spec)["admin_service_tokens_uuid_rotate_post"]
    ref = rotate["requestBody"]["$ref"].rsplit("/", 1)[1]
    request_body = spec["components"]["requestBodies"][ref]
    schema_ref = request_body["content"]["application/json"]["schema"]["$ref"]
    return request_body, spec["components"]["schemas"][schema_ref.rsplit("/", 1)[1]]


def test_the_rotate_body_is_optional_and_holds_expires_on_only():
    request_body, schema = _rotate_body_schema()
    assert request_body.get("required", False) is False
    assert set(schema["properties"]) == {"expires_on"}
    assert "required" not in schema
    assert schema["additionalProperties"] is False
    # Connexion 2 validates an ABSENT body against the schema unless the
    # schema is nullable; without this a bodiless rotate would be a 400.
    # (A schema `default` is no way round it: an empty one is ignored and a
    # non-empty one is handed to the handler as if the caller had sent it.)
    # The price is that Connexion's own 415 is off and a JSON null validates;
    # the handler's raw-request check, pinned below, covers both.
    assert schema["nullable"] is True
    assert schema["properties"]["expires_on"]["type"] == "string"
    assert "nullable" not in schema["properties"]["expires_on"]
    # No format: date-time, on purpose. With it the generated model parses the
    # value before the handler runs and a malformed one raises there (a 500,
    # which is what create does); without it the handler gets the string and
    # answers 400.
    assert "format" not in schema["properties"]["expires_on"]


@pytest.mark.parametrize(
    "body, valid",
    [
        (None, False),  # absent/null body passes only because nullable: true
        ({}, True),
        ({"expires_on": "2099-01-01T00:00:00Z"}, True),
        ({"expires_on": "not-a-date"}, True),  # the handler answers this one
        ({"expires_on": None}, False),
        ({"expires_on": 1893456000}, False),
        ({"allowed_operations": ["quotas_get"]}, False),
        ({"expires_on": "2099-01-01T00:00:00Z", "allowed_operations": None}, False),
        ({"name": "renamed"}, False),
        ({"token_class": "services"}, False),
    ],
)
def test_what_request_validation_lets_through_to_rotate(body, valid):
    """Connexion validates the body with a Draft 4 validator over this schema
    before the handler runs; anything but expires_on is a 400 there."""
    _, schema = _rotate_body_schema()
    assert Draft4Validator(schema).is_valid(body) is valid


def test_the_generated_model_carries_expires_on_only():
    from swagger_server.models.admin_service_tokens_rotate_post import (
        AdminServiceTokensRotatePost,
    )

    assert AdminServiceTokensRotatePost().swagger_types == {"expires_on": str}
    parsed = AdminServiceTokensRotatePost.from_dict(
        {"expires_on": "2099-01-01T00:00:00Z"}
    )
    assert parsed.expires_on == "2099-01-01T00:00:00Z"
    assert AdminServiceTokensRotatePost.from_dict({}).expires_on is None
    # a JSON null body gets past the nullable schema and deserializes to an
    # empty model; the handler refuses it from the raw request (400)
    assert AdminServiceTokensRotatePost.from_dict(None).expires_on is None
    # a malformed value reaches the handler as it was sent, which answers 400
    assert (
        AdminServiceTokensRotatePost.from_dict({"expires_on": "not-a-date"}).expires_on
        == "not-a-date"
    )


# ---------------------------------------------------------------------------
# A body that is not a JSON object is refused before the row is read (review
# of #396, finding 1). The handler is given what the generated controller
# would give it for that request: no body argument at all, because the
# generated controller only parses a body whose content type is JSON.
# ---------------------------------------------------------------------------

_EXPIRY_JSON = '{"expires_on": "%s"}' % _NEW_EXPIRY.isoformat()

_UNSUPPORTED_MEDIA = {
    "form-encoded": {
        "data": _EXPIRY_JSON,
        "content_type": "application/x-www-form-urlencoded",
    },
    "form-fields": {
        "data": {"expires_on": _NEW_EXPIRY.isoformat()},
        "content_type": "application/x-www-form-urlencoded",
    },
    "multipart": {
        "data": {"expires_on": _NEW_EXPIRY.isoformat()},
        "content_type": "multipart/form-data",
    },
    "text-plain": {"data": _EXPIRY_JSON, "content_type": "text/plain"},
    "no-content-type": {"data": _EXPIRY_JSON},
    "one-byte": {"data": b"x"},
    # no bytes WSGI can see, but the client said it is sending some
    "chunked-header": {"headers": {"Transfer-Encoding": "chunked"}},
}


@pytest.mark.parametrize("case", sorted(_UNSUPPORTED_MEDIA))
def test_a_body_that_is_not_json_is_a_415_before_anything_is_read(monkeypatch, case):
    from connexion.exceptions import UnsupportedMediaTypeProblem

    harness = _Harness(monkeypatch, _row())
    harness.row = None  # reading the row at all would be a 404, not a 415
    with pytest.raises(UnsupportedMediaTypeProblem) as raised:
        harness.rotate(request=_UNSUPPORTED_MEDIA[case])
    assert raised.value.status == 415
    assert "application/json" in raised.value.detail
    assert harness.updates == [] and harness.commits == 0


@pytest.mark.parametrize(
    "data", ["null", "[]", '"2099-01-01T00:00:00Z"', "7", "true", "{", " "]
)
def test_a_json_body_that_is_not_an_object_is_a_400_before_anything_is_read(
    monkeypatch, data
):
    harness = _Harness(monkeypatch, _row())
    harness.row = None
    response = harness.rotate(
        request={"data": data, "content_type": "application/json"}
    )
    assert response.status_code == 400
    assert "must be a JSON object" in response.get_data(as_text=True)
    assert harness.updates == [] and harness.commits == 0


@pytest.mark.parametrize(
    "request_kwargs",
    [
        {},
        {"content_type": "application/x-www-form-urlencoded"},
        {"content_type": "text/plain"},
        {"headers": {"Content-Length": "0"}},
    ],
    ids=["bare", "form-type-no-bytes", "text-type-no-bytes", "content-length-0"],
)
def test_a_request_with_no_body_bytes_still_rotates(monkeypatch, request_kwargs):
    harness = _Harness(monkeypatch, _row())
    update, _ = _assert_credential_replaced(
        harness, harness.rotate(request=request_kwargs)
    )
    assert "expires_on" not in update


@pytest.mark.parametrize(
    "data", ["{}", _EXPIRY_JSON], ids=["empty-object", "expires_on"]
)
@pytest.mark.parametrize(
    "content_type",
    ["application/json", "application/json; charset=utf-8"],
)
def test_a_json_object_body_passes_the_raw_request_check(monkeypatch, data, content_type):
    with flask.Flask(__name__).test_request_context(
        method="POST", data=data, content_type=content_type
    ):
        assert controller._rotate_body_problem() is None


def test_the_body_check_runs_after_the_403(monkeypatch):
    harness = _Harness(monkeypatch, _row(), operator=False)
    response = harness.rotate(request=_UNSUPPORTED_MEDIA["form-encoded"])
    assert response.status_code == 403


def test_the_spec_says_what_a_non_object_body_gets():
    _, schema = _rotate_body_schema()
    assert "415" in schema["description"] and "400" in schema["description"]


# ---------------------------------------------------------------------------
# The upper bound on expires_on, one rule for create and rotate (review of
# #396, finding 2). The database clock is _NOW here (see _database_clock).
# ---------------------------------------------------------------------------

_BOUND = _NOW + timedelta(days=controller._EXPIRES_ON_MAX_DAYS)

# The reviewer's request first; then the largest timestamp there is with each
# sign of offset. Year 9999 with a negative offset is year 10000 in UTC, which
# Postgres stores and psycopg2 cannot read back.
_BEYOND_ANY_BOUND = [
    "9999-12-31T23:59:59-01:00",
    "9999-12-31T23:59:59Z",
    "9999-12-31T23:59:59.999999+00:00",
    "9999-12-31T23:59:59+23:59",
    "9999-12-31T23:59:59-23:59",
    "9999-12-31T23:59:59.999999-23:59",
    "2099-01-01T00:00:00Z",
]


def test_the_bound_is_one_named_constant_and_the_default_is_two_years():
    assert controller._EXPIRES_ON_MAX_DAYS == 730


@pytest.mark.parametrize(
    "delta, accepted",
    [
        (timedelta(microseconds=-1), True),
        (timedelta(0), True),
        (timedelta(microseconds=1), False),
        (timedelta(days=1), False),
    ],
    ids=["just-inside", "on-the-bound", "just-outside", "a-day-outside"],
)
def test_the_edge_of_the_bound_on_rotate_and_on_create(monkeypatch, delta, accepted):
    value = (_BOUND + delta).isoformat()
    harness = _Harness(monkeypatch, _row())
    before = dict(vars(harness.row))
    response = harness.rotate(_body(expires_on=value))
    created = _create_validates(value)
    if accepted:
        update, _ = _assert_credential_replaced(harness, response)
        assert update["expires_on"] == _BOUND + delta
        assert created[3] == _BOUND + delta
    else:
        assert response.status_code == 400
        assert _TOO_FAR in response.get_data(as_text=True)
        _assert_untouched(harness, before)
        assert created == _TOO_FAR


@pytest.mark.parametrize("value", _BEYOND_ANY_BOUND)
def test_a_far_future_expires_on_is_a_400_on_rotate_and_nothing_is_written(
    monkeypatch, value
):
    harness = _Harness(monkeypatch, _row())
    before = dict(vars(harness.row))
    response = harness.rotate(_body(expires_on=value))
    assert response.status_code == 400, response.get_data(as_text=True)
    _assert_untouched(harness, before)


@pytest.mark.parametrize("value", _BEYOND_ANY_BOUND)
def test_a_far_future_expires_on_is_refused_by_create_validation(value):
    assert isinstance(_create_validates(value), str)


@pytest.mark.parametrize(
    "value, utc",
    [
        (_DAY + "T12:00:00+05:30", _DAY + "T06:30:00+00:00"),
        (_DAY + "T00:00:00-08:00", _DAY + "T08:00:00+00:00"),
        (_DAY + "T00:00:00Z", _DAY + "T00:00:00+00:00"),
    ],
)
def test_an_accepted_value_is_normalised_to_utc_before_it_is_written(
    monkeypatch, value, utc
):
    harness = _Harness(monkeypatch, _row())
    update, _ = _assert_credential_replaced(
        harness, harness.rotate(_body(expires_on=value))
    )
    assert update["expires_on"] == datetime.fromisoformat(utc)
    assert update["expires_on"].tzinfo is timezone.utc
    assert _create_validates(value)[3].tzinfo is timezone.utc


def test_the_bound_follows_the_database_clock_not_the_application_clock(monkeypatch):
    """The app host's clock says _NOW; the database says three years later."""
    db_now = _NOW + timedelta(days=3 * 365)
    monkeypatch.setattr(controller, "_db_now", lambda: db_now)
    inside_for_the_app = (_NOW + timedelta(days=365)).isoformat()
    inside_for_the_db = (db_now + timedelta(days=365)).isoformat()
    assert controller._validate_expires_on(inside_for_the_app) == _NOT_FUTURE
    assert controller._validate_expires_on(inside_for_the_db) == db_now + timedelta(
        days=365
    )


def test_db_now_asks_the_database_for_now_and_answers_in_utc(monkeypatch):
    from sqlalchemy.dialects import postgresql

    asked = []
    eastern = timezone(timedelta(hours=-5))
    stamp = datetime(2027, 3, 1, 7, 0, tzinfo=eastern)

    def _query(expression):
        asked.append(str(expression.compile(dialect=postgresql.dialect())))
        return SimpleNamespace(scalar=lambda: stamp)

    monkeypatch.undo()  # drop the fixed clock: this is the real _db_now
    monkeypatch.setattr(
        controller, "db", SimpleNamespace(session=SimpleNamespace(query=_query))
    )
    now = controller._db_now()
    assert asked == ["now()"]
    assert now == stamp and now.tzinfo is timezone.utc


def test_the_spec_states_the_bound_on_both_endpoints():
    spec = load_swagger()
    schemas = spec["components"]["schemas"]
    days = "{0} days".format(controller._EXPIRES_ON_MAX_DAYS)
    for name in ("admin_service_tokens_post", "admin_service_tokens_rotate_post"):
        assert days in schemas[name]["properties"]["expires_on"]["description"], name


# ---------------------------------------------------------------------------
# A UTC offset of 24 hours or more (review of #396, finding 3): a 400, not an
# exception out of the comparison. Dated inside the bound, so that it is the
# offset that is refused.
# ---------------------------------------------------------------------------

_OFFSET_OUT_OF_RANGE = ["+25:00", "-25:00", "+24:00", "-24:00", "+99:59", "-48:30"]


@pytest.mark.parametrize("offset", _OFFSET_OUT_OF_RANGE)
def test_an_offset_of_24_hours_or_more_is_a_400_and_nothing_changes(monkeypatch, offset):
    value = _DAY + "T00:00:00" + offset
    harness = _Harness(monkeypatch, _row())
    before = dict(vars(harness.row))
    response = harness.rotate(_body(expires_on=value))
    assert response.status_code == 400, response.get_data(as_text=True)
    assert _NOT_A_DATE in response.get_data(as_text=True)
    _assert_untouched(harness, before)
    assert controller._validate_expires_on(value) == _NOT_A_DATE


# ---------------------------------------------------------------------------
# Strict RFC 3339 with an explicit offset, on create and on rotate (review of
# #396, finding 4). Dated inside the bound wherever a date is needed, so that
# it is the form that is refused.
# ---------------------------------------------------------------------------

_YEAR = _DAY[:4]
_NOT_RFC3339 = {
    # the reviewer's five: each was a 200 that replaced the credential
    "day-of-month": "28",
    "weekday": "Sat",
    "bare-year": "2030",
    "bare-year-inside-the-bound": _YEAR,
    "us-date": "12/11/2099",
    "zone-name": "2099-01-01T00:00:00 EST",
    "zone-name-inside-the-bound": _DAY + "T00:00:00 EST",
    "naive": _DAY + "T00:00:00",
    "date-only": _DAY,
    "naive-fraction": _DAY + "T00:00:00.5",
    "space-separator": _DAY + " 00:00:00Z",
    "no-seconds": _DAY + "T00:00Z",
    "offset-without-colon": _DAY + "T00:00:00+0000",
    "offset-hours-only": _DAY + "T00:00:00+00",
    "offset-minute-60": _DAY + "T00:00:00+00:60",
    "offset-hour-24": _DAY + "T00:00:00+24:00",
    "basic-format": _DAY.replace("-", "") + "T000000Z",
    "leading-space": " " + _DAY + "T00:00:00Z",
    "trailing-space": _DAY + "T00:00:00Z ",
    "trailing-newline": _DAY + "T00:00:00Z\n",
    "trailing-junk": _DAY + "T00:00:00Zjunk",
    "two-offsets": _DAY + "T00:00:00Z+00:00",
    "empty-fraction": _DAY + "T00:00:00.Z",
    "comma-fraction": _DAY + "T00:00:00,5Z",
    "signed-year": "+" + _DAY + "T00:00:00Z",
    "arabic-indic-digits": _DAY.translate(
        {ord(str(d)): 0x0660 + d for d in range(10)}
    )
    + "T00:00:00Z",
    "fullwidth-digits": _DAY.translate({ord(str(d)): 0xFF10 + d for d in range(10)})
    + "T00:00:00Z",
    "hour-24": _DAY + "T24:00:00Z",
    "minute-60": _DAY + "T00:60:00Z",
    "second-60": _DAY + "T23:59:60Z",
    "month-13": _YEAR + "-13-01T00:00:00Z",
    "month-0": _YEAR + "-00-01T00:00:00Z",
    "day-0": _YEAR + "-01-00T00:00:00Z",
    "feb-30": _YEAR + "-02-30T00:00:00Z",
    "not-a-date": "not-a-date",
    "empty": "",
    "blank": "   ",
    "five-digit-year": "10000-01-01T00:00:00Z",
    "year-0": "0000-01-01T00:00:00Z",
    "before-year-1-in-utc": "0001-01-01T00:00:00+00:01",
    "after-year-9999-in-utc": "9999-12-31T23:59:59-00:01",
    "epoch-seconds": "1893456000",
    "very-long": "9" * 5000,
    "very-long-fraction": _DAY + "T00:00:00." + "1" * 5000 + "Z",
}


@pytest.mark.parametrize("case", sorted(_NOT_RFC3339))
def test_a_value_that_is_not_rfc3339_is_a_400_on_rotate_and_refused_by_create(
    monkeypatch, case
):
    value = _NOT_RFC3339[case]
    harness = _Harness(monkeypatch, _row())
    before = dict(vars(harness.row))
    response = harness.rotate(_body(expires_on=value))
    assert response.status_code == 400, response.get_data(as_text=True)
    assert _NOT_A_DATE in response.get_data(as_text=True)
    _assert_untouched(harness, before)
    assert _create_validates(value) == _NOT_A_DATE
    assert controller._parse_rfc3339_utc(value) is None


def test_the_refusal_names_the_expected_form():
    assert "RFC3339" in _NOT_A_DATE
    assert "explicit offset or Z" in _NOT_A_DATE
    assert "YYYY-MM-DDThh:mm:ss" in _NOT_A_DATE


def _instant(day, clock="00:00:00", microsecond=0):
    return datetime.fromisoformat("{0}T{1}+00:00".format(day, clock)).replace(
        microsecond=microsecond
    )


_NEXT_DAY = (datetime.fromisoformat(_DAY) + timedelta(days=1)).date().isoformat()
_PREVIOUS_DAY = (datetime.fromisoformat(_DAY) - timedelta(days=1)).date().isoformat()
_RFC3339_FORMS = {
    "z": (_DAY + "T00:00:00Z", _instant(_DAY)),
    "lowercase-t-and-z": (_DAY + "t00:00:00z", _instant(_DAY)),
    "plus-zero": (_DAY + "T00:00:00+00:00", _instant(_DAY)),
    "minus-zero": (_DAY + "T00:00:00-00:00", _instant(_DAY)),
    "plus-0530": (_DAY + "T05:30:00+05:30", _instant(_DAY)),
    "minus-0800": (_DAY + "T20:00:00-08:00", _instant(_NEXT_DAY, "04:00:00")),
    "plus-2359": (_DAY + "T00:00:00+23:59", _instant(_PREVIOUS_DAY, "00:01:00")),
    "minus-2359": (_DAY + "T00:00:00-23:59", _instant(_DAY, "23:59:00")),
    "tenths": (_DAY + "T00:00:00.5Z", _instant(_DAY, microsecond=500000)),
    "microseconds": (_DAY + "T00:00:00.123456Z", _instant(_DAY, microsecond=123456)),
    "nanoseconds-are-cut": (
        _DAY + "T00:00:00.123456999Z",
        _instant(_DAY, microsecond=123456),
    ),
    "last-second-of-the-day": (_DAY + "T23:59:59Z", _instant(_DAY, "23:59:59")),
}


@pytest.mark.parametrize("case", sorted(_RFC3339_FORMS))
def test_every_rfc3339_spelling_is_accepted_as_the_instant_it_names(monkeypatch, case):
    value, instant = _RFC3339_FORMS[case]
    harness = _Harness(monkeypatch, _row())
    update, _ = _assert_credential_replaced(
        harness, harness.rotate(_body(expires_on=value))
    )
    assert update["expires_on"] == instant
    assert update["expires_on"].tzinfo is timezone.utc
    assert _create_validates(value)[3] == instant


def test_the_edges_of_what_datetime_can_hold_parse_and_are_then_out_of_bound():
    """Year 1 and year 9999 are instants; the bound, not the parser, refuses
    the far one, and the near one is in the past."""
    assert controller._parse_rfc3339_utc("0001-01-01T00:00:00Z") == datetime(
        1, 1, 1, tzinfo=timezone.utc
    )
    assert controller._validate_expires_on("0001-01-01T00:00:00Z") == _NOT_FUTURE
    assert controller._parse_rfc3339_utc("9999-12-31T23:59:59.999999Z") == datetime(
        9999, 12, 31, 23, 59, 59, 999999, tzinfo=timezone.utc
    )
    assert controller._validate_expires_on("9999-12-31T23:59:59.999999Z") == _TOO_FAR


def test_neither_expires_on_is_declared_date_time_and_both_say_the_form():
    """format: date-time makes the generated model parse the value with
    dateutil before the handler runs: lenient on what it can read, and an
    unhandled exception (a 500) on what it cannot."""
    from swagger_server.models.admin_service_tokens_post import AdminServiceTokensPost

    schemas = load_swagger()["components"]["schemas"]
    for name in ("admin_service_tokens_post", "admin_service_tokens_rotate_post"):
        prop = schemas[name]["properties"]["expires_on"]
        assert prop["type"] == "string", name
        assert "format" not in prop, name
        assert "explicit offset or Z" in prop["description"], name
    assert AdminServiceTokensPost().swagger_types["expires_on"] is str


@pytest.mark.parametrize("value", ["not-a-date", "", "2031-02-30T00:00:00Z", "10000-01-01T00:00:00Z"])
def test_the_generated_create_model_no_longer_raises_on_a_malformed_expires_on(value):
    """These four raised inside AdminServiceTokensPost.from_dict, in the
    generated controller, before any handler code: a 500."""
    from swagger_server.models.admin_service_tokens_post import AdminServiceTokensPost

    body = AdminServiceTokensPost.from_dict(
        {"name": "probe", "token_class": "services", "expires_on": value}
    )
    assert body.expires_on == value
    assert controller._validate_post_body(body) == _NOT_A_DATE


# ---------------------------------------------------------------------------
# A failed create INSERT or rotate UPDATE is logged without its statement,
# its parameters (the new token_hash is one) or the driver's message (which
# can quote the failing row). Driven for real in the live file.
# ---------------------------------------------------------------------------

_SECRET_HASH = "f" * 64


def _integrity_error(driver_message):
    from sqlalchemy.exc import IntegrityError

    orig = Exception(driver_message)
    orig.pgcode = "23505"
    orig.diag = SimpleNamespace(constraint_name="constraint_service_tokens_token_id")
    return IntegrityError(
        "UPDATE service_tokens SET token_hash=%(token_hash)s",
        {"token_hash": _SECRET_HASH, "token_id": "abc"},
        orig,
    )


def test_a_database_error_is_described_without_statement_parameters_or_row():
    exc = _integrity_error("Failing row contains (7, {0}, abc)".format(_SECRET_HASH))
    assert _SECRET_HASH in str(exc)  # what used to be logged
    described = controller._exception_for_log(exc)
    assert _SECRET_HASH not in described
    assert "UPDATE" not in described and "Failing row" not in described
    assert described == (
        "IntegrityError, sqlstate 23505, constraint "
        "constraint_service_tokens_token_id "
        "(statement, parameters and driver detail withheld)"
    )


def test_a_bare_driver_error_is_withheld_too_and_anything_else_is_kept():
    driver = Exception("Failing row contains ({0})".format(_SECRET_HASH))
    driver.pgcode = "23514"
    assert _SECRET_HASH not in controller._exception_for_log(driver)
    assert controller._exception_for_log(ValueError("year 10000 is out of range")) == (
        "year 10000 is out of range"
    )


def test_a_failed_rotate_update_is_logged_without_the_new_hash(monkeypatch, caplog):
    harness = _Harness(monkeypatch, _row())

    def _fail(item, values):
        new_hash = {col.name: v for col, v in values.items()}["token_hash"]
        raise _integrity_error("Failing row contains ({0})".format(new_hash)) from None

    minted = []
    real_mint = controller._mint_token

    def _mint():
        minted.append(real_mint())
        return minted[-1]

    monkeypatch.setattr(controller, "_guarded_service_token_update", _fail)
    monkeypatch.setattr(controller, "_mint_token", _mint)
    with caplog.at_level("DEBUG"):
        response = harness.rotate(_body(expires_on=_NEW_EXPIRY.isoformat()))
    assert response.status_code == 500
    ((_, plaintext),) = minted
    new_hash = controller.token_sha256(plaintext)
    for where in (caplog.text, response.get_data(as_text=True), repr(response.headers)):
        assert new_hash not in where and plaintext not in where
    assert "IntegrityError, sqlstate 23505" in caplog.text
    assert harness.commits == 0 and harness.rollbacks == 1
