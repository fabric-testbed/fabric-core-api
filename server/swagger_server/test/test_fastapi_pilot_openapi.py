"""DB-free generated-contract tests for the opt-in FastAPI pilot."""

import os

import pytest
import yaml

# MUST precede fabric_api imports: the pilot dependency group is opt-in.
pytest.importorskip("fastapi")

import schemathesis  # noqa: E402

from fabric_api.main import (  # noqa: E402
    PORTED_OPERATION_IDS,
    PORTED_WRITE_OPERATION_IDS,
    create_app,
)

# everything the pilot routes: the reads and, since 17e-3 (A3 clause (d)),
# the storage writes in their own set
_ALL_PORTED = PORTED_OPERATION_IDS | PORTED_WRITE_OPERATION_IDS

_CANONICAL_SPEC = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "swagger", "swagger.yaml"
)


_PUBLIC_AUTHZ = {
    "anonymous": True,
    "sideEffects": {
        "callsComanage": False,
        "writesDatabase": False,
        "sendsEmail": False,
    },
}

_PROJECT_AUTHZ = {
    "anonymous": True,
    "roles": {"anyOf": ["facility-operators", "facility-viewers"]},
    "sideEffects": {
        "callsComanage": False,
        "writesDatabase": False,
        "sendsEmail": False,
    },
}

# step 17 domain 1: the first contract shape that is not anonymous, and the
# first to constrain a token CLASS -- the metrics guard admits `services` but
# denies `readonly`, despite an error string that says the opposite.
_METRICS_AUTHZ = {
    "anonymous": False,
    "roles": {"anyOf": ["facility-operators", "facility-viewers"]},
    "tokenClasses": {"anyOf": ["services"]},
    "sideEffects": {
        "callsComanage": False,
        "writesDatabase": False,
        "sendsEmail": False,
    },
}

# Domain 2 inverts domain 1's token class: journey-tracker admits
# `readonly` and denies `services`, and admits operators but not viewers.
_JOURNEY_AUTHZ = {
    "anonymous": False,
    "roles": {"anyOf": ["facility-operators"]},
    "tokenClasses": {"anyOf": ["readonly"]},
    "sideEffects": {
        "callsComanage": False,
        "writesDatabase": False,
        "sendsEmail": False,
    },
}

# Domain 3 is three auth shapes (docs/step17-17d-plan.md §0). The four option
# lists are cookie-only with no role or class: a vouch cookie that verifies.
_PEOPLE_LIST_AUTHZ = {
    "anonymous": False,
    "sideEffects": {
        "callsComanage": False,
        "writesDatabase": False,
        "sendsEmail": False,
    },
}
# people_get: facop/viewer ENRICH (every email), storage_operator is the one
# token arm (exact lookups only); the 17d-0 correction replaced `ownership`.
_PEOPLE_GET_AUTHZ = {
    "anonymous": False,
    "roles": {"anyOf": ["facility-operators", "facility-viewers"]},
    "tokenClasses": {"anyOf": ["storage_operator"]},
    "sideEffects": {
        "callsComanage": False,
        "writesDatabase": False,
        "sendsEmail": False,
    },
}
# people_uuid_get: full view for self (`as_self`) OR facop/viewer; no class.
_PEOPLE_UUID_AUTHZ = {
    "anonymous": False,
    "roles": {"anyOf": ["facility-operators", "facility-viewers"]},
    "ownership": {"anyOf": ["self"]},
    "sideEffects": {
        "callsComanage": False,
        "writesDatabase": False,
        "sendsEmail": False,
    },
}
# services-auth: the services class for any sub, else one's own sub; the
# 17d-0 correction removed the facility roles the handler never had.
_SERVICES_AUTH_AUTHZ = {
    "anonymous": False,
    "ownership": {"anyOf": ["self"]},
    "tokenClasses": {"anyOf": ["services"]},
    "sideEffects": {
        "callsComanage": False,
        "writesDatabase": False,
        "sendsEmail": False,
    },
}

# Domain 4 (17e-3): four shapes. The list admits three token classes and a
# project-member ownership arm beside the operator role; the detail read
# admits readonly/services only (no storage_operator branch -- the D2 read
# side 17e-1 left in place); the sites list is the decorator alone; the
# three WRITES are the first contracts to declare writesDatabase true (A3
# clause (c)), on the storage_operator class or the operator role.
_READ_EFFECTS = {"callsComanage": False, "writesDatabase": False, "sendsEmail": False}
_WRITE_EFFECTS = {"callsComanage": False, "writesDatabase": True, "sendsEmail": False}
_STORAGE_GET_AUTHZ = {
    "anonymous": False,
    "roles": {"anyOf": ["facility-operators"]},
    "ownership": {"anyOf": ["project-member"]},
    "tokenClasses": {"anyOf": ["readonly", "services", "storage_operator"]},
    "sideEffects": _READ_EFFECTS,
}
_STORAGE_WRITE_AUTHZ = {
    "anonymous": False,
    "roles": {"anyOf": ["facility-operators"]},
    "tokenClasses": {"anyOf": ["storage_operator"]},
    "sideEffects": _WRITE_EFFECTS,
}
_STORAGE_SITES_AUTHZ = {"anonymous": False, "sideEffects": _READ_EFFECTS}
_STORAGE_UUID_GET_AUTHZ = {
    "anonymous": False,
    "roles": {"anyOf": ["facility-operators"]},
    "ownership": {"anyOf": ["project-member"]},
    "tokenClasses": {"anyOf": ["readonly", "services"]},
    "sideEffects": _READ_EFFECTS,
}

_PUBLIC = ([], _PUBLIC_AUTHZ)
_PEOPLE_LIST = ([{"VouchSession": []}], _PEOPLE_LIST_AUTHZ)
_PEOPLE_GET = ([{"VouchSession": []}, {"FabricBearer": []}], _PEOPLE_GET_AUTHZ)
_PEOPLE_UUID = ([{"VouchSession": []}, {"FabricBearer": []}], _PEOPLE_UUID_AUTHZ)
_SERVICES_AUTH = ([{"VouchSession": []}, {"FabricBearer": []}], _SERVICES_AUTH_AUTHZ)
_PROJECT = ([{}, {"VouchSession": []}, {"FabricBearer": []}], _PROJECT_AUTHZ)
_METRICS = ([{"VouchSession": []}, {"FabricBearer": []}], _METRICS_AUTHZ)
_JOURNEY = ([{"VouchSession": []}, {"FabricBearer": []}], _JOURNEY_AUTHZ)
_COOKIE_OR_BEARER = [{"VouchSession": []}, {"FabricBearer": []}]
_STORAGE_GET = (_COOKIE_OR_BEARER, _STORAGE_GET_AUTHZ)
_STORAGE_WRITE = (_COOKIE_OR_BEARER, _STORAGE_WRITE_AUTHZ)
_STORAGE_SITES = (_COOKIE_OR_BEARER, _STORAGE_SITES_AUTHZ)
_STORAGE_UUID_GET = (_COOKIE_OR_BEARER, _STORAGE_UUID_GET_AUTHZ)

# Domain 5 (17f-3): one guard on all five -- the services token class or the
# operator role; the reads declare no write, the three writes (A4) do.
_QUOTAS_READ = (
    _COOKIE_OR_BEARER,
    {
        "anonymous": False,
        "roles": {"anyOf": ["facility-operators"]},
        "tokenClasses": {"anyOf": ["services"]},
        "sideEffects": _READ_EFFECTS,
    },
)
_QUOTAS_WRITE = (
    _COOKIE_OR_BEARER,
    {
        "anonymous": False,
        "roles": {"anyOf": ["facility-operators"]},
        "tokenClasses": {"anyOf": ["services"]},
        "sideEffects": _WRITE_EFFECTS,
    },
)

# Every ported operation names its contract. This replaces a loop that
# asserted "public" for everything with a `continue` for the one exception --
# a shape that silently absorbs any new domain whose contract differs. An
# operation with no entry here now fails rather than being skipped.
EXPECTED_CONTRACTS = {
    "version_get": _PUBLIC,
    "announcements_get": _PUBLIC,
    "announcements_uuid_get": _PUBLIC,
    "projects_uuid_get": _PROJECT,
    "core_api_metrics_overview_get": _PUBLIC,
    "core_api_metrics_events_get": _METRICS,
    "core_api_metrics_events_people_membership_uuid_get": _METRICS,
    "core_api_metrics_events_projects_membership_uuid_get": _METRICS,
    "core_api_metrics_people_get": _METRICS,
    "core_api_metrics_people_details_uuid_get": _METRICS,
    "core_api_metrics_projects_get": _METRICS,
    "core_api_metrics_projects_details_uuid_get": _METRICS,
    "journey_tracker_people_get": _JOURNEY,
    "people_get": _PEOPLE_GET,
    "people_uuid_get": _PEOPLE_UUID,
    "people_preferences_get": _PEOPLE_LIST,
    "people_profile_otheridentity_types_get": _PEOPLE_LIST,
    "people_profile_personalpage_types_get": _PEOPLE_LIST,
    "people_profile_preferences_get": _PEOPLE_LIST,
    "people_services_auth_get": _SERVICES_AUTH,
    "storage_get": _STORAGE_GET,
    "storage_post": _STORAGE_WRITE,
    "storage_sites_get": _STORAGE_SITES,
    "storage_uuid_get": _STORAGE_UUID_GET,
    "storage_uuid_delete": _STORAGE_WRITE,
    "storage_uuid_patch": _STORAGE_WRITE,
    "quotas_get": _QUOTAS_READ,
    "quotas_uuid_get": _QUOTAS_READ,
    "quotas_post": _QUOTAS_WRITE,
    "quotas_uuid_put": _QUOTAS_WRITE,
    "quotas_uuid_delete": _QUOTAS_WRITE,
}


def _operation(spec, path, method="get"):
    return spec["paths"][path][method]


def test_pilot_openapi_preserves_complete_operation_contracts():
    spec = create_app().openapi()
    operations = {
        operation["operationId"]: operation
        for path_item in spec["paths"].values()
        for operation in path_item.values()
        if isinstance(operation, dict) and operation.get("operationId")
    }
    assert set(operations) == _ALL_PORTED
    assert set(EXPECTED_CONTRACTS) == _ALL_PORTED, (
        "every ported operation must declare its contract shape here"
    )

    for op_id, operation in sorted(operations.items()):
        security, authz = EXPECTED_CONTRACTS[op_id]
        assert operation["security"] == security, op_id
        assert operation["x-fabric-authz"] == authz, op_id
        assert "422" not in operation["responses"], op_id

    projects = _operation(spec, "/projects/{uuid}")
    assert projects["security"] == [
        {},
        {"VouchSession": []},
        {"FabricBearer": []},
    ]
    assert projects["x-fabric-authz"] == _PROJECT_AUTHZ
    assert projects["parameters"][0]["name"] == "uuid"
    assert projects["parameters"][0]["in"] == "path"
    assert projects["parameters"][0]["required"] is True
    assert set(projects["responses"]) == {"200", "401", "403", "404", "500"}
    assert "422" not in projects["responses"]

    assert spec["components"]["securitySchemes"] == {
        "VouchSession": {
            "type": "apiKey",
            "in": "cookie",
            "name": "VouchCookie",
            "x-env-name": "VOUCH_COOKIE_NAME",
        },
        "FabricBearer": {
            "type": "http",
            "scheme": "bearer",
            "bearerFormat": "JWT",
        },
    }

    announcements = _operation(spec, "/announcements")
    params = {param["name"]: param for param in announcements["parameters"]}
    assert list(params) == [
        "announcement_type",
        "is_active",
        "search",
        "offset",
        "limit",
    ]
    assert params["announcement_type"]["schema"]["enum"] == [
        "carousel",
        "facility",
        "maintenance",
        "news",
    ]
    assert params["is_active"]["schema"]["type"] == "boolean"
    assert params["search"]["schema"]["minLength"] == 3
    assert params["search"]["schema"]["pattern"] == r"^[^\x00]*$"
    assert {
        "type": "integer",
        "minimum": 0,
        "default": 0,
    }.items() <= params["offset"]["schema"].items()
    assert {
        "type": "integer",
        "minimum": 1,
        "maximum": 200,
        "default": 5,
    }.items() <= params["limit"]["schema"].items()
    assert set(announcements["responses"]) == {"200", "400", "401", "403", "500"}

    details = _operation(spec, "/announcements/{uuid}")
    assert details["parameters"][0]["name"] == "uuid"
    assert details["parameters"][0]["in"] == "path"
    assert details["parameters"][0]["required"] is True
    assert set(details["responses"]) == {"200", "401", "403", "404", "500"}

    version = _operation(spec, "/version")
    assert set(version["responses"]) == {"200", "500"}

    # 17e-3: the two write bodies are documented from the strict pydantic
    # models and carry the swagger constraints (required set, minLength 5)
    post = _operation(spec, "/storage", "post")
    post_schema = spec["components"]["schemas"]["StoragePost"]
    assert post["requestBody"]["required"] is True
    assert post["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/StoragePost"
    }
    assert set(post_schema["required"]) == {
        "expires_on",
        "project_uuid",
        "requested_by_uuid",
        "volume_name",
    }
    assert post_schema["properties"]["volume_name"]["minLength"] == 5
    assert set(post["responses"]) == {"200", "400", "401", "403", "404", "409", "500"}
    patch = _operation(spec, "/storage/{uuid}", "patch")
    patch_schema = spec["components"]["schemas"]["StoragePatch"]
    assert "required" not in patch_schema
    assert patch_schema["properties"]["volume_name"]["minLength"] == 5
    assert set(patch["responses"]) == {"200", "400", "401", "403", "404", "409", "500"}
    delete = _operation(spec, "/storage/{uuid}", "delete")
    assert "requestBody" not in delete
    assert set(delete["responses"]) == {"200", "401", "403", "404", "500"}


def test_pilot_openapi_is_parseable_by_schemathesis():
    schema = schemathesis.openapi.from_dict(create_app().openapi())
    assert sum(1 for _ in schema.get_all_operations()) == len(_ALL_PORTED)


# --- 17a-4: the pilot's generated contract vs. the canonical spec ----------
# D6 makes swagger.yaml authoritative, but until now nothing compared the two.
# EXPECTED_CONTRACTS above pins the pilot against a hand-written copy and
# test_auth_policy_drift pins swagger.yaml against auth_policy.yaml -- three
# copies of the same claim, each checked against its own transcription. This
# closes the triangle.

# Response codes the pilot documents that swagger.yaml omits. Measured
# 2026-09-05: every one is a status the LEGACY stack demonstrably returns --
# the 401s on alpha-6 (docs/step17-17a-parity-cases.md §5) and the
# people-details 404 in the A/B tier matrix -- so these are gaps in the
# canonical spec, not invention in the port. Fixing swagger.yaml touches the
# 1.x line and the codegen'd models, so it is not 17a's to do; listing them
# here keeps the set from growing silently in the meantime.
UNDOCUMENTED_IN_CANONICAL = {
    "announcements_get": {"400"},
    "core_api_metrics_events_get": {"400", "401", "403"},
    "core_api_metrics_events_people_membership_uuid_get": {"401", "403"},
    "core_api_metrics_events_projects_membership_uuid_get": {"401", "403"},
    "core_api_metrics_people_get": {"401", "403"},
    "core_api_metrics_people_details_uuid_get": {"401", "403", "404"},
    "core_api_metrics_projects_get": {"401", "403"},
    "core_api_metrics_projects_details_uuid_get": {"401", "403", "404"},
    # step 17 domain 3: the four option lists declare only 200/500 while the
    # handlers return the framework 400 (search minLength, reachable
    # anonymously) and the cookie gate's 401 (parity-cases §1.3, §2).
    "people_preferences_get": {"400", "401"},
    "people_profile_otheridentity_types_get": {"400", "401"},
    "people_profile_personalpage_types_get": {"400", "401"},
    "people_profile_preferences_get": {"400", "401"},
    # step 17 domain 4 (17e-3): the sites list declares only 200/500 while
    # the handler returns the framework 400 (search minLength, reachable
    # anonymously) and the decorator's 401 (parity-cases §1.3, §8); the
    # POST and PATCH specs omit the 404s their handlers return -- unknown
    # project_uuid / requested_by_uuid (§5.2 G, H) and unknown storage uuid
    # (§6.1 E) -- while the DELETE spec documents its own 404.
    "storage_sites_get": {"400", "401"},
    "storage_post": {"404"},
    "storage_uuid_patch": {"404"},
    # step 17 domain 5 (17f-3): POST's missing-project 404 (parity-cases §5,
    # the controller pre-validation) is absent from its spec
    "quotas_post": {"404"},
}


def _spec_operations(spec):
    """{operationId: (path, method, operation)} over any OpenAPI/Swagger dict."""
    found = {}
    for path, path_item in spec["paths"].items():
        for method, operation in path_item.items():
            if isinstance(operation, dict) and operation.get("operationId"):
                found[operation["operationId"]] = (path, method, operation)
    return found


def test_pilot_contract_agrees_with_the_canonical_spec():
    """Per ported operation: same path, same method, same security, same authz.

    A port is free to differ from the legacy IMPLEMENTATION only where the
    evidence says so; it is never free to differ from the spec that governs
    both. This is the check that would catch an `openapi_extra` block edited
    to match the code instead of the code edited to match the contract.
    """
    with open(_CANONICAL_SPEC) as fh:
        canonical = _spec_operations(yaml.safe_load(fh))
    pilot = _spec_operations(create_app().openapi())

    assert set(pilot) == _ALL_PORTED
    missing = sorted(_ALL_PORTED - set(canonical))
    assert not missing, "ported operations absent from swagger.yaml: %s" % missing

    for op_id in sorted(_ALL_PORTED):
        p_path, p_method, p_op = pilot[op_id]
        c_path, c_method, c_op = canonical[op_id]
        assert (p_path, p_method) == (c_path, c_method), op_id
        assert p_op.get("security") == c_op.get("security"), (
            "%s: security differs from swagger.yaml" % op_id
        )
        assert p_op.get("x-fabric-authz") == c_op.get("x-fabric-authz"), (
            "%s: x-fabric-authz differs from swagger.yaml" % op_id
        )


def test_the_pilot_documents_every_canonical_response_and_names_its_extras():
    """The pilot may document MORE than swagger.yaml, but only on the list.

    Dropping a documented response is always wrong. Adding one is how the
    metrics domain's spec gaps surfaced, so the additions are enumerated
    rather than tolerated as a class.
    """
    with open(_CANONICAL_SPEC) as fh:
        canonical = _spec_operations(yaml.safe_load(fh))
    pilot = _spec_operations(create_app().openapi())

    extras = {}
    for op_id in sorted(_ALL_PORTED):
        pilot_codes = set(pilot[op_id][2]["responses"])
        canonical_codes = set(canonical[op_id][2]["responses"])
        dropped = sorted(canonical_codes - pilot_codes)
        assert not dropped, "%s: pilot drops documented responses %s" % (op_id, dropped)
        if pilot_codes - canonical_codes:
            extras[op_id] = pilot_codes - canonical_codes

    assert extras == UNDOCUMENTED_IN_CANONICAL, (
        "the pilot's undocumented-in-canonical response set changed; a new "
        "entry means either a spec gap worth recording or a response the "
        "port invented: added=%s removed=%s"
        % (
            {k: sorted(v) for k, v in extras.items() if UNDOCUMENTED_IN_CANONICAL.get(k) != v},
            {
                k: sorted(v)
                for k, v in UNDOCUMENTED_IN_CANONICAL.items()
                if extras.get(k) != v
            },
        )
    )
