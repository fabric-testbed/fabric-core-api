"""DB-free pins for the storage port (step 17 domain 4, 17e-3).

What the live A/B cannot hold on its own:

* the request-body schemas ``fabric_api.validation`` hands Connexion's own
  validator are the canonical ``swagger.yaml`` schemas, KEY ORDER INCLUDED
  (jsonschema raises the first error in dict order, so the order is part of
  the 400 bytes);
* ``body_validation_verdict`` renders the measured shapes of
  docs/step17-17e-parity-cases.md §2 (V1-V5, N) and connexion's two
  unparsed-body branches;
* the strict pydantic models and the jsonschema verdict AGREE on pass/fail
  over a battery of bodies -- a body pydantic refuses that jsonschema accepts
  would render the bare prefix 400, and one pydantic accepts that jsonschema
  refuses would reach the handler where legacy 400s;
* ``IdentityContext.is_storage_operator`` and the actor label.
"""

import json
import os

import pytest
import yaml

# MUST precede fabric_api imports: the pilot dependency group is opt-in.
pytest.importorskip("fastapi")

from pydantic import ValidationError as PydanticValidationError  # noqa: E402

from fabric_api.deps.auth import IdentityContext  # noqa: E402
from fabric_api.schemas.storage import StoragePatch, StoragePost  # noqa: E402
from fabric_api.validation import (  # noqa: E402
    BODY_NOT_JSON_DETAIL,
    OPERATION_BODY_SCHEMAS,
    body_validation_verdict,
)

_CANONICAL_SPEC = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "swagger", "swagger.yaml"
)

_VALID_POST = {
    "expires_on": "2027-02-01T00:00:00+00:00",
    "project_uuid": "e5000000-0000-4000-8000-0000000000b1",
    "requested_by_uuid": "d5000000-0000-4000-8000-000000000001",
    "site_list": ["RENC", "UKY"],
    "volume_name": "abcde",
    "volume_size_gb": 1,
}


def test_body_schemas_are_the_canonical_ones_in_file_order():
    with open(_CANONICAL_SPEC) as fh:
        spec = yaml.safe_load(fh)
    schemas = spec["components"]["schemas"]
    for op_id, name in (
        ("storage_post", "storage_post"),
        ("storage_uuid_patch", "storage_patch"),
    ):
        # json.dumps without sort_keys serializes dict insertion order
        assert json.dumps(OPERATION_BODY_SCHEMAS[op_id]) == json.dumps(schemas[name]), (
            op_id
        )
    # and the request bodies really resolve to those schemas
    bodies = spec["components"]["requestBodies"]
    for op_id, body_name, schema_name in (
        ("storage_post", "payload_storage_post", "storage_post"),
        ("storage_uuid_patch", "payload_storage_patch", "storage_patch"),
    ):
        ref = bodies[body_name]["content"]["application/json"]["schema"]["$ref"]
        assert ref.rsplit("/", 1)[-1] == schema_name, op_id


@pytest.mark.parametrize(
    "op_id, raw, content_type, expected",
    [
        # parity-cases §2 V1-V5, the message half (the envelope adds the prefix)
        (
            "storage_post",
            {**_VALID_POST, "volume_name": "abcd"},
            "application/json",
            (400, "'abcd' is too short - 'volume_name'"),
        ),
        (
            "storage_post",
            {**_VALID_POST, "site_list": None},
            "application/json",
            (400, "None is not of type 'array' - 'site_list'"),
        ),
        (
            "storage_post",
            {},
            "application/json",
            (400, "'expires_on' is a required property"),
        ),
        (
            "storage_post",
            {"volume_name": "abcde"},
            "application/json",
            (400, "'expires_on' is a required property"),
        ),
        (
            "storage_post",
            {**_VALID_POST, "volume_size_gb": "ten"},
            "application/json",
            (400, "'ten' is not of type 'integer' - 'volume_size_gb'"),
        ),
        (
            "storage_post",
            {**_VALID_POST, "volume_size_gb": True},
            "application/json",
            (400, "True is not of type 'integer' - 'volume_size_gb'"),
        ),
        (
            "storage_post",
            {**_VALID_POST, "site_list": "RENC"},
            "application/json",
            (400, "'RENC' is not of type 'array' - 'site_list'"),
        ),
        (
            "storage_uuid_patch",
            {"active": "yes"},
            "application/json",
            (400, "'yes' is not of type 'boolean' - 'active'"),
        ),
        (
            "storage_uuid_patch",
            {"volume_name": None},
            "application/json",
            (400, "None is not of type 'string' - 'volume_name'"),
        ),
        (
            "storage_uuid_patch",
            {"volume_size_gb": None},
            "application/json",
            (400, "None is not of type 'integer' - 'volume_size_gb'"),
        ),
        # V4: no body at all (whatever the Content-Type says)
        ("storage_post", b"", "", (400, "None is not of type 'object'")),
        (
            "storage_uuid_patch",
            b"",
            "text/plain",
            (400, "None is not of type 'object'"),
        ),
        # a JSON document that is not an object
        (
            "storage_post",
            b'"abc"',
            "application/json",
            (400, "'abc' is not of type 'object'"),
        ),
        (
            "storage_post",
            b"[1]",
            "application/json",
            (400, "[1] is not of type 'object'"),
        ),
        # N: a non-empty body Flask does not parse under a non-JSON type
        (
            "storage_post",
            b"not json",
            "text/plain",
            (415, "Invalid Content-type (text/plain), expected JSON data"),
        ),
        (
            "storage_post",
            b'{"a": 1}',
            "",
            (415, "Invalid Content-type (), expected JSON data"),
        ),
        (
            "storage_post",
            b"not json",
            "text/plain; charset=utf-8",
            (
                415,
                "Invalid Content-type (text/plain; charset=utf-8), expected JSON data",
            ),
        ),
        # connexion's "not valid JSON" 400: unparseable or the literal null
        # under a JSON type ...
        ("storage_post", b"{not json", "application/json", (400, BODY_NOT_JSON_DETAIL)),
        ("storage_post", b"null", "application/json", (400, BODY_NOT_JSON_DETAIL)),
        # ... but with parameters on the header connexion's own mimetype test
        # says "not json" and the same unparsed body is the 415
        (
            "storage_post",
            b"{not json",
            "application/json; charset=utf-8",
            (
                415,
                "Invalid Content-type (application/json; charset=utf-8), expected JSON data",
            ),
        ),
        # a valid body: no verdict (pydantic and jsonschema agree it passes)
        ("storage_post", _VALID_POST, "application/json; charset=utf-8", (400, "")),
        ("storage_uuid_patch", {}, "application/json", (400, "")),
        ("storage_uuid_patch", {"bogus": 1}, "application/vnd.api+json", (400, "")),
    ],
)
def test_body_validation_verdict_matches_the_measured_shapes(
    op_id, raw, content_type, expected
):
    if not isinstance(raw, bytes):
        raw = json.dumps(raw).encode("utf-8")
    assert body_validation_verdict(op_id, raw, content_type) == expected


_AGREEMENT_BODIES = [
    _VALID_POST,
    {**_VALID_POST, "site_list": []},
    {**_VALID_POST, "volume_size_gb": 0},
    {**_VALID_POST, "volume_size_gb": -5},
    {**_VALID_POST, "volume_name": "     "},
    {**_VALID_POST, "bogus": 1},
    {k: v for k, v in _VALID_POST.items() if k not in ("site_list", "volume_size_gb")},
    {**_VALID_POST, "volume_name": "abcd"},
    {**_VALID_POST, "volume_name": ""},
    {**_VALID_POST, "volume_name": 12345},
    {**_VALID_POST, "volume_name": None},
    {**_VALID_POST, "site_list": None},
    {**_VALID_POST, "site_list": "RENC"},
    {**_VALID_POST, "site_list": [1]},
    {**_VALID_POST, "site_list": ["RENC", None]},
    {**_VALID_POST, "volume_size_gb": "70"},
    {**_VALID_POST, "volume_size_gb": 1.0},
    {**_VALID_POST, "volume_size_gb": True},
    {**_VALID_POST, "volume_size_gb": None},
    {**_VALID_POST, "expires_on": 20270201},
    {**_VALID_POST, "expires_on": None},
    {**_VALID_POST, "project_uuid": ["x"]},
    {},
    {"volume_name": "abcde"},
    "abc",
    [1],
    1,
    None,
]


@pytest.mark.parametrize("body", _AGREEMENT_BODIES, ids=range(len(_AGREEMENT_BODIES)))
def test_strict_pydantic_and_jsonschema_agree_on_post_bodies(body):
    try:
        StoragePost.model_validate(body)
        pydantic_ok = True
    except PydanticValidationError:
        pydantic_ok = False
    raw = json.dumps(body).encode("utf-8")
    _status, detail = body_validation_verdict("storage_post", raw, "application/json")
    assert pydantic_ok == (detail == "" and raw != b"null"), (body, pydantic_ok, detail)


_PATCH_BODIES = [
    {},
    {"bogus": 1},
    {"active": True},
    {"active": False},
    {"active": "yes"},
    {"active": 1},
    {"active": None},
    {"expires_on": "garbage"},
    {"expires_on": 1},
    {"site_list": []},
    {"site_list": ["RENC", "RENC"]},
    {"site_list": None},
    {"site_list": "RENC"},
    {"volume_name": "patch-vol"},
    {"volume_name": "abcd"},
    {"volume_name": None},
    {"volume_size_gb": 0},
    {"volume_size_gb": -1},
    {"volume_size_gb": True},
    {"volume_size_gb": 1.5},
    {"volume_size_gb": "70"},
    {"volume_size_gb": None},
    "abc",
    None,
]


@pytest.mark.parametrize("body", _PATCH_BODIES, ids=range(len(_PATCH_BODIES)))
def test_strict_pydantic_and_jsonschema_agree_on_patch_bodies(body):
    try:
        StoragePatch.model_validate(body)
        pydantic_ok = True
    except PydanticValidationError:
        pydantic_ok = False
    raw = json.dumps(body).encode("utf-8")
    _status, detail = body_validation_verdict(
        "storage_uuid_patch", raw, "application/json"
    )
    assert pydantic_ok == (detail == "" and raw != b"null"), (body, pydantic_ok, detail)


def test_omitted_optional_fields_are_none_not_defaults():
    """An omitted field is legacy's None (the len(None) NOP on PATCH, the
    empty site list on POST); it must not become [] or 0 on the way in."""
    post = StoragePost.model_validate(
        {
            k: v
            for k, v in _VALID_POST.items()
            if k not in ("site_list", "volume_size_gb")
        }
    )
    assert post.site_list is None and post.volume_size_gb is None
    patch = StoragePatch.model_validate({})
    assert (
        patch.active,
        patch.expires_on,
        patch.site_list,
        patch.volume_name,
        patch.volume_size_gb,
    ) == (None, None, None, None, None)


def test_is_storage_operator_is_the_token_class():
    assert IdentityContext(
        authenticated=True, token_class="storage_operator"
    ).is_storage_operator
    assert not IdentityContext(
        authenticated=True, token_class="readonly"
    ).is_storage_operator
    assert not IdentityContext(
        authenticated=True, source="token-storage-operator"
    ).is_storage_operator
    assert not IdentityContext().is_storage_operator


def test_actor_label_names_the_token_or_the_person():
    from fabric_api.services.storage import actor_uuid_and_label

    env = IdentityContext(authenticated=True, token_class="storage_operator")
    assert actor_uuid_and_label(env) == (None, "tok:env-storage-operator")
    managed = IdentityContext(
        authenticated=True, token_class="storage_operator", service_token_uuid="abc"
    )
    assert actor_uuid_and_label(managed) == ("abc", "tok:abc")

    class _Person:
        uuid = "p-uuid"

    person = IdentityContext(authenticated=True, person=_Person())
    assert actor_uuid_and_label(person) == ("p-uuid", "usr:p-uuid")


# --- the Content-Type gate through the real app (17e-3 review) ---------------
# Parity for a VALID body with NO Content-Type (connexion's 415, parity-cases
# §15.4) holds only because fastapi's ``strict_content_type`` default is
# True: a bare body is handed to the handler as bytes, pydantic refuses it,
# and the verdict renders the 415. Pinned through TestClient so a fastapi
# upgrade that relaxes the default (and would parse the body, reach the
# gate and answer 401 where legacy answers 415) is caught DB-free. The
# lifespan builds an engine against an unreachable DSN; nothing here
# connects -- the 415 precedes the handler and the 401 is the cookie gate.

_UNREACHABLE_DSN = "postgresql+asyncpg://nobody:nothing@127.0.0.1:1/nowhere"
_VALID_PATCH = {"volume_size_gb": 1}


@pytest.fixture
def anonymous_client(monkeypatch):
    from fastapi.testclient import TestClient

    from fabric_api.main import create_app

    monkeypatch.setenv("NGINX_ACCESS_CONTROL_ALLOW_ORIGIN", "https://127.0.0.1:8443")
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "")
    monkeypatch.setenv("VOUCH_COOKIE_NAME", "PilotVouchCookie")
    monkeypatch.setenv(
        "CORE_API_401_UNAUTHORIZED_TEXT",
        "Please Log in (or Sign up) on the FABRIC Portal",
    )
    monkeypatch.setenv("CORE_API_JSON_RESPONSE_INDENT", "0")
    with TestClient(create_app(_UNREACHABLE_DSN)) as client:
        yield client


@pytest.mark.parametrize(
    "method, path, body",
    [
        ("POST", "/storage", _VALID_POST),
        ("PATCH", "/storage/f5000000-0000-4000-8000-000000000007", _VALID_PATCH),
    ],
    ids=["post", "patch"],
)
def test_a_valid_body_with_no_content_type_is_the_415_problem(
    anonymous_client, method, path, body
):
    raw = json.dumps(body).encode("utf-8")
    resp = anonymous_client.request(method, path, content=raw)
    assert resp.status_code == 415, resp.text
    assert resp.headers["content-type"] == "application/problem+json"
    assert json.loads(resp.text) == {
        "detail": "Invalid Content-type (), expected JSON data",
        "status": 415,
        "title": "Unsupported Media Type",
        "type": "about:blank",
    }
    assert "x-error" not in {k.lower() for k in resp.headers}
    # and text/plain names the header value
    resp = anonymous_client.request(
        method, path, content=raw, headers={"Content-Type": "text/plain"}
    )
    assert resp.status_code == 415
    assert (
        json.loads(resp.text)["detail"]
        == "Invalid Content-type (text/plain), expected JSON data"
    )


@pytest.mark.parametrize(
    "content_type", ["application/json; charset=utf-8", "application/problem+json"]
)
@pytest.mark.parametrize(
    "method, path, body",
    [
        ("POST", "/storage", _VALID_POST),
        ("PATCH", "/storage/f5000000-0000-4000-8000-000000000007", _VALID_PATCH),
    ],
    ids=["post", "patch"],
)
def test_a_json_mimetype_with_parameters_or_a_json_suffix_reaches_the_gate(
    anonymous_client, method, path, body, content_type
):
    """Flask parses both (parameter-stripped mimetype; ``+json`` suffix), so
    the valid body reaches the decorator and an anonymous caller gets the
    401 A -- the port must parse them too, not 415 them."""
    raw = json.dumps(body).encode("utf-8")
    resp = anonymous_client.request(
        method, path, content=raw, headers={"Content-Type": content_type}
    )
    assert resp.status_code == 401, resp.text
    assert resp.headers["content-type"] == "application/json"
    assert resp.headers["x-error"].startswith("Login or Valid Token required: ")
    assert len(resp.content) == 177, resp.content
