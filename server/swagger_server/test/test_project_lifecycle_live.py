"""Live tests for the step 13b project lifecycle sweep against a real
Postgres: the four set-based transitions fire with DB-clock comparisons, the
sweep is idempotent, NULL expires_on rows are untouched (the legacy per-request
recompute raised TypeError on them), and the executor publishes the sweep
counts as the TaskRun's result_json.

Skips cleanly unless PROJECT_LIFECYCLE_TEST_DSN is set::

    export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
    docker run --rm -d --name pg -e POSTGRES_PASSWORD="$PGPW" -p 5433:5432 postgres:17
    PROJECT_LIFECYCLE_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
        uv run pytest server/swagger_server/test/test_project_lifecycle_live.py -q
"""

import os
import shlex
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

_DSN = os.getenv("PROJECT_LIFECYCLE_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="live project-lifecycle test requires PROJECT_LIFECYCLE_TEST_DSN (a reachable Postgres)",
)

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_THIS_DIR)))
_UTC = timezone.utc


def _configure_environment():
    from sqlalchemy.engine import make_url

    url = make_url(_DSN)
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
    os.environ["POSTGRES_USER"] = url.username or "postgres"
    os.environ["POSTGRES_PASSWORD"] = url.password or ""
    os.environ["POSTGRES_SERVER"] = url.host or "127.0.0.1"
    os.environ["POSTGRES_PORT"] = str(url.port or 5432)
    os.environ["POSTGRES_DB"] = url.database or "postgres"


@pytest.fixture(scope="module")
def app_db():
    _configure_environment()

    from swagger_server.__main__ import app as flask_app
    from swagger_server.database.db import db

    with flask_app.app_context():
        db.Model.metadata.drop_all(bind=db.engine)
        db.Model.metadata.create_all(bind=db.engine)
    yield flask_app, db
    with flask_app.app_context():
        db.session.rollback()
        db.Model.metadata.drop_all(bind=db.engine)


def _project(db, name, **fields):
    from swagger_server.database.models.projects import FabricProjects

    defaults = dict(
        uuid=str(uuid4()),
        name=name,
        description="d",
        facility="FABRIC",
        created=datetime.now(_UTC),
        active=True,
        review_required=False,
        is_locked=False,
        expires_on=datetime.now(_UTC) + timedelta(days=365),
        retired_date=None,
    )
    defaults.update(fields)
    project = FabricProjects(**defaults)
    db.session.add(project)
    return project


@pytest.fixture()
def world(app_db):
    """Six projects covering every sweep transition (and two non-transitions)."""
    flask_app, db = app_db
    from swagger_server.database.models.projects import FabricProjects
    from swagger_server.database.models.tasks import TaskRun
    from swagger_server.response_code.project_lifecycle import retire_post_expiry_days

    now = datetime.now(_UTC)
    grace_days = retire_post_expiry_days()
    with flask_app.app_context():
        db.session.query(TaskRun).delete()
        db.session.query(FabricProjects).delete()

        names = {}
        # untouched: healthy and current
        names["fresh"] = _project(db, "fresh").uuid
        # step 1: expired inside the grace window -> review_required
        names["expired"] = _project(
            db, "expired", expires_on=now - timedelta(days=1)
        ).uuid
        # step 3: expired past the grace window -> silent auto-retire
        names["past_grace"] = _project(
            db, "past_grace", expires_on=now - timedelta(days=grace_days + 2)
        ).uuid
        # step 2: retired but never locked
        names["retired_unlocked"] = _project(
            db, "retired_unlocked", retired_date=now - timedelta(days=1)
        ).uuid
        # step 4 only: all-clear fields but a stale active=False flag
        names["stale_inactive"] = _project(db, "stale_inactive", active=False).uuid
        # untouched: NULL expires_on (legacy recompute raised TypeError here)
        names["null_expiry"] = _project(db, "null_expiry", expires_on=None).uuid
        db.session.commit()
    return names


def _fetch(db, uuid):
    from swagger_server.database.models.projects import FabricProjects

    db.session.expire_all()
    return FabricProjects.query.filter_by(uuid=uuid).one()


def test_sweep_transitions_and_counts(app_db, world):
    flask_app, db = app_db
    from swagger_server.response_code.project_lifecycle import project_lifecycle_sweep

    with flask_app.app_context():
        report = project_lifecycle_sweep()

        # counts: step 1 flags BOTH expired projects for review (legacy
        # ordering parity - step 3 then retires the past-grace one)
        assert report["summary"] == {
            "review_flagged": 2,
            "locked_after_retire": 1,
            "auto_retired": 1,
            "active_recomputed": 4,
        }

        fresh = _fetch(db, world["fresh"])
        assert fresh.active is True and fresh.review_required is False

        expired = _fetch(db, world["expired"])
        assert expired.review_required is True
        assert expired.retired_date is None
        assert expired.active is False

        past_grace = _fetch(db, world["past_grace"])
        assert past_grace.retired_date is not None
        assert past_grace.is_locked is True
        assert past_grace.review_required is False
        assert past_grace.active is False

        retired_unlocked = _fetch(db, world["retired_unlocked"])
        assert retired_unlocked.is_locked is True
        assert retired_unlocked.review_required is False
        assert retired_unlocked.active is False

        stale_inactive = _fetch(db, world["stale_inactive"])
        assert stale_inactive.active is True

        null_expiry = _fetch(db, world["null_expiry"])
        assert null_expiry.active is True
        assert null_expiry.review_required is False
        assert null_expiry.retired_date is None


def test_sweep_is_idempotent(app_db, world):
    flask_app, db = app_db
    from swagger_server.response_code.project_lifecycle import project_lifecycle_sweep

    with flask_app.app_context():
        project_lifecycle_sweep()
        second = project_lifecycle_sweep()
        assert second["summary"] == {
            "review_flagged": 0,
            "locked_after_retire": 0,
            "auto_retired": 0,
            "active_recomputed": 0,
        }


def test_auto_retire_is_silent(app_db, world):
    """Plan decision 3: the sweep retires with NO domain event and NO outbox
    row - parity with the retired GET-path recompute."""
    flask_app, db = app_db
    from swagger_server.database.models.events import DomainEvent, EmailOutbox
    from swagger_server.response_code.project_lifecycle import project_lifecycle_sweep

    with flask_app.app_context():
        db.session.query(EmailOutbox).delete()
        db.session.query(DomainEvent).delete()
        db.session.commit()

        report = project_lifecycle_sweep()
        assert report["summary"]["auto_retired"] == 1
        assert DomainEvent.query.count() == 0
        assert EmailOutbox.query.count() == 0


def test_recorded_task_publishes_counts_as_result_json(app_db, world):
    flask_app, db = app_db
    from swagger_server.database.models.tasks import EnumTaskRunStatus, TaskRun
    from swagger_server.response_code.task_monitor import run_project_lifecycle_task

    run_project_lifecycle_task(flask_app)

    with flask_app.app_context():
        (run,) = TaskRun.query.all()
        assert run.status == EnumTaskRunStatus.succeeded
        assert run.finished_at is not None
        summary = run.result_json["summary"]
        assert summary["auto_retired"] == 1
        assert summary["review_flagged"] == 2
