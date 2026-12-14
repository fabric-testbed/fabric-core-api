"""17e-2: the storage state oracle, proved on the LEGACY stack -- and
mutation-tested, so it is not a decoration (A3 clause (b); W7 condition 3).

No port exists yet (17e-3), so every request here goes through Connexion.
What this module pins is the ORACLE, not the handler:

(a) a PATCH that changes one column diffs to exactly that column plus the
    server stamp, and exactly one ``Storage event ... modify`` line;
(b) **the mutation test** -- a PATCH made to fail after its first per-field
    commit (the legacy ``storage_uuid_patch`` commits ``active`` before it
    validates ``expires_on``, ``docs/step17-17e-plan.md`` §2.c) leaves a
    half-commit the oracle's state diff SEES and a status+md5 oracle cannot:
    handed a fake "port" observation with the same status and bytes but no
    state change, ``compare_observations`` names ``state_diff`` and
    ``metrics_lines`` while ``status``/``body`` stay silent;
(c) a POST then DELETE of a row the test creates round-trips the state to
    exactly what it was and emits the create / modify-add / delete lines;
(d) on the D4 world (``seed_storage_world``), ``restore_storage_world()``
    masks to ``{}`` -- on the untouched world (the raw diff is the reassigned
    site ids, nothing else), after a POST that squats a seeded (project,
    volume_name) once its row was deleted, and beside a POST under a fresh
    name that it leaves alone -- and ``GET /storage`` lists the two
    ``sharedvol`` rows S1 before S2 after it;
(e) every test hands the world back as seeded up to the masked stamps
    (``modified``, which legacy's import-time ``onupdate`` constant moves,
    and the storage_sites ids a restore reassigns), and the module hands
    back the seeded world.

Seeds the same seven worlds the spike module seeds, in the same order
(``seed_storage_world`` last, 17e-2's other half). Run::

    FASTAPI_PILOT_TEST_DSN=postgresql+psycopg2://... CORE_API_JSON_RESPONSE_INDENT=0 \\
        uv run --group dev --group pilot pytest -q \\
        server/swagger_server/test/test_storage_oracle_live.py -rs

Skips cleanly without FASTAPI_PILOT_TEST_DSN.
"""

import json
import os
import shlex
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

_DSN = os.getenv("FASTAPI_PILOT_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="storage oracle live test requires FASTAPI_PILOT_TEST_DSN (a reachable Postgres)",
)

from swagger_server.test import _pilot_fixture as fixture  # noqa: E402
from swagger_server.test import _storage_oracle as oracle  # noqa: E402

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_THIS_DIR)))

STORAGE_PATH = "/storage/" + fixture.STORAGE_P1_UUID
FACOP_SUB = fixture.SUBS[fixture.FACILITY_UUID]
FACOP_LABEL = "usr:" + fixture.FACILITY_UUID
SEEDED_SIZE_GB = 100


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
    os.environ["VOUCH_JWT_SECRET"] = "pilot-storage-oracle-vouch-secret"


@pytest.fixture(scope="module")
def world(request):
    """(client, db, app, seeded snapshot) over one seeded PG, legacy only."""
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

    seeded = oracle.snapshot_storage_state(db, flask_app)
    assert set(seeded["storage"]) == {fixture.STORAGE_P1_UUID} | set(
        fixture.D4_STORAGE_UUIDS
    ), "this module is written against vol-p1 plus the 18 D4 rows; re-pin it"
    return SimpleNamespace(
        client=flask_app.test_client(), db=db, app=flask_app, seeded=seeded
    )


def _as_facop(world, method, path, body=None):
    """One request through the Connexion test client as the facility operator,
    carrying the same minted vouch cookie the spike module mints."""
    cookie_name = os.environ["VOUCH_COOKIE_NAME"]
    world.client.set_cookie(
        "localhost", cookie_name, fixture.mint_vouch_cookie(FACOP_SUB)
    )
    try:
        return world.client.open(path, method=method, json=body)
    finally:
        world.client.delete_cookie("localhost", cookie_name)


def _observe(world, method, path, body=None):
    return oracle.observe(
        world.db, lambda: _as_facop(world, method, path, body), flask_app=world.app
    )


def _assert_seeded(world):
    """The world is as seeded, up to the masked stamps. Both forms are pinned:
    the raw diff may carry only ``modified`` on a seeded row (legacy's
    import-time ``onupdate`` constant, moved by a PATCH) and id-only
    storage_sites changes on seeded rows (the ids restore_storage_world()
    reassigns); nothing is added or removed; the masked diff is empty."""
    now = oracle.snapshot_storage_state(world.db, world.app)
    raw = oracle.diff_state(world.seeded, now)
    assert set(raw) <= {"storage", "storage_sites"}, raw
    rows = raw.get("storage", {})
    assert set(rows) <= {"changed"}, raw
    for uuid, cols in rows.get("changed", {}).items():
        assert uuid in world.seeded["storage"], raw
        assert set(cols) <= oracle.STAMP_COLUMNS, raw
    sites = raw.get("storage_sites", {})
    assert set(sites) <= {"changed"}, raw
    for uuid, (before, after) in sites.get("changed", {}).items():
        assert uuid in world.seeded["storage"], raw
        assert oracle._site_names(before) == oracle._site_names(after), raw
    assert oracle.mask_state_diff(raw, frozenset()) == {}


# --------------------------------------------------------------------------
# (a) one column, one line
# --------------------------------------------------------------------------


def test_patch_one_column_diffs_to_that_column_and_one_audit_line(world):
    obs = _observe(world, "PATCH", STORAGE_PATH, {"volume_size_gb": 150})
    assert obs.status == 200, obs.body_bytes

    changed = obs.state_diff["storage"]["changed"][fixture.STORAGE_P1_UUID]
    # legacy PATCH stamps ``modified`` (TimestampMixin onupdate -- an
    # import-time CONSTANT, so it moves off FIXED_STAMP on the process's first
    # PATCH and never again) but does NOT touch modified_by_uuid -- two facts
    # 17e-4's case table must carry. Only the stamp may ride along.
    assert set(changed) - oracle.STAMP_COLUMNS == {"volume_size_gb"}, changed
    assert changed["volume_size_gb"] == (SEEDED_SIZE_GB, 150)
    if "modified" in changed:
        assert changed["modified"][0] == fixture.FIXED_STAMP
    assert set(obs.state_diff) == {"storage"}, obs.state_diff  # no sites, no links

    masked = oracle.mask_state_diff(obs.state_diff, obs.born_uuids)
    assert masked == {
        "storage": {
            "changed": {
                fixture.STORAGE_P1_UUID: {"volume_size_gb": (SEEDED_SIZE_GB, 150)}
            }
        }
    }
    assert obs.metrics_lines == [
        "Storage event stg:{0} modify 'volume_size_gb=150' by {1}".format(
            fixture.STORAGE_P1_UUID, FACOP_LABEL
        )
    ]

    # restore
    back = _observe(world, "PATCH", STORAGE_PATH, {"volume_size_gb": SEEDED_SIZE_GB})
    assert back.status == 200
    assert oracle.mask_state_diff(back.state_diff, back.born_uuids) == {
        "storage": {
            "changed": {
                fixture.STORAGE_P1_UUID: {"volume_size_gb": (150, SEEDED_SIZE_GB)}
            }
        }
    }
    _assert_seeded(world)


# --------------------------------------------------------------------------
# (b) the mutation test
# --------------------------------------------------------------------------


def test_oracle_sees_the_half_commit_a_status_and_md5_oracle_calls_consistent(
    world, monkeypatch
):
    """Fault injected between the legacy ``active`` commit and the
    ``volume_size_gb`` commit: ``normalize_date_to_utc`` is made to resolve a
    date beyond P1's expiry, so the handler takes its own ``cors_400`` return
    (``storage_controller.py`` expires_on block) after ``active=false`` is
    already committed. A raising patch would NOT do: each field block swallows
    its exception into a NOP and the request would still answer 200 -- the
    exit has to be the handler's own early return. The same half-commit is
    reachable organically with ``expires_on`` past the project's (§2.c); the
    monkeypatch makes the request body minimal and the injection explicit.
    """
    from swagger_server.response_code import storage_controller

    beyond_project_expiry = datetime(2099, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(
        storage_controller,
        "normalize_date_to_utc",
        lambda date_str=None: beyond_project_expiry,
    )

    obs = _observe(
        world, "PATCH", STORAGE_PATH, {"active": False, "volume_size_gb": 160}
    )
    try:
        assert obs.status == 400, obs.body_bytes
        assert b"cannot exceed project expires_on" in obs.body_bytes

        # the half-commit, as the oracle sees it
        changed = obs.state_diff["storage"]["changed"][fixture.STORAGE_P1_UUID]
        assert changed["active"] == (True, False)
        assert "volume_size_gb" not in changed, changed
        assert set(changed) - oracle.STAMP_COLUMNS == {"active"}, changed
        now = oracle.snapshot_storage_state(world.db, world.app)
        assert now["storage"][fixture.STORAGE_P1_UUID]["volume_size_gb"] == SEEDED_SIZE_GB
        assert now["storage"][fixture.STORAGE_P1_UUID]["active"] is False
        assert obs.metrics_lines == [
            "Storage event stg:{0} modify 'active=False' by {1}".format(
                fixture.STORAGE_P1_UUID, FACOP_LABEL
            )
        ]

        # A "port" that answered the same 400 with the same bytes but, being
        # one transaction per write, left NOTHING behind. Status and md5
        # agree ...
        one_transaction_port = obs.with_facets(state_diff={}, metrics_lines=[])
        assert (one_transaction_port.status, one_transaction_port.md5) == (
            obs.status,
            obs.md5,
        )

        # ... so an oracle on status+md5 calls the case consistent; this one
        # names the two facets that actually differ and nothing else.
        differences = oracle.compare_observations(obs, one_transaction_port)
        assert oracle.facet_names(differences) == ["state_diff", "metrics_lines"], (
            differences
        )
        assert "'active': (True, False)" in differences[0]
        assert "modify 'active=False'" in differences[1]

        # And a port that reproduced the half-commit exactly (different
        # stamp) is parity: the oracle fails on the defect, not on the clock.
        faithful_port = obs.with_facets(
            state_diff={
                "storage": {
                    "changed": {
                        fixture.STORAGE_P1_UUID: {
                            "active": (True, False),
                            "modified": (fixture.FIXED_STAMP, datetime.now(timezone.utc)),
                        }
                    }
                }
            }
        )
        assert oracle.compare_observations(obs, faithful_port) == []

    finally:
        # restore P1 even when an assertion above fails: the fault is still
        # injected, so expires_on would 400 again -- lift it before the PATCH
        # back
        monkeypatch.undo()
        back = _observe(world, "PATCH", STORAGE_PATH, {"active": True})
    assert back.status == 200, back.body_bytes
    assert oracle.mask_state_diff(back.state_diff, back.born_uuids) == {
        "storage": {"changed": {fixture.STORAGE_P1_UUID: {"active": (False, True)}}}
    }
    _assert_seeded(world)


# --------------------------------------------------------------------------
# (c) create then delete round-trips the state
# --------------------------------------------------------------------------


def test_post_then_delete_round_trips_state_and_emits_create_add_delete_lines(world):
    before = oracle.snapshot_storage_state(world.db, world.app)
    volume_name = "oracle-vol-" + uuid4().hex[:8]
    body = {
        "expires_on": "2026-12-01T00:00:00+00:00",
        "project_uuid": fixture.PROJECT_P1_UUID,
        "requested_by_uuid": fixture.LEAD_UUID,
        "site_list": ["RENC"],
        "volume_name": volume_name,
        "volume_size_gb": 10,
    }

    post = _observe(world, "POST", "/storage", body)
    assert post.status == 200, post.body_bytes
    new_uuid = json.loads(post.body_bytes)["results"][0]["uuid"]
    assert post.born_uuids == {new_uuid}

    try:
        assert set(post.state_diff["storage"]) == {"added"}
        ((added_uuid, added_row),) = post.state_diff["storage"]["added"].items()
        assert added_uuid == new_uuid
        assert added_row["volume_name"] == volume_name
        # the create helper writes active=False, storage_post flips it True and
        # commits again (a second commit the port folds into its one transaction)
        assert added_row["active"] is True
        assert added_row["created_by_uuid"] == fixture.FACILITY_UUID
        assert added_row["modified_by_uuid"] == fixture.FACILITY_UUID
        # the request's expires_on is ignored when the project has one (§2.e)
        assert added_row["expires_on"] == before["storage"][fixture.STORAGE_P1_UUID][
            "expires_on"
        ].replace(year=2027, month=1, day=1)
        assert oracle._site_names(post.state_diff["storage_sites"]["added"][new_uuid]) == [
            "RENC"
        ]
        assert post.state_diff["projects_storage"] == {
            "added": {(fixture.PROJECT_P1_UUID, new_uuid)}
        }
        assert post.metrics_lines == [
            "Storage event stg:{0} create by {1}".format(new_uuid, FACOP_LABEL),
            "Project event prj:{0} modify-add storage stg:{1} by {2}".format(
                fixture.PROJECT_P1_UUID, new_uuid, FACOP_LABEL
            ),
        ]
        # masked: the new uuid is a stamp, the site id is a stamp
        masked = oracle.mask_state_diff(post.state_diff, post.born_uuids)
        assert set(masked["storage"]["added"]) == {oracle.NEW_UUID}
        assert masked["storage_sites"] == {"added": {oracle.NEW_UUID: ["RENC"]}}
        assert masked["projects_storage"] == {
            "added": {(fixture.PROJECT_P1_UUID, oracle.NEW_UUID)}
        }
        assert oracle.mask_metrics_lines(post.metrics_lines, post.born_uuids) == [
            "Storage event stg:<new-uuid> create by " + FACOP_LABEL,
            "Project event prj:{0} modify-add storage stg:<new-uuid> by {1}".format(
                fixture.PROJECT_P1_UUID, FACOP_LABEL
            ),
        ]

    finally:
        # hand the row back even when an assertion above fails, so the
        # module still leaves the seeded world behind
        delete = _observe(world, "DELETE", "/storage/" + new_uuid)
    assert delete.status == 200, delete.body_bytes
    assert set(delete.state_diff["storage"]) == {"removed"}
    assert set(delete.state_diff["storage"]["removed"]) == {new_uuid}
    assert delete.state_diff["storage_sites"] == {
        "removed": {new_uuid: post.state_diff["storage_sites"]["added"][new_uuid]}
    }
    assert delete.state_diff["projects_storage"] == {
        "removed": {(fixture.PROJECT_P1_UUID, new_uuid)}
    }
    assert delete.metrics_lines == [
        "Storage event stg:{0} delete by {1}".format(new_uuid, FACOP_LABEL)
    ]

    after = oracle.snapshot_storage_state(world.db, world.app)
    assert oracle.diff_state(before, after) == {}  # exactly, no masking needed
    _assert_seeded(world)


# --------------------------------------------------------------------------
# (d) restore_storage_world on the D4 world
# --------------------------------------------------------------------------


def _post_body(volume_name):
    """A valid S1 POST: expires_on is ignored on a project that has one
    (§2.e), so any date-time shape normalize_date_to_utc accepts will do."""
    return {
        "expires_on": "2026-12-01T00:00:00+00:00",
        "project_uuid": fixture.D4_PROJECT_S1_UUID,
        "requested_by_uuid": fixture.D4_MEMBER_UUID,
        "site_list": ["RENC"],
        "volume_name": volume_name,
        "volume_size_gb": 1,
    }


def _snapshot(world):
    return oracle.snapshot_storage_state(world.db, world.app)


def test_restore_storage_world_masks_to_empty_and_keeps_the_sharedvol_order(world):
    start = _snapshot(world)
    assert set(fixture.D4_STORAGE_UUIDS) <= set(start["storage"])

    # Untouched world: the raw diff is exactly the reassigned storage_sites
    # ids on every D4 row (the rows keep uuid, created, modified -- the
    # re-insert stamps FIXED_STAMP, as the seed did), and the mask hides it.
    fixture.restore_storage_world(world.db, world.app)
    raw = oracle.diff_state(start, _snapshot(world))
    assert set(raw) == {"storage_sites"}, raw
    assert set(raw["storage_sites"]) == {"changed"}, raw
    assert set(raw["storage_sites"]["changed"]) == set(fixture.D4_STORAGE_UUIDS)
    assert oracle.mask_state_diff(raw, frozenset()) == {}

    # A squatter: zdel-facop deleted, then POSTed back under the seeded name
    # on the seeded project (a fresh uuid). Before the fix the re-insert of
    # the seeded row hit constraint_storage. And a keeper: a POST under a
    # name the seed never used, which the restore must leave alone.
    kept_uuid = None
    try:
        gone = _observe(world, "DELETE", "/storage/" + fixture.D4_STG_DEL_FACOP)
        assert gone.status == 200, gone.body_bytes
        squat = _observe(world, "POST", "/storage", _post_body("zdel-facop"))
        assert squat.status == 200, squat.body_bytes
        keep = _observe(
            world, "POST", "/storage", _post_body("oracle-keep-" + uuid4().hex[:8])
        )
        assert keep.status == 200, keep.body_bytes
        (kept_uuid,) = keep.born_uuids

        fixture.restore_storage_world(world.db, world.app)
        now = _snapshot(world)
        assert not squat.born_uuids & set(now["storage"]), "the squatter survived"
        assert kept_uuid in now["storage"], "the keeper did not survive"
        assert now["storage"][fixture.D4_STG_DEL_FACOP]["volume_name"] == "zdel-facop"
        masked = oracle.mask_state_diff(oracle.diff_state(start, now), {kept_uuid})
        assert set(masked["storage"]) == {"added"}, masked
        assert set(masked["storage"]["added"]) == {oracle.NEW_UUID}, masked
        assert masked["storage_sites"] == {"added": {oracle.NEW_UUID: ["RENC"]}}
        assert masked["projects_storage"] == {
            "added": {(fixture.D4_PROJECT_S1_UUID, oracle.NEW_UUID)}
        }
    finally:
        if kept_uuid is not None:
            _as_facop(world, "DELETE", "/storage/" + kept_uuid)
        fixture.restore_storage_world(world.db, world.app)
    assert oracle.mask_state_diff(oracle.diff_state(start, _snapshot(world)), frozenset()) == {}
    _assert_seeded(world)

    # the (volume_name, id) tie after a restore: S1 before S2 (§13.6)
    resp = _as_facop(world, "GET", "/storage?limit=200")
    assert resp.status_code == 200, resp.get_data()
    shared = [
        row["uuid"]
        for row in json.loads(resp.get_data())["results"]
        if row["volume_name"] == "sharedvol"
    ]
    assert shared == [fixture.D4_STG_SHARED_S1, fixture.D4_STG_SHARED_S2]


# --------------------------------------------------------------------------
# (e) the module hands back the seeded world
# --------------------------------------------------------------------------


def test_module_hands_back_the_seeded_world(world):
    _assert_seeded(world)
    now = oracle.snapshot_storage_state(world.db, world.app)
    assert len(now["storage"]) == 1 + len(fixture.D4_STORAGE)
    row = now["storage"][fixture.STORAGE_P1_UUID]
    assert (row["active"], row["volume_name"], row["volume_size_gb"]) == (
        True,
        "vol-p1",
        SEEDED_SIZE_GB,
    )
    assert oracle._site_names(now["storage_sites"][fixture.STORAGE_P1_UUID]) == [
        "RENC",
        "UKY",
    ]
    assert (fixture.PROJECT_P1_UUID, fixture.STORAGE_P1_UUID) in now["projects_storage"]
    assert len(now["projects_storage"]) == 1 + sum(row[-1] for row in fixture.D4_STORAGE)
