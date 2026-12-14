"""DB-free pins for the quotas port (step 17 domain 5, 17f-3).

What the live A/B cannot hold on its own:

* the body schemas handed to Connexion's own validator are the canonical
  ``swagger.yaml`` ones, key order and integer bounds included;
* the pydantic bodies and the jsonschema verdict AGREE on pass/fail (bool is
  not a number, +-1e15 inclusive, NaN passes, null fails);
* ``codegen_payload`` IS legacy's ``QuotasPost``/``QuotasPut.from_dict(...)
  .to_dict()`` -- the int -> float coercion point (Q4);
* the control plane's constants and key derivations equal legacy's (A4(d)):
  the admission advisory key, the singleton key, the lease seconds, the
  ``api:<host>:<pid>`` owner, ``sanitize_json``, the Idempotency-Key cap and
  the Prefer parse;
* the admission / enqueue / transition WIRING, on a recording fake session:
  the lock only for a resource uuid, ``commit=not respond_async``, the async
  branch's one commit after the singleton lock, the sync three commits;
* the guard and the A4(f) set split.
"""

import asyncio
import json
import os
import socket

import pytest
import yaml

# MUST precede fabric_api imports: the pilot dependency group is opt-in.
pytest.importorskip("fastapi")

from sqlalchemy.sql.elements import TextClause  # noqa: E402

from fabric_api import main as pilot_main  # noqa: E402
from fabric_api.deps.auth import IdentityContext  # noqa: E402
from fabric_api.schemas import quotas as schemas  # noqa: E402
from fabric_api.services import operations as ops  # noqa: E402
from fabric_api.services import quotas as service  # noqa: E402
from fabric_api.validation import (  # noqa: E402
    OPERATION_BODY_SCHEMAS,
    OPERATION_QUERY_SCHEMAS,
    body_validation_verdict,
)
from swagger_server.database.models.operations import (  # noqa: E402
    EnumOperationStatus,
    FabricOperation,
)

_CANONICAL_SPEC = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "swagger", "swagger.yaml"
)


def _spec():
    with open(_CANONICAL_SPEC) as fh:
        return yaml.safe_load(fh)


# --- schemas -------------------------------------------------------------------


def test_body_schemas_are_the_canonical_ones_in_file_order():
    spec = _spec()
    schemas_ = spec["components"]["schemas"]
    bodies = spec["components"]["requestBodies"]
    for op_id, body_name, name in (
        ("quotas_post", "payload_quotas_post", "quotas_post"),
        ("quotas_uuid_put", "payload_quotas_put", "quotas_put"),
    ):
        assert json.dumps(OPERATION_BODY_SCHEMAS[op_id]) == json.dumps(
            schemas_[name]
        ), op_id
        ref = bodies[body_name]["content"]["application/json"]["schema"]["$ref"]
        assert ref.rsplit("/", 1)[-1] == name


def test_bounds_are_integers_and_equal_on_both_modules():
    for value in (schemas.NUMBER_MAXIMUM, schemas.NUMBER_MINIMUM):
        assert type(value) is int
    assert (schemas.NUMBER_MAXIMUM, schemas.NUMBER_MINIMUM) == (10**15, -(10**15))
    props = OPERATION_BODY_SCHEMAS["quotas_uuid_put"]["properties"]
    assert props["quota_used"]["maximum"] == schemas.NUMBER_MAXIMUM
    assert props["quota_used"]["minimum"] == schemas.NUMBER_MINIMUM


def test_quotas_get_query_schema_is_spec_order():
    spec = _spec()
    params = spec["paths"]["/quotas"]["get"]["parameters"]
    assert [name for name, _ in OPERATION_QUERY_SCHEMAS["quotas_get"]] == [
        p["name"] for p in params
    ]
    for (name, schema), param in zip(OPERATION_QUERY_SCHEMAS["quotas_get"], params):
        assert json.dumps(schema) == json.dumps(param["schema"]), name


_VALID_POST = {
    "project_uuid": "e0000000-0000-4000-8000-0000000000a2",
    "quota_limit": 100.0,
    "resource_type": "core",
    "resource_unit": "hours",
}

_NUMBER_CASES = [
    0,
    7,
    -5,
    1.5,
    0.0,
    -0.0,
    True,
    False,
    "6.5",
    None,
    [1],
    {"a": 1},
    10**15,
    -(10**15),
    10**15 + 1,
    -(10**15) - 1,
    1e15,
    1e16,
    1000000000000000.125,
    float("inf"),
    float("-inf"),
    float("nan"),
    10**400,
]


def _pydantic_ok(model, body) -> bool:
    try:
        model.model_validate(body)
        return True
    except Exception:
        return False


@pytest.mark.parametrize("field", ["quota_used", "quota_limit"])
@pytest.mark.parametrize("value", _NUMBER_CASES, ids=repr)
def test_pydantic_and_jsonschema_agree_on_numbers(field, value):
    for op_id, model, base in (
        ("quotas_uuid_put", schemas.QuotasPut, {}),
        ("quotas_post", schemas.QuotasPost, dict(_VALID_POST)),
    ):
        body = dict(base, **{field: value})
        raw = json.dumps(body).encode()
        _status, detail = body_validation_verdict(op_id, raw, "application/json")
        jsonschema_ok = detail == ""
        assert _pydantic_ok(model, json.loads(raw)) == jsonschema_ok, (op_id, value)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"project_uuid": 1},
        {"project_uuid": None},
        {"resource_type": {"name": "p4", "value": "P4"}},
        {"resource_unit": "hours", "uuid": "x", "created_at": "y"},
        [1, 2],
        None,
        "x",
    ],
    ids=repr,
)
def test_pydantic_and_jsonschema_agree_on_shapes(body):
    for op_id, model, base in (
        ("quotas_uuid_put", schemas.QuotasPut, {}),
        ("quotas_post", schemas.QuotasPost, dict(_VALID_POST)),
    ):
        data = dict(base, **body) if isinstance(body, dict) else body
        raw = json.dumps(data).encode()
        _status, detail = body_validation_verdict(op_id, raw, "application/json")
        if data is None:
            # "null" is the not-valid-JSON branch, refused either way
            assert detail
            continue
        assert _pydantic_ok(model, data) == (detail == ""), (op_id, data)
    # POST: each required field missing is refused by both
    for name in ("project_uuid", "quota_limit", "resource_type", "resource_unit"):
        data = {k: v for k, v in _VALID_POST.items() if k != name}
        _s, detail = body_validation_verdict(
            "quotas_post", json.dumps(data).encode(), "application/json"
        )
        assert detail == "'{0}' is a required property".format(name)
        assert not _pydantic_ok(schemas.QuotasPost, data)


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"quota_used": 7},
        {"quota_used": 7, "quota_limit": 60},
        {"quota_used": 6.5, "resource_type": "P4", "resource_unit": "Hours"},
        {"project_uuid": "e5", "quota_used": -1.5, "extra": 1},
        {"resource_type": ""},
    ],
    ids=repr,
)
def test_codegen_payload_is_legacy_from_dict_to_dict_for_put(data):
    from swagger_server.models.quotas_put import QuotasPut as LegacyPut

    legacy = LegacyPut.from_dict(data).to_dict()
    port = schemas.codegen_payload(schemas.QuotasPut.model_validate(data))
    assert port == legacy
    assert list(port) == list(legacy)
    assert [type(v) for v in port.values()] == [type(v) for v in legacy.values()]


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"quota_used": 2},
        {"quota_used": 2.5},
        {"quota_limit": 100},
        {"quota_limit": -0.0},
    ],
    ids=repr,
)
def test_codegen_payload_is_legacy_from_dict_to_dict_for_post(extra):
    from swagger_server.models.quotas_post import QuotasPost as LegacyPost

    data = dict(_VALID_POST, **extra)
    legacy = LegacyPost.from_dict(data).to_dict()
    port = schemas.codegen_payload(schemas.QuotasPost.model_validate(data))
    assert port == legacy and list(port) == list(legacy)
    assert [type(v) for v in port.values()] == [type(v) for v in legacy.values()]
    assert repr(port["quota_limit"]) == repr(legacy["quota_limit"])


# --- control-plane constants and keys ----------------------------------------------


def test_control_plane_constants_equal_legacy():
    from swagger_server.response_code import operations_utils as legacy
    from swagger_server.response_code import quotas_operations as legacy_q

    assert ops.OPERATIONS_ACTIVE_NAMESPACE == legacy.OPERATIONS_ACTIVE_NAMESPACE
    assert (
        ops.DEFAULT_OPERATION_LEASE_SECONDS
        == legacy.DEFAULT_OPERATION_LEASE_SECONDS
        == 300
    )
    assert ops._REDACT_KEY_MARKERS == legacy._REDACT_KEY_MARKERS
    assert ops.REDACTED == legacy.REDACTED
    assert ops.ACTIVE_STATUSES == legacy.ACTIVE_STATUSES
    assert ops.MAX_IDEMPOTENCY_KEY_LENGTH == legacy_q.MAX_IDEMPOTENCY_KEY_LENGTH == 255
    assert service.QUOTAS_JOB_TYPE == legacy_q.QUOTAS_JOB_TYPE
    assert service.OPERATIONS_RESOURCE_TYPE == legacy_q.OPERATIONS_RESOURCE_TYPE
    assert (
        service.OPERATION_TYPE_CREATE,
        service.OPERATION_TYPE_UPDATE,
        service.OPERATION_TYPE_DELETE,
    ) == (
        legacy_q.OPERATION_TYPE_CREATE,
        legacy_q.OPERATION_TYPE_UPDATE,
        legacy_q.OPERATION_TYPE_DELETE,
    )


@pytest.mark.parametrize(
    "resource_uuid",
    ["f6000000-0000-4000-8000-000000000041", "", "x\x1fy", "ünïcode"],
)
def test_admission_advisory_key_is_legacys(resource_uuid):
    from swagger_server.response_code import operations_utils as legacy

    assert ops.active_operation_advisory_key("quotas", resource_uuid) == (
        legacy.active_operation_advisory_key("quotas", resource_uuid)
    )


@pytest.mark.parametrize(
    "value",
    [
        None,
        {"quota_used": 1.0, "access_token": "s", "nested": [{"Cookie": 1, "ok": 2}]},
        {"x": "y" * 70000},
        {"project_uuid": None, "quota_limit": -0.0},
    ],
    ids=["none", "redact", "cap", "plain"],
)
def test_sanitize_json_is_legacys(value):
    from swagger_server.response_code import operations_utils as legacy

    assert ops.sanitize_json(value) == legacy.sanitize_json(value)


def test_lease_owner_is_api_host_pid():
    assert ops.api_lock_owner() == "api:{0}:{1}".format(
        socket.gethostname(), os.getpid()
    )


def test_location_reads_core_api_server_url(monkeypatch):
    monkeypatch.setenv("CORE_API_SERVER_URL", "https://core.example")
    assert ops.operation_location("abc") == "https://core.example/admin/operations/abc"


class _Req:
    def __init__(self, headers):
        self.headers = headers


@pytest.mark.parametrize(
    "headers, expected",
    [
        ({}, (None, False)),
        ({"Idempotency-Key": "  k  "}, ("k", False)),
        ({"Idempotency-Key": "   "}, (None, False)),
        ({"Prefer": "respond-async"}, (None, True)),
        ({"Prefer": "RESPOND-ASYNC, wait=10"}, (None, True)),
        ({"Prefer": "respond-async;wait=5"}, (None, False)),  # Q10
        ({"Prefer": "return=minimal"}, (None, False)),
    ],
)
def test_read_operation_headers_parity_cases(headers, expected):
    assert ops.read_operation_headers(_Req(headers)) == expected


def test_idempotency_key_cap_counts_characters_after_strip():
    assert not ops.idempotency_key_too_long(None)
    assert not ops.idempotency_key_too_long("k" * 255)
    assert ops.idempotency_key_too_long("k" * 256)


# --- wiring on a recording fake session --------------------------------------------


class _Result:
    def __init__(self, value):
        self._value = value

    def scalars(self):
        return self

    def first(self):
        return self._value

    def one_or_none(self):
        return self._value


class _FakeSession:
    """Records the transaction shape. Lookups find nothing (no replay, no
    active operation); a FOR UPDATE select on fabric_operations returns the
    admitted row when its status matches."""

    def __init__(self):
        self.calls = []
        self.added = []

    async def execute(self, stmt, params=None):
        if isinstance(stmt, TextClause):
            self.calls.append(("lock", params["key"]))
            return _Result(None)
        for_update = getattr(stmt, "_for_update_arg", None) is not None
        entity = stmt.column_descriptions[0]["entity"]
        if for_update and entity is FabricOperation:
            self.calls.append(("for_update",))
            ops_rows = [o for o in self.added if isinstance(o, FabricOperation)]
            return _Result(ops_rows[-1] if ops_rows else None)
        self.calls.append(("select", entity.__name__))
        return _Result(None)

    def add(self, obj):
        if isinstance(obj, FabricOperation) and obj.id is None:
            obj.id = 1
        self.added.append(obj)
        self.calls.append(("add", type(obj).__name__))

    async def flush(self):
        self.calls.append(("flush",))

    async def commit(self):
        self.calls.append(("commit",))

    async def rollback(self):
        self.calls.append(("rollback",))

    async def refresh(self, obj):
        self.calls.append(("refresh", type(obj).__name__))


def _run(coro):
    return asyncio.run(coro)


def _begin(resource_uuid, commit, key=None):
    session = _FakeSession()
    _run(
        ops.begin_operation(
            session,
            operation_type="quotas_update",
            resource_type="quotas",
            resource_uuid=resource_uuid,
            idempotency_key=key,
            request_json={"quota_used": 1.0},
            commit=commit,
        )
    )
    return session.calls


def test_post_admission_takes_no_lock():
    calls = _begin(None, commit=True, key="k")
    assert not [c for c in calls if c[0] == "lock"]
    assert calls[-1] == ("commit",)


def test_resource_admission_locks_between_the_two_replay_lookups():
    calls = _begin("q1", commit=True, key="k")
    key = ops.active_operation_advisory_key("quotas", "q1")
    assert calls == [
        ("select", "FabricOperation"),  # replay lookup before the lock
        ("lock", key),
        ("select", "FabricOperation"),  # replay lookup under the lock
        ("select", "FabricOperation"),  # active-operation check
        ("add", "FabricOperation"),
        ("commit",),  # sync: the commit releases the xact lock
    ]


def test_async_admission_flushes_without_commit():
    calls = _begin("q1", commit=False)
    assert calls[-1] == ("flush",)
    assert ("commit",) not in calls


class _Headers(dict):
    def get(self, key, default=None):
        for k, v in self.items():
            if k.lower() == key.lower():
                return v
        return default


def _producer(headers, resource_uuid="q1", executor=None, monkeypatch=None):
    session = _FakeSession()
    if executor is not None:
        monkeypatch.setitem(service._EXECUTORS, "quotas_update", executor)
    monkeypatch.setattr(
        service.responses,
        "success",
        lambda req, body, status_code=200: ("ok", status_code, body),
    )
    monkeypatch.setattr(
        service.responses,
        "error",
        lambda req, status, msg, details: ("err", status, details),
    )

    class _R:
        pass

    resp = _run(
        service.run_quota_operation(
            _Req(_Headers(headers)),
            session,
            operation_type="quotas_update",
            resource_uuid=resource_uuid,
            requested_by_uuid=None,
            payload={"quota_used": 1.0},
        )
    )
    return session, resp


def test_async_branch_is_one_commit_after_the_singleton_lock(monkeypatch):
    from swagger_server.database.job_queue_ops import singleton_advisory_key

    monkeypatch.setattr(
        service,
        "accepted_response",
        lambda req, uuid, status: ("accepted", uuid, status),
    )
    session, resp = _producer({"Prefer": "respond-async"}, monkeypatch=monkeypatch)
    operation = session.added[0]
    assert resp == ("accepted", operation.uuid, EnumOperationStatus.pending)
    calls = session.calls
    admit_key = ops.active_operation_advisory_key("quotas", "q1")
    job_key = singleton_advisory_key("quotas_operation", operation.uuid)
    assert calls == [
        ("lock", admit_key),
        ("select", "FabricOperation"),
        ("add", "FabricOperation"),
        ("flush",),  # the operation row, uncommitted, the admission lock held
        ("lock", job_key),  # the enqueue's blocking singleton lock, nested
        ("select", "JobQueue"),
        ("add", "JobQueue"),
        ("commit",),  # ONE commit: operation + job
        ("refresh", "FabricOperation"),  # legacy re-reads the status
    ]
    job = session.added[1]
    assert (job.job_type, job.payload_json, job.resource_key, job.max_attempts) == (
        "quotas_operation",
        {"operation_uuid": operation.uuid},
        operation.uuid,
        5,
    )


def test_sync_branch_is_three_commits_with_the_mutation_in_the_last(monkeypatch):
    async def executor(session, resource_uuid, payload):
        session.calls.append(("mutation", resource_uuid, payload))
        return {
            "results": [{"details": "x"}],
            "size": 1,
            "status": 200,
            "type": "no_content",
        }

    session, resp = _producer({}, executor=executor, monkeypatch=monkeypatch)
    operation = session.added[0]
    assert resp[0:2] == ("ok", 200)
    commits = [i for i, c in enumerate(session.calls) if c == ("commit",)]
    assert len(commits) == 3
    first, second, third = commits
    mutation = session.calls.index(("mutation", "q1", {"quota_used": 1.0}))
    # admission commit, then the lease commit, then mutation + terminal
    assert session.calls[first + 1] == ("for_update",)
    assert session.calls[second + 1] == ("refresh", "FabricOperation")
    assert second < mutation < third
    assert session.calls[third - 1] == ("flush",) and session.calls[third - 2] == (
        "for_update",
    )
    assert operation.status is EnumOperationStatus.succeeded
    assert operation.lock_owner is None and operation.lock_expires_at is None
    assert operation.result_json["http_status"] == 200


def test_sync_domain_error_rolls_back_then_records_failed(monkeypatch):
    async def executor(session, resource_uuid, payload):
        raise service.QuotaValidationError("Quotas: provide a valid resource_type")

    session, resp = _producer({}, executor=executor, monkeypatch=monkeypatch)
    operation = session.added[0]
    assert resp == ("err", 400, "Quotas: provide a valid resource_type")
    assert operation.status is EnumOperationStatus.failed
    assert operation.error_json == {
        "http_status": 400,
        "details": "Quotas: provide a valid resource_type",
    }
    tail = session.calls[-4:]
    assert tail == [("rollback",), ("for_update",), ("flush",), ("commit",)]


def test_long_key_is_refused_before_admission(monkeypatch):
    session, resp = _producer({"Idempotency-Key": "k" * 256}, monkeypatch=monkeypatch)
    assert resp == ("err", 400, "Quotas: Idempotency-Key exceeds 255 characters")
    assert session.calls == []


# --- the guard and the sets -----------------------------------------------------------


def test_guard_is_services_class_or_operator_role(monkeypatch):
    monkeypatch.setenv("COU_NAME_FACILITY_OPERATORS", "facility-operators")
    allowed = [
        IdentityContext(
            authenticated=True, source="token-services", token_class="services"
        ),
        IdentityContext(
            authenticated=True,
            source="cookie-vouch-proxy",
            role_names=["Facility-Operators"],
        ),
    ]
    denied = [
        IdentityContext(
            authenticated=True, source="token-readonly", token_class="readonly"
        ),
        IdentityContext(
            authenticated=True,
            source="token-storage-operator",
            token_class="storage_operator",
        ),
        IdentityContext(
            authenticated=True,
            source="cookie-vouch-proxy",
            role_names=["facility-viewers"],
        ),
        IdentityContext(authenticated=True, source="token-user"),
    ]
    assert all(service.may_access(i) for i in allowed)
    assert not any(service.may_access(i) for i in denied)
    assert service.requested_by(allowed[0]) is None


def test_deny_split_is_401_on_the_list_403_elsewhere():
    import inspect

    from fabric_api.routers import quotas as router

    assert "_denied(request, 401)" in inspect.getsource(router.quotas_get)
    for fn in (
        router.quotas_post,
        router.quotas_uuid_get,
        router.quotas_uuid_put,
        router.quotas_uuid_delete,
    ):
        assert "_denied(request, 403)" in inspect.getsource(fn), fn.__name__
    assert service.DENIED_DETAILS == (
        "Permission Denied: must be fabric service user or fabric facility operator"
    )


def test_enqueue_set_is_the_three_writes_inside_the_write_set():
    assert pilot_main.PORTED_ENQUEUE_OPERATION_IDS == {
        "quotas_post",
        "quotas_uuid_put",
        "quotas_uuid_delete",
    }
    assert (
        pilot_main.PORTED_ENQUEUE_OPERATION_IDS <= pilot_main.PORTED_WRITE_OPERATION_IDS
    )
    assert {"quotas_get", "quotas_uuid_get"} <= pilot_main.PORTED_OPERATION_IDS
    assert {"quotas_post", "quotas_uuid_put"} <= set(OPERATION_BODY_SCHEMAS)


def test_quota_shapes_serialize_floats_and_isoformat():
    from datetime import datetime, timezone

    from swagger_server.database.models.quotas import (
        EnumResourceTypes,
        EnumResourceUnits,
        FabricQuotas,
    )
    from swagger_server.response_code.quotas_core import quota_details_dict as legacy

    row = FabricQuotas()
    row.created_at = datetime(2026, 11, 1, 1, 2, 3, 4, tzinfo=timezone.utc)
    row.updated_at = datetime(2026, 11, 1, 1, 2, 3, 0, tzinfo=timezone.utc)
    row.project_uuid = "p"
    row.quota_limit = 0.1
    row.quota_used = 250.5
    row.resource_type = EnumResourceTypes.storage_nas
    row.resource_unit = EnumResourceUnits.hours
    row.uuid = "u"
    assert service.quota_details_dict(row) == legacy(row)
    assert json.dumps(service.quota_details_dict(row), sort_keys=True) == json.dumps(
        legacy(row), sort_keys=True
    )
