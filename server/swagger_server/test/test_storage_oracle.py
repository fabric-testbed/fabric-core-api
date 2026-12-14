"""17e-2: the storage state oracle's pure half, pinned without a database.

``_storage_oracle`` reduces one request to an ``Observation`` and compares
two of them under the masked-stamp rule. ``test_storage_oracle_live.py``
proves the oracle against the legacy stack (and mutation-tests it on the
half-commit); this module pins the functions that never touch a session --
``diff_state``, ``mask_state_diff``, ``mask_metrics_lines``,
``compare_observations`` -- on hand-built snapshots, so a change to the
diff or mask semantics is red in the default ``uv run pytest`` run and not
only behind FASTAPI_PILOT_TEST_DSN.
"""

import hashlib
from datetime import datetime, timezone

from swagger_server.test import _storage_oracle as oracle

UTC = timezone.utc
S1 = "e5000000-0000-4000-8000-0000000000b1"
ALPHA = "f5000000-0000-4000-8000-000000000001"
BETA = "f5000000-0000-4000-8000-000000000012"
BORN = "0f3f5b1e-7c2a-4d9b-8e4f-1a2b3c4d5e6f"  # a uuid4 a request created
STAMP_A = datetime(2026, 1, 1, tzinfo=UTC)
STAMP_B = datetime(2026, 10, 20, 12, 0, 0, tzinfo=UTC)


def _row(**overrides):
    row = {
        "active": True,
        "expires_on": datetime(2027, 2, 1, tzinfo=UTC),
        "volume_name": "alpha-vol",
        "volume_size_gb": 10,
        "modified": STAMP_A,
        "modified_by_uuid": None,
        "created_by_uuid": None,
        "project_id": 1,
        "requested_by_id": 1,
        "created": STAMP_A,
    }
    row.update(overrides)
    return row


def _masked_row(**overrides):
    """A row as ``mask_state_diff`` renders it: the ``modified`` stamp gone
    from added and removed rows as well as from changed ones."""
    return {k: v for k, v in _row(**overrides).items() if k not in oracle.STAMP_COLUMNS}


def _world(rows, sites=None, links=None):
    """A snapshot from ``{uuid: row}``; every row gets a (possibly empty)
    site list, as ``snapshot_storage_state`` guarantees."""
    state = oracle.empty_state()
    state["storage"] = {k: dict(v) for k, v in rows.items()}
    state["storage_sites"] = {k: list((sites or {}).get(k, [])) for k in rows}
    state["projects_storage"] = set(links or ())
    return state


def _observation(status=200, body=b"{}", state_diff=None, lines=(), born=()):
    return oracle.Observation(
        status=status,
        body_bytes=body,
        md5=hashlib.md5(body).hexdigest(),
        state_diff=state_diff or {},
        metrics_lines=list(lines),
        born_uuids=frozenset(born),
    )


# --------------------------------------------------------------------------
# diff_state
# --------------------------------------------------------------------------


def test_diff_of_an_unchanged_world_is_empty():
    world = _world({ALPHA: _row()}, {ALPHA: [(1, "RENC"), (2, "UKY")]}, {(S1, ALPHA)})
    assert oracle.diff_state(world, world) == {}


def test_diff_names_an_added_row_with_its_sites_and_link():
    before = _world({ALPHA: _row()}, {ALPHA: [(1, "RENC")]}, {(S1, ALPHA)})
    after = _world(
        {ALPHA: _row(), BORN: _row(volume_name="new-vol")},
        {ALPHA: [(1, "RENC")], BORN: [(7, "RENC"), (8, "UKY")]},
        {(S1, ALPHA), (S1, BORN)},
    )
    assert oracle.diff_state(before, after) == {
        "storage": {"added": {BORN: _row(volume_name="new-vol")}},
        "storage_sites": {"added": {BORN: [(7, "RENC"), (8, "UKY")]}},
        "projects_storage": {"added": {(S1, BORN)}},
    }


def test_diff_names_a_removed_row_with_its_sites_and_link():
    before = _world(
        {ALPHA: _row(), BETA: _row(volume_name="beta-vol")},
        {ALPHA: [(1, "RENC")], BETA: [(3, "TACC")]},
        {(S1, ALPHA), (S1, BETA)},
    )
    after = _world({ALPHA: _row()}, {ALPHA: [(1, "RENC")]}, {(S1, ALPHA)})
    assert oracle.diff_state(before, after) == {
        "storage": {"removed": {BETA: _row(volume_name="beta-vol")}},
        "storage_sites": {"removed": {BETA: [(3, "TACC")]}},
        "projects_storage": {"removed": {(S1, BETA)}},
    }


def test_diff_names_only_the_changed_columns_before_and_after():
    before = _world({ALPHA: _row()})
    after = _world({ALPHA: _row(volume_size_gb=70, modified=STAMP_B)})
    assert oracle.diff_state(before, after) == {
        "storage": {
            "changed": {
                ALPHA: {"volume_size_gb": (10, 70), "modified": (STAMP_A, STAMP_B)}
            }
        }
    }


def test_diff_treats_site_order_as_a_change():
    """The relationship is ordered by storage_sites.id; the same set in a
    different order is a different wire body, so it is a different state."""
    before = _world({ALPHA: _row()}, {ALPHA: [(1, "RENC"), (2, "UKY")]})
    after = _world({ALPHA: _row()}, {ALPHA: [(9, "UKY"), (10, "RENC")]})
    assert oracle.diff_state(before, after) == {
        "storage_sites": {
            "changed": {ALPHA: ([(1, "RENC"), (2, "UKY")], [(9, "UKY"), (10, "RENC")])}
        }
    }


def test_diff_names_a_moved_project_link_on_an_unchanged_row():
    s2 = "e5000000-0000-4000-8000-0000000000b2"
    before = _world({ALPHA: _row()}, links={(S1, ALPHA)})
    after = _world({ALPHA: _row()}, links={(s2, ALPHA)})
    assert oracle.diff_state(before, after) == {
        "projects_storage": {"added": {(s2, ALPHA)}, "removed": {(S1, ALPHA)}}
    }


# --------------------------------------------------------------------------
# mask_state_diff / mask_metrics_lines
# --------------------------------------------------------------------------


def test_mask_drops_the_modified_stamp_and_a_row_left_with_nothing_else():
    diff = {
        "storage": {
            "changed": {
                ALPHA: {"modified": (STAMP_A, STAMP_B)},
                BETA: {"volume_size_gb": (22, 23), "modified": (STAMP_A, STAMP_B)},
            }
        }
    }
    assert oracle.mask_state_diff(diff, frozenset()) == {
        "storage": {"changed": {BETA: {"volume_size_gb": (22, 23)}}}
    }


def test_mask_drops_site_ids_and_keeps_the_site_order():
    diff = {
        "storage_sites": {
            "added": {BETA: [(7, "UKY"), (8, "RENC")]},
            "changed": {ALPHA: ([(1, "RENC"), (2, "UKY")], [(9, "UKY"), (10, "RENC")])},
        }
    }
    assert oracle.mask_state_diff(diff, frozenset()) == {
        "storage_sites": {
            "added": {BETA: ["UKY", "RENC"]},
            "changed": {ALPHA: (["RENC", "UKY"], ["UKY", "RENC"])},
        }
    }


def test_mask_drops_a_site_list_re_inserted_under_new_ids_only():
    """The restore_storage_world shape: every row's sites deleted and
    re-inserted in the same order, so the raw diff names an id-only change
    on each -- and, beside it, a ``modified`` that moved back. Masked, the
    world is untouched: ``{}``, not a changed entry whose before equals its
    after."""
    diff = {
        "storage": {"changed": {ALPHA: {"modified": (STAMP_B, STAMP_A)}}},
        "storage_sites": {
            "changed": {
                ALPHA: ([(1, "RENC"), (2, "UKY")], [(40, "RENC"), (41, "UKY")]),
                BETA: ([(3, "TACC")], [(42, "TACC")]),
            }
        },
    }
    assert oracle.mask_state_diff(diff, frozenset()) == {}


def test_mask_replaces_a_born_rows_created_and_keeps_a_seeded_rows():
    """``created`` is in the snapshot so a re-insert that lost it would show;
    it is a stamp only on the row the request bore."""
    diff = {
        "storage": {
            "added": {BORN: _row(volume_name="new-vol", created=STAMP_B)},
            "removed": {ALPHA: _row()},
        }
    }
    masked = oracle.mask_state_diff(diff, frozenset({BORN}))
    assert masked["storage"]["added"][oracle.NEW_UUID]["created"] == oracle.NEW_CREATED
    assert masked["storage"]["removed"][ALPHA]["created"] == STAMP_A
    # a changed row's created masks to an equal pair and drops out, so a
    # case that extends born_uuids to a row an earlier step made still
    # compares its other columns
    diff = {"storage": {"changed": {BORN: {"created": (STAMP_A, STAMP_B)}}}}
    assert oracle.mask_state_diff(diff, frozenset({BORN})) == {}
    assert oracle.mask_state_diff(diff, frozenset()) == diff


def test_mask_replaces_a_born_uuid_in_rows_sites_links_and_lines_only():
    diff = {
        "storage": {"added": {BORN: _row(volume_name="new-vol")}},
        "storage_sites": {"added": {BORN: [(7, "RENC")]}},
        "projects_storage": {"added": {(S1, BORN)}},
    }
    masked = oracle.mask_state_diff(diff, frozenset({BORN}))
    assert masked == {
        "storage": {
            "added": {
                oracle.NEW_UUID: _masked_row(
                    volume_name="new-vol", created=oracle.NEW_CREATED
                )
            }
        },
        "storage_sites": {"added": {oracle.NEW_UUID: ["RENC"]}},
        "projects_storage": {"added": {(S1, oracle.NEW_UUID)}},
    }
    lines = [
        "Storage event stg:%s create by usr:%s" % (BORN, ALPHA),
        "Project event prj:%s modify-add storage stg:%s by usr:%s" % (S1, BORN, ALPHA),
    ]
    assert oracle.mask_metrics_lines(lines, frozenset({BORN})) == [
        "Storage event stg:<new-uuid> create by usr:%s" % ALPHA,
        "Project event prj:%s modify-add storage stg:<new-uuid> by usr:%s" % (S1, ALPHA),
    ]


def test_mask_leaves_a_pre_existing_uuid_alone_but_still_drops_its_stamp():
    """Only the request's own rows are stamps; a seeded uuid stays itself --
    while ``modified`` is a stamp on every row, removed ones included."""
    diff = {"storage": {"removed": {ALPHA: _row()}}}
    assert oracle.mask_state_diff(diff, frozenset({BORN})) == {
        "storage": {"removed": {ALPHA: _masked_row()}}
    }


# --------------------------------------------------------------------------
# compare_observations
# --------------------------------------------------------------------------

_PATCH_OK = b'{"results": [], "size": 0, "status": 200, "type": "no_content"}'


def test_same_status_and_md5_with_a_different_state_diff_names_state_diff():
    """The half-commit shape: status and bytes agree, the rows do not."""
    legacy = _observation(
        body=_PATCH_OK,
        state_diff={"storage": {"changed": {ALPHA: {"active": (True, False)}}}},
    )
    port = legacy.with_facets(state_diff={})
    assert oracle.facet_names(oracle.compare_observations(legacy, port)) == [
        "state_diff"
    ]


def test_a_faithful_port_that_stamps_modified_differently_is_parity():
    legacy = _observation(
        body=_PATCH_OK,
        state_diff={
            "storage": {
                "changed": {
                    ALPHA: {"volume_size_gb": (10, 70), "modified": (STAMP_A, STAMP_A)}
                }
            }
        },
        lines=["Storage event stg:%s modify 'volume_size_gb=70' by usr:x" % ALPHA],
    )
    port = legacy.with_facets(
        state_diff={
            "storage": {
                "changed": {
                    ALPHA: {"volume_size_gb": (10, 70), "modified": (STAMP_A, STAMP_B)}
                }
            }
        }
    )
    assert oracle.compare_observations(legacy, port) == []


def test_a_different_actor_label_in_an_audit_line_names_metrics_lines():
    legacy = _observation(
        body=_PATCH_OK,
        lines=["Storage event stg:%s modify 'active=False' by usr:%s" % (ALPHA, BETA)],
    )
    port = legacy.with_facets(
        metrics_lines=[
            "Storage event stg:%s modify 'active=False' by tok:%s" % (ALPHA, BETA)
        ]
    )
    assert oracle.facet_names(oracle.compare_observations(legacy, port)) == [
        "metrics_lines"
    ]


def test_a_post_body_differing_only_in_born_uuid_and_created_on_is_parity():
    """The POST 200 carries the new uuid and now(); masked, both stacks agree
    -- and the born uuid is masked by EACH observation's own set."""
    other = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
    template = (
        b'{"results": [{"created_on": "%s", "uuid": "%s", "volume_name": "v"}],'
        b' "size": 1, "status": 200, "type": "storage.details"}'
    )
    legacy = _observation(
        body=template % (b"2026-10-20 12:00:00.000001+00:00", BORN.encode()),
        state_diff={
            "storage": {"added": {BORN: _row(volume_name="v", created=STAMP_A)}}
        },
        lines=["Storage event stg:%s create by usr:x" % BORN],
        born={BORN},
    )
    port = _observation(
        body=template % (b"2026-10-20 12:00:07.123456+00:00", other.encode()),
        state_diff={
            "storage": {"added": {other: _row(volume_name="v", created=STAMP_B)}}
        },
        lines=["Storage event stg:%s create by usr:x" % other],
        born={other},
    )
    assert legacy.md5 != port.md5
    assert oracle.compare_observations(legacy, port) == []


def test_a_port_rendering_created_on_in_another_shape_is_a_body_difference():
    """Only the digits of ``created_on`` are masked: legacy renders
    ``str(datetime)`` (space, microseconds, ``+00:00``); a port that renders
    ISO-8601 ``T...Z`` has changed the wire, and the oracle says ``body``."""
    template = (
        b'{"results": [{"created_on": "%s", "uuid": "%s", "volume_name": "v"}],'
        b' "size": 1, "status": 200, "type": "storage.details"}'
    )
    legacy = _observation(
        body=template % (b"2026-10-20 12:00:07.123456+00:00", BORN.encode()),
        born={BORN},
    )
    port = legacy.with_facets(
        body_bytes=template % (b"2026-10-20T12:00:07Z", BORN.encode())
    )
    assert oracle.facet_names(oracle.compare_observations(legacy, port)) == ["body"]
    assert oracle.mask_body(legacy.body_bytes, legacy.born_uuids) == (
        template % (b"NNNN-NN-NN NN:NN:NN.NNNNNN+NN:NN", oracle.NEW_UUID.encode())
    )


def test_status_and_body_are_named_before_state_and_lines():
    legacy = _observation(status=200, body=_PATCH_OK)
    port = _observation(status=400, body=b'{"status": 400}')
    assert oracle.facet_names(oracle.compare_observations(legacy, port)) == [
        "status",
        "body",
    ]
