"""DB-free tests for the one-shot org-affiliation repair (issue #224).

The repair walks every person with a NULL ``org_affiliation`` FK and resolves
what COmanage can resolve, without inventing an organization name for identities
that carry no ``O``. These drive the real functions against faked COmanage
payloads and a faked model layer.
"""

from types import SimpleNamespace

import pytest

from swagger_server.database.utils import repair_org_affiliation as repair
from swagger_server.response_code import comanage_utils

_BUFFALO = "The State University of New York at Buffalo"
_RENCI = "Renaissance Computing Institute"


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------


class _FakeOrganizations:
    rows = []

    def __init__(self):
        self.id = None
        self.org_identity_id = None
        self.organization = None
        self.affiliation = None

    class _Query:
        def filter_by(self, **kwargs):
            matches = [
                row
                for row in _FakeOrganizations.rows
                if all(getattr(row, k, None) == v for k, v in kwargs.items())
            ]
            return SimpleNamespace(one_or_none=lambda: matches[0] if matches else None)

    query = _Query()


class _FakeSession:
    def add(self, row):
        if row not in _FakeOrganizations.rows:
            row.id = len(_FakeOrganizations.rows) + 1
            _FakeOrganizations.rows.append(row)

    def commit(self):
        pass

    def rollback(self):
        pass


class _NullableColumn:
    def is_(self, value):
        return ("is", value)


class _PeopleQuery:
    def __init__(self, rows):
        self._rows = rows

    def filter(self, *args, **kwargs):
        return _PeopleQuery([p for p in self._rows if p.org_affiliation is None])

    def order_by(self, *args, **kwargs):
        return self

    def limit(self, n):
        return _PeopleQuery(self._rows[:n])

    def all(self):
        return list(self._rows)

    def count(self):
        return len(self._rows)


def _person(person_id, co_person_id=1000, eppn=None, org_affiliation=None, orgs=()):
    return SimpleNamespace(
        id=person_id,
        uuid="uuid-{0}".format(person_id),
        co_person_id=co_person_id,
        eppn=eppn,
        org_affiliation=org_affiliation,
        user_org_affiliations=list(orgs),
    )


def _identity(identity_id, organization=None, affiliation=None, deleted=False):
    return {
        "Id": identity_id,
        "O": organization,
        "Affiliation": affiliation,
        "Deleted": deleted,
    }


class _FakeApi:
    """COmanage stand-in that also counts calls, so the prefetch is testable."""

    def __init__(self, identities, links_by_co_person):
        self.identities = {int(i["Id"]): i for i in identities}
        self.links_by_co_person = links_by_co_person
        self.per_co_calls = 0
        self.view_one_calls = 0
        self.link_calls = 0

    def org_identities_view_per_co(self):
        self.per_co_calls += 1
        return {"OrgIdentities": list(self.identities.values())}

    def org_identities_view_one(self, org_identity_id):
        self.view_one_calls += 1
        found = self.identities.get(int(org_identity_id))
        return {"OrgIdentities": [found] if found else []}

    def coorg_identity_links_view_by_identity(self, identity_type, identity_id):
        self.link_calls += 1
        links = self.links_by_co_person.get(identity_id, [])
        return {"CoOrgIdentityLinks": [{"OrgIdentityId": i} for i in links]}


@pytest.fixture
def world(monkeypatch):
    """Wire the repair module to fakes; returns a builder for the scenario."""
    _FakeOrganizations.rows = []
    monkeypatch.setattr(repair, "Organizations", _FakeOrganizations)
    monkeypatch.setattr(repair, "db", SimpleNamespace(session=_FakeSession()))

    def build(people, identities, links_by_co_person, existing_orgs=()):
        for org_identity_id, organization in existing_orgs:
            row = _FakeOrganizations()
            row.org_identity_id = org_identity_id
            row.organization = organization
            row.affiliation = "staff"
            _FakeSession().add(row)
        api = _FakeApi(identities, links_by_co_person)
        monkeypatch.setattr(comanage_utils, "api", api)
        fake_people = SimpleNamespace(
            query=_PeopleQuery(people),
            org_affiliation=_NullableColumn(),
            id="id",
        )
        monkeypatch.setattr(repair, "FabricPeople", fake_people)
        return SimpleNamespace(api=api, people=people, orgs=_FakeOrganizations)

    return build


# ---------------------------------------------------------------------------
# dry run is the default, and it writes nothing
# ---------------------------------------------------------------------------


def test_dry_run_reports_without_writing(world):
    person = _person(1)
    scenario = world([person], [_identity(141906, _BUFFALO)], {1000: [141906]})

    report = repair.repair_null_org_affiliations()

    assert report["applied"] is False
    assert report["outcomes"] == {repair.CREATED_ORG: 1}
    assert report["resolved"] == 1
    # nothing committed
    assert scenario.orgs.rows == []
    assert person.org_affiliation is None


def test_apply_creates_org_and_sets_the_fk(world):
    person = _person(1)
    scenario = world([person], [_identity(141906, _BUFFALO)], {1000: [141906]})

    report = repair.repair_null_org_affiliations(apply_changes=True)

    assert report["applied"] is True
    assert report["outcomes"] == {repair.CREATED_ORG: 1}
    assert len(scenario.orgs.rows) == 1
    assert scenario.orgs.rows[0].organization == _BUFFALO
    # no eduPersonAffiliation on the identity - same placeholder as the live path
    assert (
        scenario.orgs.rows[0].affiliation == comanage_utils.UNSPECIFIED_ORG_AFFILIATION
    )
    assert person.org_affiliation == scenario.orgs.rows[0].id


def test_apply_links_existing_org_without_creating_a_duplicate(world):
    person = _person(1)
    scenario = world(
        [person],
        [_identity(141906, _BUFFALO)],
        {1000: [141906]},
        existing_orgs=[(141906, _BUFFALO)],
    )

    report = repair.repair_null_org_affiliations(apply_changes=True)

    assert report["outcomes"] == {repair.LINKED_EXISTING_ORG: 1}
    assert len(scenario.orgs.rows) == 1
    assert person.org_affiliation == 1


# ---------------------------------------------------------------------------
# the issue #224 population: no O attribute
# ---------------------------------------------------------------------------


def test_nameless_org_identity_is_reported_never_invented(world):
    person = _person(1, eppn="someone@buffalo.edu")
    scenario = world([person], [_identity(141906, None, "faculty")], {1000: [141906]})

    report = repair.repair_null_org_affiliations(apply_changes=True)

    assert report["outcomes"] == {repair.NO_ORGANIZATION_NAME: 1}
    assert report["resolved"] == 0
    assert report["unresolved"] == 1
    # no organization was fabricated from 'faculty', the eppn domain, or anything else
    assert scenario.orgs.rows == []
    assert person.org_affiliation is None
    # ...but the material for the naming decision is counted
    assert report["nameless_org_identities_with_affiliation_value"] == 1
    assert report["unresolved_by_idp"] == {"buffalo.edu": 1}


def test_no_org_identity_links_is_distinct_from_all_deleted(world):
    unlinked = _person(1, co_person_id=1000)
    deleted_only = _person(2, co_person_id=2000)
    world(
        [unlinked, deleted_only],
        [_identity(1, _RENCI, "staff", deleted=True)],
        {1000: [], 2000: [1]},
    )

    report = repair.repair_null_org_affiliations()

    assert report["outcomes"] == {
        repair.NO_ORG_IDENTITY_LINKS: 1,
        repair.ALL_ORG_IDENTITIES_DELETED: 1,
    }


def test_person_without_co_person_id_is_skipped(world):
    world([_person(1, co_person_id=None)], [], {})

    report = repair.repair_null_org_affiliations()

    assert report["outcomes"] == {repair.NOT_ENROLLED: 1}


# ---------------------------------------------------------------------------
# determinism, reporting, resilience
# ---------------------------------------------------------------------------


def test_multi_link_person_picks_the_lowest_org_identity_id(world):
    """The production loop lets the last link win with no defined order (#76).
    The repair is ordered so a re-run lands on the same org."""
    person = _person(1)
    scenario = world(
        [person],
        [_identity(900, _RENCI, "staff"), _identity(100, _BUFFALO, "faculty")],
        {1000: [900, 100]},
    )

    report = repair.repair_null_org_affiliations(apply_changes=True)

    assert report["multi_link_people"] == 1
    assert scenario.orgs.rows[0].org_identity_id == 100
    assert scenario.orgs.rows[0].organization == _BUFFALO


def test_unresolved_people_carrying_a_string_affiliation_are_counted(world):
    """Issue #224 check 1: is the affiliation already in the list nothing reads?"""
    with_string = _person(
        1, eppn="a@buffalo.edu", orgs=[SimpleNamespace(affiliation=_BUFFALO)]
    )
    without = _person(2, co_person_id=2000, eppn="b@renci.org")
    world([with_string, without], [_identity(1, None)], {1000: [1], 2000: [1]})

    report = repair.repair_null_org_affiliations()

    assert report["unresolved"] == 2
    assert report["unresolved_with_user_org_affiliations"] == 1


def test_one_failing_person_does_not_end_the_walk(world):
    boom = _person(1, co_person_id=666)
    ok = _person(2, co_person_id=2000)
    scenario = world([boom, ok], [_identity(1, _RENCI, "staff")], {2000: [1]})

    def explode(identity_type, identity_id):
        if identity_id == 666:
            raise RuntimeError("COmanage timeout")
        return {"CoOrgIdentityLinks": [{"OrgIdentityId": 1}]}

    scenario.api.coorg_identity_links_view_by_identity = explode

    report = repair.repair_null_org_affiliations(apply_changes=True)

    assert report["outcomes"][repair.ERROR] == 1
    assert report["outcomes"][repair.CREATED_ORG] == 1
    assert ok.org_affiliation is not None


def test_people_already_carrying_an_fk_are_not_scanned(world):
    already_set = _person(1, org_affiliation=7)
    needs_repair = _person(2, co_person_id=2000)
    world([already_set, needs_repair], [_identity(1, _RENCI, "staff")], {2000: [1]})

    report = repair.repair_null_org_affiliations()

    assert report["people_total"] == 2
    assert report["people_scanned"] == 1


def test_catalog_is_prefetched_once_not_per_person(world):
    """A 600-person repair must not re-fetch the same identity 600 times."""
    people = [_person(i, co_person_id=1000 + i) for i in range(5)]
    scenario = world(
        people,
        [_identity(1, _RENCI, "staff")],
        {1000 + i: [1] for i in range(5)},
    )

    repair.repair_null_org_affiliations(apply_changes=True)

    assert scenario.api.per_co_calls == 1
    assert scenario.api.view_one_calls == 0
    assert scenario.api.link_calls == 5


def test_limit_bounds_the_walk(world):
    people = [_person(i, co_person_id=1000 + i) for i in range(5)]
    world(people, [_identity(1, _RENCI, "staff")], {1000 + i: [1] for i in range(5)})

    report = repair.repair_null_org_affiliations(limit=2)

    assert report["people_scanned"] == 2


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_apply_is_opt_in():
    assert repair._parse_args([]).apply is False
    assert repair._parse_args(["--apply"]).apply is True
    assert repair._parse_args(["--limit", "25"]).limit == 25


def test_main_defaults_to_dry_run_and_writes_json(world, tmp_path):
    person = _person(1)
    scenario = world([person], [_identity(141906, _BUFFALO)], {1000: [141906]})
    out = tmp_path / "report.json"

    report = repair.main(["--json-out", str(out)])

    assert report["applied"] is False
    assert scenario.orgs.rows == []
    assert out.exists()
    import json

    assert json.loads(out.read_text())["people_scanned"] == 1
