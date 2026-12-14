"""DB-free tests for the SECOND cause of the person_refresh treadmill.

#237 fixed one cause -- a CoPersonRole with ``CouId: null`` -- and
test_person_refresh_treadmill.py pins it. This file pins the other one, which
that fix does not cover and which no v2 tier has ever executed.

``people_roles`` is unique on **(co_cou_id, people_id)** -- one row per COU
membership -- while ``update_people_roles`` looks a role up by
``co_person_role_id``. COmanage can hold TWO live CoPersonRoles for one person
in one COU, so the second one misses the lookup, is classed as ``roles_added``,
and collides on insert. The old handler logged ``DUPLICATE ROLE`` and set
``success = False``.

That reaches strict refresh exactly as the CouId-null case did:
``update_fabric_person(fail_on_partial=True)`` -- the worker's ``person_refresh``
job -- raises before it stamps ``fab_person.updated``, so the person stays
permanently stale, every login re-enqueues, and each job burns five attempts
into ``dead_letter``. #238's producer-side breaker bounds the churn; it does
not make the refresh succeed.

Measured on uis (production, 1.x) over one 7-day container log, 2026-09-08:
266 collisions from **15 distinct people** across 3 COUs -- 0.45% of 3313. 1.x
masks it because ``update_fabric_person`` discards the substep return and
stamps ``updated`` anyway; all 15 look freshly refreshed there. The mask comes
off at 16b.

The membership row that already exists mirrors the membership; the duplicate
carries nothing the model can hold, and COmanage keeps returning both ids
forever -- so this is skipped, not retried and not adopted onto the existing
row (adopting flaps the row between the two ids on every refresh).
"""

import importlib
import pkgutil
from types import SimpleNamespace

import pytest

import swagger_server.database.models as _models_pkg
from swagger_server.response_code import comanage_utils, people_utils

# Import the full model graph before constructing ORM instances (the
# test_person_refresh_treadmill precedent): production does this in
# __main__.py's Alembic fence, and a partially-imported graph trips the
# string-based relationships.
for _m in pkgutil.iter_modules(_models_pkg.__path__):
    importlib.import_module("swagger_server.database.models.{0}".format(_m.name))


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------


class _RolesQuery:
    """people_roles lookups, keyed the two ways the refresh loop asks.

    The loop resolves an existing role by ``co_person_role_id``; the duplicate
    guard resolves the membership by ``(co_cou_id, people_id)``. A fake that
    answered both out of one bucket could not tell a collision apart from an
    ordinary update, so the two are deliberately separate dicts.
    """

    def __init__(self, by_role_id=None, by_membership=None):
        self._by_role_id = dict(by_role_id or {})
        self._by_membership = dict(by_membership or {})
        self.calls = []
        self._pending = {}

    def filter_by(self, **kwargs):
        self.calls.append(kwargs)
        self._pending = kwargs
        return self

    def one_or_none(self):
        kw = self._pending
        if "co_person_role_id" in kw:
            return self._by_role_id.get(kw["co_person_role_id"])
        if "co_cou_id" in kw and "people_id" in kw:
            return self._by_membership.get((kw["co_cou_id"], kw["people_id"]))
        return None


class _GroupsQuery:
    """groups lookup keyed by co_cou_id, like the real table."""

    def __init__(self, by_cou_id):
        self._by_cou_id = dict(by_cou_id)
        self._pending = None

    def filter_by(self, **kwargs):
        self._pending = kwargs.get("co_cou_id")
        return self

    def one_or_none(self):
        return self._by_cou_id.get(self._pending)


def _build_integrity_error(constraint, with_diag):
    from sqlalchemy.exc import IntegrityError

    orig = Exception(
        'duplicate key value violates unique constraint "{0}"\n'
        "DETAIL:  Key (co_cou_id, people_id)=(23, 1589) already exists.".format(
            constraint
        )
    )
    if with_diag:
        orig.diag = SimpleNamespace(constraint_name=constraint)
    return IntegrityError("INSERT INTO people_roles ...", {}, orig)


# people_id / co_cou_id below are the real uis shape: the person holds
# fabric-active-users (COU 23) under one CoPersonRole and COmanage returns a
# second live one in the same COU.
PERSON_ID = 1589
COU_ACTIVE = 23
LOCAL_ROLE_ID = 15566
DUPLICATE_ROLE_ID = 41654


def _roles_env(
    monkeypatch,
    co_roles,
    groups=None,
    local_roles=(),
    memberships=(),
    commit_error=None,
):
    """Wire update_people_roles' collaborators; return the recorded call log.

    ``local_roles``  - rows people_roles already holds, keyed by co_person_role_id
    ``memberships``  - (co_cou_id, people_id) pairs people_roles already holds
    ``commit_error`` - raised by the FIRST commit that follows an add(), to
                       exercise the race backstop rather than the guard.
    """
    log = {"created": [], "commits": 0, "added": []}
    person = SimpleNamespace(
        id=PERSON_ID,
        uuid="person-{0}".format(PERSON_ID),
        co_person_id=42,
        roles=list(local_roles),
    )

    monkeypatch.setattr(
        comanage_utils,
        "FabricPeople",
        SimpleNamespace(
            query=SimpleNamespace(
                filter_by=lambda **kw: SimpleNamespace(one_or_none=lambda: person)
            )
        ),
    )

    roles_query = _RolesQuery(
        by_role_id={r.co_person_role_id: r for r in local_roles},
        by_membership={pair: object() for pair in memberships},
    )

    class _FakeRole:
        """Callable stand-in: update_people_roles both queries and instantiates."""

        query = roles_query

        def __init__(self):
            log["created"].append(self)

    monkeypatch.setattr(comanage_utils, "FabricRoles", _FakeRole)
    monkeypatch.setattr(
        comanage_utils,
        "FabricGroups",
        SimpleNamespace(query=_GroupsQuery(groups or {})),
    )
    monkeypatch.setattr(
        comanage_utils,
        "api",
        SimpleNamespace(
            coperson_roles_view_per_coperson=lambda coperson_id: {
                "CoPersonRoles": co_roles
            }
        ),
    )
    monkeypatch.setattr(
        comanage_utils, "import_comanage_group", lambda co_cou_id: False
    )

    def _commit():
        log["commits"] += 1
        if commit_error is not None and log["added"]:
            raise commit_error

    monkeypatch.setattr(
        comanage_utils.db,
        "session",
        SimpleNamespace(
            add=lambda obj: log["added"].append(obj),
            commit=_commit,
            rollback=lambda: None,
        ),
    )
    log["roles_query"] = roles_query
    return log


def _local_role(role_id, cou_id):
    return SimpleNamespace(
        co_person_role_id=role_id,
        co_cou_id=cou_id,
        affiliation="member",
        name="fabric-active-users",
        description="active",
        status="Active",
        id=role_id,
    )


def _active(role_id, cou_id):
    return {"Id": role_id, "CouId": cou_id, "Status": "Active"}


# ---------------------------------------------------------------------------
# the defect: a duplicate COU membership is not a failed step
# ---------------------------------------------------------------------------


def test_duplicate_cou_membership_is_skipped_not_failed(monkeypatch):
    """The uis shape: one COU, one local row, two live CoPersonRoles.

    This is the whole bug. Reported as a failure it reaches strict refresh,
    which raises before the stamp and dead-letters the person forever.
    """
    log = _roles_env(
        monkeypatch,
        co_roles=[
            _active(LOCAL_ROLE_ID, COU_ACTIVE),
            _active(DUPLICATE_ROLE_ID, COU_ACTIVE),
        ],
        groups={
            COU_ACTIVE: SimpleNamespace(
                name="fabric-active-users", description="active"
            )
        },
        local_roles=[_local_role(LOCAL_ROLE_ID, COU_ACTIVE)],
        memberships=[(COU_ACTIVE, PERSON_ID)],
    )
    assert (
        comanage_utils.update_people_roles(fab_person_id=PERSON_ID, co_person_id=42)
        is True
    )
    # and no second row was even attempted -- the guard runs before the insert
    assert log["created"] == []
    assert log["added"] == []


def test_duplicate_is_rejected_before_it_reaches_the_database(monkeypatch):
    """The guard must query (co_cou_id, people_id), not rely on the constraint.

    Catching the IntegrityError alone would leave the rollback mid-loop and
    keep 266 error lines a week on uis; the lookup is what makes the skip cheap
    and silent.
    """
    log = _roles_env(
        monkeypatch,
        co_roles=[_active(DUPLICATE_ROLE_ID, COU_ACTIVE)],
        groups={
            COU_ACTIVE: SimpleNamespace(
                name="fabric-active-users", description="active"
            )
        },
        memberships=[(COU_ACTIVE, PERSON_ID)],
    )
    assert (
        comanage_utils.update_people_roles(fab_person_id=PERSON_ID, co_person_id=42)
        is True
    )
    assert {"co_cou_id": COU_ACTIVE, "people_id": PERSON_ID} in log["roles_query"].calls


def test_duplicate_does_not_poison_its_siblings(monkeypatch):
    """A genuinely new COU alongside the duplicate is still written."""
    other_cou = 2846
    log = _roles_env(
        monkeypatch,
        co_roles=[
            _active(DUPLICATE_ROLE_ID, COU_ACTIVE),
            _active(40941, other_cou),
        ],
        groups={
            COU_ACTIVE: SimpleNamespace(
                name="fabric-active-users", description="active"
            ),
            other_cou: SimpleNamespace(name="project-pm", description="pm"),
        },
        memberships=[(COU_ACTIVE, PERSON_ID)],
    )
    assert (
        comanage_utils.update_people_roles(fab_person_id=PERSON_ID, co_person_id=42)
        is True
    )
    assert len(log["created"]) == 1  # only the new COU


def test_new_cou_membership_is_still_created(monkeypatch):
    """Non-regression: with no existing membership the row is created as before."""
    log = _roles_env(
        monkeypatch,
        co_roles=[_active(DUPLICATE_ROLE_ID, COU_ACTIVE)],
        groups={
            COU_ACTIVE: SimpleNamespace(
                name="fabric-active-users", description="active"
            )
        },
        memberships=[],
    )
    assert (
        comanage_utils.update_people_roles(fab_person_id=PERSON_ID, co_person_id=42)
        is True
    )
    assert len(log["created"]) == 1
    assert len(log["added"]) == 1


def test_membership_guard_is_scoped_to_this_person(monkeypatch):
    """Another person's row in the same COU must not suppress this person's."""
    log = _roles_env(
        monkeypatch,
        co_roles=[_active(DUPLICATE_ROLE_ID, COU_ACTIVE)],
        groups={
            COU_ACTIVE: SimpleNamespace(
                name="fabric-active-users", description="active"
            )
        },
        memberships=[(COU_ACTIVE, PERSON_ID + 1)],
    )
    assert (
        comanage_utils.update_people_roles(fab_person_id=PERSON_ID, co_person_id=42)
        is True
    )
    assert len(log["created"]) == 1


# ---------------------------------------------------------------------------
# the race backstop, and the errors it must NOT swallow
# ---------------------------------------------------------------------------


def test_raced_insert_is_not_a_failed_step(monkeypatch):
    """A concurrent refresh wrote the membership first.

    The outcome is the intended one -- the row exists -- so it is not a failure
    and must not freeze the person.
    """
    _roles_env(
        monkeypatch,
        co_roles=[_active(DUPLICATE_ROLE_ID, COU_ACTIVE)],
        groups={
            COU_ACTIVE: SimpleNamespace(
                name="fabric-active-users", description="active"
            )
        },
        memberships=[],
        commit_error=_build_integrity_error("constraint_fabric_roles", True),
    )
    assert (
        comanage_utils.update_people_roles(fab_person_id=PERSON_ID, co_person_id=42)
        is True
    )


def test_other_insert_error_still_fails(monkeypatch):
    """The transient case keeps its retry and must not be swept up by the fix."""
    _roles_env(
        monkeypatch,
        co_roles=[_active(DUPLICATE_ROLE_ID, COU_ACTIVE)],
        groups={
            COU_ACTIVE: SimpleNamespace(
                name="fabric-active-users", description="active"
            )
        },
        memberships=[],
        commit_error=RuntimeError("connection reset"),
    )
    assert (
        comanage_utils.update_people_roles(fab_person_id=PERSON_ID, co_person_id=42)
        is False
    )


def test_a_different_constraint_still_fails(monkeypatch):
    """Only THIS constraint is benign; another unique index is a real failure."""
    _roles_env(
        monkeypatch,
        co_roles=[_active(DUPLICATE_ROLE_ID, COU_ACTIVE)],
        groups={
            COU_ACTIVE: SimpleNamespace(
                name="fabric-active-users", description="active"
            )
        },
        memberships=[],
        commit_error=_build_integrity_error("constraint_some_other_thing", True),
    )
    assert (
        comanage_utils.update_people_roles(fab_person_id=PERSON_ID, co_person_id=42)
        is False
    )


# ---------------------------------------------------------------------------
# is_duplicate_cou_membership
# ---------------------------------------------------------------------------


def test_constraint_is_read_from_diagnostics_first():
    assert (
        comanage_utils.is_duplicate_cou_membership(
            _build_integrity_error("constraint_fabric_roles", True)
        )
        is True
    )
    assert (
        comanage_utils.is_duplicate_cou_membership(
            _build_integrity_error("constraint_some_other_thing", True)
        )
        is False
    )


def test_constraint_falls_back_to_the_message_without_diagnostics():
    """Drivers that do not populate diag must still classify correctly."""
    assert (
        comanage_utils.is_duplicate_cou_membership(
            _build_integrity_error("constraint_fabric_roles", False)
        )
        is True
    )
    assert (
        comanage_utils.is_duplicate_cou_membership(
            _build_integrity_error("constraint_some_other_thing", False)
        )
        is False
    )


def test_non_integrity_errors_are_never_duplicates():
    assert comanage_utils.is_duplicate_cou_membership(RuntimeError("boom")) is False
    assert (
        comanage_utils.is_duplicate_cou_membership(
            RuntimeError('unique constraint "constraint_fabric_roles"')
        )
        is False
    )


# ---------------------------------------------------------------------------
# why True matters: the freeze it prevents in strict refresh
# ---------------------------------------------------------------------------


def _strict_refresh_env(monkeypatch, roles_result):
    """Drive update_fabric_person's strict arm with only update_people_roles varying."""
    person = SimpleNamespace(
        id=PERSON_ID,
        uuid="person-{0}".format(PERSON_ID),
        co_person_id=42,
        roles=[],
        active=False,
        updated=None,
    )
    for name in (
        "update_email_addresses",
        "update_user_subject_identities",
        "update_user_org_affiliations",
        "verify_token_holder_membership",
        "set_jupyterhub_role",
    ):
        monkeypatch.setattr(people_utils, name, lambda *a, **k: True)
    monkeypatch.setattr(
        people_utils, "update_people_roles", lambda *a, **k: roles_result
    )
    monkeypatch.setattr(
        people_utils.db,
        "session",
        SimpleNamespace(commit=lambda: None, rollback=lambda: None),
    )
    return person


def test_failed_roles_step_freezes_the_person(monkeypatch):
    """The mechanism the fix defuses: no stamp, so the person stays stale.

    Pinned so the fix cannot be read as cosmetic -- False here is what turns
    one COmanage duplicate into a permanent dead-letter loop.
    """
    person = _strict_refresh_env(monkeypatch, roles_result=False)
    with pytest.raises(RuntimeError, match="update_people_roles"):
        people_utils.update_fabric_person(fab_person=person, fail_on_partial=True)
    assert person.updated is None


def test_skipped_duplicate_lets_strict_refresh_stamp(monkeypatch):
    """With the duplicate skipped, the same person refreshes and is stamped."""
    person = _strict_refresh_env(monkeypatch, roles_result=True)
    assert (
        people_utils.update_fabric_person(fab_person=person, fail_on_partial=True)
        is True
    )
    assert person.updated is not None
