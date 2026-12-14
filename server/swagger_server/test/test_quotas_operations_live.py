"""API-level tests for the step 11c quotas operations producer, driven
through the REAL Connexion app against a real Postgres: sync mutations
record fabric_operations rows, Idempotency-Key replay returns the recorded
outcome, an active operation yields the first-ever 423, the legacy
duplicate-quota 500 is now a deterministic 409, and Prefer: respond-async
returns 202 + Location with the worker's job handler (driven in-process via
worker.process_one_job) executing the same mutation core.

Auth uses the step-6 static service tokens (no COmanage, no people rows).
Full schema is created/dropped on the target DB (quotas validation needs
the projects table). Skips cleanly unless QUOTAS_OPERATIONS_TEST_DSN is set::

    export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
    docker run --rm -d --name pg -e POSTGRES_PASSWORD="$PGPW" -p 5433:5432 postgres:17
    QUOTAS_OPERATIONS_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
        uv run pytest server/swagger_server/test/test_quotas_operations_live.py -q
"""

import json
import os
import shlex
from datetime import datetime, timezone
from uuid import uuid4

import pytest

_DSN = os.getenv("QUOTAS_OPERATIONS_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live quotas-operations test requires QUOTAS_OPERATIONS_TEST_DSN (a reachable Postgres)",
)

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_THIS_DIR)))

_SERVICES_TOKEN = "test-services-token-11c"
_READONLY_TOKEN = "test-readonly-token-11c"


def _load_env_template():
    """Seed os.environ from env.template without overwriting anything set."""
    path = os.path.join(_REPO_ROOT, "env.template")
    with open(path) as fh:
        for raw in fh:
            try:
                parts = shlex.split(raw, comments=True)
            except ValueError:
                continue
            if len(parts) != 2 or parts[0] != "export" or "=" not in parts[1]:
                continue
            key, _, value = parts[1].partition("=")
            os.environ.setdefault(key, value)


def _configure_environment():
    from sqlalchemy.engine import make_url

    url = make_url(_DSN)
    _load_env_template()
    os.environ["POSTGRES_USER"] = url.username or "postgres"
    os.environ["POSTGRES_PASSWORD"] = url.password or ""
    os.environ["POSTGRES_SERVER"] = url.host or "127.0.0.1"
    os.environ["POSTGRES_PORT"] = str(url.port or 5432)
    os.environ["POSTGRES_DB"] = url.database or "postgres"
    os.environ["SERVICES_AUTHORIZATION_TOKEN"] = _SERVICES_TOKEN
    os.environ["READONLY_AUTHORIZATION_TOKEN"] = _READONLY_TOKEN
    os.environ["ANSIBLE_AUTHORIZATION_TOKEN"] = "test-ansible-token-unused"


@pytest.fixture(scope="module")
def api():
    """(flask_app, db) with the full schema on the target DB."""
    _configure_environment()

    from swagger_server.__main__ import app as flask_app
    from swagger_server.database.db import db

    with flask_app.app_context():
        db.Model.metadata.drop_all(bind=db.engine)  # a prior aborted run
        db.Model.metadata.create_all(bind=db.engine)
    yield flask_app, db
    with flask_app.app_context():
        db.session.rollback()
        db.Model.metadata.drop_all(bind=db.engine)


@pytest.fixture()
def project(api):
    """A clean slate (quotas/operations/jobs) plus one target project."""
    flask_app, db = api
    from swagger_server.database.models.job_queue import JobQueue
    from swagger_server.database.models.operations import FabricOperation
    from swagger_server.database.models.projects import FabricProjects
    from swagger_server.database.models.quotas import FabricQuotas

    with flask_app.app_context():
        db.session.query(JobQueue).delete()
        db.session.query(FabricOperation).delete()
        db.session.query(FabricQuotas).delete()
        db.session.query(FabricProjects).delete()
        fab_project = FabricProjects(
            uuid=str(uuid4()),
            name="Live 11c Project",
            description="quotas operations live test",
            facility="FABRIC",
            created=datetime.now(timezone.utc),
        )
        db.session.add(fab_project)
        db.session.commit()
        project_uuid = fab_project.uuid
    return project_uuid


def _get_json(response):
    return json.loads(response.data)


def _services_headers(**extra):
    headers = {"Authorization": "Bearer {0}".format(_SERVICES_TOKEN)}
    headers.update(extra)
    return headers


def _create_body(project_uuid, resource_type="core"):
    return {
        "project_uuid": project_uuid,
        "quota_limit": 100.0,
        "quota_used": 0.0,
        "resource_type": resource_type,
        "resource_unit": "hours",
    }


def _operations(db, **filters):
    from swagger_server.database.models.operations import FabricOperation

    db.session.expire_all()
    query = FabricOperation.query
    if filters:
        query = query.filter_by(**filters)
    return query.order_by(FabricOperation.id.asc()).all()


def _quotas(db):
    from swagger_server.database.models.quotas import FabricQuotas

    db.session.expire_all()
    return FabricQuotas.query.order_by(FabricQuotas.id.asc()).all()


def _jobs(db):
    from swagger_server.database.models.job_queue import JobQueue

    db.session.expire_all()
    return JobQueue.query.order_by(JobQueue.id.asc()).all()


def _run_one_job(flask_app):
    from swagger_server import worker

    return worker.process_one_job(flask_app, "test-worker:1")


# ---------------------------------------------------------------------------
# AuthN (writers unchanged: 401 before the handler)
# ---------------------------------------------------------------------------


def test_quotas_writers_require_authentication(api, project):
    flask_app, _db = api
    client = flask_app.test_client()
    assert client.post("/quotas", json=_create_body(project)).status_code == 401
    assert client.put("/quotas/nope", json={"quota_limit": 1.0}).status_code == 401
    assert client.delete("/quotas/nope").status_code == 401


# ---------------------------------------------------------------------------
# Sync default (200 contract unchanged; operations recorded)
# ---------------------------------------------------------------------------


def test_sync_create_records_succeeded_operation(api, project):
    flask_app, db = api
    client = flask_app.test_client()

    response = client.post(
        "/quotas", json=_create_body(project), headers=_services_headers()
    )
    assert response.status_code == 200
    body = _get_json(response)
    assert body["type"] == "quotas.details"
    (quota,) = body["results"]
    assert quota["project_uuid"] == project
    assert quota["resource_type"]["name"] == "core"

    with flask_app.app_context():
        (operation,) = _operations(db, operation_type="quotas_create")
        assert operation.status.name == "succeeded"
        assert operation.resource_type == "quotas"
        assert operation.resource_uuid is None  # creates never backfill (11a rule)
        assert operation.result_json["http_status"] == 200
        assert operation.result_json["response_body"] == body
        assert operation.lock_owner is None  # lease released on completion
        (fab_quota,) = _quotas(db)
        assert fab_quota.uuid == quota["uuid"]


def test_sync_update_and_delete_record_operations(api, project):
    flask_app, db = api
    client = flask_app.test_client()
    created = _get_json(
        client.post("/quotas", json=_create_body(project), headers=_services_headers())
    )["results"][0]

    updated = client.put(
        "/quotas/{0}".format(created["uuid"]),
        json={"quota_limit": 250.0},
        headers=_services_headers(),
    )
    assert updated.status_code == 200
    assert _get_json(updated)["type"] == "no_content"

    delete_headers = _services_headers(**{"Idempotency-Key": "delete-key-1"})
    deleted = client.delete(
        "/quotas/{0}".format(created["uuid"]), headers=delete_headers
    )
    assert deleted.status_code == 200
    replay = client.delete(
        "/quotas/{0}".format(created["uuid"]), headers=delete_headers
    )
    assert replay.status_code == 200
    assert _get_json(replay) == _get_json(deleted)

    with flask_app.app_context():
        (update_op,) = _operations(db, operation_type="quotas_update")
        (delete_op,) = _operations(db, operation_type="quotas_delete")
        assert update_op.status.name == "succeeded"
        assert update_op.resource_uuid == created["uuid"]
        assert delete_op.status.name == "succeeded"
        assert _quotas(db) == []


def test_duplicate_create_is_deterministic_409(api, project):
    flask_app, db = api
    client = flask_app.test_client()
    first = client.post(
        "/quotas", json=_create_body(project), headers=_services_headers()
    )
    assert first.status_code == 200

    duplicate = client.post(
        "/quotas", json=_create_body(project), headers=_services_headers()
    )
    assert duplicate.status_code == 409  # legacy: 500 via bare except, then 400 while the spec had no 409
    assert "already exists" in _get_json(duplicate)["errors"][0]["details"]

    with flask_app.app_context():
        operations = _operations(db, operation_type="quotas_create")
        assert [op.status.name for op in operations] == ["succeeded", "failed"]
        assert operations[1].error_json["http_status"] == 409
        assert len(_quotas(db)) == 1


def test_prevalidation_never_mints_operations(api, project):
    flask_app, db = api
    client = flask_app.test_client()

    bad_type = _create_body(project, resource_type="warp-drive")
    assert (
        client.post("/quotas", json=bad_type, headers=_services_headers()).status_code
        == 400
    )
    bad_project = _create_body(str(uuid4()))
    assert (
        client.post(
            "/quotas", json=bad_project, headers=_services_headers()
        ).status_code
        == 404
    )
    with flask_app.app_context():
        assert _operations(db) == []


# ---------------------------------------------------------------------------
# Idempotency-Key replay
# ---------------------------------------------------------------------------


def test_idempotency_key_replay_returns_original_outcome(api, project):
    flask_app, db = api
    client = flask_app.test_client()
    headers = _services_headers(**{"Idempotency-Key": "create-key-1"})

    first = client.post("/quotas", json=_create_body(project), headers=headers)
    assert first.status_code == 200
    replay = client.post("/quotas", json=_create_body(project), headers=headers)
    assert replay.status_code == 200
    assert _get_json(replay) == _get_json(first)  # same body, same quota uuid

    with flask_app.app_context():
        assert len(_operations(db, operation_type="quotas_create")) == 1
        assert len(_quotas(db)) == 1


def test_failed_outcome_replays_recorded_error(api, project):
    flask_app, db = api
    client = flask_app.test_client()
    client.post("/quotas", json=_create_body(project), headers=_services_headers())

    headers = _services_headers(**{"Idempotency-Key": "dup-key-1"})
    duplicate = client.post("/quotas", json=_create_body(project), headers=headers)
    assert duplicate.status_code == 409
    replay = client.post("/quotas", json=_create_body(project), headers=headers)
    assert replay.status_code == 409
    assert _get_json(replay) == _get_json(duplicate)

    with flask_app.app_context():
        operations = _operations(db, idempotency_key="dup-key-1")
        assert [op.status.name for op in operations] == ["failed"]


# ---------------------------------------------------------------------------
# Active-operation conflict (the first cors_423 caller)
# ---------------------------------------------------------------------------


def test_active_operation_yields_423_until_worker_executes(api, project):
    flask_app, db = api
    client = flask_app.test_client()
    created = _get_json(
        client.post("/quotas", json=_create_body(project), headers=_services_headers())
    )["results"][0]

    accepted = client.put(
        "/quotas/{0}".format(created["uuid"]),
        json={"quota_limit": 500.0},
        headers=_services_headers(Prefer="respond-async"),
    )
    assert accepted.status_code == 202

    blocked = client.put(
        "/quotas/{0}".format(created["uuid"]),
        json={"quota_limit": 999.0},
        headers=_services_headers(),
    )
    assert blocked.status_code == 423
    details = _get_json(blocked)["errors"][0]["details"]
    assert "active operation" in details

    assert _run_one_job(flask_app) is True
    with flask_app.app_context():
        (operation,) = _operations(db, operation_type="quotas_update")
        assert operation.status.name == "succeeded"
        (fab_quota,) = _quotas(db)
        assert fab_quota.quota_limit == 500.0

    unblocked = client.put(
        "/quotas/{0}".format(created["uuid"]),
        json={"quota_limit": 750.0},
        headers=_services_headers(),
    )
    assert unblocked.status_code == 200


# ---------------------------------------------------------------------------
# Prefer: respond-async (202 + Location; worker executes the same core)
# ---------------------------------------------------------------------------


def test_async_create_202_then_worker_executes(api, project):
    flask_app, db = api
    client = flask_app.test_client()
    headers = _services_headers(
        Prefer="respond-async", **{"Idempotency-Key": "async-key-1"}
    )

    accepted = client.post("/quotas", json=_create_body(project), headers=headers)
    assert accepted.status_code == 202
    location = accepted.headers["Location"]
    assert "/admin/operations/" in location
    operation_uuid = location.rsplit("/", 1)[-1]

    with flask_app.app_context():
        (operation,) = _operations(db, operation_type="quotas_create")
        assert operation.uuid == operation_uuid
        assert operation.status.name == "pending"
        (job,) = _jobs(db)
        assert job.job_type == "quotas_operation"
        assert job.payload_json == {"operation_uuid": operation_uuid}
        assert _quotas(db) == []

    # a retry of the same request while in flight replays as 202 + Location
    retry = client.post("/quotas", json=_create_body(project), headers=headers)
    assert retry.status_code == 202
    assert retry.headers["Location"] == location
    with flask_app.app_context():
        assert len(_jobs(db)) == 1  # replay does not duplicate the job

    assert _run_one_job(flask_app) is True
    with flask_app.app_context():
        (operation,) = _operations(db, operation_type="quotas_create")
        assert operation.status.name == "succeeded"
        (fab_quota,) = _quotas(db)
        assert (
            operation.result_json["response_body"]["results"][0]["uuid"]
            == fab_quota.uuid
        )

    # once executed, the same Idempotency-Key replays the captured 200 body
    replay = client.post("/quotas", json=_create_body(project), headers=headers)
    assert replay.status_code == 200
    assert _get_json(replay)["results"][0]["uuid"] == fab_quota.uuid


def test_cancel_before_execution_prevents_the_mutation(api, project):
    flask_app, db = api
    client = flask_app.test_client()
    created = _get_json(
        client.post("/quotas", json=_create_body(project), headers=_services_headers())
    )["results"][0]
    delete_headers = _services_headers(
        Prefer="respond-async", **{"Idempotency-Key": "cancel-delete-key-1"}
    )

    accepted = client.delete(
        "/quotas/{0}".format(created["uuid"]),
        headers=delete_headers,
    )
    assert accepted.status_code == 202
    operation_uuid = accepted.headers["Location"].rsplit("/", 1)[-1]

    cancelled = client.post(
        "/admin/operations/{0}/cancel".format(operation_uuid),
        headers=_services_headers(),
    )
    assert cancelled.status_code == 200
    replay = client.delete(
        "/quotas/{0}".format(created["uuid"]),
        headers=_services_headers(**{"Idempotency-Key": "cancel-delete-key-1"}),
    )
    assert replay.status_code == 400
    assert "new Idempotency-Key" in _get_json(replay)["errors"][0]["details"]

    # the job still runs, but the guarded start refuses a cancelled record
    assert _run_one_job(flask_app) is True
    with flask_app.app_context():
        (operation,) = _operations(db, operation_type="quotas_delete")
        assert operation.status.name == "cancelled"
        assert len(_quotas(db)) == 1  # the quota survived
        (job,) = _jobs(db)
        assert job.status.name == "succeeded"


# ---------------------------------------------------------------------------
# Step 17f-1: legacy fixes pinned before the port (parity-cases Q1/Q2/Q4/Q5)
# ---------------------------------------------------------------------------


def _extra_project(db, name):
    from swagger_server.database.models.projects import FabricProjects

    fab_project = FabricProjects(
        uuid=str(uuid4()),
        name=name,
        description="quotas 17f-1 live test",
        facility="FABRIC",
        created=datetime.now(timezone.utc),
    )
    db.session.add(fab_project)
    db.session.commit()
    return fab_project.uuid


def _list_uuids(client, query=""):
    response = client.get("/quotas{0}".format(query), headers=_services_headers())
    assert response.status_code == 200
    return [row["uuid"] for row in _get_json(response)["results"]]


def test_q1_global_list_order_survives_heap_moves_and_paging(api, project):
    """Q1: rows tied on resource_type come back in id order, on the
    PRODUCTION list query, after the heap has been rearranged."""
    from sqlalchemy import text

    flask_app, db = api
    client = flask_app.test_client()
    with flask_app.app_context():
        projects = [project] + [
            _extra_project(db, "Live 17f-1 Project {0}".format(n)) for n in range(4)
        ]
    for project_uuid in projects:
        created = client.post(
            "/quotas", json=_create_body(project_uuid), headers=_services_headers()
        )
        assert created.status_code == 200

    with flask_app.app_context():
        by_id = [quota.uuid for quota in _quotas(db)]
        ids = [quota.id for quota in _quotas(db)]
        # no-op updates write new row versions: the oldest rows move to the
        # end of the heap, so an unordered tie no longer reads in id order
        db.session.execute(
            text("UPDATE quotas SET quota_used = quota_used WHERE id IN (:a, :b)"),
            {"a": ids[0], "b": ids[2]},
        )
        db.session.commit()
        heap = [
            row[0] for row in db.session.execute(text("SELECT uuid FROM quotas"))
        ]
        db.session.rollback()
    # the proof is only as good as the churn: the heap must really differ
    assert heap != by_id

    assert _list_uuids(client, "?limit=5") == by_id
    paged = []
    for offset in range(5):
        paged += _list_uuids(client, "?limit=1&offset={0}".format(offset))
    assert paged == by_id
    assert _list_uuids(client, "?limit=2&offset=2") == by_id[2:4]


def test_q1_project_filtered_list_is_in_enum_declaration_order(api, project):
    """Pins the sort key's meaning, not the id tiebreak. Within one project a
    tie on resource_type cannot exist: the unique key is (project, type,
    unit) and the unit enum has one member. The filtered query's tiebreak is
    pinned by the AST test only."""
    flask_app, db = api
    client = flask_app.test_client()
    for resource_type in ("ram", "core", "disk"):
        created = client.post(
            "/quotas",
            json=_create_body(project, resource_type=resource_type),
            headers=_services_headers(),
        )
        assert created.status_code == 200
    response = client.get(
        "/quotas?project_uuid={0}".format(project), headers=_services_headers()
    )
    assert response.status_code == 200
    # the DB enum's declaration order, not alphabetical: core, disk, ..., ram
    assert [row["resource_type"]["name"] for row in _get_json(response)["results"]] == [
        "core",
        "disk",
        "ram",
    ]


def test_q2_put_conflict_names_the_attempted_values(api, project):
    """Q2: the 409 names what the PUT asked for, not the row's old values."""
    flask_app, db = api
    client = flask_app.test_client()
    uuids = {}
    for resource_type in ("core", "ram"):
        created = client.post(
            "/quotas",
            json=_create_body(project, resource_type=resource_type),
            headers=_services_headers(),
        )
        assert created.status_code == 200
        uuids[resource_type] = _get_json(created)["results"][0]["uuid"]

    conflict = client.put(
        "/quotas/{0}".format(uuids["ram"]),
        json={"resource_type": "core"},
        headers=_services_headers(),
    )
    assert conflict.status_code == 409
    details = _get_json(conflict)["errors"][0]["details"]
    assert "resource_type = 'core'" in details
    assert "'ram'" not in details
    with flask_app.app_context():
        (operation,) = _operations(db, operation_type="quotas_update")
        assert operation.status.name == "failed"
        assert operation.error_json["details"] == details
        assert sorted(quota.resource_type.name for quota in _quotas(db)) == [
            "core",
            "ram",
        ]


def test_q2_project_move_conflict_names_the_target_project(api, project):
    """Every part of the key is the attempted one, not only the type."""
    flask_app, db = api
    client = flask_app.test_client()
    with flask_app.app_context():
        other = _extra_project(db, "Live 17f-1 Move Target")
    uuids = {}
    for project_uuid in (project, other):
        created = client.post(
            "/quotas", json=_create_body(project_uuid), headers=_services_headers()
        )
        assert created.status_code == 200
        uuids[project_uuid] = _get_json(created)["results"][0]["uuid"]

    conflict = client.put(
        "/quotas/{0}".format(uuids[project]),
        json={"project_uuid": other},
        headers=_services_headers(),
    )
    assert conflict.status_code == 409
    assert _get_json(conflict)["errors"][0]["details"] == (
        "Quotas: a quota for project_uuid = '{0}' with resource_type = 'core' "
        "and resource_unit = 'hours' already exists".format(other)
    )


def test_q4_integer_json_numbers_are_applied_on_put(api, project):
    """Q4: an integer JSON number is coerced to float by the codegen model
    BEFORE the executor's isinstance(float) test, so it is applied."""
    flask_app, db = api
    client = flask_app.test_client()
    created = client.post(
        "/quotas", json=_create_body(project), headers=_services_headers()
    )
    uuid = _get_json(created)["results"][0]["uuid"]

    updated = client.put(
        "/quotas/{0}".format(uuid),
        json={"quota_used": 7, "quota_limit": 250},
        headers=_services_headers(),
    )
    assert updated.status_code == 200
    with flask_app.app_context():
        (quota,) = _quotas(db)
        assert (quota.quota_used, quota.quota_limit) == (7.0, 250.0)
        (operation,) = _operations(db, operation_type="quotas_update")
        assert operation.request_json["quota_used"] == 7.0
        assert isinstance(operation.request_json["quota_used"], float)


@pytest.mark.parametrize("length", [256, 6400])
def test_q5_oversized_idempotency_key_is_a_400_on_every_writer(api, project, length):
    """Q5: a key past the cap is refused before admission (it was a 500 from
    the btree row limit at ~2.7 kB) and leaves no operation behind."""
    flask_app, db = api
    client = flask_app.test_client()
    created = client.post(
        "/quotas", json=_create_body(project), headers=_services_headers()
    )
    uuid = _get_json(created)["results"][0]["uuid"]
    # random hex: a repeated character compresses under the btree limit and
    # never reproduced the 500
    key = os.urandom(length).hex()[:length]
    long_key = _services_headers(**{"Idempotency-Key": key})

    responses = [
        client.post(
            "/quotas", json=_create_body(project, resource_type="ram"), headers=long_key
        ),
        client.put(
            "/quotas/{0}".format(uuid), json={"quota_used": 1.5}, headers=long_key
        ),
        client.delete("/quotas/{0}".format(uuid), headers=long_key),
    ]
    for response in responses:
        assert response.status_code == 400
        assert (
            "Idempotency-Key" in _get_json(response)["errors"][0]["details"]
        )
    # async is refused the same way: nothing is admitted, nothing is enqueued
    accepted = client.put(
        "/quotas/{0}".format(uuid),
        json={"quota_used": 1.5},
        headers=_services_headers(
            Prefer="respond-async", **{"Idempotency-Key": key}
        ),
    )
    assert accepted.status_code == 400
    with flask_app.app_context():
        assert [op.operation_type for op in _operations(db)] == ["quotas_create"]
        (quota,) = _quotas(db)
        assert quota.quota_used == 0.0
        assert _jobs(db) == []


def test_q5_key_at_the_cap_is_admitted_and_replays(api, project):
    flask_app, db = api
    client = flask_app.test_client()
    at_cap = _services_headers(**{"Idempotency-Key": "k" * 255})
    first = client.post("/quotas", json=_create_body(project), headers=at_cap)
    assert first.status_code == 200
    replay = client.post("/quotas", json=_create_body(project), headers=at_cap)
    assert replay.status_code == 200
    assert _get_json(replay) == _get_json(first)
    with flask_app.app_context():
        (operation,) = _operations(db, operation_type="quotas_create")
        assert len(operation.idempotency_key) == 255




# ---------------------------------------------------------------------------
# Step 17f-1: number edges (parity-cases Q19/Q20/Q21, ruled 2026-11-19).
# The request numbers are bounded at +-1e15 in swagger.yaml; these pin the
# bound, its exact 400 text, and NaN, the one edge left frozen for the port.
# ---------------------------------------------------------------------------


def _raw(headers=None):
    merged = {"Content-Type": "application/json"}
    merged.update(headers or {})
    return merged


def _one_quota(client, project_uuid):
    created = client.post(
        "/quotas", json=_create_body(project_uuid), headers=_services_headers()
    )
    assert created.status_code == 200
    return _get_json(created)["results"][0]["uuid"]


_HUGE_INT = "1" + "0" * 400  # an integer literal past the float range
_BOUND = 10**15  # swagger.yaml: maximum / minimum on the four request numbers
_CALLERS = pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer " + _READONLY_TOKEN}, _services_headers()],
    ids=["anonymous", "readonly", "services"],
)


@_CALLERS
@pytest.mark.parametrize(
    "literal, phrase",
    [
        # jsonschema elides a long instance, taking the comparison text with
        # it: the body is a fixed 384 bytes and never echoes the 400 digits.
        (_HUGE_INT, "0000..."),
        ("-" + _HUGE_INT, "0000..."),
        ("1e400", "inf is greater than the maximum of 1000000000000000"),
        ("Infinity", "inf is greater than the maximum of 1000000000000000"),
        ("-Infinity", "-inf is less than the minimum of -1000000000000000"),
        ("1e16", "1e+16 is greater than the maximum of 1000000000000000"),
        (str(_BOUND + 1), "is greater than the maximum of 1000000000000000"),
        (str(-_BOUND - 1), "is less than the minimum of -1000000000000000"),
        # the next float above the bound; a literal nearer than .0625 parses
        # to exactly 1e15 and is admitted
        ("1000000000000000.125", "is greater than the maximum of 1000000000000000"),
        ("-1000000000000000.125", "is less than the minimum of -1000000000000000"),
    ],
    ids=[
        "huge-int", "huge-negative-int", "1e400", "Infinity", "-Infinity",
        "1e16", "bound+1", "-bound-1", "next-float-up", "next-float-down",
    ],
)
@pytest.mark.parametrize("field", ["quota_used", "quota_limit"])
def test_q19_number_past_the_bound_is_a_400_before_auth(
    api, project, headers, literal, phrase, field
):
    """Q19, closed by ruling (2026-11-19, option 1). The four request number
    fields carry maximum / minimum of +-1e15 in swagger.yaml, so Connexion's
    body validation answers 400 BEFORE the auth decorator, for every caller,
    like any other schema violation. Before the bound an integer past the
    float range raised OverflowError out of the WSGI app (no body at all),
    and the infinities reached the admission INSERT and answered 500 (the
    non-NaN half of Q21)."""
    flask_app, db = api
    client = flask_app.test_client()
    uuid = _one_quota(client, project)

    refused = client.put(
        "/quotas/{0}".format(uuid),
        data='{{"{0}": {1}}}'.format(field, literal),
        headers=_raw(headers),
    )
    assert refused.status_code == 400
    details = _get_json(refused)["errors"][0]["details"]
    assert phrase in details
    assert _HUGE_INT not in details
    if "..." not in phrase:
        # the whole tail, so a bound written as a float (1e15 -> "...0.0")
        # or moved by one ulp shows up as a byte difference
        assert details.endswith("{0} - '{1}'".format(phrase, field))

    body = _create_body(project, resource_type="ram")
    body["quota_used"] = 1.25
    marked = json.dumps({k: ("@@" if k == field else v) for k, v in body.items()})
    refused = client.post(
        "/quotas", data=marked.replace('"@@"', literal), headers=_raw(headers)
    )
    assert refused.status_code == 400
    assert phrase in _get_json(refused)["errors"][0]["details"]

    with flask_app.app_context():
        db.session.rollback()
        assert [op.operation_type for op in _operations(db)] == ["quotas_create"]
        (quota,) = _quotas(db)
        assert (quota.quota_used, quota.quota_limit) == (0.0, 100.0)


@pytest.mark.parametrize(
    "literal",
    ["1e15", "1000000000000000", "-1e15", "-1000000000000000", "999999999999999.9"],
)
@pytest.mark.parametrize("field", ["quota_used", "quota_limit"])
def test_q19_the_bound_is_inclusive_and_the_value_is_applied(
    api, project, literal, field
):
    """The bound itself is admitted, and it is applied: 1e15 sits below the
    point (1e16) where Python stops writing an integral float with a ".0",
    so the JSONB round trip still hands the executor a float (see Q20)."""
    flask_app, db = api
    client = flask_app.test_client()
    uuid = _one_quota(client, project)
    path = "/quotas/{0}".format(uuid)
    body = '{{"{0}": {1}}}'.format(field, literal)

    assert client.put(path, data=body, headers=_raw()).status_code == 401
    updated = client.put(path, data=body, headers=_raw(_services_headers()))
    assert updated.status_code == 200
    with flask_app.app_context():
        (quota,) = _quotas(db)
        (operation,) = _operations(db, operation_type="quotas_update")
        assert operation.status.name == "succeeded"
        assert isinstance(operation.request_json[field], float)
        assert getattr(quota, field) == float(literal)


def test_q19_post_at_the_bound_is_applied_and_answers_with_a_float(api, project):
    flask_app, db = api
    client = flask_app.test_client()
    created = client.post(
        "/quotas",
        data=json.dumps(_create_body(project)).replace("100.0", "1e15"),
        headers=_raw(_services_headers()),
    )
    assert created.status_code == 200
    assert b'"quota_limit": 1000000000000000.0' in created.data
    with flask_app.app_context():
        (quota,) = _quotas(db)
        assert quota.quota_limit == 1e15


@pytest.mark.parametrize("field", ["quota_used", "quota_limit"])
def test_q21_nan_is_a_500_after_auth(api, project, field):
    """Q21, what is left of it: NaN compares false against both bounds, so
    the schema admits it. The admission INSERT of request_json (JSONB) then
    refuses it and the handler's bare except answers the generic CORS 500.
    Nothing is committed. Unauthorized callers never reach it: they get
    their 401/403. Frozen as a named deviation for the port."""
    flask_app, db = api
    http_client = flask_app.test_client()
    uuid = _one_quota(http_client, project)
    body = '{{"{0}": NaN}}'.format(field)
    path = "/quotas/{0}".format(uuid)

    assert http_client.put(path, data=body, headers=_raw()).status_code == 401
    readonly = _raw({"Authorization": "Bearer " + _READONLY_TOKEN})
    assert http_client.put(path, data=body, headers=readonly).status_code == 403

    refused = http_client.put(path, data=body, headers=_raw(_services_headers()))
    assert refused.status_code == 500
    assert _get_json(refused)["errors"][0]["details"] == (
        "An internal server error occurred."
    )
    with flask_app.app_context():
        assert [op.operation_type for op in _operations(db)] == ["quotas_create"]
        (quota,) = _quotas(db)
        assert (quota.quota_used, quota.quota_limit) == (0.0, 100.0)

    create = _create_body(project, resource_type="ram")
    create["quota_used"] = 1.25
    marked = json.dumps({k: ("@@" if k == field else v) for k, v in create.items()})
    refused = http_client.post(
        "/quotas",
        data=marked.replace('"@@"', "NaN"),
        headers=_raw(_services_headers()),
    )
    assert refused.status_code == 500
    assert _get_json(refused)["errors"][0]["details"] == (
        "An internal server error occurred."
    )
    with flask_app.app_context():
        db.session.rollback()
        assert [op.operation_type for op in _operations(db)] == ["quotas_create"]
        assert len(_quotas(db)) == 1


@pytest.mark.parametrize(
    "literal",
    ["9999999999999998.0", "1e16", "1e+22", "1" + "0" * 16, "1.5e16"],
)
def test_q20_range_is_refused_before_it_can_be_dropped(api, project, literal):
    """Q20 was: an integral float at or above 1e16 is serialized without a
    decimal point, JSONB hands it back as an int, the executor's
    isinstance(float) test skips it, and the PUT answers 200 "successfully
    updated" over an unchanged row. The executor still works that way; the
    +-1e15 bound keeps every such value out, so it is unreachable over HTTP.
    """
    flask_app, db = api
    client = flask_app.test_client()
    uuid = _one_quota(client, project)
    refused = client.put(
        "/quotas/{0}".format(uuid),
        data='{{"quota_used": {0}}}'.format(literal),
        headers=_raw(_services_headers()),
    )
    assert refused.status_code == 400
    with flask_app.app_context():
        assert _operations(db, operation_type="quotas_update") == []
        (quota,) = _quotas(db)
        assert quota.quota_used == 0.0
