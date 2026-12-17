"""Create-time validation of a managed token's ``allowed_operations`` (18-1,
W1d section 5 item 4).

Before this, any non-empty list of non-blank strings was accepted, so a typo
in an operationId minted a token that failed closed on every call and the
operator heard about it from the consumer. Creation now refuses entries that
are no operationId, and real operationIds outside what the token's class is
granted in ``auth_policy.yaml``, naming each one.

DB-free: the validator is driven directly. The same cases run through the
real Connexion app, including what lands in the row, in
``test_admin_service_tokens_api_live.py``.

Rotate's optional body holds ``expires_on`` only and it never writes
``allowed_operations`` (pinned below), so create is the only place a value
enters.
"""

from types import SimpleNamespace

import pytest

from swagger_server.response_code import admin_service_tokens_controller as controller
from swagger_server.response_code import static_tokens

from ._harness_util import swagger_operation_ids, swagger_operation_map

# One valid narrowed list per class. The first three are the lists the W1d
# consumer inventory (section 4) will actually mint.
_VALID_NARROWED = {
    "services": ["quotas_get", "quotas_uuid_get", "quotas_uuid_put"],
    "readonly": ["journey_tracker_people_get"],
    "storage_operator": [
        "people_get",
        "storage_get",
        "storage_post",
        "storage_uuid_patch",
        "storage_uuid_delete",
    ],
    "bastion": ["bastionkeys_get"],
}

_ALL_CLASSES = ("storage_operator", "readonly", "services", "bastion")


def _validate(token_class, allowed_operations):
    body = SimpleNamespace(
        name="probe",
        token_class=token_class,
        allowed_operations=allowed_operations,
        expires_on=None,
    )
    return controller._validate_post_body(body)


def _rejected(token_class, allowed_operations):
    result = _validate(token_class, allowed_operations)
    assert isinstance(result, str), "accepted %r for %s" % (
        allowed_operations,
        token_class,
    )
    return result


def _accepted(token_class, allowed_operations):
    result = _validate(token_class, allowed_operations)
    assert not isinstance(result, str), result
    return result[2]


# ---------------------------------------------------------------------------
# Rejections
# ---------------------------------------------------------------------------


def test_unknown_operation_id_is_rejected_and_named():
    # a one-letter typo of quotas_get
    message = _rejected("services", ["quotas_gte"])
    assert "unknown operationIds ['quotas_gte']" in message


def test_real_operation_outside_class_grant_is_rejected_and_named():
    # people_get is a real operationId, but storage_operator-only
    message = _rejected("services", ["people_get"])
    assert "not granted to token_class 'services' ['people_get']" in message
    assert "unknown" not in message


def test_every_bad_value_is_named_and_good_ones_are_not():
    message = _rejected(
        "services",
        ["quotas_get", "quotas_gte", "people_get", "nope", "bastionkeys_get"],
    )
    assert "unknown operationIds ['quotas_gte', 'nope']" in message
    assert (
        "not granted to token_class 'services' ['people_get', 'bastionkeys_get']"
        in message
    )
    assert "'quotas_get'" not in message


def test_one_bad_value_rejects_an_otherwise_valid_list():
    _rejected("readonly", ["journey_tracker_people_get", "storage_post"])


def test_repeated_bad_value_is_named_once():
    message = _rejected("services", ["nope", "nope"])
    assert message.count("nope") == 1


@pytest.mark.parametrize(
    "operation",
    ["quotas_get", "admin_tasks_get", "people_get", "storage_get", "nope"],
)
def test_bastion_rejects_everything_but_bastionkeys_get(operation):
    message = _rejected("bastion", [operation])
    assert operation in message
    _rejected("bastion", ["bastionkeys_get", operation])


@pytest.mark.parametrize("token_class", ["storage_operator", "readonly", "services"])
def test_bearer_classes_cannot_take_the_bastion_operation(token_class):
    message = _rejected(token_class, ["bastionkeys_get"])
    assert "not granted to token_class '%s' ['bastionkeys_get']" % token_class in (
        message
    )


def test_operation_ids_are_case_sensitive_like_the_request_time_check():
    _rejected("services", ["Quotas_Get"])


# ---------------------------------------------------------------------------
# Acceptances (unchanged behaviour; guards against over-rejecting)
# ---------------------------------------------------------------------------


def test_bastion_accepts_bastionkeys_get():
    assert _accepted("bastion", ["bastionkeys_get"]) == ["bastionkeys_get"]


@pytest.mark.parametrize("token_class", _ALL_CLASSES)
def test_null_is_accepted_for_every_class(token_class):
    assert _accepted(token_class, None) is None


@pytest.mark.parametrize("token_class", _ALL_CLASSES)
def test_valid_narrowed_list_is_accepted_unchanged(token_class):
    narrowed = _VALID_NARROWED[token_class]
    assert _accepted(token_class, list(narrowed)) == narrowed


@pytest.mark.parametrize("token_class", _ALL_CLASSES)
def test_the_whole_class_grant_is_accepted(token_class):
    granted = sorted(static_tokens.token_class_operation_grants()[token_class])
    assert granted, "%s is granted nothing" % token_class
    assert _accepted(token_class, granted) == granted


def test_whitespace_and_duplicates_are_normalised_as_before_not_rejected():
    # strip, keep duplicates: exactly what was stored before this change
    assert _accepted("services", [" quotas_get ", "quotas_get"]) == [
        "quotas_get",
        "quotas_get",
    ]


@pytest.mark.parametrize("malformed", [[], "quotas_get", ["quotas_get", 7], [" "]])
def test_malformed_shape_keeps_its_original_message(malformed):
    assert "must be a non-empty list" in _rejected("services", malformed)


# ---------------------------------------------------------------------------
# One source of truth with the request-time check
# ---------------------------------------------------------------------------


def test_known_operation_ids_are_exactly_the_swagger_operation_ids():
    # _current_operation_id() yields swagger operationIds at request time, so
    # the create-time vocabulary must be the same set or a "valid" entry could
    # never match.
    assert static_tokens.token_class_operation_grants()["*"] == set(
        swagger_operation_ids()
    )


def test_bastion_grant_is_bastionkeys_get_only():
    assert static_tokens.token_class_operation_grants()["bastion"] == {
        "bastionkeys_get"
    }


def test_every_enum_class_has_a_grant():
    grants = static_tokens.token_class_operation_grants()
    assert set(_ALL_CLASSES) == set(controller._TOKEN_CLASS_NAMES)
    assert set(_ALL_CLASSES) <= set(grants)


@pytest.mark.parametrize("token_class", ["storage_operator", "readonly", "services"])
def test_a_create_time_valid_list_passes_the_request_time_check(
    token_class, monkeypatch
):
    narrowed = _accepted(token_class, list(_VALID_NARROWED[token_class]))
    record = SimpleNamespace(allowed_operations=narrowed, token_id="ab" * 8)
    for operation in narrowed:
        monkeypatch.setattr(
            static_tokens,
            "_current_operation_id",
            lambda operation=operation: operation,
        )
        assert static_tokens.managed_token_operation_allowed(record) is True


def test_create_and_request_time_share_the_shape_predicate():
    for value in ([], {}, "x", ["x", 7], [" "], None):
        assert static_tokens.allowed_operations_well_formed(value) is False
    assert static_tokens.allowed_operations_well_formed(["quotas_get"]) is True


def test_unreadable_policy_mints_nothing(monkeypatch, tmp_path):
    monkeypatch.setattr(
        static_tokens, "_AUTH_POLICY_PATH", str(tmp_path / "missing.yaml")
    )
    static_tokens.token_class_operation_grants.cache_clear()
    try:
        with pytest.raises(OSError):
            _validate("services", ["quotas_get"])
        # null never consults the policy
        assert _accepted("services", None) is None
    finally:
        static_tokens.token_class_operation_grants.cache_clear()


def test_explicit_null_allowed_operations_is_refused_by_the_schema():
    """Class-default privileges are requested by OMITTING the key. The create
    schema is not nullable, so Connexion's request validation (a Draft 4
    validator over this schema) answers an explicit JSON null with a 400
    before the handler runs. The swagger description says so; this holds it.
    The same request goes through the real app in the live suite."""
    from jsonschema import Draft4Validator

    from ._harness_util import load_swagger

    schema = load_swagger()["components"]["schemas"]["admin_service_tokens_post"]
    assert "nullable" not in schema["properties"]["allowed_operations"]
    validator = Draft4Validator(schema)
    base = {"name": "probe", "token_class": "services"}
    assert validator.is_valid(base)
    assert validator.is_valid(dict(base, allowed_operations=["quotas_get"]))
    errors = list(validator.iter_errors(dict(base, allowed_operations=None)))
    assert [list(error.path) for error in errors] == [["allowed_operations"]]
    assert errors[0].validator == "type"


def test_rotate_cannot_change_allowed_operations():
    """Rotate's optional body holds expires_on and nothing else, and refuses
    additional properties, so allowed_operations cannot be sent to it (the
    body itself is pinned in test_service_tokens_rotate_expires_on.py)."""
    from ._harness_util import load_swagger

    spec = load_swagger()
    rotate = swagger_operation_map(spec)["admin_service_tokens_uuid_rotate_post"]
    assert rotate["requestBody"] == {
        "$ref": "#/components/requestBodies/payload_admin_service_tokens_rotate_post"
    }
    schema = spec["components"]["schemas"]["admin_service_tokens_rotate_post"]
    assert "allowed_operations" not in schema["properties"]
    assert schema["additionalProperties"] is False
