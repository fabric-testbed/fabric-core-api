"""17f-2: the quotas (domain 5) world of the pilot fixture, live.

Pins what ``_pilot_fixture`` promises about the eighth seeder and its two
helpers, on the legacy stack (nothing in domain 5 is ported yet) plus one A/B
of the already-ported operation the new rows reach:

(a) ``seed_quotas_world`` leaves exactly the 22 rows of
    ``D5_SEEDED_QUOTAS`` in table order, the scoped managed services token,
    and no operation, job or TRL row;
(b) ``restore_quotas_world`` is idempotent on an untouched world, and after
    every kind of residue a quota write case can leave -- a changed row, a
    deleted row, a squatter on a seeded (project, resource_type), a row born
    on a project outside ``D5_QUOTA_PROJECT_UUIDS``, an unledgered row on one
    inside it, a seeded row moved
    there, a second row forged under a seeded uuid, a pending async
    operation holding its row 423-locked, a spent Idempotency-Key -- the
    table is the seeded one again and the next write sees no ledger; while a
    job, an operation and a quotas row that belong to another world survive;
(c) ``revoked_cm_tokens`` inserts the TRL row for the block only, removes it
    when the block raises, and refuses to stack;
(d) ``projects_uuid_get`` embeds a project's quotas and is already ported,
    so it is the one ported operation the new rows could move. They do not:
    S1/S2/S3 have no projects profile, and the detail of a profile-less
    project is a 500 on BOTH stacks for every identity that would be shown
    quotas -- raised before the quotas query. Pinned as found, with the
    counts that apply the day those projects get a profile.

Run::

    FASTAPI_PILOT_TEST_DSN=postgresql+psycopg2://... CORE_API_JSON_RESPONSE_INDENT=0 \\
        uv run --group dev --group pilot pytest -q \\
        server/swagger_server/test/test_quotas_world_live.py -rs

Skips cleanly without FASTAPI_PILOT_TEST_DSN or the `pilot` dependency
group. It DROPS every table at that
DSN (fixture.reset_schema), before and after.
"""

import hashlib
import json
import os
import shlex
from types import SimpleNamespace
from uuid import uuid4

import pytest

# MUST precede any fabric_api / fastapi-dependent import: the pilot deps are
# an opt-in dependency group and the default dev env skips cleanly here.
pytest.importorskip("fastapi")

_DSN = os.getenv("FASTAPI_PILOT_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="quotas world live test requires FASTAPI_PILOT_TEST_DSN (a reachable Postgres)",
)

from swagger_server.test import _pilot_fixture as fixture  # noqa: E402

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_THIS_DIR)))

FACOP_SUB = fixture.SUBS[fixture.FACILITY_UUID]
MEMBER_SUB = fixture.D4_SUBS[fixture.D4_MEMBER_UUID]
# a project of the fixture that holds no quota row and is NOT one of
# D5_QUOTA_PROJECT_UUIDS: a row born or moved here is found by uuid only
OUTSIDE_PROJECT_UUID = fixture.PROJECT_P3_UUID
# a project_uuid no seeder made: its quota row stands for another world's
FOREIGN_PROJECT_UUID = "e7000000-0000-4000-8000-0000000000f2"
FOREIGN_QUOTA_UUID = "f7000000-0000-4000-8000-0000000000f2"
FOREIGN_OPERATION_UUID = "a7000000-0000-4000-8000-0000000000f2"
FOREIGN_JOB_UUID = "b7000000-0000-4000-8000-0000000000f2"


def _configure_environment():
    """The spike module's recipe: env.template defaults, then the DSN's parts
    as the POSTGRES_* the app reads, then test-controlled vouch cookie creds."""
    from sqlalchemy.engine import make_url

    url = make_url(_DSN)
    with open(os.path.join(_REPO_ROOT, "env.template")) as fh:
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
    os.environ["NGINX_ACCESS_CONTROL_ALLOW_ORIGIN"] = "https://127.0.0.1:8443"
    os.environ["CORS_ALLOWED_ORIGINS"] = fixture.EXTRA_ALLOWED_ORIGIN
    os.environ["VOUCH_COOKIE_NAME"] = "PilotVouchCookie"
    os.environ["VOUCH_JWT_SECRET"] = "pilot-quotas-world-vouch-secret"


@pytest.fixture(scope="module")
def world(request):
    """(legacy client, pilot client, db, app) over one seeded PG."""
    _configure_environment()

    from swagger_server.__main__ import app as flask_app
    from swagger_server.database.db import db
    from swagger_server.response_code import announcements_controller, cors_response

    # Registered before anything is seeded so the database is handed back
    # empty however this module exits (#253).
    request.addfinalizer(lambda: fixture.reset_schema(db, flask_app))

    os.environ["CORE_API_JSON_RESPONSE_INDENT"] = str(cors_response._INDENT)
    os.environ["CORE_API_SERVER_URL"] = announcements_controller._SERVER_URL

    fixture.seed_announcements(db, flask_app)
    fixture.seed_projects_world(db, flask_app)
    fixture.seed_metrics_world(db, flask_app)
    fixture.seed_identity_world(db, flask_app)
    fixture.seed_people_world(db, flask_app)
    fixture.seed_service_tokens(db, flask_app)
    fixture.seed_storage_world(db, flask_app)
    fixture.seed_quotas_world(db, flask_app)

    from fastapi.testclient import TestClient

    from fabric_api.main import create_app

    os.environ["FASTAPI_PILOT_DATABASE_URI"] = _DSN
    with TestClient(create_app()) as pilot_client:
        yield SimpleNamespace(
            client=flask_app.test_client(), pilot=pilot_client, db=db, app=flask_app
        )


def _legacy(world, method, path, sub=FACOP_SUB, body=None, headers=None):
    """One request through the Connexion test client under a vouch cookie."""
    cookie_name = os.environ["VOUCH_COOKIE_NAME"]
    if sub:
        world.client.set_cookie(
            "localhost", cookie_name, fixture.mint_vouch_cookie(sub)
        )
    try:
        return world.client.open(path, method=method, json=body, headers=headers or {})
    finally:
        world.client.delete_cookie("localhost", cookie_name)


def _rows(world):
    """quotas in id order as D5_SEEDED_QUOTAS-shaped tuples + (unit, stamps)."""
    from sqlalchemy import text

    with world.app.app_context():
        return [
            tuple(row)
            for row in world.db.session.execute(
                text(
                    "SELECT uuid, project_uuid, resource_type::text, quota_limit, quota_used,"
                    " resource_unit::text, created_at, updated_at FROM quotas ORDER BY id"
                )
            )
        ]


def _scalar(world, sql, **params):
    from sqlalchemy import text

    with world.app.app_context():
        return world.db.session.execute(text(sql), params).scalar()


def _execute(world, sql, **params):
    from sqlalchemy import text

    with world.app.app_context():
        world.db.session.execute(text(sql), params)
        world.db.session.commit()


SEEDED_ROWS = [
    row + ("hours", fixture.FIXED_STAMP, fixture.FIXED_STAMP)
    for row in fixture.D5_SEEDED_QUOTAS
]


def _ledger(world):
    return (
        _scalar(world, "SELECT count(*) FROM fabric_operations"),
        _scalar(world, "SELECT count(*) FROM job_queue"),
    )


# --------------------------------------------------------------------------
# (a) the seeded world
# --------------------------------------------------------------------------


def test_the_world_constants_are_the_parity_cases_world():
    """§9, without a database: 20 rows + the fixture's 2, one (project,
    resource_type) each, every role constant a seeded row."""
    assert len(fixture.D5_QUOTAS) == 20 and len(fixture.D5_SEEDED_QUOTAS) == 22
    assert len(set(fixture.D5_SEEDED_QUOTA_UUIDS)) == 22
    keys = [(row[1], row[2]) for row in fixture.D5_SEEDED_QUOTAS]
    assert len(set(keys)) == len(keys), (
        "project_resource_type_unit would refuse the seed"
    )
    assert {row[1] for row in fixture.D5_SEEDED_QUOTAS} | {
        fixture.D5_POST_PROJECT_UUID
    } == set(fixture.D5_QUOTA_PROJECT_UUIDS)
    assert fixture.D5_POST_PROJECT_UUID not in {
        row[1] for row in fixture.D5_SEEDED_QUOTAS
    }
    roles = [
        fixture.D5_PUT_TARGET_UUID,
        fixture.D5_PUT_DUP_UUID,
        fixture.D5_ASYNC_INVALID_PUT_UUID,
        fixture.D5_LOCK_UUID,
        fixture.D5_ASYNC_DELETE_UUID,
        fixture.D5_ORPHAN_UUID,
        fixture.D5_RETIRED_PROJECT_QUOTA_UUID,
    ] + fixture.D5_DELETE_FODDER_UUIDS
    assert len(set(roles)) == 13 and set(roles) <= set(fixture.D5_QUOTA_UUIDS)
    assert fixture.D5_QTA_UNKNOWN not in fixture.D5_SEEDED_QUOTA_UUIDS
    by_uuid = {row[0]: row for row in fixture.D5_QUOTAS}
    assert by_uuid[fixture.D5_ORPHAN_UUID][1] == fixture.PROJECT_MISSING_UUID
    assert by_uuid[fixture.D5_RETIRED_PROJECT_QUOTA_UUID][1] == fixture.D4_PROJECT_S3_UUID
    assert {by_uuid[u][1] for u in fixture.D5_DELETE_FODDER_UUIDS} == {
        fixture.D4_PROJECT_S3_UUID
    }


def test_seed_quotas_world_is_the_22_rows_one_token_and_nothing_else(world):
    assert _rows(world) == SEEDED_ROWS
    assert _ledger(world) == (0, 0)
    assert (
        _scalar(
            world,
            "SELECT count(*) FROM task_timeout_tracker WHERE name = :n",
            n=os.getenv("TRL_NAME"),
        )
        == 0
    )
    token = fixture.D5_MANAGED_SERVICES_SCOPED_TOKEN
    with world.app.app_context():
        from sqlalchemy import text

        row = world.db.session.execute(
            text(
                "SELECT token_class::text, allowed_operations, token_hash, token_id, revoked_at"
                " FROM service_tokens WHERE uuid = :u"
            ),
            {"u": fixture.D5_MANAGED_SERVICES_SCOPED_UUID},
        ).one()
    assert tuple(row) == (
        "services",
        ["quotas_get"],
        hashlib.sha256(token.encode()).hexdigest(),
        token.split("_")[1],
        None,
    )
    # the projects the rows name: S1/S2/S3/P1/P2 exist, the orphan's does not
    for project_uuid in fixture.D5_QUOTA_PROJECT_UUIDS:
        expected = 0 if project_uuid == fixture.PROJECT_MISSING_UUID else 1
        assert (
            _scalar(
                world, "SELECT count(*) FROM projects WHERE uuid = :u", u=project_uuid
            )
            == expected
        ), project_uuid
    assert (
        _scalar(
            world,
            "SELECT count(*) FROM projects WHERE uuid = :u",
            u=OUTSIDE_PROJECT_UUID,
        )
        == 1
    )


def test_the_scoped_token_reads_the_list_and_nothing_else(world):
    """The W1b allowed_operations arm the probe measured (parity-cases §1)."""
    bearer = {"Authorization": "Bearer " + fixture.D5_MANAGED_SERVICES_SCOPED_TOKEN}
    listed = _legacy(world, "GET", "/quotas?limit=200", sub=None, headers=bearer)
    assert listed.status_code == 200, listed.get_data()
    assert [r["uuid"] for r in json.loads(listed.get_data())["results"]] == [
        row[0]
        for row in sorted(
            fixture.D5_SEEDED_QUOTAS,
            key=lambda row: (
                _ENUM_ORDER.index(row[2]),
                fixture.D5_SEEDED_QUOTA_UUIDS.index(row[0]),
            ),
        )
    ]
    one = _legacy(
        world, "GET", "/quotas/" + fixture.D5_QTA_S1_CORE, sub=None, headers=bearer
    )
    assert one.status_code == 401, one.get_data()
    assert _rows(world) == SEEDED_ROWS


def _enum_order():
    from swagger_server.database.models.quotas import EnumResourceTypes

    return [member.name for member in EnumResourceTypes]


_ENUM_ORDER = _enum_order()


# --------------------------------------------------------------------------
# (b) restore_quotas_world
# --------------------------------------------------------------------------


def test_restore_is_idempotent_on_an_untouched_world(world):
    ids_before = _scalar(world, "SELECT array_agg(id ORDER BY id) FROM quotas")
    fixture.restore_quotas_world(world.db, world.app)
    assert _rows(world) == SEEDED_ROWS
    ids_after = _scalar(world, "SELECT array_agg(id ORDER BY id) FROM quotas")
    # the documented cost: ids are reassigned, the sequence is not reset
    assert min(ids_after) > max(ids_before)
    fixture.restore_quotas_world(world.db, world.app)
    assert _rows(world) == SEEDED_ROWS
    assert _ledger(world) == (0, 0)


def _post_body(project_uuid, resource_type):
    return {
        "project_uuid": project_uuid,
        "quota_limit": 10.0,
        "quota_used": 0.0,
        "resource_type": resource_type,
        "resource_unit": "hours",
    }


def test_restore_undoes_every_residue_of_a_write_case_and_spares_other_worlds(world):
    q = "/quotas/"
    key = {"Idempotency-Key": "world-live-" + uuid4().hex}
    stamp = fixture.FIXED_STAMP

    # rows that belong to another world: restore must not touch them
    _execute(
        world,
        "INSERT INTO quotas (created_at, project_uuid, quota_limit, quota_used, resource_type,"
        " resource_unit, updated_at, uuid) VALUES (:t, :p, 1, 0, 'core', 'hours', :t, :u)",
        t=stamp,
        p=FOREIGN_PROJECT_UUID,
        u=FOREIGN_QUOTA_UUID,
    )
    _execute(
        world,
        "INSERT INTO fabric_operations (created_at, operation_type, resource_type, status, uuid)"
        " VALUES (:t, 'projects_create', 'projects', 'succeeded', :u)",
        t=stamp,
        u=FOREIGN_OPERATION_UUID,
    )
    _execute(
        world,
        "INSERT INTO job_queue (attempts, enqueued_at, job_type, max_attempts, priority,"
        " run_after, status, uuid) VALUES (0, :t, 'person_refresh', 5, 0, :t, 'succeeded', :u)",
        t=stamp,
        u=FOREIGN_JOB_UUID,
    )
    try:
        # a changed row, with a spent Idempotency-Key
        put = _legacy(
            world,
            "PUT",
            q + fixture.D5_PUT_TARGET_UUID,
            body={"quota_used": 6.5},
            headers=key,
        )
        assert put.status_code == 200, put.get_data()
        # a deleted row, and a squatter on its (project, resource_type)
        gone = _legacy(world, "DELETE", q + fixture.D5_QTA_DEL_FACOP)
        assert gone.status_code == 200, gone.get_data()
        squat = _legacy(
            world,
            "POST",
            "/quotas",
            body=_post_body(fixture.D4_PROJECT_S3_UUID, "gpu_a40"),
        )
        assert squat.status_code == 200, squat.get_data()
        # rows born on the POST project and on a project outside the list
        born = []
        for project_uuid in (fixture.D5_POST_PROJECT_UUID, OUTSIDE_PROJECT_UUID):
            resp = _legacy(
                world, "POST", "/quotas", body=_post_body(project_uuid, "core")
            )
            assert resp.status_code == 200, resp.get_data()
            born.append(json.loads(resp.get_data())["results"][0]["uuid"])
        # a seeded row moved outside the list
        moved = _legacy(
            world,
            "PUT",
            q + fixture.D5_QTA_S2_RAM,
            body={"project_uuid": OUTSIDE_PROJECT_UUID},
        )
        assert moved.status_code == 200, moved.get_data()
        # a second row forged under a seeded uuid (parity-cases §7)
        _execute(
            world,
            "INSERT INTO quotas (created_at, project_uuid, quota_limit, quota_used, resource_type,"
            " resource_unit, updated_at, uuid) VALUES (:t, :p, 1, 0, 'disk', 'hours', :t, :u)",
            t=stamp,
            p=OUTSIDE_PROJECT_UUID,
            u=fixture.D5_QTA_S2_CORE,
        )
        # a row on a D5 project the ledger never heard of (found by project)
        unledgered = "f7000000-0000-4000-8000-0000000000f3"
        _execute(
            world,
            "INSERT INTO quotas (created_at, project_uuid, quota_limit, quota_used, resource_type,"
            " resource_unit, updated_at, uuid) VALUES (:t, :p, 1, 0, 'ram', 'hours', :t, :u)",
            t=stamp,
            p=fixture.D5_POST_PROJECT_UUID,
            u=unledgered,
        )
        # a pending async operation: its job is queued and its row is locked
        admitted = _legacy(
            world,
            "PUT",
            q + fixture.D5_LOCK_UUID,
            body={"quota_used": 1.5},
            headers={"Prefer": "respond-async"},
        )
        assert admitted.status_code == 202, admitted.get_data()
        locked = _legacy(
            world, "PUT", q + fixture.D5_LOCK_UUID, body={"quota_used": 2.5}
        )
        assert locked.status_code == 423, locked.get_data()

        dirty = _rows(world)
        assert dirty != SEEDED_ROWS and len(dirty) == 22 + 1 - 1 + 1 + 2 + 1 + 1
        assert _ledger(world) == (1 + 7, 1 + 1)

        fixture.restore_quotas_world(world.db, world.app)

        foreign = (
            FOREIGN_QUOTA_UUID,
            FOREIGN_PROJECT_UUID,
            "core",
            1.0,
            0.0,
            "hours",
            stamp,
            stamp,
        )
        now = _rows(world)
        assert foreign in now, (
            "restore deleted a quotas row of a project it does not own"
        )
        assert [row for row in now if row != foreign] == SEEDED_ROWS
        assert not {row[0] for row in now} & set(born)
        assert _scalar(world, "SELECT array_agg(uuid) FROM fabric_operations") == [
            FOREIGN_OPERATION_UUID
        ]
        assert _scalar(world, "SELECT array_agg(uuid) FROM job_queue") == [
            FOREIGN_JOB_UUID
        ]

        # the ledger is gone, not merely the rows: the lock is released and
        # the spent key executes instead of replaying the first answer
        unlocked = _legacy(
            world, "PUT", q + fixture.D5_LOCK_UUID, body={"quota_used": 2.5}
        )
        assert unlocked.status_code == 200, unlocked.get_data()
        again = _legacy(
            world,
            "PUT",
            q + fixture.D5_PUT_TARGET_UUID,
            body={"quota_used": 7.5},
            headers=key,
        )
        assert again.status_code == 200, again.get_data()
        assert (
            _scalar(
                world,
                "SELECT quota_used FROM quotas WHERE uuid = :u",
                u=fixture.D5_PUT_TARGET_UUID,
            )
            == 7.5
        )
    finally:
        fixture.restore_quotas_world(world.db, world.app)
        _execute(world, "DELETE FROM quotas WHERE uuid = :u", u=FOREIGN_QUOTA_UUID)
        _execute(
            world,
            "DELETE FROM fabric_operations WHERE uuid = :u",
            u=FOREIGN_OPERATION_UUID,
        )
        _execute(world, "DELETE FROM job_queue WHERE uuid = :u", u=FOREIGN_JOB_UUID)
    assert _rows(world) == SEEDED_ROWS
    assert _ledger(world) == (0, 0)


def test_restore_keeps_the_resource_type_tie_order(world):
    """quotas_get sorts (resource_type, id): after a restore the five `core`
    rows still read P1, S1, S2, S3, orphan -- the re-insert follows table
    order, P1's two rows included."""
    fixture.restore_quotas_world(world.db, world.app)
    resp = _legacy(world, "GET", "/quotas?limit=200")
    assert resp.status_code == 200, resp.get_data()
    results = json.loads(resp.get_data())["results"]
    assert [r["uuid"] for r in results if r["resource_type"]["name"] == "core"] == [
        fixture.QUOTA_P1_CORE_UUID,
        fixture.D5_QTA_S1_CORE,
        fixture.D5_QTA_S2_CORE,
        fixture.D5_QTA_S3_CORE,
        fixture.D5_QTA_ORPHAN,
    ]
    assert len(results) == len(fixture.D5_SEEDED_QUOTAS)


# --------------------------------------------------------------------------
# (c) revoked_cm_tokens
# --------------------------------------------------------------------------


def _trl_values(world):
    from sqlalchemy import text

    with world.app.app_context():
        return [
            row[0]
            for row in world.db.session.execute(
                text("SELECT value FROM task_timeout_tracker WHERE name = :n"),
                {"n": os.getenv("TRL_NAME")},
            )
        ]


def test_revoked_cm_tokens_holds_the_trl_row_for_the_block_only(world):
    assert _trl_values(world) == []
    with fixture.revoked_cm_tokens(world.db, world.app, ["token-a", "token-b"]):
        (value,) = _trl_values(world)
        assert json.loads(value) == [
            hashlib.sha256(b"token-a").hexdigest(),
            hashlib.sha256(b"token-b").hexdigest(),
        ]
        with pytest.raises(AssertionError, match="does not stack"):
            with fixture.revoked_cm_tokens(world.db, world.app, ["token-c"]):
                pass  # pragma: no cover
        assert _trl_values(world) == [value], (
            "the refused inner block removed the outer row"
        )
    assert _trl_values(world) == []

    with pytest.raises(RuntimeError, match="inside the block"):
        with fixture.revoked_cm_tokens(world.db, world.app, ["token-a"]):
            raise RuntimeError("inside the block")
    assert _trl_values(world) == []


# --------------------------------------------------------------------------
# (d) the ported operation the new rows reach
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "project_uuid, detail_status, entries",
    [
        # 17e-2 seeded S1/S2/S3 without a projects profile: the detail
        # branch dereferences fab_project.profile.id first and 500s (the
        # port reproduces it), so the 5 / 7 / 7 quota rows are never read
        (fixture.D4_PROJECT_S1_UUID, 500, 5),
        (fixture.D4_PROJECT_S2_UUID, 500, 7),
        (fixture.D4_PROJECT_S3_UUID, 500, 7),
        (fixture.PROJECT_P1_UUID, 200, 2),
        (fixture.PROJECT_P2_UUID, 200, 0),
    ],
)
def test_projects_uuid_get_is_not_moved_by_the_quota_world(
    world, project_uuid, detail_status, entries
):
    path = "/projects/" + project_uuid
    cookie_name = os.environ["VOUCH_COOKIE_NAME"]
    seen = {}
    for label, sub in (("facop", FACOP_SUB), ("member", MEMBER_SUB), ("anon", None)):
        legacy = _legacy(world, "GET", path, sub=sub)
        headers = (
            {"Cookie": "{0}={1}".format(cookie_name, fixture.mint_vouch_cookie(sub))}
            if sub
            else {}
        )
        pilot = world.pilot.get(path, headers=headers)
        assert (pilot.status_code, pilot.content) == (
            legacy.status_code,
            legacy.get_data(),
        ), (project_uuid, label)
        seen[label] = legacy
    expected = [row for row in fixture.D5_SEEDED_QUOTAS if row[1] == project_uuid]
    assert len(expected) == entries
    assert seen["facop"].status_code == detail_status, (
        "the facility operator's detail of this project changed status; if "
        "S1/S2/S3 gained a profile, their quotas are now served by a ported "
        "operation -- re-pin this and A/B the bodies: %r"
        % seen["facop"].get_data()[:200]
    )
    if detail_status != 200:
        return
    quotas = json.loads(seen["facop"].get_data())["results"][0].get("quotas") or []
    assert [(e["quota_limit"], e["quota_used"]) for e in quotas] == [
        (row[3], row[4])
        for row in sorted(expected, key=lambda row: _ENUM_ORDER.index(row[2]))
    ]


def test_restore_quotas_world_clears_every_token_stamp(world):
    """17f-2 review S6: the stamp is throttled, so a token left stamped would
    make the next case's first request write nothing on either stack."""
    from sqlalchemy import text

    with world.app.app_context():
        assert (
            world.db.session.execute(
                text("UPDATE service_tokens SET last_used_at = now()")
            ).rowcount
            > 1
        )
        world.db.session.commit()
    fixture.restore_quotas_world(world.db, world.app)
    assert (
        _scalar(
            world, "SELECT count(*) FROM service_tokens WHERE last_used_at IS NOT NULL"
        )
        == 0
    )
    assert _scalar(world, "SELECT count(*) FROM service_tokens") > 1
