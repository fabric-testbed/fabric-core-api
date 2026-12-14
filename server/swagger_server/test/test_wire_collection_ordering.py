"""Deterministic ordering for every collection that reaches the wire as an array.

Found on alpha-6 2026-08-30 by the step-16c temporary projects probe arm: the
authenticated ``GET /projects/{uuid}`` body differed between the Connexion and
FastAPI stacks at *identical byte length* -- ``project_members`` and
``project_owners`` were the same multiset in a different order.

Root cause: the collection declared no ``order_by``, so its row order was
whatever the loader's query plan produced. The legacy stack loads with
``lazy='subquery'`` / ``lazy=True``; the pilot overrides that with
``selectinload`` (server/fabric_api/services/projects.py). Two strategies, two
plans, two orders -- and neither serializer sorts.

Why it hid for so long:

* every list of length <= 1 matches trivially, and the alpha-6 private projects
  had owners=1 / members<=1, so the rows that were *meant* to be the tripwire
  carried no ordering signal at all -- only the public projects (owners 2/3/5)
  exposed it;
* the pilot fixture seeds ``project_owners`` with exactly one person, so the
  suite could not see it either;
* on freshly seeded data insertion order == id order, so both strategies agree.
  Divergence needs a table with mutation history, i.e. a real tier.

The fix orders every wire-facing collection by ``id``, chosen deliberately:
on fresh data it is a no-op (so goldens and fixtures do not churn) while a
mutated production table becomes deterministic.

WIDENED after the first fix: the same reasoning applies one nesting level down.
The pilot's projects load plan also reaches ``FabricStorage.sites``,
``FabricProfilesProjects.keywords`` and ``FabricProfilesProjects.references``,
all of which serialize as arrays (``site_list``, ``keywords``, ``references``)
and none of which was pinned by the first pass. The probe arm passed over them
for exactly the reason above: alpha-6 carries <= 1 site / keyword / reference
per row, so they proved nothing. The AST pins below therefore cover a registry
of models rather than ``FabricProjects`` alone, and
``test_pilot_load_plan_only_touches_classified_collections`` derives the
obligation from the pilot's real load plan instead of a hand-kept list.
"""

import ast
import glob
import io
import os

import pytest

_HERE = os.path.dirname(__file__)
_MODELS_DIR = os.path.join(_HERE, "..", "database", "models")
# The pilot's SERVING layer. deps/auth.py also selectinloads FabricPeople.roles,
# but that load feeds an authorization decision and never reaches a response
# body, so collection order there is irrelevant by construction.
_PILOT_SERVICES_DIR = os.path.join(_HERE, "..", "..", "fabric_api", "services")

# Per model: which relationships reach the wire as an ORDERED ARRAY (must pin an
# order_by), which cannot carry order to the wire at all, and which are array-
# shaped on the legacy wire but not yet served by the pilot.
#
# `pilot_pending` is the step-17/18 handoff. Those collections are unordered
# today and that is currently harmless -- one stack, one plan, nothing to
# diverge from. The moment a pilot service loads one, the plan-derived test
# below fails until it moves into `wire_arrays` with an order_by.
REGISTRY = {
    "FabricProjects": {
        "module": "projects.py",
        "wire_arrays": frozenset(
            {
                "communities",
                "project_creators",
                "project_funding",
                "project_members",
                "project_owners",
                "project_storage",
                "tags",
                "token_holders",
                "topics",
            }
        ),
        # preferences: both stacks fold it into {key: value}; order unreachable.
        # profile / project_lead: uselist=False -- a scalar has no order.
        "not_arrays": frozenset({"preferences", "profile", "project_lead"}),
        "pilot_pending": frozenset(),
    },
    "FabricStorage": {
        "module": "storage.py",
        # serialized as "site_list" (services/projects.py)
        "wire_arrays": frozenset({"sites"}),
        "not_arrays": frozenset(),
        "pilot_pending": frozenset(),
    },
    "FabricProfilesProjects": {
        "module": "profiles.py",
        # serialized as "keywords" / "references" (services/projects.py)
        "wire_arrays": frozenset({"keywords", "references"}),
        "not_arrays": frozenset({"preferences"}),
        "pilot_pending": frozenset(),
    },
    "FabricPeople": {
        "module": "people.py",
        # `roles` graduated at 17a-1: core-api-metrics' people-details serves it
        # as an array of {description, name}. The handler stable-sorts by
        # name.casefold(), so duplicate names fall through to DB order --
        # ~73/day of them on uis.
        # The other four graduated at 17d-1 (domain 3, people reads): the
        # legacy full view (people_uuid_get) serializes each as an array --
        # email_addresses through a first-occurrence dedupe, sshkeys through
        # the type/status filter, the other two verbatim. Measured on uis
        # 2026-10-09: 3,223 of 3,387 people hold 2+ email rows (max 9), 762
        # hold 2+ sshkeys (max 62), 124 hold 2+ subject ids, 56 hold 2+ org
        # affiliations -- so an unordered load is client-visible at scale.
        "wire_arrays": frozenset(
            {
                "email_addresses",
                "roles",
                "sshkeys",
                "user_sub_identities",
                "user_org_affiliations",
            }
        ),
        "not_arrays": frozenset({"preferences", "profile"}),
        "pilot_pending": frozenset(),
    },
    "FabricProfilesPeople": {
        "module": "profiles.py",
        # `other_identities` graduated at 17a-1. It is NOT array-shaped on the
        # wire -- core-api-metrics reduces it last-wins to the google_scholar
        # and scopus scalars -- but order still reaches the wire, through the
        # value rather than a position. `wire_arrays` is the right bucket
        # because it is the one the test requires an order_by for;
        # `not_arrays` would be literally true and functionally wrong.
        # `personal_pages` graduated at 17d-1: the full people view serializes
        # it as an array of {type, url} (profiles_utils.get_profile_personal_pages).
        "wire_arrays": frozenset({"other_identities", "personal_pages"}),
        "not_arrays": frozenset({"preferences"}),
        "pilot_pending": frozenset(),
    },
}


def _relationship_targets(module, class_name):
    """{attr: (target class, order_by value or None)} for one model class.

    The kwarg-presence check alone is not enough: an order_by naming some
    *other* model's column satisfies "declares an order_by" while ordering the
    collection by a column that is not in its own table. Caught in review at
    17a-1, when a careless edit pointed five FabricPeople collections at
    FabricRoles.id and the whole suite stayed green.
    """
    path = os.path.join(_MODELS_DIR, module)
    tree = ast.parse(io.open(path, encoding="utf-8").read())
    cls = next(
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.ClassDef) and n.name == class_name
    )
    out = {}
    for node in cls.body:
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
            continue
        func = node.value.func
        if not (isinstance(func, ast.Attribute) and func.attr == "relationship"):
            continue
        target = None
        if node.value.args and isinstance(node.value.args[0], ast.Constant):
            target = node.value.args[0].value
        order_by = None
        for kw in node.value.keywords:
            if kw.arg == "order_by" and isinstance(kw.value, ast.Constant):
                order_by = kw.value.value
        for t in node.targets:
            if isinstance(t, ast.Name):
                out[t.id] = (target, order_by)
    return out


def test_order_by_names_the_relationship_own_target():
    """An order_by must name a column on the collection's OWN target model."""
    offenders = []
    for class_name, spec in sorted(REGISTRY.items()):
        for attr, (target, order_by) in sorted(
            _relationship_targets(spec["module"], class_name).items()
        ):
            if not order_by:
                continue
            named = order_by.split(".", 1)[0]
            if target and named != target:
                offenders.append(
                    "%s.%s -> relationship(%r) but order_by=%r"
                    % (class_name, attr, target, order_by)
                )
    assert not offenders, (
        "these order_by clauses name a model other than the relationship's own "
        "target, so the collection is ordered by a column that is not in its "
        "table: %s" % offenders
    )


def _relationship_kwargs(module, class_name):
    """{attr: {kwarg names}} for every db.relationship on one model class."""
    path = os.path.join(_MODELS_DIR, module)
    tree = ast.parse(io.open(path, encoding="utf-8").read())
    cls = next(
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.ClassDef) and n.name == class_name
    )
    out = {}
    for node in cls.body:
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
            continue
        func = node.value.func
        if not (isinstance(func, ast.Attribute) and func.attr == "relationship"):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                out[target.id] = {kw.arg for kw in node.value.keywords}
    return out


def _pilot_loaded_attributes():
    """{(class_name, attr)} for every selectinload() in the pilot serving layer."""
    found = set()
    for path in sorted(glob.glob(os.path.join(_PILOT_SERVICES_DIR, "*.py"))):
        tree = ast.parse(io.open(path, encoding="utf-8").read())
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
            if name not in ("selectinload", "joinedload", "subqueryload"):
                continue
            for arg in node.args:
                if isinstance(arg, ast.Attribute) and isinstance(arg.value, ast.Name):
                    found.add((arg.value.id, arg.attr))
    return found


@pytest.mark.parametrize("class_name", sorted(REGISTRY))
def test_every_wire_array_collection_is_ordered(class_name):
    """Each collection that reaches the wire as an array must pin its order."""
    spec = REGISTRY[class_name]
    kwargs = _relationship_kwargs(spec["module"], class_name)
    missing = sorted(
        name
        for name in spec["wire_arrays"]
        if "order_by" not in kwargs.get(name, set())
    )
    assert not missing, (
        "these %s collections reach the wire as ordered arrays but declare no "
        "order_by, so the two stacks can return the same multiset in different "
        "orders: %s" % (class_name, missing)
    )


@pytest.mark.parametrize("class_name", sorted(REGISTRY))
def test_relationship_set_is_pinned(class_name):
    """A NEW relationship must be a deliberate decision, not an inherited order.

    Mirrors the routing-template pin: adding a relationship fails until someone
    classifies it -- it reaches the pilot wire as an array (`wire_arrays`, with
    an order_by), it cannot carry order (`not_arrays`, with a reason), or it is
    array-shaped but not pilot-served yet (`pilot_pending`).
    """
    spec = REGISTRY[class_name]
    discovered = set(_relationship_kwargs(spec["module"], class_name))
    classified = spec["wire_arrays"] | spec["not_arrays"] | spec["pilot_pending"]
    assert discovered == set(classified), (
        "%s relationships changed; classify the difference.\n"
        "  unclassified (new?): %s\n"
        "  expected but gone:   %s"
        % (
            class_name,
            sorted(discovered - classified),
            sorted(classified - discovered),
        )
    )


def test_pilot_load_plan_only_touches_classified_collections():
    """The obligation is derived from the pilot's real plan, not a hand-kept list.

    This is the test that would have caught the nested collections. Any
    collection the pilot's serving layer loads is, by definition, on its way to
    a response body -- so it must be classified, and if it is array-shaped it
    must be ordered. A `pilot_pending` collection appearing here means an
    endpoint started being served before its order was pinned.
    """
    unknown_models, unclassified, pending_but_served, unordered = [], [], [], []
    for class_name, attr in sorted(_pilot_loaded_attributes()):
        spec = REGISTRY.get(class_name)
        if spec is None:
            unknown_models.append("%s.%s" % (class_name, attr))
            continue
        if attr in spec["not_arrays"]:
            continue
        if attr in spec["pilot_pending"]:
            pending_but_served.append("%s.%s" % (class_name, attr))
            continue
        if attr not in spec["wire_arrays"]:
            unclassified.append("%s.%s" % (class_name, attr))
            continue
        kwargs = _relationship_kwargs(spec["module"], class_name)
        if "order_by" not in kwargs.get(attr, set()):
            unordered.append("%s.%s" % (class_name, attr))

    assert not unknown_models, (
        "the pilot loads collections on models this pin does not know; add them "
        "to REGISTRY: %s" % unknown_models
    )
    assert not pending_but_served, (
        "the pilot now serves collections marked pilot_pending. Move them to "
        "wire_arrays AND give them an order_by before the endpoint cuts over, or "
        "the alpha-6 parity defect repeats: %s" % pending_but_served
    )
    assert not unclassified, (
        "the pilot loads unclassified collections: %s" % unclassified
    )
    assert not unordered, (
        "the pilot loads these collections but they declare no order_by: %s" % unordered
    )


def test_personnel_collections_order_by_id():
    """The people collections must order by FabricPeople.id specifically.

    Ordering by id is the property that keeps fresh fixtures and the committed
    goldens byte-stable while making mutated tables deterministic; ordering by
    a mutable column (display_name) would reorder rows whenever a user renames.
    """
    path = os.path.join(_MODELS_DIR, "projects.py")
    source = io.open(path, encoding="utf-8").read()
    for name in (
        "project_creators",
        "project_members",
        "project_owners",
        "token_holders",
    ):
        start = source.index("    %s = db.relationship(" % name)
        block = source[start : start + 400]
        assert "order_by='FabricPeople.id'" in block, (
            "%s must order by FabricPeople.id (found no such order_by)" % name
        )


# ---------------------------------------------------------------------------
# Live regression: reproduce the alpha-6 divergence against a real Postgres.
#
#   export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
#   docker run --rm -d --name pg-ord -e POSTGRES_PASSWORD="$PGPW" -p 5434:5432 postgres:14
#   PROJECTS_ORDERING_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5434/postgres" \
#       uv run pytest server/swagger_server/test/test_wire_collection_ordering.py -q
# ---------------------------------------------------------------------------

_DSN = os.getenv("PROJECTS_ORDERING_TEST_DSN")

live = pytest.mark.skipif(
    not _DSN,
    reason="live ordering test requires PROJECTS_ORDERING_TEST_DSN (a reachable Postgres)",
)


def _churn(db, table, column, ids):
    """Give a table the mutation history a real tier has and a fixture never does.

    In PostgreSQL an UPDATE writes a new tuple version at the END of the heap,
    so updating in DESCENDING id order leaves an unordered seqscan returning ids
    descending. Without this the unordered loaders coincidentally agree
    (insertion order == id order) and the regression is invisible -- which is
    precisely why the defect survived every live gate and only surfaced on a
    tier with real mutation history.
    """
    from sqlalchemy import text

    for row_id in sorted(ids, reverse=True):
        db.session.execute(
            text("UPDATE %s SET %s = %s WHERE id = :i" % (table, column, column)),
            {"i": row_id},
        )
    db.session.commit()


@pytest.fixture(scope="module")
def seeded():
    import importlib
    import pkgutil
    from datetime import datetime, timezone

    from flask import Flask

    import swagger_server.database.models as _models_pkg
    from swagger_server.database.db import db

    for _m in pkgutil.iter_modules(_models_pkg.__path__):
        importlib.import_module("swagger_server.database.models.{0}".format(_m.name))

    from swagger_server.database.models.core_api_metrics import (
        CoreApiEvents,
        EnumEvents,
        EnumEventTypes,
    )
    from swagger_server.database.models.people import FabricPeople, FabricRoles
    from swagger_server.database.models.profiles import (
        FabricProfilesPeople,
        FabricProfilesProjects,
        ProfilesKeywords,
        ProfilesOtherIdentities,
        ProfilesReferences,
    )
    from swagger_server.database.models.projects import FabricProjects
    from swagger_server.database.models.storage import FabricStorage, StorageSites

    app = Flask("wire_collection_ordering_test")
    app.config["SQLALCHEMY_DATABASE_URI"] = _DSN
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    db.init_app(app)

    stamp = datetime(2026, 8, 30, 12, 0, 0, tzinfo=timezone.utc)
    with app.app_context():
        db.create_all()
        project = FabricProjects()
        project.uuid = "0e5d1a00-0000-4000-8000-00000000ord1"[:36]
        project.name = "Ordering Regression Project"
        project.description = ">=2 of every wire array, seeded out of order"
        project.facility = "FABRIC"
        project.is_public = True
        project.active = True
        project.created = stamp
        project.modified = stamp
        db.session.add(project)
        db.session.flush()

        people = []
        for i in range(1, 5):
            p = FabricPeople()
            p.uuid = "0e5d1a00-0000-4000-8000-%012d" % i
            # names deliberately DESCENDING so a name-sort and an id-sort differ
            p.display_name = "Zed Person %02d" % (99 - i)
            p.preferred_email = "ord%02d@example.org" % i
            p.active = True
            p.registered_on = stamp
            p.updated = stamp
            p.created = stamp
            p.modified = stamp
            db.session.add(p)
            db.session.flush()
            people.append(p)

        # append in a NON-id order; the relationship must still come back by id
        for person in (people[2], people[0], people[3], people[1]):
            project.project_owners.append(person)
            project.project_members.append(person)

        # --- nested collections the pilot's plan reaches one level down -------
        storage = FabricStorage()
        storage.uuid = "0e5d1a00-0000-4000-8000-00000000stg1"[:36]
        storage.project_id = project.id
        storage.requested_by_id = people[0].id
        storage.expires_on = stamp
        storage.volume_name = "ordering-regression-vol"
        storage.active = True
        storage.created = stamp
        storage.modified = stamp
        db.session.add(storage)
        db.session.flush()
        project.project_storage.append(storage)

        profile = FabricProfilesProjects()
        profile.uuid = "0e5d1a00-0000-4000-8000-00000000prf1"[:36]
        profile.projects_id = project.id
        profile.created = stamp
        profile.modified = stamp
        db.session.add(profile)
        db.session.flush()

        sites, keywords, references = [], [], []
        for i in range(1, 5):
            s = StorageSites()
            s.storage_id = storage.id
            s.site = "SITE%02d" % (99 - i)  # descending text, ascending ids
            db.session.add(s)
            db.session.flush()
            sites.append(s.id)

            k = ProfilesKeywords()
            k.profiles_projects_id = profile.id
            k.keyword = "zzz-keyword-%02d" % (99 - i)
            db.session.add(k)
            db.session.flush()
            keywords.append(k.id)

            r = ProfilesReferences()
            r.profiles_projects_id = profile.id
            r.description = "zzz-reference-%02d" % (99 - i)
            r.url = "https://example.org/%02d" % (99 - i)
            db.session.add(r)
            db.session.flush()
            references.append(r.id)

        # --- 17a-2: the collections core-api-metrics serves -----------------
        # Two roles sharing a NAME and differing in description. Legal: the
        # unique constraint is (co_cou_id, people_id), not name. The handler
        # stable-sorts by name.casefold(), so for these two the sort key is a
        # tie and their relative order is whatever the loader returned.
        subject = people[0]
        role_ids = []
        for cou_id, description in ((901, "dup role A"), (902, "dup role B")):
            role = FabricRoles()
            role.affiliation = "member"
            role.co_cou_id = cou_id
            role.co_person_id = 9000 + cou_id
            role.co_person_role_id = 9500 + cou_id
            role.name = "ordering-duplicate-role"
            role.description = description
            role.people_id = subject.id
            role.status = "Active"
            db.session.add(role)
            db.session.flush()
            role_ids.append(role.id)

        # Two google_scholar rows with different values. core-api-metrics
        # reduces other_identities LAST-WINS to a scalar, so loader order picks
        # which VALUE reaches the wire -- order-dependence through a value
        # rather than a position.
        pprofile = FabricProfilesPeople()
        pprofile.uuid = "c2000000-0000-4000-8000-000000000001"
        pprofile.people_id = subject.id
        pprofile.created = stamp
        pprofile.modified = stamp
        db.session.add(pprofile)
        db.session.flush()
        identity_ids = []
        for value in ("gs-first", "gs-second"):
            oi = ProfilesOtherIdentities()
            oi.type = "google_scholar"
            oi.identity = value
            oi.profiles_id = pprofile.id
            oi.created = stamp
            oi.modified = stamp
            db.session.add(oi)
            db.session.flush()
            identity_ids.append(oi.id)

        # Two events at ONE instant, differing in `event` so the unique index
        # on (event_date, event, people_uuid, project_uuid) permits them.
        event_ids = []
        for event in (EnumEvents.project_add_member.name,
                      EnumEvents.project_add_owner.name):
            ev = CoreApiEvents()
            ev.event = event
            ev.event_date = stamp
            ev.event_triggered_by = subject.uuid
            ev.event_type = EnumEventTypes.projects.name
            ev.people_uuid = subject.uuid
            ev.project_is_public = True
            ev.project_uuid = project.uuid
            db.session.add(ev)
            db.session.flush()
            event_ids.append(ev.id)

        db.session.commit()
        pid = project.id
        people_ids = [p.id for p in people]
        # Read every attribute this fixture hands out BEFORE the churn commits
        # below. expire_on_commit means a later `subject.id` re-SELECTs, which
        # opens a transaction on this module-scoped session that nothing
        # closes until teardown -- and the PEOPLE_ORDERING gate below starts
        # with reset_schema, whose DROP TABLE then waits on that lock forever
        # when both gates point at one database.
        subject_id, subject_uuid = subject.id, subject.uuid

        _churn(db, "people", "modified", people_ids)
        _churn(db, "storage_sites", "site", sites)
        _churn(db, "profiles_keywords", "keyword", keywords)
        _churn(db, "profiles_references", "description", references)
        _churn(db, "people_roles", "description", role_ids)
        _churn(db, "profiles_other_identities", "identity", identity_ids)
        _churn(db, "core_api_events", "event_triggered_by", event_ids)

        yield {
            "app": app,
            "db": db,
            "pid": pid,
            "people_ids": people_ids,
            "site_ids": sites,
            "keyword_ids": keywords,
            "reference_ids": references,
            "subject_id": subject_id,
            "subject_uuid": subject_uuid,
            "role_ids": role_ids,
            "identity_ids": identity_ids,
            "event_ids": event_ids,
        }

        db.session.remove()
        db.drop_all()


@live
def test_legacy_and_pilot_loaders_agree_on_order(seeded):
    """The exact alpha-6 failure: two loader strategies, one order.

    ``lazy='subquery'`` is what the Connexion stack uses; ``selectinload`` is
    what fabric_api/services/projects.py overrides it with. Before the fix these
    could return the same people in different sequence, which is invisible to a
    status-code check and to any list of length <= 1.
    """
    from sqlalchemy.orm import selectinload

    app, db = seeded["app"], seeded["db"]
    pid, people_ids = seeded["pid"], seeded["people_ids"]
    from swagger_server.database.models.projects import FabricProjects

    with app.app_context():
        legacy = db.session.get(FabricProjects, pid)
        legacy_owners = [p.id for p in legacy.project_owners]
        legacy_members = [p.id for p in legacy.project_members]

        db.session.expire_all()
        pilot = db.session.scalar(
            db.select(FabricProjects)
            .where(FabricProjects.id == pid)
            .options(
                selectinload(FabricProjects.project_owners),
                selectinload(FabricProjects.project_members),
            )
        )
        pilot_owners = [p.id for p in pilot.project_owners]
        pilot_members = [p.id for p in pilot.project_members]

    assert len(legacy_owners) >= 2 and len(legacy_members) >= 2, (
        "the regression needs multi-element lists; a list of length <= 1 matches "
        "trivially and proves nothing (that is exactly how this defect hid)"
    )
    assert legacy_owners == pilot_owners, (
        "project_owners order differs between the legacy subquery loader and the "
        "pilot selectinload plan: %s vs %s" % (legacy_owners, pilot_owners)
    )
    assert legacy_members == pilot_members, (
        "project_members order differs between the legacy subquery loader and the "
        "pilot selectinload plan: %s vs %s" % (legacy_members, pilot_members)
    )
    assert legacy_owners == sorted(people_ids), (
        "expected ascending id order regardless of append order, got %s" % legacy_owners
    )
    assert legacy_members == sorted(people_ids)


@live
def test_nested_collections_survive_heap_churn(seeded):
    """The collections the first fix missed, in both load shapes.

    ``site_list``, ``keywords`` and ``references`` are arrays on the projects
    response, reached one level below the collections the first pass pinned:
    the legacy stack lazy-loads each through its parent, the pilot batches them
    in a selectinload chain (services/projects.py). Both must come back in id
    order on a heap-churned table -- without an order_by an unordered seqscan
    returns them descending.
    """
    from sqlalchemy.orm import selectinload

    from swagger_server.database.models.profiles import FabricProfilesProjects
    from swagger_server.database.models.projects import FabricProjects
    from swagger_server.database.models.storage import FabricStorage

    app, db, pid = seeded["app"], seeded["db"], seeded["pid"]

    with app.app_context():
        legacy = db.session.get(FabricProjects, pid)
        legacy_sites = [s.id for s in legacy.project_storage[0].sites]
        legacy_keywords = [k.id for k in legacy.profile.keywords]
        legacy_references = [r.id for r in legacy.profile.references]

        db.session.expire_all()
        pilot = db.session.scalar(
            db.select(FabricProjects)
            .where(FabricProjects.id == pid)
            .options(
                selectinload(FabricProjects.project_storage).selectinload(
                    FabricStorage.sites
                ),
                selectinload(FabricProjects.profile).options(
                    selectinload(FabricProfilesProjects.keywords),
                    selectinload(FabricProfilesProjects.references),
                ),
            )
        )
        pilot_sites = [s.id for s in pilot.project_storage[0].sites]
        pilot_keywords = [k.id for k in pilot.profile.keywords]
        pilot_references = [r.id for r in pilot.profile.references]

    # NOTE on discriminating power, measured 2026-08-30 on PG17: with the pins
    # reverted, `keywords` and `references` both come back [4, 3, 2, 1] and fail.
    # `sites` does NOT -- it returns id order either way, so that case passes
    # with and without the fix and proves nothing on its own. (The churn helper
    # is not at fault: descending updates demonstrably relocate tuples to the
    # heap end, ctid (0,5)..(0,8). storage_sites simply is not reaching an
    # unordered seqscan here, likely via its UNIQUE(storage_id, site) index.)
    # It is kept for shape coverage -- the pilot loads it through the same
    # nested chain -- but `sites` is guarded by the two AST pins above, not by
    # this assertion. Do not read a green `sites` as evidence the pin works.
    cases = (
        ("sites", legacy_sites, pilot_sites, seeded["site_ids"]),
        ("keywords", legacy_keywords, pilot_keywords, seeded["keyword_ids"]),
        ("references", legacy_references, pilot_references, seeded["reference_ids"]),
    )
    # Collect rather than assert per case: when this regresses it matters which
    # of the three moved, and a short-circuiting loop hides the other two.
    problems = []
    for name, legacy_ids, pilot_ids, seeded_ids in cases:
        if len(legacy_ids) < 2:
            problems.append(
                "%s: needs a multi-element list to carry any ordering signal" % name
            )
            continue
        if legacy_ids != pilot_ids:
            problems.append(
                "%s: order differs between the legacy lazy load and the pilot "
                "selectinload chain: %s vs %s" % (name, legacy_ids, pilot_ids)
            )
        if legacy_ids != sorted(seeded_ids):
            problems.append(
                "%s: expected ascending id order after heap churn, got %s"
                % (name, legacy_ids)
            )
    assert not problems, "\n".join(problems)

@live
def test_roles_order_survives_heap_churn(seeded):
    """FabricPeople.roles: ordered by id, so a name-tie is deterministic.

    core-api-metrics' people-details stable-sorts roles by name.casefold(),
    which is a TOTAL order only while names are distinct -- measured
    2026-09-05, zero people on uis or alpha-6 hold two roles with one name. It
    is nonetheless schema-legal, and under a tie the sort falls through to
    loader order, so the two roles seeded here differ only in description and
    the wire shows which one the loader put first.
    """
    from swagger_server.database.models.people import FabricPeople

    with seeded["app"].app_context():
        person = FabricPeople.query.filter_by(id=seeded["subject_id"]).one()
        got = [r.id for r in person.roles if r.id in seeded["role_ids"]]
        assert got == sorted(seeded["role_ids"]), (
            "roles came back in a non-id order after heap churn: %s" % got
        )
        # and the wire projection of the tie is stable
        tied = [
            (r.name, r.description)
            for r in person.roles
            if r.name == "ordering-duplicate-role"
        ]
        assert tied == [
            ("ordering-duplicate-role", "dup role A"),
            ("ordering-duplicate-role", "dup role B"),
        ], tied


@live
def test_other_identities_order_survives_heap_churn(seeded):
    """ProfilesOtherIdentities: the last-wins reduction picks a stable VALUE.

    Unlike every other entry in the registry this collection is not
    array-shaped on the wire -- core-api-metrics folds it to the
    google_scholar and scopus scalars with a last-match-wins loop
    (core_api_metrics_controller.py:265-269). Loader order therefore decides a
    value, not a position, which is why it is classified wire_arrays: that is
    the bucket requiring an order_by, and not_arrays would be literally true
    and functionally wrong.
    """
    from swagger_server.database.models.profiles import FabricProfilesPeople

    with seeded["app"].app_context():
        prof = FabricProfilesPeople.query.filter_by(
            people_id=seeded["subject_id"]
        ).one()
        got = [oi.id for oi in prof.other_identities]
        assert got == sorted(seeded["identity_ids"]), (
            "other_identities came back in a non-id order after heap churn: %s" % got
        )
        # reproduce the handler's fold; last-wins must land on the LAST row by id
        google_scholar = None
        for oi in prof.other_identities:
            if oi.type == "google_scholar":
                google_scholar = oi.identity
        assert google_scholar == "gs-second", google_scholar


@live
def test_core_api_events_tiebreak_survives_heap_churn(seeded):
    """Two events at one instant come back in a total order.

    order_by(event_date) alone leaves tied rows in whatever order the scan
    produced, so the position of entries in the results array is not stable --
    22 of alpha-6's 108 rows share a timestamp (v1.9.0 backfill artefacts that
    reuse project.created across a person's roles), and five repeated
    timestamps appeared inside one 17-row response. The .id tiebreak makes it
    total. This is ordering only: the add/remove fold matches on membership
    TYPE and the unique index forbids two competing adds sharing a timestamp,
    so removed_by attribution was already deterministic.
    """
    from swagger_server.response_code.core_api_utils import (
        core_api_events_by_people,
    )

    with seeded["app"].app_context():
        # Drive the PRODUCTION query, not a hand-written one -- a test that
        # spells out its own order_by asserts that SQLAlchemy sorts, which is
        # never in doubt, and would pass with the tiebreak removed.
        events = core_api_events_by_people(seeded["subject_uuid"])
        got = [e["membership_type"] for e in events]
        assert got == ["member", "owner"], (
            "tied events came back in a non-id order after heap churn: %s" % got
        )
        assert len({e["added_date"] for e in events}) == 1, (
            "the fixture is supposed to tie both events on one timestamp"
        )


# ---------------------------------------------------------------------------
# 17c-1: journey-tracker (domain 2). Its two orderings are query-level
# order_by clauses, not relationship order_bys, so the registry above cannot
# see them; they are pinned here by AST and, for the one that reaches the
# wire, by a live churn test.
# ---------------------------------------------------------------------------

_JOURNEY_UTILS = os.path.join(
    _HERE, "..", "response_code", "journey_tracker_utils.py"
)


def _journey_order_by_calls():
    tree = ast.parse(io.open(_JOURNEY_UTILS, encoding="utf-8").read())
    return [
        [ast.unparse(a) for a in node.args]
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "order_by"
    ]


def test_journey_tracker_queries_carry_an_id_tiebreak():
    """Both journey-tracker queries order totally (#212 rule, 17c-1).

    people: `updated DESC` alone left 116 of uis's 3,350 people (55 tie
    groups, measured 2026-09-23) in heap order inside their group. roles:
    `ORDER BY 'name'` alone is total only while a person's role names are
    distinct. The roles tiebreak is NOT wire-observable here -- the endpoint
    emits names only, and two roles sharing a name are identical strings --
    so it is pinned for determinism and for the port's (name, id) sort to
    match, not because a byte can differ today.
    """
    calls = _journey_order_by_calls()
    assert ["FabricPeople.updated.desc()", "FabricPeople.id.desc()"] in calls, calls
    assert ["FabricRoles.name", "FabricRoles.id"] in calls, calls
    assert len(calls) == 2, (
        "journey_tracker_utils grew an order_by nobody classified: %s" % calls
    )


@live
def test_journey_tracker_people_tiebreak_survives_heap_churn(seeded):
    """Four people tied on `updated` come back id-descending whatever the heap.

    The module fixture churns `people` in DESCENDING id order, which makes a
    seqscan return ids descending -- exactly the order this pin asserts, so on
    that heap the test would pass with the tiebreak removed. Re-churn in
    ASCENDING order first, so an untiebroken sort sees the opposite order.
    The fixture's descending churn is restored in a finally, so selecting
    this test with -k, or appending tests after it, cannot leave the earlier
    churn tests running against an id-ordered heap.
    """
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import text

    from swagger_server.database.models.people import FabricPeople
    from swagger_server.response_code.journey_tracker_utils import (
        journey_tracker_people_by_start_date,
    )

    db = seeded["db"]
    try:
        with seeded["app"].app_context():
            for row_id in sorted(seeded["people_ids"]):
                db.session.execute(
                    text("UPDATE people SET modified = modified WHERE id = :i"),
                    {"i": row_id},
                )
            db.session.commit()
            heap = [
                r[0]
                for r in db.session.execute(
                    # ORDER BY ctid = physical order; a bare SELECT may take the
                    # pkey index and read ids ascending whatever the heap holds
                    text("SELECT id FROM people WHERE id = ANY(:ids) ORDER BY ctid"),
                    {"ids": seeded["people_ids"]},
                )
            ]
            assert heap == sorted(seeded["people_ids"]), (
                "re-churn did not leave the heap ascending: %s" % heap
            )

            stamp = datetime(2026, 8, 30, 12, 0, 0, tzinfo=timezone.utc)
            rows = journey_tracker_people_by_start_date(
                start_date=stamp - timedelta(days=1), end_date=stamp + timedelta(days=1)
            )
            uuid_by_id = {
                p.id: p.uuid
                for p in FabricPeople.query.filter(
                    FabricPeople.id.in_(seeded["people_ids"])
                )
            }
            want = [uuid_by_id[i] for i in sorted(seeded["people_ids"], reverse=True)]
            got = [r.fabric_uuid for r in rows if r.fabric_uuid in want]
            assert got == want, (
                "tied people came back in a non-(updated desc, id desc) order: %s" % got
            )
    finally:
        with seeded["app"].app_context():
            _churn(db, "people", "modified", seeded["people_ids"])


# ---------------------------------------------------------------------------
# 17d-1: people reads (domain 3). Three orderings live outside the registry:
# the people_get list query sorts by display_name alone (uis 2026-10-09: 41
# tie groups / 86 people / max 3), the full view's email_addresses went
# through list(set(...)) (hash order per interpreter -- 11 of 310 probe cells
# differed between two PYTHONHASHSEED values, parity-cases §7), and the roles
# lists are a Python sort whose stability is what makes (name.casefold(), id)
# the effective order. Pinned here by AST, DB-free, and by a live churn test
# that drives the legacy handlers through the Flask test client.
# ---------------------------------------------------------------------------

_PEOPLE_CONTROLLER = os.path.join(_HERE, "..", "response_code", "people_controller.py")
_PEOPLE_UTILS = os.path.join(_HERE, "..", "response_code", "people_utils.py")


def _function_node(path, name):
    tree = ast.parse(io.open(path, encoding="utf-8").read())
    return next(
        n
        for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name
    )


def _order_by_calls(fn):
    return [
        [ast.unparse(a) for a in node.args]
        for node in ast.walk(fn)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "order_by"
    ]


def _calls_named(fn, name):
    """Call nodes in fn whose callee unparses to ``name`` (``set``, ``sorted``, ...)."""
    return [
        node
        for node in ast.walk(fn)
        if isinstance(node, ast.Call) and ast.unparse(node.func) == name
    ]


def test_people_get_display_name_sort_carries_an_id_tiebreak():
    """All three people_get list queries order totally (#212 rule, 17d-1).

    exact-match search, substring search and the unsearched page are three
    separate queries that each sorted by display_name alone; the tie order was
    plan-dependent (parity-cases §7: A-then-B on `search=Probe Tie`, B-then-A
    on `search=Probe&limit=200`). The tiebreak is client-visible for whichever
    shape disagreed, and it is what lets the port match bytes.
    """
    calls = _order_by_calls(_function_node(_PEOPLE_CONTROLLER, "people_get"))
    by_name = [c for c in calls if c and c[0] == "FabricPeople.display_name"]
    assert len(by_name) == 3, (
        "people_get should sort by display_name in exactly three queries: %s" % calls
    )
    assert all(
        c == ["FabricPeople.display_name", "FabricPeople.id"] for c in by_name
    ), "a people_get query sorts by display_name without the id tiebreak: %s" % by_name
    assert len(calls) == 3, "people_get grew an order_by nobody classified: %s" % calls


def test_people_uuid_get_email_addresses_dedupe_preserves_id_order():
    """email_addresses: a first-occurrence dedupe over the id-ordered relationship.

    list(set(...)) kept the dedupe but handed the wire hash order -- stable
    within one interpreter, different after every uWSGI restart. dict.fromkeys
    is the order-preserving dedupe: the first occurrence in relationship order
    (EmailAddresses.id, pinned by the registry above) wins, duplicates fold.
    """
    fn = _function_node(_PEOPLE_CONTROLLER, "people_uuid_get")
    assigns = [
        n
        for n in ast.walk(fn)
        if isinstance(n, ast.Assign)
        and any(
            isinstance(t, ast.Attribute) and t.attr == "email_addresses"
            for t in n.targets
        )
    ]
    assert len(assigns) == 1, "expected one email_addresses assignment, got %d" % len(
        assigns
    )
    value = assigns[0].value
    set_calls = [ast.unparse(n) for n in _calls_named(value, "set")]
    assert not set_calls, (
        "email_addresses is built through a set, which hands the wire hash "
        "order: %s" % set_calls
    )
    assert isinstance(value, ast.Call) and ast.unparse(value.func) == "list", (
        ast.unparse(value)
    )
    inner = value.args[0]
    assert isinstance(inner, ast.Call) and ast.unparse(inner.func) == "dict.fromkeys", (
        "email_addresses must dedupe with dict.fromkeys (order-preserving): %s"
        % ast.unparse(value)
    )
    gen = inner.args[0]
    assert isinstance(gen, (ast.GeneratorExp, ast.ListComp)), ast.unparse(value)
    assert ast.unparse(gen.generators[0].iter) == "fab_person.email_addresses", (
        "the dedupe must iterate the relationship itself, whose order_by is the "
        "pin: %s" % ast.unparse(value)
    )


@pytest.mark.parametrize(
    "fn_name", ["get_people_roles_as_self", "get_people_roles_as_other"]
)
def test_people_roles_sort_is_a_stable_casefold_over_the_id_ordered_relationship(
    fn_name,
):
    """roles: effective order (name.casefold(), id) without a code change.

    Both helpers build their list by iterating the `roles` relationship (which
    the registry pins to FabricRoles.id since 17a-1) and then call sorted()
    with a casefold name key. Python's sort is stable, so two roles sharing a
    name keep relationship order -- lower id first -- and the port's explicit
    (name.casefold(), id) sort matches. The contract has three legs: the
    relationship order, a single stable sorted() with that key, and no
    reverse=True / second sort that could re-order the tie.
    """
    assert _relationship_targets("people.py", "FabricPeople")["roles"] == (
        "FabricRoles",
        "FabricRoles.id",
    )
    fn = _function_node(_PEOPLE_UTILS, fn_name)
    loops = [
        n
        for n in ast.walk(fn)
        if isinstance(n, ast.For) and ast.unparse(n.iter) == "people_roles"
    ]
    assert len(loops) == 1, "%s must iterate people_roles exactly once" % fn_name
    sorts = _calls_named(fn, "sorted")
    assert len(sorts) == 1, "%s must sort exactly once, found %d" % (
        fn_name,
        len(sorts),
    )
    call = sorts[0]
    assert ast.unparse(call.args[0]) == "roles", ast.unparse(call)
    kwargs = {k.arg: k.value for k in call.keywords}
    assert "reverse" not in kwargs, (
        "%s sorts with reverse=, which flips the tie order: %s"
        % (fn_name, ast.unparse(call))
    )
    key = kwargs.get("key")
    assert isinstance(key, ast.Lambda), ast.unparse(call)
    body = key.body
    assert (
        isinstance(body, ast.Call)
        and isinstance(body.func, ast.Attribute)
        and body.func.attr == "casefold"
        and not body.args
    ), "%s key must be <name>.casefold(): %s" % (fn_name, ast.unparse(call))
    assert "'name'" in ast.unparse(body.func.value), (
        "%s key must casefold the role NAME: %s" % (fn_name, ast.unparse(call))
    )
    in_place = [
        ast.unparse(n)
        for n in ast.walk(fn)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "sort"
    ]
    assert not in_place, "%s re-sorts in place: %s" % (fn_name, in_place)


# ---------------------------------------------------------------------------
# Live regression for 17d-1: the legacy people handlers over a heap-churned
# pilot world, driven through the Flask test client. Separate gate from the
# PROJECTS_ORDERING_TEST_DSN tests above because this one needs the Connexion
# app (vouch cookie env, env.template defaults) and the pilot fixture world,
# and it resets that database's schema on the way in and out. It needs no
# `pilot` dependency group.
#
#   export PGPW="$(openssl rand -hex 16)"   # throwaway; ephemeral container only
#   docker run --rm -d --name pg-ord -e POSTGRES_PASSWORD="$PGPW" -p 5434:5432 postgres:14
#   PEOPLE_ORDERING_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5434/postgres" \
#       uv run pytest server/swagger_server/test/test_wire_collection_ordering.py -q
# ---------------------------------------------------------------------------

from swagger_server.test import _pilot_fixture as _fixture  # noqa: E402

_PEOPLE_DSN = os.getenv("PEOPLE_ORDERING_TEST_DSN")

people_live = pytest.mark.skipif(
    not _PEOPLE_DSN,
    reason="live people ordering test requires PEOPLE_ORDERING_TEST_DSN (a reachable Postgres)",
)

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(_HERE))))

# 17d1 namespace; d1 is the bulk-member one, d2 journey-tracker, d3 the probe's
TIE_A_UUID = "d4000000-0000-4000-8000-0000000017d1"
TIE_ZED_UUID = "d4000000-0000-4000-8000-0000000017d2"
TIE_B_UUID = "d4000000-0000-4000-8000-0000000017d3"
TIE_NAME = "Ordering Tie Name"
_SUB_PREFIX = "https://cilogon.example/users/17d1-"

# (uuid, display_name, login sub) -- ZED sits BETWEEN the tied pair by id and
# AFTER them by name, so an id walk and a name walk disagree on where it goes
ORDERING_PEOPLE = [
    (TIE_A_UUID, TIE_NAME, _SUB_PREFIX + "tie-a"),
    (TIE_ZED_UUID, "Ordering Zed Name", _SUB_PREFIX + "zed"),
    (TIE_B_UUID, TIE_NAME, _SUB_PREFIX + "tie-b"),
]

# TIE_A's nested rows, each list in INSERTION order, each deliberately not in
# alphabetical order so a value-sort and an id-sort differ. The email list
# carries one duplicate: the dedupe must keep the FIRST occurrence's slot.
TIE_A_EMAILS = [
    "zed.tie-a@example.org",
    "mid.tie-a@example.org",
    "alpha.tie-a@example.org",
    "mid.tie-a@example.org",  # duplicate value, its own co_email_address_id
    "tie-a@example.org",
    "beta.tie-a@example.org",
]
TIE_A_EMAILS_ON_WIRE = list(dict.fromkeys(TIE_A_EMAILS))
TIE_A_SUBS = [
    _SUB_PREFIX + "tie-a",
    _SUB_PREFIX + "tie-a-zed",
    _SUB_PREFIX + "tie-a-alpha",
    _SUB_PREFIX + "tie-a-mid",
]
TIE_A_AFFILIATIONS = ["staff", "faculty", "member", "alum"]
# (uuid tail, fabric_key_type, status): the self view serves active sliver
# AND bastion keys and filters the deactivated one out
TIE_A_SSHKEYS = [
    ("0001", "sliver", "active"),
    ("0002", "bastion", "active"),
    ("0003", "sliver", "deactivated"),
    ("0004", "sliver", "active"),
    ("0005", "bastion", "active"),
]
# DESCENDS with id: idx_owner_fingerprint is (people_id, fingerprint) and a
# plain index scan returns index-KEY order whatever the heap holds (see
# _churn_indexed), so key order must differ from id order for the live test
# to be able to fail
TIE_A_FINGERPRINTS = ["SHA256:17d1-" + letter for letter in "edcba"]
TIE_A_SSHKEY_UUIDS_ON_WIRE = [
    "ab17d100-0000-4000-8000-00000000" + tail
    for tail, _ktype, status in TIE_A_SSHKEYS
    if status == "active"
]
TIE_A_PAGES = [
    ("other", "https://zed.example.org/tie-a"),
    ("github", "https://github.com/tie-a"),
    ("other", "https://alpha.example.org/tie-a"),
]


def _configure_people_environment():
    """env.template defaults + the DSN + throwaway vouch credentials.

    Mirrors test_fastapi_auth_live._configure_environment, which cannot be
    imported here: that module importorskips fastapi at import time and this
    test needs only the Connexion stack.
    """
    import shlex

    from sqlalchemy.engine import make_url

    url = make_url(_PEOPLE_DSN)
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
    os.environ["VOUCH_COOKIE_NAME"] = "PilotVouchCookie"
    os.environ["VOUCH_JWT_SECRET"] = "pilot-spike-vouch-secret"
    # the CM is never reachable in tests; cookie identities never consult it
    os.environ["FABRIC_CREDENTIAL_MANAGER"] = "http://127.0.0.1:9"


def _add_ordering_person(db, uuid, name, sub, email=None):
    """INSERT one active person with everything the full view dereferences.

    A profile row (people_uuid_get reads fab_person.profile.id unguarded) and
    a show_email preference (people_get reads prefs.show_email unguarded for
    non-facility callers; parity-cases §4.1) are both load-bearing: without
    them the page is a 500, not a wrong order.
    """
    from swagger_server.database.models.people import (
        EmailAddresses,
        FabricPeople,
        UserSubjectIdentifiers,
    )
    from swagger_server.database.models.preferences import (
        EnumPreferenceTypes,
        FabricPreferences,
    )
    from swagger_server.database.models.profiles import FabricProfilesPeople

    stamp = _fixture.FIXED_STAMP
    person = FabricPeople()
    person.uuid = uuid
    person.display_name = name
    person.preferred_email = email or uuid[-4:] + "@example.org"
    person.active = True
    person.oidc_claim_sub = sub
    person.oidc_claim_email = person.preferred_email
    person.registered_on = stamp
    person.updated = stamp
    person.created = stamp
    person.modified = stamp
    db.session.add(person)
    db.session.flush()
    db.session.add(UserSubjectIdentifiers(people_id=person.id, sub=sub))
    db.session.add(
        EmailAddresses(
            people_id=person.id,
            email=person.preferred_email,
            type="official",
            co_email_address_id=1,
        )
    )
    pref = FabricPreferences()
    pref.key = "show_email"
    pref.value = True
    pref.type = EnumPreferenceTypes.people
    pref.people_id = person.id
    pref.created = stamp
    pref.modified = stamp
    db.session.add(pref)
    profile = FabricProfilesPeople()
    profile.uuid = "c4000000-0000-4000-8000-%012d" % person.id
    profile.people_id = person.id
    profile.created = stamp
    profile.modified = stamp
    db.session.add(profile)
    db.session.flush()
    return person, profile


def _add_tie_a_collections(db, person, profile):
    """TIE_A's multi-row collections, each inserted in a non-sorted order."""
    from datetime import timedelta

    from swagger_server.database.models.people import (
        EmailAddresses,
        UserOrgAffiliations,
        UserSubjectIdentifiers,
    )
    from swagger_server.database.models.profiles import ProfilesPersonalPages
    from swagger_server.database.models.sshkeys import (
        EnumSshKeyStatus,
        EnumSshKeyTypes,
        FabricSshKeys,
    )

    stamp = _fixture.FIXED_STAMP
    ids = {"emails": [], "subs": [], "affiliations": [], "sshkeys": [], "pages": []}
    # the login row _add_ordering_person inserted is TIE_A_EMAILS[0] / TIE_A_SUBS[0]
    assert person.preferred_email == TIE_A_EMAILS[0]
    assert person.oidc_claim_sub == TIE_A_SUBS[0]
    ids["emails"].append(person.email_addresses[0].id)
    ids["subs"].append(person.user_sub_identities[0].id)
    for n, email in enumerate(TIE_A_EMAILS[1:], start=2):
        row = EmailAddresses(
            people_id=person.id, email=email, type="personal", co_email_address_id=n
        )
        db.session.add(row)
        db.session.flush()
        ids["emails"].append(row.id)
    for sub in TIE_A_SUBS[1:]:
        row = UserSubjectIdentifiers(people_id=person.id, sub=sub)
        db.session.add(row)
        db.session.flush()
        ids["subs"].append(row.id)
    for affiliation in TIE_A_AFFILIATIONS:
        row = UserOrgAffiliations(people_id=person.id, affiliation=affiliation)
        db.session.add(row)
        db.session.flush()
        ids["affiliations"].append(row.id)
    for tail, ktype, status in TIE_A_SSHKEYS:
        key = FabricSshKeys()
        key.uuid = "ab17d100-0000-4000-8000-00000000" + tail
        key.people_id = person.id
        key.active = status == "active"
        key.comment = "tie-a-%s-%s-%s" % (tail, ktype, status)
        key.description = "17d-1 %s key" % ktype
        key.expires_on = stamp + timedelta(days=180)
        key.fabric_key_type = EnumSshKeyTypes[ktype]
        key.fingerprint = TIE_A_FINGERPRINTS[int(tail) - 1]
        key.public_key = "ssh-ed25519 AAAAC3Ordering" + tail + " 17d1"
        key.ssh_key_type = "ssh-ed25519"
        key.status = EnumSshKeyStatus[status]
        if status == "deactivated":
            key.deactivated_on = stamp + timedelta(days=1)
            key.deactivated_reason = "17d-1 deactivation"
        key.created = stamp
        key.modified = stamp
        db.session.add(key)
        db.session.flush()
        ids["sshkeys"].append(key.id)
    for page_type, url in TIE_A_PAGES:
        row = ProfilesPersonalPages(
            profiles_people_id=profile.id, url=url, type=page_type
        )
        db.session.add(row)
        db.session.flush()
        ids["pages"].append(row.id)
    return ids


def _churn_indexed(db, table, column, ids):
    """_churn for a table whose lazy load goes through an index on people_id.

    user_subject_identifiers and user_org_affiliations carry a unique
    constraint with people_id leading ((people_id, sub) / (people_id,
    affiliation)), sshkeys an explicit (people_id, fingerprint) index, so an
    unordered `WHERE people_id = ?` takes one of three plan shapes, each with
    its own row order:

    * seqscan -- physical (ctid) order of the visible tuple versions, which
      is what _churn reverses; the planner never chose it here;
    * bitmap heap scan -- the order of the index entries' ROOT line pointers.
      A same-value UPDATE is a HOT update: the new version sits behind the
      original root pointer, so the rows still come out in insertion order
      while `ORDER BY ctid` says descending (measured under the mutation:
      the plain _churn left all three id-ascending);
    * plain index scan -- index-KEY order, i.e. by sub / affiliation /
      fingerprint, with the heap irrelevant.

    Changing an INDEXED column and changing it back is two non-HOT updates:
    the final version gets its own index entry at its new heap position, so
    the bitmap shape returns the rows id-descending as _churn intends. The
    plain-index shape is covered by the fixture values instead -- key order
    must differ from id order, pinned by
    test_indexed_collection_fixture_values_sort_differently_from_their_ids.
    """
    from sqlalchemy import text

    for row_id in sorted(ids, reverse=True):
        db.session.execute(
            text("UPDATE %s SET %s = %s || '~' WHERE id = :i" % (table, column, column)),
            {"i": row_id},
        )
        db.session.execute(
            text("UPDATE %s SET %s = left(%s, -1) WHERE id = :i" % (table, column, column)),
            {"i": row_id},
        )
    db.session.commit()


def test_indexed_collection_fixture_values_sort_differently_from_their_ids():
    """Without this, a plain index scan would hand back id order by accident.

    DB-free guard on the constants: for each table whose lazy load may take
    the index-key shape (see _churn_indexed), the key column's values must
    NOT sort the way the ids do, or the live nested-collections test could
    pass with the order_by removed.
    """
    for table, values in (
        ("user_subject_identifiers (people_id, sub)", TIE_A_SUBS),
        ("user_org_affiliations (people_id, affiliation)", TIE_A_AFFILIATIONS),
        ("sshkeys idx_owner_fingerprint (people_id, fingerprint)", TIE_A_FINGERPRINTS),
    ):
        assert sorted(values) != list(values), (
            "%s: key order equals insertion (id) order, so an index scan cannot "
            "be told from the order_by: %s" % (table, values)
        )
        assert len(set(values)) == len(values), (table, values)


def _churn_tie_a_collections(db, ids):
    _churn(db, "people_email_addresses", "type", ids["emails"])
    _churn_indexed(db, "user_subject_identifiers", "sub", ids["subs"])
    _churn_indexed(db, "user_org_affiliations", "affiliation", ids["affiliations"])
    _churn_indexed(db, "sshkeys", "fingerprint", ids["sshkeys"])
    _churn(db, "profiles_personal_pages", "url", ids["pages"])


def _churn_people_presorted_by_name(db):
    """Leave the people heap sorted by display_name with every tie id-DESCENDING.

    PostgreSQL's in-memory sort short-circuits on presorted input: if every
    adjacent pair already compares <= 0 under the ORDER BY, the rows come out
    in heap order. With `ORDER BY display_name` alone two tied rows compare
    equal, so a heap that is name-sorted with ties reversed passes that check
    and the page shows the tie id-descending -- which is the order this pin
    must reject. With the `.id` tiebreak the tie no longer compares equal,
    the shortcut fails, and the sort fixes the pair. Updating every row in
    (display_name, id DESC) order appends new tuple versions in exactly that
    sequence, which is the heap a tier with real rename history can have.
    """
    from sqlalchemy import text

    ids = [
        r[0]
        for r in db.session.execute(
            text("SELECT id FROM people ORDER BY display_name, id DESC")
        )
    ]
    for row_id in ids:
        db.session.execute(
            text("UPDATE people SET modified = modified WHERE id = :i"), {"i": row_id}
        )
    db.session.commit()


def _assert_tie_heap(world, want):
    """The guard that turns a silently-failed churn into a red, not a green.

    `ORDER BY ctid` is the physical order the unsearched and searched people
    queries read on a seqscan; _churn_people_presorted_by_name must have left
    the tied pair id-DESCENDING (the opposite of what the tiebreak returns),
    or the result assertions that follow prove nothing.
    """
    from sqlalchemy import text

    with world["app"].app_context():
        heap = [
            r[0]
            for r in world["db"].session.execute(
                text(
                    "SELECT uuid FROM people WHERE uuid IN (:a, :b) ORDER BY ctid"
                ),
                {"a": TIE_A_UUID, "b": TIE_B_UUID},
            )
        ]
        world["db"].session.rollback()
    assert heap == want, (
        "people heap does not hold the tie reversed, so the churn silently "
        "failed and the order assertions below cannot fail: %s" % heap
    )


def _delete_person(db, uuid):
    """Hard-delete a person and every child row (no cascade is declared)."""
    from sqlalchemy import text

    person_id = db.session.execute(
        text("SELECT id FROM people WHERE uuid = :u"), {"u": uuid}
    ).scalar_one()
    profile_id = db.session.execute(
        text("SELECT id FROM profiles_people WHERE people_id = :p"), {"p": person_id}
    ).scalar_one_or_none()
    if profile_id is not None:
        for table in ("profiles_personal_pages", "profiles_other_identities"):
            db.session.execute(
                text("DELETE FROM %s WHERE profiles_people_id = :p" % table)
                if table == "profiles_personal_pages"
                else text("DELETE FROM %s WHERE profiles_id = :p" % table),
                {"p": profile_id},
            )
        db.session.execute(
            text("DELETE FROM preferences WHERE profiles_people_id = :p"),
            {"p": profile_id},
        )
        db.session.execute(
            text("DELETE FROM profiles_people WHERE id = :p"), {"p": profile_id}
        )
    for table in (
        "preferences",
        "people_email_addresses",
        "user_subject_identifiers",
        "user_org_affiliations",
        "sshkeys",
        "people_roles",
    ):
        db.session.execute(
            text("DELETE FROM %s WHERE people_id = :p" % table), {"p": person_id}
        )
    db.session.execute(text("DELETE FROM people WHERE id = :p"), {"p": person_id})
    db.session.commit()
    return person_id


@pytest.fixture(scope="module")
def people_world(request):
    _configure_people_environment()

    from swagger_server.__main__ import app as flask_app
    from swagger_server.database.db import db
    from swagger_server.database.models.people import FabricPeople
    from swagger_server.response_code import announcements_controller, cors_response

    # Registered before anything is seeded so the database is handed back
    # empty however this module exits (#253; pinned by test_pilot_world_teardown).
    request.addfinalizer(lambda: _fixture.reset_schema(db, flask_app))

    os.environ["CORE_API_JSON_RESPONSE_INDENT"] = str(cors_response._INDENT)
    os.environ["CORE_API_SERVER_URL"] = announcements_controller._SERVER_URL

    _fixture.seed_announcements(db, flask_app)
    _fixture.seed_projects_world(db, flask_app)
    _fixture.seed_metrics_world(db, flask_app)

    with flask_app.app_context():
        people = {}
        for uuid, name, sub in ORDERING_PEOPLE:
            person, profile = _add_ordering_person(
                db, uuid, name, sub, email=TIE_A_EMAILS[0] if uuid == TIE_A_UUID else None
            )
            people[uuid] = (person, profile)
        tie_a_ids = _add_tie_a_collections(db, *people[TIE_A_UUID])
        db.session.commit()
        people_ids = {uuid: people[uuid][0].id for uuid in people}
        facility = FabricPeople.query.filter_by(uuid=_fixture.FACILITY_UUID).one()
        dup_role_ids = [
            r.id for r in facility.roles if r.name == "pilot-duplicate-role"
        ]
        assert len(dup_role_ids) == 2, dup_role_ids
        facility_role_ids = [r.id for r in facility.roles]

        _churn_tie_a_collections(db, tie_a_ids)
        _churn(db, "people_roles", "description", facility_role_ids)
        _churn_people_presorted_by_name(db)

        yield {
            "app": flask_app,
            "db": db,
            "client": flask_app.test_client(),
            "cookie_name": os.environ["VOUCH_COOKIE_NAME"],
            "people_ids": people_ids,
            "tie_a_ids": tie_a_ids,
            "dup_role_ids": dup_role_ids,
        }


def _get_as(world, sub, path, **query):
    client, cookie_name = world["client"], world["cookie_name"]
    client.delete_cookie("localhost", cookie_name)
    client.set_cookie("localhost", cookie_name, _fixture.mint_vouch_cookie(sub))
    resp = client.get(path, query_string=query or None)
    assert resp.status_code == 200, "%s %s as %s: %s %s" % (
        path,
        query,
        sub,
        resp.status_code,
        resp.get_data()[:300],
    )
    return resp.get_json()


# the three query shapes of people_get, one per order_by call pinned above;
# (label, caller sub, query). The member cookie is the non-facility projection
# (reads show_email per row), the operator cookie the privileged one.
_PEOPLE_GET_SHAPES = [
    ("page", _fixture.SUBS[_fixture.FACILITY_UUID], {"limit": 200}),
    ("search", _fixture.SUBS[_fixture.MEMBER_UUID], {"search": TIE_NAME, "limit": 200}),
    (
        "exact",
        _fixture.SUBS[_fixture.FACILITY_UUID],
        {"search": TIE_NAME.lower(), "exact_match": "true", "limit": 200},
    ),
]


def _ordering_uuids(body):
    ours = {uuid for uuid, _name, _sub in ORDERING_PEOPLE}
    return [r["uuid"] for r in body["results"] if r["uuid"] in ours]


@people_live
def test_people_get_tie_order_is_id_order_in_every_shape(people_world):
    """Two people sharing a display_name come back lower id first, in all three queries.

    The heap is name-sorted with the tie REVERSED (see
    _churn_people_presorted_by_name), so a sort by display_name alone hands
    the page the heap and the pair comes back id-descending.
    """
    _assert_tie_heap(people_world, [TIE_B_UUID, TIE_A_UUID])
    for label, sub, query in _PEOPLE_GET_SHAPES:
        body = _get_as(people_world, sub, "/people", **query)
        got = _ordering_uuids(body)
        want = [TIE_A_UUID, TIE_B_UUID] + ([TIE_ZED_UUID] if label == "page" else [])
        assert got == want, "%s shape: tied people in a non-id order: %s" % (label, got)
        if label == "page":
            names = [r["name"] for r in body["results"]]
            assert names == sorted(names, key=str.casefold) or names == sorted(names), (
                "page is not name-sorted: %s" % names
            )


@people_live
def test_people_get_tie_order_follows_a_reinserted_person(people_world):
    """The churn proof: delete and re-insert TIE_A and the pair flips.

    The pin is the ORDER the data takes, not the already-visible state: after
    TIE_A is hard-deleted and re-created (same uuid, same name, a new higher
    id) the tiebreak must put TIE_B first in every shape, while the re-churned
    heap again holds the opposite. A test that only read the seeded world
    would pass on any plan that happened to agree with insertion order.
    """
    db = people_world["db"]
    with people_world["app"].app_context():
        old_id = _delete_person(db, TIE_A_UUID)
        person, profile = _add_ordering_person(
            db, TIE_A_UUID, TIE_NAME, TIE_A_SUBS[0], email=TIE_A_EMAILS[0]
        )
        tie_a_ids = _add_tie_a_collections(db, person, profile)
        db.session.commit()
        new_id = person.id
        assert new_id > old_id > 0 and new_id > people_world["people_ids"][TIE_B_UUID]
        people_world["people_ids"][TIE_A_UUID] = new_id
        people_world["tie_a_ids"] = tie_a_ids
        _churn_tie_a_collections(db, tie_a_ids)
        _churn_people_presorted_by_name(db)

    # TIE_A now has the higher id, so "tie reversed" is A before B on the heap
    _assert_tie_heap(people_world, [TIE_A_UUID, TIE_B_UUID])
    for label, sub, query in _PEOPLE_GET_SHAPES:
        body = _get_as(people_world, sub, "/people", **query)
        got = _ordering_uuids(body)
        want = [TIE_B_UUID, TIE_A_UUID] + ([TIE_ZED_UUID] if label == "page" else [])
        assert got == want, (
            "%s shape: the re-inserted person did not move behind its tie: %s"
            % (label, got)
        )


@people_live
def test_people_uuid_get_nested_collections_come_back_in_id_order(people_world):
    """The full view's five arrays follow EmailAddresses/...id after heap churn.

    Driven as a facility operator with as_self=true -- the privileged branch
    serves the same full projection the owner sees. Every nested table was
    churned id-descending, so an unordered relationship load returns each
    list reversed; email_addresses additionally proves the dedupe keeps the
    first occurrence's slot and folds the later duplicate.
    """
    from sqlalchemy import text

    ids = people_world["tie_a_ids"]
    with people_world["app"].app_context():
        for table, key in (
            ("people_email_addresses", "emails"),
            ("user_subject_identifiers", "subs"),
            ("user_org_affiliations", "affiliations"),
            ("sshkeys", "sshkeys"),
            ("profiles_personal_pages", "pages"),
        ):
            heap = [
                r[0]
                for r in people_world["db"].session.execute(
                    # ORDER BY ctid = physical order: what a seqscan returns,
                    # and after _churn_indexed what the bitmap scans return too
                    text("SELECT id FROM %s WHERE id = ANY(:ids) ORDER BY ctid" % table),
                    {"ids": ids[key]},
                )
            ]
            assert heap == sorted(ids[key], reverse=True), (
                "%s heap is not id-descending after churn, so this test could "
                "pass without the order_by: %s" % (table, heap)
            )
        people_world["db"].session.rollback()

    body = _get_as(
        people_world,
        _fixture.SUBS[_fixture.FACILITY_UUID],
        "/people/" + TIE_A_UUID,
        as_self="true",
    )
    one = body["results"][0]
    assert one["uuid"] == TIE_A_UUID
    assert one["email_addresses"] == TIE_A_EMAILS_ON_WIRE, one["email_addresses"]
    assert one["user_sub_identities"] == TIE_A_SUBS, one["user_sub_identities"]
    assert one["user_org_affiliations"] == TIE_A_AFFILIATIONS, one[
        "user_org_affiliations"
    ]
    assert [k["uuid"] for k in one["sshkeys"]] == TIE_A_SSHKEY_UUIDS_ON_WIRE, one[
        "sshkeys"
    ]
    assert [
        (p["type"], p["url"]) for p in one["profile"]["personal_pages"]
    ] == TIE_A_PAGES, one["profile"]["personal_pages"]


@people_live
def test_people_uuid_get_duplicate_role_names_come_back_lower_id_first(people_world):
    """Two roles sharing a name: casefold-name order, then id (the stable sort).

    FACILITY holds pilot-duplicate-role twice (seed_metrics_world). The
    relationship is id-ordered and the handler's sorted() is stable, so A (the
    lower id) precedes B on the wire even though people_roles was churned
    id-descending. The names-only view of the same list is unaffected -- two
    equal strings -- which is why the description is the observable.
    """
    body = _get_as(
        people_world,
        _fixture.SUBS[_fixture.FACILITY_UUID],
        "/people/" + _fixture.FACILITY_UUID,
        as_self="true",
    )
    roles = body["results"][0]["roles"]
    names = [r["name"] for r in roles]
    assert names == sorted(names, key=str.casefold), names
    tied = [r["description"] for r in roles if r["name"] == "pilot-duplicate-role"]
    assert tied == ["duplicate-name role A", "duplicate-name role B"], tied
