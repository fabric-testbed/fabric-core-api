"""DB-free tests for a CoOrgIdentityLink whose OrgIdentity COmanage hard-deleted.

Observed on alpha-6 2026-09-17: one person's ``person_refresh`` dead-lettered
at 5/5 attempts with ``incomplete refresh steps: update_user_org_affiliations``.
One of their CoOrgIdentityLinks pointed at OrgIdentity 3497, which registry-test
had hard-deleted, so ``org_identities_view_one`` answered
``404 Client Error: OrgIdentity Unknown``. The lookup sat OUTSIDE the per-link
``try``, so the 404 escaped to the function's outer ``except`` and ONE dangling
link discarded every other link's work. No retry could succeed while COmanage
kept answering 404; the #237/#238 breaker stopped it at 5 attempts, which is
the breaker working, not a fix.

The ``oi.get('Deleted')`` guard was meant for this but only reaches SOFT-deleted
identities -- a hard delete 404s before the guard runs.

The fix absorbs exactly the 404 in ``comanage_utils.org_identities_for_link``.
Every other failure still raises: skipping a link on a transient error would
drop its organization from the add/remove diff, and a refresh that fails is
retried, while one that silently loses an affiliation is not.
"""

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest
from requests import Response
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import HTTPError, RetryError

from swagger_server.database.utils import repair_org_affiliation
from swagger_server.response_code import comanage_utils

_DANGLING = 3497
_LIVE = 141906
_BUFFALO = "The State University of New York at Buffalo"


def _http_error(status):
    resp = Response()
    resp.status_code = status
    return HTTPError(
        "{0} Client Error: OrgIdentity Unknown".format(status), response=resp
    )


def _org_identity(identity_id, organization):
    return {"Id": identity_id, "O": organization, "Affiliation": None, "Deleted": False}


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
                r
                for r in _FakeOrganizations.rows
                if all(getattr(r, k, None) == v for k, v in kwargs.items())
            ]
            return SimpleNamespace(one_or_none=lambda: matches[0] if matches else None)

    query = _Query()


class _Col:
    """A column whose ``==`` yields a (name, value) pair the fake query can read."""

    def __init__(self, name):
        self.name = name

    def __eq__(self, other):
        return (self.name, other)

    __hash__ = object.__hash__


class _FakeUserOrgAffiliations:
    """Column stand-ins plus a query over ``rows`` -- existing affiliations are
    FOUND, so the removal loop really runs (an always-None query would make any
    "nothing was removed" assertion unfalsifiable)."""

    rows = []
    people_id = _Col("people_id")
    affiliation = _Col("affiliation")

    class _Query:
        def filter(self, *conds):
            want = dict(conds)
            matches = [
                r
                for r in _FakeUserOrgAffiliations.rows
                if r.people_id == want["people_id"]
                and r.affiliation == want["affiliation"]
            ]
            return SimpleNamespace(one_or_none=lambda: matches[0] if matches else None)

    query = _Query()


class _FakeSession:
    def __init__(self):
        self.inserted = []
        self.deleted = []
        self.rolled_back = False

    def add(self, row):
        if row not in _FakeOrganizations.rows:
            row.id = len(_FakeOrganizations.rows) + 1
            _FakeOrganizations.rows.append(row)

    def commit(self):
        pass

    def rollback(self):
        self.rolled_back = True

    def delete(self, row):
        self.deleted.append(row.affiliation)
        _FakeUserOrgAffiliations.rows.remove(row)

    def execute(self, stmt):
        self.inserted.append(stmt.values_kw)
        return SimpleNamespace(rowcount=1)


def _fake_pg_insert(_model):
    class _Stmt:
        values_kw = None

        def values(self, **kw):
            self.values_kw = kw
            return self

        def on_conflict_do_nothing(self):
            return self

    return _Stmt()


def _api(links, lookup):
    """COmanage stand-in: ``lookup(org_identity_id)`` returns a payload or raises."""
    calls = []

    def view_one(org_identity_id):
        calls.append(org_identity_id)
        return lookup(org_identity_id)

    api = SimpleNamespace(
        coorg_identity_links_view_by_identity=lambda **kw: {
            "CoOrgIdentityLinks": [{"OrgIdentityId": i} for i in links]
        },
        org_identities_view_one=view_one,
    )
    api.calls = calls
    return api


def _dangling_then_live(status=404):
    def lookup(org_identity_id):
        if org_identity_id == _DANGLING:
            raise _http_error(status)
        return {"OrgIdentities": [_org_identity(_LIVE, _BUFFALO)]}

    return lookup


@pytest.fixture
def session(monkeypatch):
    _FakeOrganizations.rows = []
    _FakeUserOrgAffiliations.rows = []
    sess = _FakeSession()
    monkeypatch.setattr(comanage_utils, "Organizations", _FakeOrganizations)
    monkeypatch.setattr(comanage_utils, "UserOrgAffiliations", _FakeUserOrgAffiliations)
    monkeypatch.setattr(comanage_utils, "pg_insert", _fake_pg_insert)
    monkeypatch.setattr(comanage_utils, "db", SimpleNamespace(session=sess))
    return sess


def _person():
    return SimpleNamespace(
        id=7, co_person_id=1003367, uuid="dead-beef", user_org_affiliations=[]
    )


# ---------------------------------------------------------------------------
# the helper
# ---------------------------------------------------------------------------


def test_helper_absorbs_only_404(monkeypatch, caplog):
    monkeypatch.setattr(comanage_utils, "api", _api([], _dangling_then_live()))
    assert comanage_utils.org_identities_for_link(_DANGLING) == []
    assert "[NEEDS REVIEW] org_identity_id = 3497" in caplog.text
    assert comanage_utils.org_identities_for_link(_LIVE) == [
        _org_identity(_LIVE, _BUFFALO)
    ]


@pytest.mark.parametrize("status", [401, 403])
def test_helper_reraises_other_http_errors(monkeypatch, status):
    monkeypatch.setattr(comanage_utils, "api", _api([], _dangling_then_live(status)))
    with pytest.raises(HTTPError):
        comanage_utils.org_identities_for_link(_DANGLING)


@pytest.mark.parametrize(
    "exc",
    [
        # comanage_api retries 429/500/502/503/504, so a 5xx surfaces as
        # RetryError once the retries are spent -- never as an HTTPError
        RetryError("Max retries exceeded (too many 500 error responses)"),
        RequestsConnectionError("registry unreachable"),
    ],
    ids=["5xx-retries-exhausted", "connection"],
)
def test_helper_reraises_transport_errors(monkeypatch, exc):
    def lookup(_i):
        raise exc

    monkeypatch.setattr(comanage_utils, "api", _api([], lookup))
    with pytest.raises(type(exc)):
        comanage_utils.org_identities_for_link(_LIVE)


def test_helper_reraises_an_http_error_without_a_response(monkeypatch):
    def lookup(_i):
        raise HTTPError("no response attached")

    monkeypatch.setattr(comanage_utils, "api", _api([], lookup))
    with pytest.raises(HTTPError):
        comanage_utils.org_identities_for_link(_LIVE)


# ---------------------------------------------------------------------------
# update_user_org_affiliations -- the step person_refresh dead-lettered on
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "links",
    [[_DANGLING, _LIVE], [_LIVE, _DANGLING]],
    ids=["dangling-first", "dangling-last"],
)
def test_dangling_link_no_longer_fails_the_step(session, monkeypatch, links):
    api = _api(links, _dangling_then_live())
    monkeypatch.setattr(comanage_utils, "api", api)

    assert comanage_utils.update_user_org_affiliations(fab_person=_person()) is True

    assert sorted(api.calls) == sorted(links), "every link is still looked up"
    assert [r.organization for r in _FakeOrganizations.rows] == [_BUFFALO]
    assert session.inserted == [{"people_id": 7, "affiliation": _BUFFALO}]
    assert session.rolled_back is False


def _existing_affiliation(person, name):
    row = SimpleNamespace(people_id=person.id, affiliation=name)
    _FakeUserOrgAffiliations.rows.append(row)
    person.user_org_affiliations.append(row)
    return row


def test_transient_error_still_fails_the_step_and_writes_nothing(session, monkeypatch):
    """A retryable failure must not be mistaken for a dangling link.

    The person already holds "Existing Org". Had the failed lookup been skipped
    like a 404, org_new would be [Buffalo] and the diff would REMOVE the
    existing affiliation -- the fake query finds that row, so it would show.
    """
    person = _person()
    _existing_affiliation(person, "Existing Org")

    def lookup(org_identity_id):
        if org_identity_id == _DANGLING:
            raise RetryError("Max retries exceeded (too many 500 error responses)")
        return {"OrgIdentities": [_org_identity(_LIVE, _BUFFALO)]}

    monkeypatch.setattr(comanage_utils, "api", _api([_DANGLING, _LIVE], lookup))

    assert comanage_utils.update_user_org_affiliations(fab_person=person) is False

    assert session.inserted == []
    assert session.deleted == []
    assert session.rolled_back is True
    assert [p.affiliation for p in person.user_org_affiliations] == ["Existing Org"]


def test_fake_removal_path_is_live(session, monkeypatch):
    """Control for the test above: with a clean refresh, an affiliation that no
    link backs IS removed -- so an empty ``deleted`` there means something."""
    person = _person()
    _existing_affiliation(person, "Existing Org")
    monkeypatch.setattr(comanage_utils, "api", _api([_LIVE], _dangling_then_live()))

    assert comanage_utils.update_user_org_affiliations(fab_person=person) is True

    assert session.deleted == ["Existing Org"]
    assert session.inserted == [{"people_id": 7, "affiliation": _BUFFALO}]


# ---------------------------------------------------------------------------
# update_org_affiliation -- the per-person FK, same loop shape
# ---------------------------------------------------------------------------


def test_fk_resolves_past_a_dangling_link(session, monkeypatch):
    person = SimpleNamespace(id=7, org_affiliation=None)
    monkeypatch.setattr(
        comanage_utils,
        "FabricPeople",
        SimpleNamespace(
            query=SimpleNamespace(
                filter_by=lambda **kw: SimpleNamespace(one_or_none=lambda: person)
            )
        ),
    )
    monkeypatch.setattr(
        comanage_utils, "api", _api([_DANGLING, _LIVE], _dangling_then_live())
    )

    comanage_utils.update_org_affiliation(fab_person_id=7, co_person_id=1003367)

    assert person.org_affiliation == _FakeOrganizations.rows[0].id
    assert _FakeOrganizations.rows[0].organization == _BUFFALO


# ---------------------------------------------------------------------------
# repair_org_affiliation -- the operator tool's targeted fetch
# ---------------------------------------------------------------------------


def test_repair_targeted_fetch_treats_a_dangling_link_as_empty(monkeypatch):
    monkeypatch.setattr(comanage_utils, "api", _api([], _dangling_then_live()))
    assert repair_org_affiliation._org_identity(_DANGLING, catalog={}) == {}
    assert repair_org_affiliation._org_identity(_LIVE, catalog={})["O"] == _BUFFALO


# ---------------------------------------------------------------------------
# source pin -- no call site may go around the helper
# ---------------------------------------------------------------------------


_SERVER = Path(comanage_utils.__file__).resolve().parents[1]


def _direct_lookups(path: Path) -> list:
    """Every ``.org_identities_view_one`` reference outside the helper's body,
    at any depth -- module level and nested functions included."""
    tree = ast.parse(path.read_text())
    exempt = set()
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef) and fn.name == "org_identities_for_link":
            exempt.update(id(n) for n in ast.walk(fn))
    return [
        "{0}:{1}".format(path.relative_to(_SERVER), node.lineno)
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr == "org_identities_view_one"
        and id(node) not in exempt
    ]


def test_every_single_identity_lookup_goes_through_the_helper():
    sources = [
        p for p in _SERVER.rglob("*.py") if "test" not in p.relative_to(_SERVER).parts
    ]
    assert Path(comanage_utils.__file__).resolve() in sources
    direct = [hit for p in sources for hit in _direct_lookups(p)]
    assert direct == [], (
        "call org_identities_for_link(), not api.org_identities_view_one() -- "
        "a raw lookup lets one hard-deleted OrgIdentity abort the whole loop: {0}".format(direct)
    )
