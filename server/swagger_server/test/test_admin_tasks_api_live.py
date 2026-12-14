"""API-level tests for the step 8c-2 /admin/tasks + /admin/task-runs operations,
driven through the REAL Connexion app (spec routing, parameter validation, the
login_or_token_required gate, and the response_code handlers) against a real
Postgres.

Auth is exercised with the step-6 static service tokens, which need no COmanage
and no people tables:

  * no credentials      -> 401 from login_or_token_required
  * READONLY bearer     -> 403 from the in-body facility-operator/services gate
  * SERVICES bearer     -> authorized (operator-equivalent)

Skips cleanly unless a reachable DSN is provided; reuses the JOB_QUEUE_TEST_DSN
gate (the run-now producer writes job_queue). Environment for the app import is
seeded from env.template with the DSN's Postgres coordinates and throwaway
static tokens overriding the placeholders. Creates ONLY the task_definitions /
task_runs / job_queue tables on the target DB and drops them on teardown::

    export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
    docker run --rm -d --name pg -e POSTGRES_PASSWORD="$PGPW" -p 5433:5432 postgres:17
    JOB_QUEUE_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
        uv run pytest server/swagger_server/test/test_admin_tasks_api_live.py -q
"""

import json
import os
import shlex

import pytest

_DSN = os.getenv("JOB_QUEUE_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live admin-tasks API test requires JOB_QUEUE_TEST_DSN (a reachable Postgres)",
)

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_THIS_DIR)))

_SERVICES_TOKEN = "test-services-token-8c2"
_READONLY_TOKEN = "test-readonly-token-8c2"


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
    # never let the remaining static token collide with the test tokens
    os.environ["ANSIBLE_AUTHORIZATION_TOKEN"] = "test-ansible-token-unused"


@pytest.fixture(scope="module")
def api():
    """(flask_app, db) with the admin task tables created on the target DB."""
    _configure_environment()

    from swagger_server.__main__ import app as flask_app
    from swagger_server.database.db import db
    from swagger_server.database.models.job_queue import JobQueue
    from swagger_server.database.models.tasks import TaskDefinition, TaskRun
    from sqlalchemy import text

    def _drop():
        JobQueue.__table__.drop(bind=db.engine, checkfirst=True)
        TaskRun.__table__.drop(bind=db.engine, checkfirst=True)
        TaskDefinition.__table__.drop(bind=db.engine, checkfirst=True)
        db.session.execute(text("DROP TYPE IF EXISTS enumjobstatus"))
        db.session.execute(text("DROP TYPE IF EXISTS enumtaskrunstatus"))
        db.session.execute(text("DROP TYPE IF EXISTS enumtaskschedulekind"))
        db.session.commit()

    with flask_app.app_context():
        _drop()  # clean slate in case a prior run aborted mid-way
        TaskDefinition.__table__.create(bind=db.engine)
        TaskRun.__table__.create(bind=db.engine)
        JobQueue.__table__.create(bind=db.engine)
    yield flask_app, db
    with flask_app.app_context():
        _drop()


def _seed(db):
    """Three definitions (SKE first alphabetically last) and three SKE runs."""
    from datetime import datetime, timedelta, timezone

    from swagger_server.database.models.job_queue import JobQueue
    from swagger_server.database.models.tasks import (
        EnumTaskRunStatus,
        EnumTaskScheduleKind,
        TaskDefinition,
        TaskRun,
    )
    from swagger_server.response_code.task_monitor import SKE_SINGLETON_KEY

    db.session.query(JobQueue).delete()
    db.session.query(TaskRun).delete()
    db.session.query(TaskDefinition).delete()
    db.session.commit()

    ske = TaskDefinition(
        uuid="def-uuid-ske",
        name="ssh_key_expiry",
        singleton_key=SKE_SINGLETON_KEY,
        schedule_kind=EnumTaskScheduleKind.interval,
        schedule_expr="86400",
        enabled=True,
        description="SSH key expiry notification",
    )
    other = TaskDefinition(
        uuid="def-uuid-other",
        name="other_task",
        singleton_key="other_task",
        schedule_kind=EnumTaskScheduleKind.cron,
        schedule_expr="0 4 * * *",
        enabled=False,
    )
    third = TaskDefinition(
        uuid="def-uuid-third",
        name="third_task",
        singleton_key="third_task",
        schedule_kind=EnumTaskScheduleKind.interval,
        schedule_expr="3600",
        enabled=True,
    )
    db.session.add_all([ske, other, third])
    db.session.commit()

    base = datetime(2026, 7, 1, 12, 0, 0, tzinfo=timezone.utc)
    statuses = [
        ("run-uuid-1", EnumTaskRunStatus.succeeded),
        ("run-uuid-2", EnumTaskRunStatus.failed),
        ("run-uuid-3", EnumTaskRunStatus.succeeded),
    ]
    for idx, (run_uuid, run_status) in enumerate(statuses):
        db.session.add(
            TaskRun(
                uuid=run_uuid,
                task_definition_id=ske.id,
                status=run_status,
                started_at=base + timedelta(minutes=idx),
                finished_at=base + timedelta(minutes=idx, seconds=30),
                worker_id="host:{0}".format(idx),
                error_json={"error": "boom"} if run_status == EnumTaskRunStatus.failed else None,
            )
        )
    db.session.commit()
    return ske


def _get_json(response):
    return json.loads(response.data)


def _services_headers():
    return {"Authorization": "Bearer {0}".format(_SERVICES_TOKEN)}


def _readonly_headers():
    return {"Authorization": "Bearer {0}".format(_READONLY_TOKEN)}


# ---------------------------------------------------------------------------
# AuthN / AuthZ
# ---------------------------------------------------------------------------


def test_admin_operations_require_authentication(api):
    flask_app, _db = api
    client = flask_app.test_client()
    assert client.get("/admin/tasks").status_code == 401
    assert client.get("/admin/tasks/ssh_key_expiry").status_code == 401
    assert client.patch(
        "/admin/tasks/ssh_key_expiry", json={"enabled": False}
    ).status_code == 401
    assert client.post("/admin/tasks/ssh_key_expiry/runs").status_code == 401
    assert client.get("/admin/task-runs").status_code == 401
    assert client.get("/admin/task-runs/run-uuid-1").status_code == 401


def test_admin_operations_forbid_non_operator(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()
    headers = _readonly_headers()
    assert client.get("/admin/tasks", headers=headers).status_code == 403
    assert client.get("/admin/tasks/ssh_key_expiry", headers=headers).status_code == 403
    assert client.patch(
        "/admin/tasks/ssh_key_expiry", headers=headers, json={"enabled": False}
    ).status_code == 403
    assert client.post(
        "/admin/tasks/ssh_key_expiry/runs", headers=headers
    ).status_code == 403
    assert client.get("/admin/task-runs", headers=headers).status_code == 403
    assert client.get("/admin/task-runs/run-uuid-1", headers=headers).status_code == 403


# ---------------------------------------------------------------------------
# GET /admin/tasks + /admin/tasks/{name}
# ---------------------------------------------------------------------------


def test_tasks_list_paginates(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()

    page1 = client.get("/admin/tasks?offset=0&limit=2", headers=_services_headers())
    assert page1.status_code == 200
    data = _get_json(page1)
    assert data["type"] == "admin_tasks"
    assert data["total"] == 3
    assert data["size"] == 2
    # ordered by name: other_task, ssh_key_expiry | third_task
    assert [r["name"] for r in data["results"]] == ["other_task", "ssh_key_expiry"]
    assert "offset=2" in data["links"]["next"]

    page2 = client.get("/admin/tasks?offset=2&limit=2", headers=_services_headers())
    data2 = _get_json(page2)
    assert [r["name"] for r in data2["results"]] == ["third_task"]
    assert data2["links"].get("next") is None

    offset_one = client.get("/admin/tasks?offset=1&limit=2", headers=_services_headers())
    assert [r["name"] for r in _get_json(offset_one)["results"]] == [
        "ssh_key_expiry", "third_task",
    ]


def test_task_get_by_name(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()

    ok = client.get("/admin/tasks/ssh_key_expiry", headers=_services_headers())
    assert ok.status_code == 200
    data = _get_json(ok)
    assert data["type"] == "admin_tasks.details"
    (result,) = data["results"]
    assert result["name"] == "ssh_key_expiry"
    assert result["singleton_key"] == "ssh_key_expiry"
    assert result["schedule_kind"] == "interval"
    assert result["enabled"] is True

    missing = client.get("/admin/tasks/nope", headers=_services_headers())
    assert missing.status_code == 404


# ---------------------------------------------------------------------------
# PATCH /admin/tasks/{name}
# ---------------------------------------------------------------------------


def test_task_patch_updates_fields(api):
    from swagger_server.database.models.tasks import TaskDefinition

    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()

    ok = client.patch(
        "/admin/tasks/ssh_key_expiry",
        headers=_services_headers(),
        json={
            "description": "updated by test",
            "enabled": False,
            "max_runtime": 900,
            "schedule_expr": "43200",
        },
    )
    assert ok.status_code == 200
    with flask_app.app_context():
        row = TaskDefinition.query.filter_by(name="ssh_key_expiry").one()
        assert row.description == "updated by test"
        assert row.enabled is False
        assert row.max_runtime == 900
        assert row.schedule_expr == "43200"
        assert row.modified is not None

    assert client.patch(
        "/admin/tasks/nope", headers=_services_headers(), json={"enabled": True}
    ).status_code == 404


def test_task_patch_validates_input(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()

    # interval task: schedule_expr must be interval seconds
    bad_expr = client.patch(
        "/admin/tasks/ssh_key_expiry",
        headers=_services_headers(),
        json={"schedule_expr": "not-a-number"},
    )
    assert bad_expr.status_code == 400
    zero_expr = client.patch(
        "/admin/tasks/ssh_key_expiry",
        headers=_services_headers(),
        json={"schedule_expr": "0"},
    )
    assert zero_expr.status_code == 400

    bad_runtime = client.patch(
        "/admin/tasks/ssh_key_expiry",
        headers=_services_headers(),
        json={"max_runtime": -5},
    )
    assert bad_runtime.status_code == 400

    no_body = client.patch("/admin/tasks/ssh_key_expiry", headers=_services_headers())
    assert no_body.status_code == 400

    # cron task accepts a cron schedule_expr
    cron_ok = client.patch(
        "/admin/tasks/other_task",
        headers=_services_headers(),
        json={"schedule_expr": "0 6 * * *"},
    )
    assert cron_ok.status_code == 200


# ---------------------------------------------------------------------------
# POST /admin/tasks/{name}/runs (run-now)
# ---------------------------------------------------------------------------


def test_run_now_enqueues_and_dedupes(api):
    from swagger_server.database.models.job_queue import EnumJobStatus, JobQueue
    from swagger_server.response_code.run_now import RUN_NOW_JOB_TYPE

    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()

    first = client.post("/admin/tasks/ssh_key_expiry/runs", headers=_services_headers())
    assert first.status_code == 200
    details = _get_json(first)["results"][0]["details"]
    assert "enqueued as job:" in details

    dup = client.post("/admin/tasks/ssh_key_expiry/runs", headers=_services_headers())
    assert dup.status_code == 200
    dup_details = _get_json(dup)["results"][0]["details"]
    assert "already pending as job:" in dup_details

    with flask_app.app_context():
        jobs = db.session.query(JobQueue).all()
        assert len(jobs) == 1
        job = jobs[0]
        assert job.job_type == RUN_NOW_JOB_TYPE
        assert job.resource_key == "ssh_key_expiry"
        assert job.status == EnumJobStatus.queued
        assert job.payload_json["singleton_key"] == "ssh_key_expiry"
        assert job.payload_json["lease_seconds"] == 3600

    # a task with no registered executor cannot be run-now
    no_executor = client.post("/admin/tasks/other_task/runs", headers=_services_headers())
    assert no_executor.status_code == 400

    missing = client.post("/admin/tasks/nope/runs", headers=_services_headers())
    assert missing.status_code == 404


# ---------------------------------------------------------------------------
# GET /admin/task-runs + /admin/task-runs/{uuid}
# ---------------------------------------------------------------------------


def test_task_runs_list_orders_and_filters(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()

    listed = client.get("/admin/task-runs", headers=_services_headers())
    assert listed.status_code == 200
    data = _get_json(listed)
    assert data["type"] == "admin_task_runs"
    assert data["total"] == 3
    # newest started_at first
    assert [r["uuid"] for r in data["results"]] == [
        "run-uuid-3", "run-uuid-2", "run-uuid-1",
    ]
    assert all(r["task"] == "ssh_key_expiry" for r in data["results"])

    failed_only = client.get(
        "/admin/task-runs?status=failed", headers=_services_headers()
    )
    data = _get_json(failed_only)
    assert [r["uuid"] for r in data["results"]] == ["run-uuid-2"]
    assert data["results"][0]["error_json"] == {"error": "boom"}

    by_task = client.get(
        "/admin/task-runs?task=ssh_key_expiry&status=succeeded",
        headers=_services_headers(),
    )
    assert _get_json(by_task)["total"] == 2

    offset_one = client.get(
        "/admin/task-runs?offset=1&limit=2", headers=_services_headers()
    )
    assert [r["uuid"] for r in _get_json(offset_one)["results"]] == [
        "run-uuid-2", "run-uuid-1",
    ]

    unknown_task = client.get(
        "/admin/task-runs?task=nope", headers=_services_headers()
    )
    assert unknown_task.status_code == 404

    # bogus status enum is rejected by Connexion parameter validation
    bogus_status = client.get(
        "/admin/task-runs?status=bogus", headers=_services_headers()
    )
    assert bogus_status.status_code == 400


def test_task_run_get_by_uuid(api):
    flask_app, db = api
    with flask_app.app_context():
        _seed(db)
    client = flask_app.test_client()

    ok = client.get("/admin/task-runs/run-uuid-2", headers=_services_headers())
    assert ok.status_code == 200
    data = _get_json(ok)
    assert data["type"] == "admin_task_runs.details"
    (result,) = data["results"]
    assert result["status"] == "failed"
    assert result["task"] == "ssh_key_expiry"
    assert result["worker_id"] == "host:1"

    missing = client.get("/admin/task-runs/nope", headers=_services_headers())
    assert missing.status_code == 404
