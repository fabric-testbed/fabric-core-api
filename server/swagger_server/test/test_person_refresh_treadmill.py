"""DB-free tests for the person_refresh dead-letter treadmill.

Observed on beta-3 2026-09-02: two dead-lettered ``person_refresh`` jobs, same
person, same error, both 5/5 attempts --
``update_fabric_person() incomplete refresh steps: update_people_roles``.

COmanage returned 18 CoPersonRoles for that person; 17 resolved and one carried
``CouId: null``. A CoPersonRole with no CouId is a CO-level membership rather
than a COU-backed role, so ``import_comanage_group`` took a 404 on
``cous/None.json`` and ``update_people_roles`` reported a failed step -- an
UNSATISFIABLE one, which no retry can fix.

Two independent defects made that permanent:

1. ``update_people_roles`` treated a COU-less role as a failure at all. It is
   not: FABRIC mirrors only COU-backed roles, so there is nothing to resolve.
2. Strict refresh raises before ``fab_person.updated`` is stamped, and the
   singleton index is partial on ('queued', 'claimed'). So the person stayed
   stale forever, every login enqueued a fresh job, and each job burned five
   attempts into dead_letter -- one dead letter per login burst, unbounded.

(1) is fixed at the source; (2) is fixed cause-agnostically with a
producer-side breaker, because ANY persistently-failing refresh (COmanage down
for a day, say) produces the same treadmill across the whole user base.
"""

import importlib
import pkgutil
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import swagger_server.database.models as _models_pkg
from swagger_server.database import job_queue_ops
from swagger_server.response_code import comanage_utils, person_refresh

# Import the full model graph before constructing ORM instances or compiling
# selects (the test_job_queue_ops precedent): production does this in
# __main__.py's Alembic fence, and a partially-imported graph trips the
# string-based relationships.
for _m in pkgutil.iter_modules(_models_pkg.__path__):
    importlib.import_module("swagger_server.database.models.{0}".format(_m.name))

_UTC = timezone.utc


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------


class _OneOrNoneQuery:
    """Minimal .query.filter_by(...).one_or_none() stand-in."""

    def __init__(self, result=None):
        self._result = result
        self.calls = []

    def filter_by(self, **kwargs):
        self.calls.append(kwargs)
        return self

    def one_or_none(self):
        return self._result


class _GroupsQuery:
    """groups lookup keyed by co_cou_id, like the real table.

    Deliberately NOT a constant: a fake that resolves ANY co_cou_id -- None
    included -- would let a COU-less role sail through the group branch and
    quietly stop these tests from reproducing the defect at all.
    """

    def __init__(self, by_cou_id):
        self._by_cou_id = dict(by_cou_id)
        self._pending = None

    def filter_by(self, **kwargs):
        self._pending = kwargs.get("co_cou_id")
        return self

    def one_or_none(self):
        return self._by_cou_id.get(self._pending)


def _roles_env(monkeypatch, co_roles, groups=None, import_result=False):
    """Wire update_people_roles' collaborators; return the recorded call log."""
    log = {"imports": [], "commits": 0}
    person = SimpleNamespace(id=1, uuid="person-1", co_person_id=42, roles=[])

    monkeypatch.setattr(
        comanage_utils, "FabricPeople", SimpleNamespace(query=_OneOrNoneQuery(person))
    )
    class _FakeRole:
        """Callable stand-in: update_people_roles both queries and instantiates."""

        query = _OneOrNoneQuery(None)

        def __init__(self):
            log.setdefault("created", []).append(self)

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

    def _import_group(co_cou_id):
        log["imports"].append(co_cou_id)
        return import_result

    monkeypatch.setattr(comanage_utils, "import_comanage_group", _import_group)
    monkeypatch.setattr(
        comanage_utils.db,
        "session",
        SimpleNamespace(
            add=lambda _obj: None,
            commit=lambda: log.__setitem__("commits", log["commits"] + 1),
            rollback=lambda: None,
        ),
    )
    return log


# ---------------------------------------------------------------------------
# D1 - a COU-less COmanage role is not a failure
# ---------------------------------------------------------------------------


def test_cou_less_role_is_skipped_not_failed(monkeypatch):
    """CouId: null must not make update_people_roles report a failed step.

    This is the whole bug: reported as a failure it reaches strict refresh,
    which raises before the stamp and dead-letters forever.
    """
    log = _roles_env(monkeypatch, [{"Id": 1, "CouId": None, "Status": "Active"}])
    assert comanage_utils.update_people_roles(fab_person_id=1, co_person_id=42) is True
    # and it never asks COmanage for cous/None.json again
    assert log["imports"] == []


def test_cou_less_role_does_not_poison_its_siblings(monkeypatch):
    """The COU-backed roles alongside it still resolve normally."""
    group = SimpleNamespace(name="fabric-active-users", description="active")
    log = _roles_env(
        monkeypatch,
        [
            {"Id": 1, "CouId": None, "Status": "Active"},
            {"Id": 2, "CouId": 452, "Status": "Active"},
        ],
        groups={452: group},
    )
    assert comanage_utils.update_people_roles(fab_person_id=1, co_person_id=42) is True
    assert log["imports"] == []
    assert log["commits"] >= 1  # the COU-backed role was written


def test_unimportable_real_cou_still_fails(monkeypatch):
    """The transient case keeps its retry: a REAL co_cou_id we could not import
    is a failure worth retrying, and must not be swept up by the None fix."""
    log = _roles_env(
        monkeypatch,
        [{"Id": 2, "CouId": 999, "Status": "Active"}],
        groups={},
        import_result=False,
    )
    assert comanage_utils.update_people_roles(fab_person_id=1, co_person_id=42) is False
    assert log["imports"] == [999]


# ---------------------------------------------------------------------------
# D2 - the producer-side breaker
# ---------------------------------------------------------------------------


def test_recent_dead_letter_disabled_by_nonpositive_cooldown():
    """The escape hatch must not touch the session at all."""
    assert (
        job_queue_ops.recent_dead_letter("person_refresh", "p1", within_seconds=0)
        is None
    )
    assert (
        job_queue_ops.recent_dead_letter("person_refresh", "p1", within_seconds=-1)
        is None
    )


def test_recent_dead_letter_window_is_measured_from_finished_at(monkeypatch):
    captured = {}

    def _first_scalar(_session, stmt):
        captured["stmt"] = stmt
        return "row"

    monkeypatch.setattr(job_queue_ops, "_session_or_default", lambda _s: object())
    monkeypatch.setattr(job_queue_ops, "_first_scalar", _first_scalar)
    now = datetime.now(_UTC)
    assert (
        job_queue_ops.recent_dead_letter(
            "person_refresh", "p1", within_seconds=3600, now=now
        )
        == "row"
    )
    compiled = str(captured["stmt"])
    assert "finished_at" in compiled
    assert "job_type" in compiled and "resource_key" in compiled


def _breaker_env(monkeypatch, dead_letter):
    enqueued = []

    monkeypatch.setattr(
        person_refresh,
        "recent_dead_letter",
        lambda job_type, resource_key, within_seconds: dead_letter,
    )

    def _fake_enqueue(job_type, payload_json=None, resource_key=None, **_kwargs):
        enqueued.append((job_type, resource_key))
        return SimpleNamespace(uuid="job-1"), True

    monkeypatch.setattr(person_refresh, "enqueue_job", _fake_enqueue)
    return enqueued


def test_enqueue_skipped_while_dead_letter_is_inside_cooldown(monkeypatch):
    row = SimpleNamespace(
        uuid="dead-1", finished_at=datetime.now(_UTC) - timedelta(minutes=5)
    )
    enqueued = _breaker_env(monkeypatch, row)
    job, created = person_refresh.enqueue_person_refresh("person-1", reason="whoami")
    assert enqueued == []  # the treadmill stops here
    assert created is False
    assert job is row  # the dead letter is returned, never cleared


def test_enqueue_proceeds_when_breaker_is_closed(monkeypatch):
    enqueued = _breaker_env(monkeypatch, None)
    job, created = person_refresh.enqueue_person_refresh("person-1", reason="whoami")
    assert enqueued == [("person_refresh", "person-1")]
    assert created is True
    assert job.uuid == "job-1"


def test_cooldown_is_env_tunable(monkeypatch):
    monkeypatch.delenv(
        "CORE_API_PERSON_REFRESH_DEAD_LETTER_COOLDOWN_SECONDS", raising=False
    )
    assert person_refresh._dead_letter_cooldown_seconds() == 3600
    monkeypatch.setenv("CORE_API_PERSON_REFRESH_DEAD_LETTER_COOLDOWN_SECONDS", "0")
    assert person_refresh._dead_letter_cooldown_seconds() == 0


def test_cooldown_exceeds_one_full_attempt_budget():
    """A cooldown shorter than the attempt budget never closes ahead of the
    treadmill: the job would dead-letter after the window it was meant to
    suppress. 5 attempts of exponential backoff from 60s is 60+120+240+480."""
    budget = sum(
        job_queue_ops._backoff_seconds(n) for n in range(1, 5)
    )  # attempts 1..4 back off; the 5th dead-letters
    assert person_refresh._DEFAULT_DEAD_LETTER_COOLDOWN_SECONDS > budget
