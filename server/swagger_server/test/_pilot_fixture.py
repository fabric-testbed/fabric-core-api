"""Deterministic announcements fixture dataset for the step-14 FastAPI pilot.

The golden oracle stores raw bytes with no volatile-field masking, so byte
parity requires a FIXED dataset: fixed uuids, fixed timestamps, distinct
start_dates (deterministic ORDER BY start_date DESC; one NULL start_date to
pin PostgreSQL's NULLS-FIRST-on-DESC plus the legacy str(None) rendering).

Rows deliberately exercise every serialization trap the ported handlers must
replicate: empty-string button ('' collapses to absent at INDENT=0),
sequence 0 (falsy -> absent), NULL start_date -> the string "None", and all
four announcement types across active/inactive.

Imported by the golden capture flow and test_fastapi_pilot_live.py. This
module itself is DB-free at import (models import inside functions).

DATASET names the fixture generation: bump it whenever FIXTURES changes and
re-capture the goldens (records stamped with the old name stop comparing).
"""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

DATASET = "step17f2-quotas-fixture-v8"

UTC = timezone.utc

# uuid of the row the announcements_uuid_get golden targets (see
# FIXTURE_OP_PATH_PARAMS in test_golden_responses.py)
DETAILS_UUID = "a0000000-0000-4000-8000-000000000002"
MISSING_UUID = "b0000000-0000-4000-8000-00000000dead"
CREATOR_UUID = "c0000000-0000-4000-8000-000000000000"
FIXED_STAMP = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)

# (uuid, type, title, content, is_active, start, end, display, button, link,
#  sequence, background_image_url)
FIXTURES = [
    (
        "a0000000-0000-4000-8000-000000000001",
        "facility",
        "Facility window",
        "Facility maintenance content",
        True,
        datetime(2026, 1, 10, 12, 0, 0, tzinfo=UTC),
        None,
        datetime(2026, 1, 9, 0, 0, 0, tzinfo=UTC),
        "",  # empty-string button: the falsy collapse trap
        None,
        None,
        None,
    ),
    (
        DETAILS_UUID,
        "carousel",
        "Carousel zero",
        "Carousel with sequence zero",
        True,
        datetime(2026, 2, 20, 8, 30, 0, tzinfo=UTC),
        None,
        None,
        "Learn more",
        "https://example.org/c0",
        0,  # sequence 0: the falsy collapse trap
        None,
    ),
    (
        "a0000000-0000-4000-8000-000000000003",
        "carousel",
        "Carousel two",
        "Carousel with sequence two",
        False,
        datetime(2026, 3, 5, 9, 0, 0, tzinfo=UTC),
        None,
        None,
        "Go",
        "https://example.org/c2",
        2,
        "https://example.org/bg.png",
    ),
    (
        "a0000000-0000-4000-8000-000000000004",
        "maintenance",
        "Maintenance FABRIC downtime",
        "Maintenance content",
        False,
        datetime(2026, 4, 1, 0, 0, 0, tzinfo=UTC),
        datetime(2026, 4, 2, 0, 0, 0, tzinfo=UTC),
        None,
        None,
        None,
        None,
        None,
    ),
    (
        "a0000000-0000-4000-8000-000000000005",
        "news",
        "News about FABRIC",
        "News content",
        True,
        datetime(2026, 5, 15, 18, 45, 30, tzinfo=UTC),
        None,
        datetime(2026, 5, 15, 0, 0, 0, tzinfo=UTC),
        None,
        "https://example.org/news",
        None,
        None,
    ),
    (
        "a0000000-0000-4000-8000-000000000006",
        "carousel",
        "Carousel null start",
        "Carousel with NULL start_date",
        True,
        None,  # NULL start_date: NULLS FIRST on DESC + str(None) rendering
        None,
        None,
        "Btn",
        "https://example.org/c3",
        1,
        None,
    ),
]

# The A/B request-shape matrix: (case_name, path, extra_request_headers).
# Happy paths cover pagination page-math, every filter combination branch,
# the Python-bool link rendering, and the details hit/miss; invalid cases
# cover each validation rule (all must produce the constant 400 body);
# origin cases pin the credentialed-CORS echo rules.
REQUEST_MATRIX = [
    ("version", "/version", {}),
    ("announcements_default", "/announcements", {}),
    ("announcements_limit2", "/announcements?limit=2", {}),
    ("announcements_offset2_limit2", "/announcements?offset=2&limit=2", {}),
    ("announcements_offset3_limit5", "/announcements?offset=3&limit=5", {}),
    ("announcements_type_facility", "/announcements?announcement_type=facility", {}),
    ("announcements_active_true", "/announcements?is_active=true", {}),
    ("announcements_active_false", "/announcements?is_active=false", {}),
    ("announcements_active_capital_true", "/announcements?is_active=True", {}),
    ("announcements_search", "/announcements?search=FABRIC", {}),
    (
        "announcements_combo",
        "/announcements?announcement_type=carousel&is_active=true&search=Carousel",
        {},
    ),
    (
        "announcements_type_search",
        "/announcements?announcement_type=news&search=FABRIC",
        {},
    ),
    (
        "announcements_active_search",
        "/announcements?is_active=false&search=Maintenance",
        {},
    ),
    ("announcements_uuid_hit", "/announcements/" + DETAILS_UUID, {}),
    ("announcements_uuid_miss", "/announcements/" + MISSING_UUID, {}),
    ("invalid_bool", "/announcements?is_active=xx", {}),
    # Pydantic's stock bool parser accepts 1/0/yes/no/on/off; Connexion does not.
    ("invalid_bool_numeric", "/announcements?is_active=1", {}),
    ("invalid_enum", "/announcements?announcement_type=bogus", {}),
    ("short_search", "/announcements?search=ab", {}),
    # PostgreSQL text cannot contain NUL. The canonical contract rejects it
    # before either psycopg2 or asyncpg sees the value.
    ("nul_search", "/announcements?search=ab%00cd", {}),
    ("negative_offset", "/announcements?offset=-1", {}),
    ("limit_high", "/announcements?limit=500", {}),
    ("limit_low", "/announcements?limit=0", {}),
    ("offset_not_int", "/announcements?offset=abc", {}),
    ("limit_not_int", "/announcements?limit=abc", {}),
    # Pydantic's stock int parser accepts integral float strings; int() does not.
    ("limit_float", "/announcements?limit=2.0", {}),
    ("limit_blank", "/announcements?limit=", {}),
    ("unknown_param", "/announcements?foo=bar", {}),
    ("trailing_slash", "/announcements/", {}),
    (
        "version_with_allowed_origin",
        "/version",
        {"Origin": "https://portal.example.org"},
    ),
    (
        "version_with_disallowed_origin",
        "/version",
        {"Origin": "https://evil.example.org"},
    ),
]

# The extra allowed origin the origin-echo cases rely on; the live suite sets
# CORS_ALLOWED_ORIGINS to include it before driving either app.
EXTRA_ALLOWED_ORIGIN = "https://portal.example.org"


def reset_schema(db, flask_app):
    """Drop and recreate every table -- the pilot world's setup AND teardown.

    A module that seeds this world owns the whole throwaway database while it
    runs, and must hand it back empty. The world is densely cross-linked
    (profiles_people alone holds a row per seeded person), so rows left behind
    break every later module that clears its own tables with row deletes:
    test_admin_jobs_live's ``DELETE FROM people`` fails on
    ``profiles_people_people_id_fkey`` whenever it runs after a pilot module
    against the same DSN (#253) -- including a later pytest run on the same
    database. Pinned by test_pilot_world_teardown.
    """
    with flask_app.app_context():
        db.Model.metadata.drop_all(bind=db.engine)
        db.Model.metadata.create_all(bind=db.engine)


def seed_announcements(db, flask_app):
    """Reset the schema and load FIXTURES (deterministic, idempotent)."""
    from swagger_server.database.models.announcements import FabricAnnouncements

    reset_schema(db, flask_app)
    with flask_app.app_context():
        for (
            uuid,
            atype,
            title,
            content,
            active,
            start,
            end,
            display,
            button,
            link,
            sequence,
            background,
        ) in FIXTURES:
            row = FabricAnnouncements()
            row.uuid = uuid
            row.announcement_type = atype
            row.title = title
            row.content = content
            row.is_active = active
            row.start_date = start
            row.end_date = end
            row.display_date = display
            row.button = button
            row.link = link
            row.sequence = sequence
            row.background_image_url = background
            row.created = FIXED_STAMP
            row.modified = FIXED_STAMP
            row.created_by_uuid = CREATOR_UUID
            row.modified_by_uuid = CREATOR_UUID
            db.session.add(row)
        db.session.commit()


# ---------------------------------------------------------------------------
# Step-14b: deterministic projects world for the projects_uuid_get spike.
#
# People cover every tier of the handler's in-body authorization:
#   lead     - project lead AND member (-pm role) -> privileged branch
#   creator  - creators junction + -po role       -> privileged, as_owner profile
#   member   - -pm role                            -> privileged, plain profile
#   token    - -tk role ONLY: the privileged condition tests is_creator/
#              is_owner/is_member (NOT is_token_holder/is_lead), so a pure
#              token holder falls to the LIMITED branch - a legacy quirk the
#              pilot must preserve
#   viewer   - active user, no roles              -> limited branch (pref gates)
#   facility - facility-operators COU role        -> privileged w/o membership
#   inactive - active=False                        -> 403 before any project read
#
# Projects: P1 public with EVERY relationship populated; P2 private (denied
# to the anonymous tier since W8); P3 retired with NULL expires_on
# (str(None) -> "None" quirk on a privileged read).
#
# BUG-COMPATIBILITY POLICY (step-15 gate decision D7, 2026-07-30 - see
# docs/step15-gate-decision.md Part D). Every behaviour this fixture pins has
# a recorded verdict; do not relax an assertion without amending that record.
#
#   FROZEN - permanent contracts. Their pins stay as-is:
#     * pure token holder falls to the LIMITED branch
#     * NULL expires_on serializes as the string "None"
#     * personnel array ordering unspecified (oracle sorts on uuid)
#     * CORE_API_JSON_RESPONSE_INDENT delete_none fork
#     * the four client-compat items in test_fastapi_pilot.py
#
#   FIXED by W8 - latent defects, NOT inherited into FastAPI. Corrected on
#   BOTH stacks in one change, so the A/B oracle stayed green:
#     * the anonymous branch now checks is_public (P2 below is denied), and
#       sets is_locked/review_required from the row
#     * get_fabric_matrix joins through profiles_projects
#   The seed still forces project.id != profile.id and still plants the
#   wrong-id-space decoy, so a regression to either defect is caught rather
#   than hidden by the two id spaces coinciding.
# ---------------------------------------------------------------------------

LEAD_UUID = "d0000000-0000-4000-8000-000000000001"
CREATOR_UUID = "d0000000-0000-4000-8000-000000000002"
MEMBER_UUID = "d0000000-0000-4000-8000-000000000003"
TOKEN_UUID = "d0000000-0000-4000-8000-000000000004"
VIEWER_UUID = "d0000000-0000-4000-8000-000000000005"
FACILITY_UUID = "d0000000-0000-4000-8000-000000000006"
INACTIVE_UUID = "d0000000-0000-4000-8000-000000000007"

SUBS = {
    LEAD_UUID: "https://cilogon.example/users/pilot-lead",
    CREATOR_UUID: "https://cilogon.example/users/pilot-creator",
    MEMBER_UUID: "https://cilogon.example/users/pilot-member",
    TOKEN_UUID: "https://cilogon.example/users/pilot-token",
    VIEWER_UUID: "https://cilogon.example/users/pilot-viewer",
    FACILITY_UUID: "https://cilogon.example/users/pilot-facility",
    INACTIVE_UUID: "https://cilogon.example/users/pilot-inactive",
}
UNKNOWN_SUB = "https://cilogon.example/users/pilot-unknown"

PROJECT_P1_UUID = "e0000000-0000-4000-8000-0000000000a1"
PROJECT_P2_UUID = "e0000000-0000-4000-8000-0000000000a2"
PROJECT_P3_UUID = "e0000000-0000-4000-8000-0000000000a3"
PROJECT_MISSING_UUID = "e0000000-0000-4000-8000-00000000dead"
STORAGE_P1_UUID = "f0000000-0000-4000-8000-000000000001"
BULK_MEMBER_COUNT = 20

# (person_uuid, display_name, email, active, show_email_pref)
PEOPLE = [
    (LEAD_UUID, "Pilot Lead", "lead@example.org", True, True),
    (CREATOR_UUID, "Pilot Creator", "creator@example.org", True, False),
    (MEMBER_UUID, "Pilot Member", "member@example.org", True, True),
    (TOKEN_UUID, "Pilot Token Holder", "token@example.org", True, False),
    (VIEWER_UUID, "Pilot Viewer", "viewer@example.org", True, False),
    (FACILITY_UUID, "Pilot Facility Operator", "facility@example.org", True, True),
    (INACTIVE_UUID, "Pilot Inactive", "inactive@example.org", False, False),
]

# --- 17a-2: the core-api-metrics world -------------------------------------
# A facility VIEWER, distinct from FACILITY_UUID's operator: the metrics
# authorization guard passes on operator OR viewer OR a services token, and
# nothing in the pilot has ever exercised the viewer arm.
FACILITY_VIEWER_UUID = "d0000000-0000-4000-8000-000000000008"
SUBS[FACILITY_VIEWER_UUID] = "https://cilogon.example/users/pilot-fac-viewer"

METRICS_ORG = "Pilot University"

# Four fixed instants. EVENT_TIE carries TWO events deliberately -- see
# seed_metrics_world for why that is the load-bearing row.
EVENT_TIE = datetime(2026, 2, 1, 12, 0, 0, tzinfo=UTC)
EVENT_ADD = datetime(2026, 2, 2, 12, 0, 0, tzinfo=UTC)
EVENT_REMOVE = datetime(2026, 2, 3, 12, 0, 0, tzinfo=UTC)
EVENT_ORPHAN = datetime(2026, 2, 4, 12, 0, 0, tzinfo=UTC)

# The A/B tier matrix: (case_name, path, identity_sub_or_None). The live
# suite drives BOTH stacks with the same minted vouch cookie (since 16a the
# pilot resolves identity through the ported auth stack).
PROJECT_TIER_MATRIX = [
    ("proj_anon_p1", "/projects/" + PROJECT_P1_UUID, None),
    # W8: private P2 is denied to the anonymous tier on both stacks. Kept in
    # the matrix so the 403 itself is compared A/B; the status is additionally
    # asserted per-stack by test_anonymous_is_denied_a_private_project.
    ("proj_anon_p2_private", "/projects/" + PROJECT_P2_UUID, None),
    ("proj_anon_p3_retired", "/projects/" + PROJECT_P3_UUID, None),
    ("proj_anon_missing", "/projects/" + PROJECT_MISSING_UUID, None),
    ("proj_lead_p1", "/projects/" + PROJECT_P1_UUID, SUBS[LEAD_UUID]),
    ("proj_creator_p1", "/projects/" + PROJECT_P1_UUID, SUBS[CREATOR_UUID]),
    ("proj_member_p1", "/projects/" + PROJECT_P1_UUID, SUBS[MEMBER_UUID]),
    # pure token holder: limited branch despite is_token_holder=True
    ("proj_token_p1_limited", "/projects/" + PROJECT_P1_UUID, SUBS[TOKEN_UUID]),
    ("proj_viewer_p1_limited", "/projects/" + PROJECT_P1_UUID, SUBS[VIEWER_UUID]),
    ("proj_facility_p1", "/projects/" + PROJECT_P1_UUID, SUBS[FACILITY_UUID]),
    ("proj_facility_p3_retired", "/projects/" + PROJECT_P3_UUID, SUBS[FACILITY_UUID]),
    ("proj_viewer_p2_private_403", "/projects/" + PROJECT_P2_UUID, SUBS[VIEWER_UUID]),
    ("proj_inactive_403", "/projects/" + PROJECT_P1_UUID, SUBS[INACTIVE_UUID]),
    ("proj_unknown_sub_403", "/projects/" + PROJECT_P1_UUID, UNKNOWN_SUB),
    ("proj_member_missing_404", "/projects/" + PROJECT_MISSING_UUID, SUBS[MEMBER_UUID]),
]


# --- 17a-3: the metrics A/B identity matrix --------------------------------
# A2 requires FOUR identities, because on a strict operation a lost identity
# returns 401 -- and 401 is also the correct answer to an anonymous probe, so
# the anonymous observation is independent of the thing under test. The
# load-bearing one is authenticated-but-UNPRIVILEGED: without it "the
# credential never arrived" and "the credential arrived and authorization said
# no" are indistinguishable. Measured on alpha-6 2026-09-05, the two 401s carry
# different bodies (213 vs 219 bytes), so the distinction is observable.
#
# The fourth identity, a `services`-class bearer token, takes a different code
# path (_strict_bearer_identity -> resolve_static_token) and is NOT covered
# here; it must be measured, never inferred from the operator case.

# An absolute window: with no dates the handler defaults s_date = e_date =
# now(), which returns an empty set and drifts. The seeded events sit at
# 2026-02-01..04.
_EVENTS_QS = (
    "?event_type=all"
    "&start_date=2026-01-01%2000%3A00%3A00"
    "&end_date=2026-03-01%2000%3A00%3A00"
)

METRICS_PATHS = [
    ("overview", "/core-api-metrics/overview"),
    ("events", "/core-api-metrics/events" + _EVENTS_QS),
    ("ev_people", "/core-api-metrics/events/people-membership/" + LEAD_UUID),
    ("ev_projects", "/core-api-metrics/events/projects-membership/" + PROJECT_P1_UUID),
    ("people", "/core-api-metrics/people"),
    ("people_details", "/core-api-metrics/people-details/" + LEAD_UUID),
    ("projects", "/core-api-metrics/projects"),
    ("projects_details", "/core-api-metrics/projects-details/" + PROJECT_P1_UUID),
    # a uuid that exists in neither table: details 404s, membership 200s empty
    ("people_details_missing", "/core-api-metrics/people-details/" + MISSING_UUID),
    ("ev_people_missing", "/core-api-metrics/events/people-membership/" + MISSING_UUID),
]

_METRICS_IDENTITIES = [
    ("anon", None),
    ("unpriv", SUBS[MEMBER_UUID]),
    ("facop", SUBS[FACILITY_UUID]),
    ("facview", SUBS[FACILITY_VIEWER_UUID]),
]

METRICS_TIER_MATRIX = [
    ("metrics_{0}_{1}".format(case, who), path, sub)
    for case, path in METRICS_PATHS
    for who, sub in _METRICS_IDENTITIES
]


# --- 17a-4: the token-class identities (D and F) ---------------------------
# The guard has two independent arms -- `identity.source == token-services`
# OR a facility role -- and no cookie identity can reach the first one. These
# are minted as MANAGED service_tokens rows on purpose: not the env static
# tokens, which step 18 deprecates and which would make the suite depend on
# secrets in .env; not a Credential-Manager JWT, which expires and needs a
# reachable CM. A fixture row is to a token what mint_vouch_cookie is to a
# session.
#
# Measured on alpha-6 2026-09-05 (docs/step17-17a-parity-cases.md §5):
# `services` is admitted on all eight operations with bodies byte-identical
# to a facility operator's, and `readonly` is DENIED on the seven gated ones
# -- by the very error string that names it ("must be fabric read-only
# service user or fabric facility operator"). That string is the single most
# inviting wrong fix in this domain, which is why F is in the matrix.
SERVICES_TOKEN = "fabt_00000000000000d1_pilotservicessecret"
READONLY_TOKEN = "fabt_00000000000000f6_pilotreadonlysecret"

# A `services` token that WOULD pass the guard if it authenticated. It does
# not: it is revoked, and revocation is an authentication-layer denial, so it
# must land on the anonymous 401 rather than the guard's "Permission Denied".
REVOKED_TOKEN = "fabt_00000000000000e0_pilotrevokedsecret"

# (token_class, plaintext token, row uuid)
SERVICE_TOKENS = [
    ("services", SERVICES_TOKEN, "e0000000-0000-4000-8000-0000000000d1"),
    ("readonly", READONLY_TOKEN, "e0000000-0000-4000-8000-0000000000f6"),
]

# Seeded like the others but with revoked_at set; kept out of the matrix,
# which is about identities that authenticate.
REVOKED_SERVICE_TOKEN = (
    "services",
    REVOKED_TOKEN,
    "e0000000-0000-4000-8000-0000000000e0",
)

METRICS_TOKEN_MATRIX = [
    ("metrics_{0}_{1}".format(case, who), path, token)
    for case, path in METRICS_PATHS
    for who, token, _uuid in SERVICE_TOKENS
]


def seed_projects_world(db, flask_app):
    """Add the deterministic projects world. Assumes seed_announcements ran
    first (it drops/creates the schema); this only inserts rows."""
    import os

    from swagger_server.database.models.people import (
        FabricPeople,
        FabricRoles,
        UserSubjectIdentifiers,
    )
    from swagger_server.database.models.preferences import (
        EnumPreferenceTypes,
        FabricPreferences,
    )
    from swagger_server.database.models.profiles import (
        FabricProfilesProjects,
        ProfilesKeywords,
        ProfilesReferences,
    )
    from swagger_server.database.models.projects import (
        FabricProjects,
        ProjectsCommunities,
        ProjectsFunding,
        ProjectsTags,
        ProjectsTopics,
    )
    from swagger_server.database.models.quotas import FabricQuotas
    from swagger_server.database.models.storage import FabricStorage, StorageSites

    with flask_app.app_context():
        people = {}
        for idx, (uuid, name, email, active, show_email) in enumerate(PEOPLE, start=1):
            person = FabricPeople()
            person.uuid = uuid
            person.display_name = name
            person.preferred_email = email
            person.active = active
            person.oidc_claim_sub = SUBS[uuid]
            person.registered_on = FIXED_STAMP
            person.updated = FIXED_STAMP
            person.created = FIXED_STAMP
            person.modified = FIXED_STAMP
            db.session.add(person)
            db.session.flush()
            people[uuid] = person
            db.session.add(UserSubjectIdentifiers(people_id=person.id, sub=SUBS[uuid]))
            pref = FabricPreferences()
            pref.key = "show_email"
            pref.value = show_email
            pref.type = EnumPreferenceTypes.people
            pref.people_id = person.id
            pref.created = FIXED_STAMP
            pref.modified = FIXED_STAMP
            db.session.add(pref)

        def _role(person, name, cou_id):
            role = FabricRoles()
            role.affiliation = "member"
            role.co_cou_id = cou_id
            role.co_person_id = 9000 + cou_id
            role.co_person_role_id = 9500 + cou_id
            role.name = name
            role.description = name
            role.people_id = person.id
            role.status = "Active"
            db.session.add(role)

        def _project(
            uuid,
            name,
            description,
            is_public,
            active,
            project_type,
            expires_on,
            retired_date,
            lead,
        ):
            project = FabricProjects()
            project.uuid = uuid
            project.name = name
            project.description = description
            project.facility = os.getenv("CORE_API_DEFAULT_FACILITY")
            project.is_public = is_public
            project.active = active
            project.is_locked = False
            project.review_required = False
            project.project_type = project_type
            project.expires_on = expires_on
            project.retired_date = retired_date
            project.project_lead = lead
            project.created = FIXED_STAMP
            project.modified = FIXED_STAMP
            project.created_by_uuid = CREATOR_UUID
            project.modified_by_uuid = CREATOR_UUID
            db.session.add(project)
            db.session.flush()
            return project

        p1 = _project(
            PROJECT_P1_UUID,
            "Pilot Project One",
            "Fully-populated public project for the step-14b spike",
            True,
            True,
            "research",
            datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC),
            None,
            people[LEAD_UUID],
        )
        p2 = _project(
            PROJECT_P2_UUID,
            "Pilot Project Two (private)",
            "Private project - denied to the anonymous tier",
            False,
            True,
            "research",
            datetime(2027, 6, 1, 0, 0, 0, tzinfo=UTC),
            None,
            people[LEAD_UUID],
        )
        p3 = _project(
            PROJECT_P3_UUID,
            "Pilot Project Three (retired)",
            "Retired project with NULL expires_on",
            True,
            False,
            "educational",
            None,
            datetime(2026, 6, 30, 12, 0, 0, tzinfo=UTC),
            people[LEAD_UUID],
        )

        # membership roles are '<project-uuid>-pm/-po/-tk' COU names
        _role(people[LEAD_UUID], PROJECT_P1_UUID + "-pm", 101)
        _role(people[MEMBER_UUID], PROJECT_P1_UUID + "-pm", 102)
        _role(people[CREATOR_UUID], PROJECT_P1_UUID + "-po", 103)
        _role(people[TOKEN_UUID], PROJECT_P1_UUID + "-tk", 104)
        _role(people[FACILITY_UUID], os.getenv("COU_NAME_FACILITY_OPERATORS"), 105)

        p1.project_creators.append(people[CREATOR_UUID])
        p1.project_owners.append(people[CREATOR_UUID])
        p1.project_members.append(people[LEAD_UUID])
        p1.project_members.append(people[MEMBER_UUID])
        p1.token_holders.append(people[TOKEN_UUID])

        # Bulk members expose the asymptotic difference the 14b measurement
        # exists to show: the legacy per-listed-person preference lookup is
        # O(members) queries, the pilot's nested selectinload stays O(1).
        # Anonymous-tier bytes (the committed golden) are unaffected.
        for i in range(1, BULK_MEMBER_COUNT + 1):
            bulk = FabricPeople()
            bulk.uuid = "d1000000-0000-4000-8000-%012d" % i
            bulk.display_name = "Bulk Member %02d" % i
            bulk.preferred_email = "bulk%02d@example.org" % i
            bulk.active = True
            bulk.registered_on = FIXED_STAMP
            bulk.updated = FIXED_STAMP
            bulk.created = FIXED_STAMP
            bulk.modified = FIXED_STAMP
            db.session.add(bulk)
            db.session.flush()
            pref = FabricPreferences()
            pref.key = "show_email"
            pref.value = i % 2 == 0
            pref.type = EnumPreferenceTypes.people
            pref.people_id = bulk.id
            pref.created = FIXED_STAMP
            pref.modified = FIXED_STAMP
            db.session.add(pref)
            p1.project_members.append(bulk)

        for community in ("Research", "Education"):
            db.session.add(ProjectsCommunities(projects_id=p1.id, community=community))
        for topic in ("networking", "testbeds"):
            db.session.add(ProjectsTopics(projects_id=p1.id, topic=topic))
        for tag in ("tag-a", "tag-b"):
            db.session.add(ProjectsTags(projects_id=p1.id, tag=tag))
        db.session.add(
            ProjectsFunding(
                projects_id=p1.id,
                agency="NSF",
                agency_other=None,
                award_amount="100000",
                award_number="ABC-123",
                directorate="CISE",
            )
        )
        db.session.add(
            ProjectsFunding(
                projects_id=p1.id,
                agency="Other",
                agency_other="Example Agency",
                award_amount=None,
                award_number=None,
                directorate=None,
            )
        )

        # project-scope preference gates for the limited branch:
        # members shown, owners hidden, profile shown
        for key, value in (
            ("show_profile", True),
            ("show_project_members", True),
            ("show_project_owners", False),
        ):
            pref = FabricPreferences()
            pref.key = key
            pref.value = value
            pref.type = EnumPreferenceTypes.projects
            pref.projects_id = p1.id
            pref.created = FIXED_STAMP
            pref.modified = FIXED_STAMP
            db.session.add(pref)

        def _profile(project, **fields):
            profile = FabricProfilesProjects()
            profile.projects_id = project.id
            profile.uuid = project.uuid.replace("e0000000", "ee000000")
            profile.created = FIXED_STAMP
            profile.modified = FIXED_STAMP
            for key, value in fields.items():
                setattr(profile, key, value)
            db.session.add(profile)
            db.session.flush()
            return profile

        # Insert P2's profile first so P1's project id and profile id differ.
        # This keeps the pre-W8 wrong-id lookup observable as a regression:
        # profile2.id equals p1.id, while profile1 is P1's actual profile.
        profile2 = _profile(p2)
        profile1 = _profile(
            p1,
            award_information="NSF ABC-123",
            goals="Prove the async ORM path",
            project_status="active",
            purpose="research",
        )
        _profile(p3)

        for keyword in ("async", "fastapi"):
            db.session.add(
                ProfilesKeywords(profiles_projects_id=profile1.id, keyword=keyword)
            )
        # Wrong-id decoy: a regression to filtering profiles_references by the
        # project id returns this P2-profile reference because profile2.id == p1.id.
        db.session.add(
            ProfilesReferences(
                profiles_projects_id=profile2.id,
                description="fabric-matrix",
                url="https://example.org/matrix",
            )
        )
        # W8: this profile-scoped reference is now the EXPECTED fabric_matrix
        # on both stacks. The wrong-id-space row seeded just above is the decoy
        # - a regression to the old project-id lookup returns it and fails.
        db.session.add(
            ProfilesReferences(
                profiles_projects_id=profile1.id,
                description="fabric-matrix",
                url="https://example.org/correct-profile-matrix",
            )
        )
        db.session.add(
            ProfilesReferences(
                profiles_projects_id=profile1.id,
                description="paper",
                url="https://example.org/paper",
            )
        )
        # profile-scope preference gates (limited/member view of the profile)
        for key, value in (
            ("show_award_information", True),
            ("show_goals", False),
            ("show_keywords", True),
            ("show_notebooks", False),
            ("show_project_status", True),
            ("show_purpose", False),
            ("show_references", True),
        ):
            pref = FabricPreferences()
            pref.key = key
            pref.value = value
            pref.type = EnumPreferenceTypes.profiles_projects
            pref.profiles_projects_id = profile1.id
            pref.created = FIXED_STAMP
            pref.modified = FIXED_STAMP
            db.session.add(pref)

        storage = FabricStorage()
        storage.uuid = STORAGE_P1_UUID
        storage.active = True
        storage.expires_on = datetime(2027, 3, 1, 0, 0, 0, tzinfo=UTC)
        storage.project_id = p1.id
        storage.requested_by_id = people[LEAD_UUID].id
        storage.volume_name = "vol-p1"
        storage.volume_size_gb = 100
        storage.created = FIXED_STAMP
        storage.modified = FIXED_STAMP
        storage.created_by_uuid = LEAD_UUID
        storage.modified_by_uuid = LEAD_UUID
        db.session.add(storage)
        db.session.flush()
        for site in ("RENC", "UKY"):
            db.session.add(StorageSites(storage_id=storage.id, site=site))
        p1.project_storage.append(storage)

        for quota_uuid, _project_uuid, resource_type, limit_val, used_val in P1_QUOTAS:
            quota = FabricQuotas()
            quota.uuid = quota_uuid
            quota.project_uuid = p1.uuid
            quota.resource_type = resource_type
            quota.resource_unit = "hours"
            quota.quota_limit = limit_val
            quota.quota_used = used_val
            quota.created_at = FIXED_STAMP
            quota.updated_at = FIXED_STAMP
            db.session.add(quota)

        db.session.commit()


def seed_metrics_world(db, flask_app):
    """Add the core-api-metrics world (17a-2).

    Runs AFTER seed_projects_world and only INSERTS rows it owns, so the
    step-14 project and announcement goldens are unaffected by construction --
    a claim the DATASET re-capture is expected to confirm byte-for-byte.

    Three things here are not obvious and are deliberate.

    **Every person gets a profile, including the bulk members.**
    `core_api_metrics_people_get` serializes every FabricPeople and reads
    `p.profile.other_identities` with no None guard
    (core_api_metrics_controller.py:265), so a single profile-less person
    raises AttributeError inside the handler's try and returns 500 for the
    whole endpoint. Before this fixture the pilot world had ZERO
    FabricProfilesPeople rows, so both stacks returned identical 500s and an
    A/B comparison passed having serialized nobody. Measured on the tiers
    2026-09-05: 3312/3312 people on uis and 16/16 on alpha-6 carry a profile,
    so profile-less is not a real state and seeding one would pin a 500 rather
    than the shape under test. The fragility is real but latent; it is filed,
    not fixtured.

    **The duplicate cases are seeded even though no tier has one.** Measured
    2026-09-05: zero people on uis or alpha-6 hold two roles with the same
    name, and zero profiles hold two other_identities rows of the same type.
    Both are nonetheless schema-legal -- FabricRoles is unique on
    (co_cou_id, people_id), not on name -- and under both the code is
    order-dependent: roles are stable-sorted by name.casefold() so a tie falls
    through to loader order, and other_identities is reduced last-wins to the
    google_scholar/scopus scalars so loader order picks the VALUE. A fixture
    that only reproduces states production happens to be in cannot pin
    behaviour production could reach tomorrow, which is the same blindness
    that let the #211 ordering defect survive every live gate.

    **EVENT_TIE carries two events at one instant.** That is the only
    discriminating case for the CoreApiEvents .id tiebreak, and it mirrors
    real data: 22 of alpha-6's 108 event rows share a timestamp, all of them
    v1.9.0 backfill artifacts that stamp a person's several roles with one
    reused project.created. The unique index is on
    (event_date, event, people_uuid, project_uuid), so a tie must differ in
    `event` -- which is exactly what the backfill produces.
    """
    import os

    from swagger_server.database.models.core_api_metrics import (
        CoreApiEvents,
        CoreApiMetrics,
        EnumCoreApiMetricsTypes,
        EnumEvents,
        EnumEventTypes,
    )
    from swagger_server.database.models.people import (
        FabricPeople,
        FabricRoles,
        Organizations,
        UserSubjectIdentifiers,
    )
    from swagger_server.database.models.profiles import (
        FabricProfilesPeople,
        ProfilesOtherIdentities,
    )

    with flask_app.app_context():
        # people-details reads `organization`, not `affiliation`
        # (core_api_metrics_controller.py:356-357).
        org = Organizations()
        org.affiliation = "Faculty"
        org.organization = METRICS_ORG
        org.org_identity_id = 4242
        db.session.add(org)
        db.session.flush()

        viewer = FabricPeople()
        viewer.uuid = FACILITY_VIEWER_UUID
        viewer.display_name = "Pilot Facility Viewer"
        viewer.preferred_email = "fac-viewer@example.org"
        viewer.active = True
        viewer.oidc_claim_sub = SUBS[FACILITY_VIEWER_UUID]
        viewer.registered_on = FIXED_STAMP
        viewer.updated = FIXED_STAMP
        viewer.created = FIXED_STAMP
        viewer.modified = FIXED_STAMP
        db.session.add(viewer)
        db.session.flush()
        db.session.add(
            UserSubjectIdentifiers(
                people_id=viewer.id, sub=SUBS[FACILITY_VIEWER_UUID]
            )
        )
        vrole = FabricRoles()
        vrole.affiliation = "member"
        vrole.co_cou_id = 106
        vrole.co_person_id = 9106
        vrole.co_person_role_id = 9606
        vrole.name = os.getenv("COU_NAME_FACILITY_VIEWERS")
        vrole.description = vrole.name
        vrole.people_id = viewer.id
        vrole.status = "Active"
        db.session.add(vrole)

        # Every person, named and bulk, gets a profile -- see the docstring.
        profiles = {}
        for person in FabricPeople.query.order_by(FabricPeople.id).all():
            prof = FabricProfilesPeople()
            # Deterministic, derived from the person's id: the goldens store
            # raw bytes with no masking, so a uuid4() here would make every
            # capture differ from the last.
            prof.uuid = "c1000000-0000-4000-8000-%012d" % person.id
            prof.people_id = person.id
            prof.created = FIXED_STAMP
            prof.modified = FIXED_STAMP
            db.session.add(prof)
            db.session.flush()
            profiles[person.uuid] = prof
            if person.uuid in (LEAD_UUID, MEMBER_UUID):
                person.org_affiliation = org.id

        def _identity(prof, kind, value):
            row = ProfilesOtherIdentities()
            row.type = kind
            row.identity = value
            row.profiles_id = prof.id
            row.created = FIXED_STAMP
            row.modified = FIXED_STAMP
            db.session.add(row)

        # LEAD holds TWO google_scholar rows with different values: the
        # last-wins reduction makes loader order pick which one reaches the
        # wire, so an unordered load changes a VALUE, not a position.
        _identity(profiles[LEAD_UUID], "google_scholar", "gs-lead-first")
        _identity(profiles[LEAD_UUID], "google_scholar", "gs-lead-second")
        _identity(profiles[LEAD_UUID], "scopus", "scopus-lead")
        _identity(profiles[MEMBER_UUID], "google_scholar", "gs-member")

        # FACILITY holds two roles sharing a name and differing in description
        # -- legal because the unique constraint is (co_cou_id, people_id).
        # sorted(key=name.casefold()) is stable, so their relative order is
        # whatever the loader returned.
        facility = FabricPeople.query.filter_by(uuid=FACILITY_UUID).one()
        for cou_id, description in ((201, "duplicate-name role A"),
                                    (202, "duplicate-name role B")):
            dup = FabricRoles()
            dup.affiliation = "member"
            dup.co_cou_id = cou_id
            dup.co_person_id = 9000 + cou_id
            dup.co_person_role_id = 9500 + cou_id
            dup.name = "pilot-duplicate-role"
            dup.description = description
            dup.people_id = facility.id
            dup.status = "Active"
            db.session.add(dup)

        def _event(event, stamp, people_uuid, project_uuid, triggered_by):
            row = CoreApiEvents()
            row.event = event
            row.event_date = stamp
            row.event_triggered_by = triggered_by
            row.event_type = EnumEventTypes.projects.name
            row.people_uuid = people_uuid
            row.project_is_public = True
            row.project_uuid = project_uuid
            row.created = FIXED_STAMP
            row.modified = FIXED_STAMP
            db.session.add(row)

        # THE TIE: two events, one instant, one person, one project. Differ in
        # `event`, so the unique index permits them and the fold does not pair
        # them with each other.
        _event(EnumEvents.project_add_member.name, EVENT_TIE,
               LEAD_UUID, PROJECT_P1_UUID, CREATOR_UUID)
        _event(EnumEvents.project_add_owner.name, EVENT_TIE,
               LEAD_UUID, PROJECT_P1_UUID, CREATOR_UUID)
        # A pair that folds: the remove attaches to the add.
        _event(EnumEvents.project_add_member.name, EVENT_ADD,
               MEMBER_UUID, PROJECT_P1_UUID, CREATOR_UUID)
        _event(EnumEvents.project_remove_member.name, EVENT_REMOVE,
               MEMBER_UUID, PROJECT_P1_UUID, CREATOR_UUID)
        # An UNMATCHED remove: exercises the "match error" branch, which logs
        # and appends nothing, so it must not appear in the results array.
        _event(EnumEvents.project_remove_owner.name, EVENT_ORPHAN,
               TOKEN_UUID, PROJECT_P2_UUID, CREATOR_UUID)

        overview = CoreApiMetrics()
        overview.metrics_type = EnumCoreApiMetricsTypes.overview.name
        overview.last_updated = FIXED_STAMP
        overview.json_data = {
            "last_updated": str(FIXED_STAMP),
            "projects": {"active": 2, "total": 3},
            "users": {"active": 27, "total": 28},
        }
        db.session.add(overview)

        db.session.commit()


def mint_vouch_cookie(sub: str) -> str:
    """Forge the vouch-proxy session cookie the Connexion stack decodes:
    base64url(gzip(HS256-JWT carrying CustomClaims)). Uses the same
    VOUCH_JWT_SECRET env the app reads - tests set a throwaway value."""
    import base64
    import gzip
    import os

    import jwt

    token = jwt.encode(
        {"CustomClaims": {"sub": sub, "email": None, "name": None}},
        os.getenv("VOUCH_JWT_SECRET"),
        algorithm="HS256",
    )
    return base64.urlsafe_b64encode(gzip.compress(token.encode("utf-8"))).decode(
        "ascii"
    )


def seed_service_tokens(db, flask_app):
    """Mint the managed service tokens the metrics token-class arm needs.

    Both stacks verify a fabt_ credential by looking up token_id and
    constant-time comparing sha256(full token) against token_hash, so one
    seeded row serves both. allowed_operations stays SQL NULL: a scoped token
    is a different test (test_storage_operator_token.py), and only NULL means
    class-default privileges.
    """
    import hashlib
    from datetime import datetime

    from swagger_server.database.models.service_tokens import (
        EnumServiceTokenClass,
        ServiceToken,
    )

    revoked_token_id = REVOKED_SERVICE_TOKEN[1].split("_")[1]
    with flask_app.app_context():
        for token_class, token, row_uuid in SERVICE_TOKENS + [REVOKED_SERVICE_TOKEN]:
            token_id = token.split("_")[1]
            # Fetch-or-create, then set every field unconditionally: a row left
            # over from an earlier fixture generation must not keep a stale
            # revoked_at, or the revocation test passes by accident.
            row = ServiceToken.query.filter_by(token_id=token_id).one_or_none()
            if row is None:
                row = ServiceToken()
                db.session.add(row)
            row.allowed_operations = None
            row.name = "pilot fixture {0} token".format(token_class)
            row.token_class = EnumServiceTokenClass[token_class]
            row.token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
            row.token_id = token_id
            row.uuid = row_uuid
            row.revoked_at = (
                datetime(2026, 1, 1, tzinfo=UTC)
                if token_id == revoked_token_id
                else None
            )
        db.session.commit()


# --- 17c-2: the journey-tracker (domain 2) world ----------------------------
# Every earlier person carries updated = FIXED_STAMP, so the only window that
# has ever been exercised is "everyone ties". These people sit ON and one
# second OUTSIDE each edge of an exactly-90-day window ending at FIXED_STAMP
# (the longest window the endpoint admits; both bounds are inclusive,
# docs/step17-17c-parity-cases.md §3), plus a two-person tie away from the
# FIXED_STAMP mass so the (updated desc, id desc) tiebreak has a small group
# to order, and a person with no roles.
JT_WINDOW_END = FIXED_STAMP
JT_WINDOW_START = FIXED_STAMP - timedelta(days=90)
JT_TIE_STAMP = datetime(2025, 11, 15, 12, 0, 0, tzinfo=UTC)
JT_NO_ROLES_STAMP = datetime(2025, 12, 1, 12, 0, 0, tzinfo=UTC)

JT_EDGE_START_UUID = "d2000000-0000-4000-8000-000000000001"
JT_BEFORE_START_UUID = "d2000000-0000-4000-8000-000000000002"
JT_AFTER_END_UUID = "d2000000-0000-4000-8000-000000000003"
JT_TIE_A_UUID = "d2000000-0000-4000-8000-000000000004"
JT_TIE_B_UUID = "d2000000-0000-4000-8000-000000000005"
JT_NO_ROLES_UUID = "d2000000-0000-4000-8000-000000000006"

# d2 prefix: d1000000-... is the bulk-member namespace, which
# test_measurements counts with a LIKE -- sharing it breaks that count.
# (uuid, display_name, updated, has_role, org_affiliated), inserted in this
# order, so TIE_A gets the lower id and the tiebreak must put TIE_B first.
JT_PEOPLE = [
    (JT_EDGE_START_UUID, "Journey Edge Start", JT_WINDOW_START, True, False),
    (JT_BEFORE_START_UUID, "Journey Before Start",
     JT_WINDOW_START - timedelta(seconds=1), True, False),
    (JT_AFTER_END_UUID, "Journey After End",
     JT_WINDOW_END + timedelta(seconds=1), True, False),
    (JT_TIE_A_UUID, "Journey Tie A", JT_TIE_STAMP, True, True),
    (JT_TIE_B_UUID, "Journey Tie B", JT_TIE_STAMP, True, False),
    (JT_NO_ROLES_UUID, "Journey No Roles", JT_NO_ROLES_STAMP, False, True),
]

# Managed readonly tokens with a NON-null scope. seed_service_tokens keeps its
# rows at allowed_operations = NULL (class default) on purpose; scope is this
# domain's question, so it lives here. OUT is scoped to a real operation that
# is not journey-tracker: the decorator rejects it before the handler, so it
# must land on the ANONYMOUS 401, not the guard's denial (parity-cases §1).
JT_READONLY_SCOPED_IN_TOKEN = "fabt_00000000000000a1_pilotscopedinsecret"
JT_READONLY_SCOPED_OUT_TOKEN = "fabt_00000000000000a2_pilotscopedoutsecret"
# row uuids ...c1/...c2: ...a1/...a2 are PROJECT_P1/P2_UUID -- no table clash,
# but a log or an A/B case reading a token as a project is not worth risking.
JT_SCOPED_TOKENS = [
    (JT_READONLY_SCOPED_IN_TOKEN, "e0000000-0000-4000-8000-0000000000c1",
     ["journey_tracker_people_get"]),
    (JT_READONLY_SCOPED_OUT_TOKEN, "e0000000-0000-4000-8000-0000000000c2",
     ["core_api_metrics_overview_get"]),
]


def seed_identity_world(db, flask_app):
    """Add the journey-tracker world (17c-2).

    Runs AFTER seed_metrics_world and only INSERTS rows it owns, so the
    existing goldens change in their `dataset` stamp and nothing else -- a
    claim the DATASET re-capture confirms byte-for-byte.

    Every person added here gets a profile. seed_metrics_world only profiles
    the people present when it runs, and core_api_metrics_people_get returns
    500 for the whole endpoint on a single profile-less person, so a person
    without one would silently turn the metrics A/B arms into matching 500s.
    """
    import hashlib

    from swagger_server.database.models.people import (
        FabricPeople,
        FabricRoles,
        Organizations,
    )
    from swagger_server.database.models.profiles import FabricProfilesPeople
    from swagger_server.database.models.service_tokens import (
        EnumServiceTokenClass,
        ServiceToken,
    )

    with flask_app.app_context():
        org = Organizations.query.filter_by(organization=METRICS_ORG).one()
        for idx, (uuid, name, updated, has_role, affiliated) in enumerate(
            JT_PEOPLE, start=1
        ):
            person = FabricPeople()
            person.uuid = uuid
            person.display_name = name
            person.preferred_email = "journey%02d@example.org" % idx
            person.active = True
            person.oidc_claim_sub = "https://cilogon.example/users/journey-%02d" % idx
            person.registered_on = FIXED_STAMP - timedelta(days=365)
            person.updated = updated
            person.created = FIXED_STAMP
            person.modified = FIXED_STAMP
            if affiliated:
                person.org_affiliation = org.id
            db.session.add(person)
            db.session.flush()

            prof = FabricProfilesPeople()
            prof.uuid = "c1000000-0000-4000-8000-%012d" % person.id
            prof.people_id = person.id
            prof.created = FIXED_STAMP
            prof.modified = FIXED_STAMP
            db.session.add(prof)

            if has_role:
                role = FabricRoles()
                role.affiliation = "member"
                role.co_cou_id = 300 + idx
                role.co_person_id = 9300 + idx
                role.co_person_role_id = 9600 + idx
                role.name = "fabric-active-users"
                role.description = "fabric-active-users"
                role.people_id = person.id
                role.status = "Active"
                db.session.add(role)

        for token, row_uuid, allowed in JT_SCOPED_TOKENS:
            row = ServiceToken()
            row.allowed_operations = allowed
            row.name = "pilot fixture scoped readonly token"
            row.token_class = EnumServiceTokenClass["readonly"]
            row.token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
            row.token_id = token.split("_")[1]
            row.uuid = row_uuid
            db.session.add(row)

        db.session.commit()


# --- 17d-2: the people-reads (domain 3) world --------------------------------
# Folded from scripts/step17/probe_people_legacy.py (17d-0, parity-cases §10):
# the shapes the fixture lacked and the seven people reads dereference.
# d3 prefix: d1 is the bulk-member namespace, d2 journey-tracker, d4 the
# 17d-1 ordering tests'. Every stamp is FIXED_STAMP.
D3_RICH_UUID = "d3000000-0000-4000-8000-000000000001"
D3_HIDDEN_UUID = "d3000000-0000-4000-8000-000000000002"
D3_PARTIAL_UUID = "d3000000-0000-4000-8000-000000000003"
D3_NOPREF_UUID = "d3000000-0000-4000-8000-000000000004"
D3_NOPROFILE_UUID = "d3000000-0000-4000-8000-000000000005"
D3_TIE_A_UUID = "d3000000-0000-4000-8000-000000000006"
D3_TIE_B_UUID = "d3000000-0000-4000-8000-000000000007"
D3_PCT_UUID = "d3000000-0000-4000-8000-000000000008"
D3_PCT_DECOY_UUID = "d3000000-0000-4000-8000-000000000009"
D3_INACTIVE_TARGET_UUID = "d3000000-0000-4000-8000-00000000000a"
D3_NOPROFILE_HIDDEN_UUID = "d3000000-0000-4000-8000-00000000000b"
D3_UNKNOWN_UUID = "d3000000-0000-4000-8000-00000000dead"

# Every d3 person is cookie-capable (one UserSubjectIdentifiers row each; the
# JT_PEOPLE have none), so the identity matrix can log in as any of them.
D3_SUBS = {
    D3_RICH_UUID: "https://cilogon.example/users/probe-rich",
    D3_HIDDEN_UUID: "https://cilogon.example/users/probe-hidden",
    D3_PARTIAL_UUID: "https://cilogon.example/users/probe-partial",
    D3_NOPREF_UUID: "https://cilogon.example/users/probe-nopref",
    D3_NOPROFILE_UUID: "https://cilogon.example/users/probe-noprofile",
    D3_TIE_A_UUID: "https://cilogon.example/users/probe-tie-a",
    D3_TIE_B_UUID: "https://cilogon.example/users/probe-tie-b",
    D3_PCT_UUID: "https://cilogon.example/users/probe-pct",
    D3_PCT_DECOY_UUID: "https://cilogon.example/users/probe-pct-decoy",
    D3_INACTIVE_TARGET_UUID: "https://cilogon.example/users/probe-inactive-target",
    D3_NOPROFILE_HIDDEN_UUID: "https://cilogon.example/users/probe-noprofile-hidden",
}
# RICH's second and third subject identifiers: people_services_auth_get
# resolves ANY of a person's subs, and a cookie minted for one of them must
# land on the same person.
D3_RICH_SUB_2 = "https://cilogon.example/users/probe-rich-second"
D3_RICH_SUB_3 = "https://cilogon.example/users/probe-rich-third"
D3_UNKNOWN_SUB = "https://cilogon.example/users/probe-nobody"

D3_PEOPLE_PREFS = [
    "show_email",
    "show_eppn",
    "show_profile",
    "show_publications",
    "show_roles",
    "show_sshkeys",
]
D3_PROFILE_PREFS = [
    "show_bio",
    "show_cv",
    "show_job",
    "show_other_identities",
    "show_personal_pages",
    "show_pronouns",
    "show_website",
]

# (uuid, display_name, given, family, email, active, has_profile,
#  people_prefs dict or None, profile_prefs dict or None), inserted in this
# order so TIE_A gets the lower id and the 17d-1 tiebreak lists it first.
D3_PEOPLE = [
    # every projection on, every collection multi-row: 3 email rows (the
    # dedupe/id-order pin), 3 subs, 3 org affiliations, a public AND a
    # private project role (the as_other drop), 4 ssh keys, 2 pages, 2 ids
    (D3_RICH_UUID, "Probe Rich Person", "Rich", "Person", "rich@example.org",
     True, True, {k: True for k in D3_PEOPLE_PREFS}, {k: True for k in D3_PROFILE_PREFS}),
    # every projection off: the other view serves the bare required fields
    (D3_HIDDEN_UUID, "Probe Hidden Person", "Hidden", "Person", "hidden@example.org",
     True, True, {k: False for k in D3_PEOPLE_PREFS}, {k: False for k in D3_PROFILE_PREFS}),
    # people prefs on, profile prefs split: bio/cv/job shown, the rest hidden
    (D3_PARTIAL_UUID, "Probe Partial Person", "Partial", "Person", "partial@example.org",
     True, True, {k: True for k in D3_PEOPLE_PREFS},
     {"show_bio": True, "show_cv": True, "show_job": True, "show_other_identities": False,
      "show_personal_pages": False, "show_pronouns": False, "show_website": False}),
    # NO people preference rows: the one deliberate people_get 500 trigger
    # (prefs.__getattribute__('show_email') raises for non-facility callers,
    # parity-cases §4.1). It is row 37 of 41 active, after every "Pilot ..."
    # name, so no page with limit <= 36 and offset 0 reaches it; a page that
    # does (limit=200) is a named 500 row, on purpose.
    (D3_NOPREF_UUID, "Probe Nopref Person", "Nopref", "Person", "nopref@example.org",
     True, True, None, {k: True for k in D3_PROFILE_PREFS}),
    # the display_name tie, same name, TIE_A inserted first
    (D3_TIE_A_UUID, "Probe Tie Name", "TieA", "Name", "tie-a@example.org",
     True, True, {k: True for k in D3_PEOPLE_PREFS}, {k: True for k in D3_PROFILE_PREFS}),
    (D3_TIE_B_UUID, "Probe Tie Name", "TieB", "Name", "tie-b@example.org",
     True, True, {k: True for k in D3_PEOPLE_PREFS}, {k: True for k in D3_PROFILE_PREFS}),
    # the wildcard target and its decoy: `search=100%` and `search=100% _d`
    # reach the decoy only because the ilike is unescaped
    (D3_PCT_UUID, "Probe 100% _done", "Pct", "Done", "pct@example.org",
     True, True, {k: True for k in D3_PEOPLE_PREFS}, {k: True for k in D3_PROFILE_PREFS}),
    (D3_PCT_DECOY_UUID, "Probe 100x ydone", "Decoy", "Done", "decoy@example.org",
     True, True, {k: True for k in D3_PEOPLE_PREFS}, {k: True for k in D3_PROFILE_PREFS}),
    # inactive TARGET (INACTIVE_UUID is an inactive CALLER): served by
    # people_uuid_get, absent from every people_get page, keys and all
    (D3_INACTIVE_TARGET_UUID, "Probe Inactive Target", "Inactive", "Target",
     "inactive-target@example.org", False, True,
     {k: True for k in D3_PEOPLE_PREFS}, {k: True for k in D3_PROFILE_PREFS}),
]

# The storage world's four people (domain 4, 17e-2; the rest of the D4 block
# follows seed_people_world below). Declared here, ahead of it, because the
# derived journey-tracker count that follows counts them: they carry
# updated = FIXED_STAMP like everyone else (parity-cases §10 verbatim). They
# sort after every "Pilot"/"Probe" name, so NOPREF keeps row 37 of /people
# and the 17d pins hold.
D4_MEMBER_UUID = "d5000000-0000-4000-8000-000000000001"     # member-only of S1 (+ member of S2, S3)
D4_OWNER_UUID = "d5000000-0000-4000-8000-000000000002"      # owner-only of S1
D4_CREATOR_UUID = "d5000000-0000-4000-8000-000000000003"    # creator-only of S1
D4_NONMEMBER_UUID = "d5000000-0000-4000-8000-000000000004"  # no project at all
D4_SUBS = {
    D4_MEMBER_UUID: "https://cilogon.example/users/probe-storage-member",
    D4_OWNER_UUID: "https://cilogon.example/users/probe-storage-owner",
    D4_CREATOR_UUID: "https://cilogon.example/users/probe-storage-creator",
    D4_NONMEMBER_UUID: "https://cilogon.example/users/probe-storage-nonmember",
}
D4_PEOPLE = [
    (D4_MEMBER_UUID, "Storage Member Only", "storage-member@example.org"),
    (D4_OWNER_UUID, "Storage Owner Only", "storage-owner@example.org"),
    (D4_CREATOR_UUID, "Storage Creator Only", "storage-creator@example.org"),
    (D4_NONMEMBER_UUID, "Storage Nonmember", "storage-nonmember@example.org"),
]

# Rows an exactly-90-day journey-tracker window ending at FIXED_STAMP lists:
# everyone stamped FIXED_STAMP (the named, bulk, facility-viewer, d3 and d4
# people -- inactive ones too, the handler does not filter active) plus the
# in-window journey people. Derived, so a fixture addition cannot leave a
# literal count stale in two modules (17d-2 moved it 32 -> 41; the storage
# world's four people, 41 -> 45).
JT_WIDE_WINDOW_ROWS = (
    len(PEOPLE)
    + BULK_MEMBER_COUNT
    + 1  # FACILITY_VIEWER_UUID, seed_metrics_world
    + sum(JT_WINDOW_START <= updated <= JT_WINDOW_END for _u, _n, updated, _r, _a in JT_PEOPLE)
    + len(D3_PEOPLE)
    + len(D4_PEOPLE)  # seed_storage_world, updated = FIXED_STAMP
)

# The two people with NO profiles_people row. They are NOT in the seeded
# world: core_api_metrics_people_get serializes every FabricPeople and reads
# p.profile.other_identities unguarded (core_api_metrics_controller.py:265),
# so one profile-less person turns that list into a 500 on BOTH stacks and
# test_fastapi_pilot_spike_live asserts the facility operator's 200 there.
# NOPREF stays in the world because its 500 is confined to people_get pages
# that reach it; these two would break an already-cut-over domain on every
# page. They exist for the duration of `noprofile_people()` only.
D3_NOPROFILE_PEOPLE = [
    # full view 500 (fab_person.profile.id on None); other view 500 only
    # because show_profile is true
    (D3_NOPROFILE_UUID, "Probe Noprofile Person", "Noprofile", "Person",
     "noprofile@example.org", True, False,
     {k: True for k in D3_PEOPLE_PREFS}, None),
    # no profile row AND show_profile False: the other view never touches
    # fab_person.profile, so this one serves where D3_NOPROFILE 500s
    (D3_NOPROFILE_HIDDEN_UUID, "Probe Noprofilehidden Person", "Noprofilehidden",
     "Person", "noprofile-hidden@example.org", True, False,
     {**{k: True for k in D3_PEOPLE_PREFS}, "show_profile": False}, None),
]

# People seeded before 17d-2 without a show_email preference row: the
# facility viewer (17a-2) and the six journey people (17c-2). Seven of them
# sorted at rows 21-26 and 29 of the people_get order, so any unprivileged page
# with limit >= 21 compared two 500s. seed_people_world gives each the row.
D3_SHOW_EMAIL_BACKFILL_UUIDS = [FACILITY_VIEWER_UUID] + [
    uuid for uuid, _name, _updated, _role, _aff in JT_PEOPLE
]


def _insert_d3_people(db, rows, cou_start):
    """INSERT `rows` (D3_PEOPLE-shaped) inside an open app context; return
    the new people ids in insertion order. The loop body is the probe's."""
    from swagger_server.database.models.people import (
        EmailAddresses,
        FabricPeople,
        FabricRoles,
        Organizations,
        UserOrgAffiliations,
        UserSubjectIdentifiers,
    )
    from swagger_server.database.models.preferences import (
        EnumPreferenceTypes,
        FabricPreferences,
    )
    from swagger_server.database.models.profiles import (
        FabricProfilesPeople,
        ProfilesOtherIdentities,
        ProfilesPersonalPages,
    )
    from swagger_server.database.models.sshkeys import (
        EnumSshKeyStatus,
        EnumSshKeyTypes,
        FabricSshKeys,
    )

    def _role(person, rname, cou_id):
        r = FabricRoles()
        r.affiliation = "member"
        r.co_cou_id = cou_id
        r.co_person_id = 9000 + cou_id
        r.co_person_role_id = 9500 + cou_id
        r.name = rname
        r.description = rname
        r.people_id = person.id
        r.status = "Active"
        db.session.add(r)

    stamp = FIXED_STAMP
    org = Organizations.query.filter_by(organization=METRICS_ORG).one()
    ids = []
    cou = cou_start
    for (uuid, name, given, family, email, active, has_profile,
         people_prefs, profile_prefs) in rows:
        cou += 1
        p = FabricPeople()
        p.uuid = uuid
        p.display_name = name
        p.preferred_email = email
        p.active = active
        p.oidc_claim_sub = D3_SUBS[uuid]
        p.oidc_claim_email = email
        p.oidc_claim_given_name = given
        p.oidc_claim_family_name = family
        p.oidc_claim_name = given + " " + family
        p.eppn = uuid[-4:] + "@example.org"
        p.gecos = name + ",,,,"
        p.fabric_id = "fabric-" + uuid[-4:]
        p.bastion_login = "probe_" + uuid[-4:]
        p.project_lead_approved = False
        p.receive_promotional_email = True
        p.registered_on = stamp
        p.updated = stamp
        p.created = stamp
        p.modified = stamp
        p.org_affiliation = org.id if uuid == D3_RICH_UUID else None
        db.session.add(p)
        db.session.flush()
        ids.append(p.id)
        db.session.add(UserSubjectIdentifiers(people_id=p.id, sub=D3_SUBS[uuid]))
        # every d3 person carries the login email row; RICH gets more
        db.session.add(EmailAddresses(people_id=p.id, email=email, type="official",
                                      co_email_address_id=cou * 10))
        if people_prefs:
            for key, value in people_prefs.items():
                pref = FabricPreferences()
                pref.key = key
                pref.value = value
                pref.type = EnumPreferenceTypes.people
                pref.people_id = p.id
                pref.created = stamp
                pref.modified = stamp
                db.session.add(pref)
        if has_profile:
            prof = FabricProfilesPeople()
            # deterministic, derived from the person's id (17a-2 lesson)
            prof.uuid = "c1000000-0000-4000-8000-%012d" % p.id
            prof.people_id = p.id
            prof.bio = "bio of " + name
            prof.cv = "https://example.org/cv/" + uuid[-4:]
            prof.job = "job of " + name
            prof.pronouns = "they/them"
            prof.website = "https://example.org/" + uuid[-4:]
            prof.created = stamp
            prof.modified = stamp
            db.session.add(prof)
            db.session.flush()
            for key, value in (profile_prefs or {}).items():
                pref = FabricPreferences()
                pref.key = key
                pref.value = value
                pref.type = EnumPreferenceTypes.profiles_people
                pref.profiles_people_id = prof.id
                pref.created = stamp
                pref.modified = stamp
                db.session.add(pref)
            db.session.add(ProfilesPersonalPages(profiles_people_id=prof.id,
                                                 url="https://github.com/" + uuid[-4:], type="github"))
            db.session.add(ProfilesPersonalPages(profiles_people_id=prof.id,
                                                 url="https://example.org/" + uuid[-4:], type="other"))
            db.session.add(ProfilesOtherIdentities(profiles_id=prof.id,
                                                   identity="0000-0002-" + uuid[-4:], type="orcid"))
            db.session.add(ProfilesOtherIdentities(profiles_id=prof.id,
                                                   identity="gs-" + uuid[-4:], type="google_scholar"))
        # one global role each; RICH also holds a public and a private project role
        _role(p, "fabric-active-users", cou)
        if uuid == D3_RICH_UUID:
            _role(p, PROJECT_P1_UUID + "-pm", 501)  # public project
            _role(p, PROJECT_P2_UUID + "-pm", 502)  # private project
            _role(p, PROJECT_P1_UUID + "-po", 503)
            # three email rows whose sorted order differs from insertion order
            db.session.add(EmailAddresses(people_id=p.id, email="zed.rich@example.org",
                                          type="personal", co_email_address_id=4011))
            db.session.add(EmailAddresses(people_id=p.id, email="alpha.rich@example.org",
                                          type="personal", co_email_address_id=4012))
            db.session.add(UserSubjectIdentifiers(people_id=p.id, sub=D3_RICH_SUB_2))
            db.session.add(UserSubjectIdentifiers(people_id=p.id, sub=D3_RICH_SUB_3))
            for aff in ("faculty", "staff", "member"):
                db.session.add(UserOrgAffiliations(people_id=p.id, affiliation=aff))
        if uuid in (D3_RICH_UUID, D3_HIDDEN_UUID, D3_PARTIAL_UUID, D3_INACTIVE_TARGET_UUID):
            for idx, (ktype, kstatus) in enumerate((
                (EnumSshKeyTypes.sliver, EnumSshKeyStatus.active),
                (EnumSshKeyTypes.sliver, EnumSshKeyStatus.deactivated),
                (EnumSshKeyTypes.bastion, EnumSshKeyStatus.active),
                (EnumSshKeyTypes.bastion, EnumSshKeyStatus.deactivated),
            ), start=1):
                k = FabricSshKeys()
                k.uuid = "ab000000-0000-4000-8000-%08d%04d" % (p.id, idx)
                k.people_id = p.id
                k.active = kstatus == EnumSshKeyStatus.active
                k.comment = "%s-%s-%s" % (uuid[-4:], ktype.name, kstatus.name)
                k.description = "probe %s key" % ktype.name
                k.expires_on = stamp + timedelta(days=180)
                k.fabric_key_type = ktype
                k.fingerprint = "SHA256:%s%02d" % (uuid[-4:], idx)
                k.public_key = "ssh-ed25519 AAAAC3Probe%s%02d probe" % (uuid[-4:], idx)
                k.ssh_key_type = "ssh-ed25519"
                k.status = kstatus
                if kstatus == EnumSshKeyStatus.deactivated:
                    k.deactivated_on = stamp + timedelta(days=1)
                    k.deactivated_reason = "probe deactivation"
                k.created = stamp
                k.modified = stamp
                db.session.add(k)
    return ids


def seed_people_world(db, flask_app):
    """Add the people-reads world (17d-2).

    Runs AFTER seed_identity_world and INSERTS only: the nine D3_PEOPLE with
    everything the seven people reads dereference (login sub + email row,
    oidc_claim_*, eppn, gecos, fabric_id, bastion_login, a profile with both
    preference sets, pages and other identities, a fabric-active-users role;
    RICH's multi-row collections and project roles; ssh keys on four of
    them), plus a show_email=true preference row for the seven earlier
    people that had none. The existing goldens change in their `dataset`
    stamp and nothing else -- a claim the DATASET re-capture confirms
    byte-for-byte.

    The backfill is the one write on rows another seeder made, and it is
    deliberate: people_get reads prefs.show_email unguarded for callers who
    are not facility operator/viewer, and those seven sorted at rows 21-29,
    so every unprivileged page with limit >= 21 was a 500 on both stacks --
    an A/B that passed having listed nobody (parity-cases §4.1). The tiers
    have no such person (plan §9: 0 on all three). D3_NOPREF_UUID stays the
    single deliberate trigger.

    The two profile-less people are NOT seeded here; see D3_NOPROFILE_PEOPLE
    and noprofile_people().
    """
    from swagger_server.database.models.people import FabricPeople
    from swagger_server.database.models.preferences import (
        EnumPreferenceTypes,
        FabricPreferences,
    )

    with flask_app.app_context():
        for uuid in D3_SHOW_EMAIL_BACKFILL_UUIDS:
            person = FabricPeople.query.filter_by(uuid=uuid).one()
            assert not any(p.key == "show_email" for p in person.preferences), uuid
            pref = FabricPreferences()
            pref.key = "show_email"
            pref.value = True
            pref.type = EnumPreferenceTypes.people
            pref.people_id = person.id
            pref.created = FIXED_STAMP
            pref.modified = FIXED_STAMP
            db.session.add(pref)
        _insert_d3_people(db, D3_PEOPLE, cou_start=400)
        db.session.commit()


@contextmanager
def noprofile_people(db, flask_app):
    """INSERT D3_NOPROFILE_PEOPLE for the block, DELETE them on exit.

    Yields {uuid: people.id}. Use it around the people_uuid_get 500 arms only;
    while it is open, core_api_metrics_people_get is a 500 on both stacks
    (see D3_NOPROFILE_PEOPLE). Rows are deleted child-first by people_id and
    the delete is committed, so a test that fails inside the block still
    hands the world back as seed_people_world left it.
    """
    from swagger_server.database.models.people import (
        EmailAddresses,
        FabricPeople,
        FabricRoles,
        UserOrgAffiliations,
        UserSubjectIdentifiers,
    )
    from swagger_server.database.models.preferences import FabricPreferences
    from swagger_server.database.models.sshkeys import FabricSshKeys

    # the delete list below covers every people.id FK a profile-less person
    # can hold; a profile would add three more tables and leave orphans
    assert not any(row[6] for row in D3_NOPROFILE_PEOPLE), "has_profile rows"
    with flask_app.app_context():
        ids = _insert_d3_people(db, D3_NOPROFILE_PEOPLE, cou_start=420)
        db.session.commit()
    try:
        yield dict(zip([row[0] for row in D3_NOPROFILE_PEOPLE], ids))
    finally:
        with flask_app.app_context():
            for model in (
                EmailAddresses,
                UserSubjectIdentifiers,
                UserOrgAffiliations,
                FabricPreferences,
                FabricRoles,
                FabricSshKeys,
            ):
                model.query.filter(model.people_id.in_(ids)).delete(
                    synchronize_session=False
                )
            FabricPeople.query.filter(FabricPeople.id.in_(ids)).delete(
                synchronize_session=False
            )
            db.session.commit()


# --- 17e-2: the storage (domain 4) world ------------------------------------
# The probe-local world of docs/step17-17e-parity-cases.md §10, folded here
# verbatim: d5 people / e5 projects / f5 storage / c5 profiles (d1 bulk, d2
# journey, d3 people-reads, e0/f0 the fixture's projects/storage, f1 quotas).
# Every stamp is FIXED_STAMP. The four D4_PEOPLE (and their D4_SUBS) are
# declared above JT_WIDE_WINDOW_ROWS, which counts them.
D4_PROJECT_S1_UUID = "e5000000-0000-4000-8000-0000000000b1"  # active, public, expires_on 2027-03-01
D4_PROJECT_S2_UUID = "e5000000-0000-4000-8000-0000000000b2"  # active, private, expires_on NULL
D4_PROJECT_S3_UUID = "e5000000-0000-4000-8000-0000000000b3"  # retired (active=False), expired
D4_PROJECT_S1_EXPIRES = datetime(2027, 3, 1, 0, 0, 0, tzinfo=UTC)
D4_PROJECT_S3_EXPIRES = datetime(2026, 6, 30, 12, 0, 0, tzinfo=UTC)

D4_STG = "f5000000-0000-4000-8000-0000000000"
D4_STG_ALPHA = D4_STG + "01"        # S1 alpha-vol, active, 2 sites
D4_STG_SHARED_S1 = D4_STG + "02"    # S1 sharedvol (name shared with S2)
D4_STG_INACTIVE = D4_STG + "03"     # S1 inact-vol, active=False
D4_STG_EXPIRED = D4_STG + "04"      # S1 expired-vol, expires_on in the past, active
D4_STG_FIVE = D4_STG + "05"         # S1 vol05, volume_name of exactly 5 chars
# S1 orphan-vol: NOT in projects_storage. Since 17e-1 (§2.f) storage_uuid_delete
# tolerates the missing link, so this is a legitimate A/B row for every
# operation -- no longer the 500 trap §10 recorded; keep it out of nothing.
D4_STG_ORPHAN = D4_STG + "06"
D4_STG_PATCH = D4_STG + "07"        # S1 patch-vol, the PATCH target
D4_STG_PATCH_DUP = D4_STG + "08"    # S1 patch-dup-vol, renamed into a duplicate -> 409
D4_STG_DEL_FACOP = D4_STG + "0a"    # zdel-* delete fodder, one per authorized identity + one
D4_STG_DEL_STATIC = D4_STG + "0b"
D4_STG_DEL_MANAGED = D4_STG + "0c"
D4_STG_DEL_CM = D4_STG + "0d"
D4_STG_DEL_NORMAL = D4_STG + "0e"
D4_STG_SHARED_S2 = D4_STG + "11"    # S2 sharedvol, 3 sites
D4_STG_BETA = D4_STG + "12"         # S2 beta-vol
D4_STG_BETA_INACT = D4_STG + "13"   # S2 beta-inact, active=False
D4_STG_RETIRED = D4_STG + "21"      # S3 retired-vol, active, on a retired project
D4_STG_RETIRED_INACT = D4_STG + "22"
D4_STG_UNKNOWN = D4_STG + "dead"    # never seeded (38 chars: the probe's E body is 180 B)

D4_S1_EXPIRES = datetime(2027, 2, 1, 0, 0, 0, tzinfo=UTC)   # under S1's 2027-03-01 bound
D4_S2_EXPIRES = datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)
D4_PAST_EXPIRES = datetime(2025, 1, 1, 0, 0, 0, tzinfo=UTC)

# (uuid, project, volume_name, active, expires_on, sites, size_gb, requested_by, in_projects_storage)
D4_STORAGE = [
    (D4_STG_ALPHA, D4_PROJECT_S1_UUID, "alpha-vol", True, D4_S1_EXPIRES, ["RENC", "UKY"], 10, D4_MEMBER_UUID, True),
    (D4_STG_SHARED_S1, D4_PROJECT_S1_UUID, "sharedvol", True, D4_S1_EXPIRES, ["LBNL", "STAR"], 20, D4_OWNER_UUID, True),
    (D4_STG_INACTIVE, D4_PROJECT_S1_UUID, "inact-vol", False, D4_S1_EXPIRES, ["RENC", "TACC"], 30, D4_MEMBER_UUID, True),
    (D4_STG_EXPIRED, D4_PROJECT_S1_UUID, "expired-vol", True, D4_PAST_EXPIRES, ["UKY", "MAX"], 40, D4_MEMBER_UUID, True),
    (D4_STG_FIVE, D4_PROJECT_S1_UUID, "vol05", True, D4_S1_EXPIRES, ["RENC", "UKY"], 5, D4_CREATOR_UUID, True),
    (D4_STG_ORPHAN, D4_PROJECT_S1_UUID, "orphan-vol", True, D4_S1_EXPIRES, ["RENC", "UKY"], 60, D4_MEMBER_UUID, False),
    (D4_STG_PATCH, D4_PROJECT_S1_UUID, "patch-vol", True, D4_S1_EXPIRES, ["RENC", "UKY"], 70, D4_MEMBER_UUID, True),
    (D4_STG_PATCH_DUP, D4_PROJECT_S1_UUID, "patch-dup-vol", True, D4_S1_EXPIRES, ["RENC", "UKY"], 80, D4_MEMBER_UUID, True),
    (D4_STG_DEL_FACOP, D4_PROJECT_S1_UUID, "zdel-facop", True, D4_S1_EXPIRES, ["RENC", "UKY"], 1, D4_MEMBER_UUID, True),
    (D4_STG_DEL_STATIC, D4_PROJECT_S1_UUID, "zdel-static-op", True, D4_S1_EXPIRES, ["RENC", "UKY"], 1, D4_MEMBER_UUID, True),
    (D4_STG_DEL_MANAGED, D4_PROJECT_S1_UUID, "zdel-managed-op", True, D4_S1_EXPIRES, ["RENC", "UKY"], 1, D4_MEMBER_UUID, True),
    (D4_STG_DEL_CM, D4_PROJECT_S1_UUID, "zdel-cm-facop", True, D4_S1_EXPIRES, ["RENC", "UKY"], 1, D4_MEMBER_UUID, True),
    (D4_STG_DEL_NORMAL, D4_PROJECT_S1_UUID, "zdel-normal", True, D4_S1_EXPIRES, ["RENC", "UKY"], 1, D4_MEMBER_UUID, True),
    (D4_STG_SHARED_S2, D4_PROJECT_S2_UUID, "sharedvol", True, D4_S2_EXPIRES, ["RENC", "UKY", "LBNL"], 21, D4_MEMBER_UUID, True),
    (D4_STG_BETA, D4_PROJECT_S2_UUID, "beta-vol", True, D4_S2_EXPIRES, ["TACC", "MICH"], 22, D4_MEMBER_UUID, True),
    (D4_STG_BETA_INACT, D4_PROJECT_S2_UUID, "beta-inact", False, D4_S2_EXPIRES, ["RENC", "UKY"], 23, D4_MEMBER_UUID, True),
    (D4_STG_RETIRED, D4_PROJECT_S3_UUID, "retired-vol", True, D4_PROJECT_S3_EXPIRES, ["RENC", "UKY"], 31, D4_MEMBER_UUID, True),
    (D4_STG_RETIRED_INACT, D4_PROJECT_S3_UUID, "retired-inact", False, D4_PROJECT_S3_EXPIRES, ["RENC", "UKY"], 32, D4_MEMBER_UUID, True),
]
D4_STORAGE_UUIDS = [row[0] for row in D4_STORAGE]
D4_STORAGE_NAMES = sorted({row[2] for row in D4_STORAGE})
D4_PROJECT_UUIDS = [D4_PROJECT_S1_UUID, D4_PROJECT_S2_UUID, D4_PROJECT_S3_UUID]

# The §10 "fixture facts", decided: write arms CREATE WHAT THEY CONSUME. A
# write case that needs a row to PATCH or DELETE takes one of these, and
# restore_storage_world() puts the seeded row back afterwards; nothing is
# snapshotted or rolled back around a request.
D4_PATCH_TARGET_UUID = D4_STG_PATCH
D4_PATCH_DUP_UUID = D4_STG_PATCH_DUP
D4_DELETE_FODDER_UUIDS = [
    D4_STG_DEL_FACOP,
    D4_STG_DEL_STATIC,
    D4_STG_DEL_MANAGED,
    D4_STG_DEL_CM,
    D4_STG_DEL_NORMAL,
]

# managed storage_operator tokens (fabt_ rows; scope NULL, and one scoped to
# storage_get only -- the W1b allowed_operations arm)
D4_MANAGED_STORAGE_OPERATOR_TOKEN = "fabt_00000000000000b7_pilotstorageopsecret"
D4_MANAGED_STORAGE_OPERATOR_UUID = "e5000000-0000-4000-8000-0000000000c7"
D4_MANAGED_STORAGE_OPERATOR_SCOPED_TOKEN = "fabt_00000000000000b8_pilotstoragescopedsecret"
D4_MANAGED_STORAGE_OPERATOR_SCOPED_UUID = "e5000000-0000-4000-8000-0000000000c8"


def _insert_d4_storage(db, people, projects):
    """INSERT every D4_STORAGE row (+ sites, + the projects_storage link unless
    the row is the orphan) inside an open app context, in table order -- so
    the (volume_name, id) tie of the two `sharedvol` rows is S1 before S2 on
    first seed and after every restore alike."""
    from swagger_server.database.models.storage import FabricStorage, StorageSites

    stamp = FIXED_STAMP
    for (uuid, prj, name, active, expires_on, sites, size, requested_by, held) in D4_STORAGE:
        storage = FabricStorage()
        storage.uuid = uuid
        storage.active = active
        storage.expires_on = expires_on
        storage.project_id = projects[prj].id
        storage.requested_by_id = people[requested_by].id
        storage.volume_name = name
        storage.volume_size_gb = size
        storage.created = stamp
        storage.modified = stamp
        storage.created_by_uuid = FACILITY_UUID
        storage.modified_by_uuid = FACILITY_UUID
        db.session.add(storage)
        db.session.flush()
        for site in sites:
            db.session.add(StorageSites(storage_id=storage.id, site=site))
        if held:
            projects[prj].project_storage.append(storage)


def seed_storage_world(db, flask_app):
    """Add the storage (domain 4) world (17e-2).

    Runs AFTER seed_people_world (seventh seeder) and INSERTS only: the four
    D4_PEOPLE (login sub, show_email, an empty profile, a fabric-active-users
    role; COU ids 501-504), the three storage projects S1/S2/S3 with their
    membership in the association tables (what the handlers test), the 18
    D4_STORAGE rows with 37 storage_sites and 17 projects_storage links, and
    the two managed storage_operator tokens. With the fixture's own `vol-p1`
    that is 19 storage rows (16 active), 39 sites, 18 links -- the world
    docs/step17-17e-parity-cases.md measured.

    It touches no row another seeder made (the only reads are the LEAD /
    CREATOR / MEMBER people it links S1-S3 to), so the existing goldens
    change in their `dataset` stamp and nothing else -- a claim the DATASET
    re-capture confirms byte-for-byte (parity-cases §14).
    """
    import hashlib
    import os

    from swagger_server.database.models.people import (
        FabricPeople,
        FabricRoles,
        UserSubjectIdentifiers,
    )
    from swagger_server.database.models.preferences import (
        EnumPreferenceTypes,
        FabricPreferences,
    )
    from swagger_server.database.models.profiles import FabricProfilesPeople
    from swagger_server.database.models.projects import FabricProjects
    from swagger_server.database.models.service_tokens import (
        EnumServiceTokenClass,
        ServiceToken,
    )

    stamp = FIXED_STAMP
    with flask_app.app_context():
        people = {}
        for idx, (uuid, name, email) in enumerate(D4_PEOPLE, start=1):
            person = FabricPeople()
            person.uuid = uuid
            person.display_name = name
            person.preferred_email = email
            person.active = True
            person.oidc_claim_sub = D4_SUBS[uuid]
            person.registered_on = stamp
            person.updated = stamp
            person.created = stamp
            person.modified = stamp
            db.session.add(person)
            db.session.flush()
            people[uuid] = person
            db.session.add(UserSubjectIdentifiers(people_id=person.id, sub=D4_SUBS[uuid]))
            pref = FabricPreferences()
            pref.key = "show_email"
            pref.value = True
            pref.type = EnumPreferenceTypes.people
            pref.people_id = person.id
            pref.created = stamp
            pref.modified = stamp
            db.session.add(pref)
            prof = FabricProfilesPeople()
            prof.uuid = "c5000000-0000-4000-8000-%012d" % person.id
            prof.people_id = person.id
            prof.created = stamp
            prof.modified = stamp
            db.session.add(prof)
            role = FabricRoles()
            role.affiliation = "member"
            role.co_cou_id = 500 + idx
            role.co_person_id = 9500 + idx
            role.co_person_role_id = 9800 + idx
            role.name = "fabric-active-users"
            role.description = "fabric-active-users"
            role.people_id = person.id
            role.status = "Active"
            db.session.add(role)
        for uuid in (LEAD_UUID, CREATOR_UUID, MEMBER_UUID):
            people[uuid] = FabricPeople.query.filter_by(uuid=uuid).one()

        def _project(uuid, name, description, is_public, active, expires_on, retired_date):
            project = FabricProjects()
            project.uuid = uuid
            project.name = name
            project.description = description
            project.facility = os.getenv("CORE_API_DEFAULT_FACILITY")
            project.is_public = is_public
            project.active = active
            project.is_locked = False
            project.review_required = False
            project.project_type = "research"
            project.expires_on = expires_on
            project.retired_date = retired_date
            project.project_lead = people[LEAD_UUID]
            project.created = stamp
            project.modified = stamp
            project.created_by_uuid = CREATOR_UUID
            project.modified_by_uuid = CREATOR_UUID
            db.session.add(project)
            db.session.flush()
            return project

        s1 = _project(D4_PROJECT_S1_UUID, "Storage Project One",
                      "Active project with expires_on; member/owner/creator split", True, True,
                      D4_PROJECT_S1_EXPIRES, None)
        s2 = _project(D4_PROJECT_S2_UUID, "Storage Project Two (no expiry)",
                      "Active private project with expires_on NULL", False, True, None, None)
        s3 = _project(D4_PROJECT_S3_UUID, "Storage Project Three (retired)",
                      "Retired project that still holds storage rows", True, False,
                      D4_PROJECT_S3_EXPIRES, D4_PROJECT_S3_EXPIRES)
        projects = {D4_PROJECT_S1_UUID: s1, D4_PROJECT_S2_UUID: s2, D4_PROJECT_S3_UUID: s3}
        # membership is the association tables (what the handlers test), not COU roles
        s1.project_members.append(people[D4_MEMBER_UUID])
        s1.project_owners.append(people[D4_OWNER_UUID])
        s1.project_creators.append(people[D4_CREATOR_UUID])
        s2.project_members.append(people[D4_MEMBER_UUID])
        s2.project_creators.append(people[CREATOR_UUID])
        s2.project_owners.append(people[CREATOR_UUID])
        s3.project_members.append(people[D4_MEMBER_UUID])
        db.session.flush()

        _insert_d4_storage(db, people, projects)

        for token, row_uuid, allowed in (
            (D4_MANAGED_STORAGE_OPERATOR_TOKEN, D4_MANAGED_STORAGE_OPERATOR_UUID, None),
            (D4_MANAGED_STORAGE_OPERATOR_SCOPED_TOKEN, D4_MANAGED_STORAGE_OPERATOR_SCOPED_UUID, ["storage_get"]),
        ):
            row = ServiceToken()
            row.allowed_operations = allowed
            row.name = "probe storage_operator token"
            row.token_class = EnumServiceTokenClass["storage_operator"]
            row.token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
            row.token_id = token.split("_")[1]
            row.uuid = row_uuid
            db.session.add(row)
        db.session.commit()


def restore_storage_world(db, flask_app):
    """Put the D4_STORAGE rows back exactly as seed_storage_world left them.

    Contract: DELETE the projects_storage links, storage_sites and storage
    rows of the seeded D4 uuids (whatever a PATCH renamed or resized, whatever
    a DELETE removed) AND of any row on S1/S2/S3 that squats a seeded
    (project, volume_name) -- a POST that re-used a seeded name after the
    seeded row was deleted or renamed would otherwise break the re-insert on
    `constraint_storage` -- then re-INSERT all 18 from D4_STORAGE in table
    order, and commit. Nothing else moves -- not the people, projects or
    tokens (no write touches them), not the fixture's `vol-p1`, and not a
    row a POST created under a NON-seeded name (its uuid is fresh; the case
    that made it removes it). Idempotent: calling it on an untouched world
    leaves the same state. Row ids are reassigned -- storage AND
    storage_sites, the sequences are not reset -- so a test must key on uuid
    (or on the ordered site names), never on id; the (volume_name, id) tie
    order of the two `sharedvol` rows is reproduced because the re-insert
    follows table order.
    """
    from sqlalchemy import text

    from swagger_server.database.models.people import FabricPeople
    from swagger_server.database.models.projects import FabricProjects

    with flask_app.app_context():
        ids = [
            row[0]
            for row in db.session.execute(text(
                "SELECT s.id FROM storage s JOIN projects p ON p.id = s.project_id"
                " WHERE s.uuid = ANY(:uuids)"
                " OR (p.uuid = ANY(:projects) AND s.volume_name = ANY(:names))"),
                {"uuids": D4_STORAGE_UUIDS, "projects": D4_PROJECT_UUIDS,
                 "names": D4_STORAGE_NAMES}).all()
        ]
        params = {"ids": ids}
        db.session.execute(text(
            "DELETE FROM projects_storage WHERE storage_id = ANY(:ids)"), params)
        db.session.execute(text(
            "DELETE FROM storage_sites WHERE storage_id = ANY(:ids)"), params)
        db.session.execute(text("DELETE FROM storage WHERE id = ANY(:ids)"), params)
        people = {
            uuid: FabricPeople.query.filter_by(uuid=uuid).one()
            for uuid in (D4_MEMBER_UUID, D4_OWNER_UUID, D4_CREATOR_UUID)
        }
        projects = {
            uuid: FabricProjects.query.filter_by(uuid=uuid).one()
            for uuid in (D4_PROJECT_S1_UUID, D4_PROJECT_S2_UUID, D4_PROJECT_S3_UUID)
        }
        _insert_d4_storage(db, people, projects)
        db.session.commit()


# --- 17f-2: the quotas (domain 5) world -------------------------------------
# The probe-local world of docs/step17-17f-parity-cases.md §9, folded here
# verbatim: f6 quotas / e6 token (f1 is the fixture's own two P1 rows, seeded
# by seed_projects_world and named here because the restore puts them back
# too). Quotas hang off a project by `project_uuid` -- a plain string, no FK
# -- so the world adds no project: it reuses S1/S2/S3 of the storage world,
# P1/P2 of the projects world and PROJECT_MISSING_UUID (the orphan). Every
# row is unit `hours` with created_at = updated_at = FIXED_STAMP.
QUOTA_P1_CORE_UUID = "f1000000-0000-4000-8000-000000000001"  # P1 core 1000.0/250.5
QUOTA_P1_GPU_UUID = "f1000000-0000-4000-8000-000000000002"  # P1 gpu_a30 64.0/8.0
# (uuid, project_uuid, resource_type, quota_limit, quota_used)
P1_QUOTAS = [
    (QUOTA_P1_CORE_UUID, PROJECT_P1_UUID, "core", 1000.0, 250.5),
    (QUOTA_P1_GPU_UUID, PROJECT_P1_UUID, "gpu_a30", 64.0, 8.0),
]

D5_QTA = "f6000000-0000-4000-8000-0000000000"
D5_QTA_S1_CORE = (
    D5_QTA + "01"
)  # S1 core 1000/10 (ties P1/S2/S3/orphan on resource_type)
D5_QTA_S1_RAM = D5_QTA + "02"  # S1 ram 2048/0
D5_QTA_S1_DISK = D5_QTA + "03"  # S1 disk 500/600: used > limit
D5_QTA_S1_GPU = D5_QTA + "04"  # S1 gpu_a30 0/0: zero limit
D5_QTA_S1_NAS = D5_QTA + "05"  # S1 storage_nas 1.5/0.25: fractional
D5_QTA_S2_CORE = D5_QTA + "11"  # S2 core 100/1
D5_QTA_S2_RAM = D5_QTA + "12"  # S2 ram 100/2
D5_QTA_S3_CORE = D5_QTA + "21"  # S3 core 10/10: on a retired project
# project_uuid = PROJECT_MISSING_UUID: no projects row behind it (no FK stops
# it). quotas_get / quotas_uuid_get / PUT / DELETE all serve it (§4, §5, §8).
D5_QTA_ORPHAN = D5_QTA + "31"
D5_QTA_PUT = D5_QTA + "41"  # S2 p4 50/5, the PUT target
D5_QTA_PUT_DUP = D5_QTA + "42"  # S2 fpga_xilinx_u280 8/1, PUT into a duplicate -> 409
D5_QTA_ASYNC = (
    D5_QTA + "51"
)  # S2 smartnic_connectx_6: async invalid PUT (202, then 400)
D5_QTA_LOCK = D5_QTA + "52"  # S2 smartnic_connectx_7_100: async PUT holds it -> 423
D5_QTA_ASYNC_DEL = D5_QTA + "53"  # S2 smartnic_connectx_7_400: async DELETE
D5_QTA_DEL_FACOP = D5_QTA + "61"  # S3 delete fodder, one per authorized identity + two
D5_QTA_DEL_CM = D5_QTA + "62"
D5_QTA_DEL_STATIC = D5_QTA + "63"
D5_QTA_DEL_MANAGED = D5_QTA + "64"
D5_QTA_DEL_NORMAL = D5_QTA + "65"
D5_QTA_DEL_REPLAY = D5_QTA + "66"  # Idempotency-Key replay after the row is gone
D5_QTA_UNKNOWN = D5_QTA + "dead"  # never seeded (38 chars, as the probe measured it)

# (uuid, project_uuid, resource_type, quota_limit, quota_used) -- table order
# is insert order is id order, which quotas_get's (resource_type, id) sort
# makes the tie order of the five `core` rows: P1, S1, S2, S3, orphan.
D5_QUOTAS = [
    (D5_QTA_S1_CORE, D4_PROJECT_S1_UUID, "core", 1000.0, 10.0),
    (D5_QTA_S1_RAM, D4_PROJECT_S1_UUID, "ram", 2048.0, 0.0),
    (D5_QTA_S1_DISK, D4_PROJECT_S1_UUID, "disk", 500.0, 600.0),
    (D5_QTA_S1_GPU, D4_PROJECT_S1_UUID, "gpu_a30", 0.0, 0.0),
    (D5_QTA_S1_NAS, D4_PROJECT_S1_UUID, "storage_nas", 1.5, 0.25),
    (D5_QTA_S2_CORE, D4_PROJECT_S2_UUID, "core", 100.0, 1.0),
    (D5_QTA_S2_RAM, D4_PROJECT_S2_UUID, "ram", 100.0, 2.0),
    (D5_QTA_S3_CORE, D4_PROJECT_S3_UUID, "core", 10.0, 10.0),
    (D5_QTA_ORPHAN, PROJECT_MISSING_UUID, "core", 5.0, 0.0),
    (D5_QTA_PUT, D4_PROJECT_S2_UUID, "p4", 50.0, 5.0),
    (D5_QTA_PUT_DUP, D4_PROJECT_S2_UUID, "fpga_xilinx_u280", 8.0, 1.0),
    (D5_QTA_ASYNC, D4_PROJECT_S2_UUID, "smartnic_connectx_6", 4.0, 0.0),
    (D5_QTA_LOCK, D4_PROJECT_S2_UUID, "smartnic_connectx_7_100", 4.0, 0.0),
    (D5_QTA_ASYNC_DEL, D4_PROJECT_S2_UUID, "smartnic_connectx_7_400", 4.0, 0.0),
    (D5_QTA_DEL_FACOP, D4_PROJECT_S3_UUID, "gpu_a40", 1.0, 0.0),
    (D5_QTA_DEL_CM, D4_PROJECT_S3_UUID, "gpu_rtx6000", 1.0, 0.0),
    (D5_QTA_DEL_STATIC, D4_PROJECT_S3_UUID, "gpu_tesla_t4", 1.0, 0.0),
    (D5_QTA_DEL_MANAGED, D4_PROJECT_S3_UUID, "nvme_p4510", 1.0, 0.0),
    (D5_QTA_DEL_NORMAL, D4_PROJECT_S3_UUID, "p4", 1.0, 0.0),
    (D5_QTA_DEL_REPLAY, D4_PROJECT_S3_UUID, "ram", 1.0, 0.0),
]
D5_QUOTA_UUIDS = [row[0] for row in D5_QUOTAS]
# The whole `quotas` table as the eight seeders leave it: 22 rows.
D5_SEEDED_QUOTAS = P1_QUOTAS + D5_QUOTAS
D5_SEEDED_QUOTA_UUIDS = [row[0] for row in D5_SEEDED_QUOTAS]
# The projects a quota case writes on: the five that hold seeded rows, and P2,
# which holds none (`project_uuid=P2` is the empty list) and is therefore the
# project a POST case creates on. restore_quotas_world() empties these of
# anything unseeded.
D5_POST_PROJECT_UUID = PROJECT_P2_UUID
D5_QUOTA_PROJECT_UUIDS = [
    PROJECT_P1_UUID,
    PROJECT_P2_UUID,
    D4_PROJECT_S1_UUID,
    D4_PROJECT_S2_UUID,
    D4_PROJECT_S3_UUID,
    PROJECT_MISSING_UUID,
]

# §9 "fixture facts", as storage decided them: write arms CREATE WHAT THEY
# CONSUME. A case takes one of these rows and restore_quotas_world() puts the
# table back afterwards; nothing is snapshotted or rolled back around a
# request. The both-credential services arm (the bearer decides) deletes too,
# and the probe gave it D5_QTA_S1_GPU.
D5_PUT_TARGET_UUID = D5_QTA_PUT
D5_PUT_DUP_UUID = D5_QTA_PUT_DUP
D5_ASYNC_INVALID_PUT_UUID = D5_QTA_ASYNC
D5_LOCK_UUID = D5_QTA_LOCK
D5_ASYNC_DELETE_UUID = D5_QTA_ASYNC_DEL
D5_ORPHAN_UUID = D5_QTA_ORPHAN
D5_RETIRED_PROJECT_QUOTA_UUID = D5_QTA_S3_CORE
D5_DELETE_FODDER_UUIDS = [
    D5_QTA_DEL_FACOP,
    D5_QTA_DEL_CM,
    D5_QTA_DEL_STATIC,
    D5_QTA_DEL_MANAGED,
    D5_QTA_DEL_NORMAL,
    D5_QTA_DEL_REPLAY,
]

# a managed SERVICES token (fabt_ row) scoped to quotas_get only -- the W1b
# allowed_operations arm: it reads the list and is the anonymous 401 on the
# other four operations
D5_MANAGED_SERVICES_SCOPED_TOKEN = "fabt_00000000000000f9_probequotasscopedsecret"
D5_MANAGED_SERVICES_SCOPED_UUID = "e6000000-0000-4000-8000-0000000000f9"


def _insert_quotas(db, rows):
    """INSERT quotas rows inside an open app context, in the order given."""
    from swagger_server.database.models.quotas import FabricQuotas

    for uuid, project_uuid, resource_type, limit_val, used_val in rows:
        quota = FabricQuotas()
        quota.uuid = uuid
        quota.project_uuid = project_uuid
        quota.resource_type = resource_type
        quota.resource_unit = "hours"
        quota.quota_limit = limit_val
        quota.quota_used = used_val
        quota.created_at = FIXED_STAMP
        quota.updated_at = FIXED_STAMP
        db.session.add(quota)


def seed_quotas_world(db, flask_app):
    """Add the quotas (domain 5) world (17f-2).

    Runs AFTER seed_storage_world (eighth seeder; it needs S1/S2/S3 to exist
    only in the sense that the rows name them -- quotas.project_uuid is not a
    foreign key) and INSERTS only: the 20 D5_QUOTAS rows and one managed
    services token scoped to ["quotas_get"]. With the fixture's two P1 rows
    that is 22 quotas rows -- the world docs/step17-17f-parity-cases.md
    measured. It seeds no fabric_operations and no job_queue row: quota
    writes make those, and restore_quotas_world() removes them.

    It touches no row another seeder made, and it moves no ported response.
    The one ported operation that reads quotas is projects_uuid_get, which
    embeds a project's rows for the identities shown the detail
    (get_projects_quotas): P1's two were already there and P2 has none, and
    S1/S2/S3 -- which now hold 5 / 7 / 7 -- have no projects profile, so
    their detail is a 500 on both stacks before the quotas query is reached
    (pinned in test_quotas_world_live; the day they get a profile, these
    rows start to show). The existing goldens change in their `dataset`
    stamp and nothing else, which the DATASET re-capture confirms
    byte-for-byte.

    The token-revocation list is deliberately NOT seeded here: see
    revoked_cm_tokens().
    """
    import hashlib

    from swagger_server.database.models.service_tokens import (
        EnumServiceTokenClass,
        ServiceToken,
    )

    with flask_app.app_context():
        _insert_quotas(db, D5_QUOTAS)
        row = ServiceToken()
        row.allowed_operations = ["quotas_get"]
        row.name = "probe services token scoped to quotas_get"
        row.token_class = EnumServiceTokenClass["services"]
        row.token_hash = hashlib.sha256(
            D5_MANAGED_SERVICES_SCOPED_TOKEN.encode("utf-8")
        ).hexdigest()
        row.token_id = D5_MANAGED_SERVICES_SCOPED_TOKEN.split("_")[1]
        row.uuid = D5_MANAGED_SERVICES_SCOPED_UUID
        db.session.add(row)
        db.session.commit()


def restore_quotas_world(db, flask_app):
    """Put `quotas` back exactly as the seeders left it, and clear the ledger.

    Contract, in this order (nothing here is a foreign key, so the order is
    the logical one -- a job names its operation, an operation names the row
    it made):

    1. read the uuids of the rows quota POSTs created, from the operations
       ledger (`quotas_create` rows whose result carries the created body) --
       the one record of a row born on a project outside the list below;
    2. DELETE every job_queue row of job_type `quotas_operation` and every
       fabric_operations row of resource_type `quotas`, whatever its status
       (a pending operation would otherwise keep its row 423-locked through
       uq_fabric_operations_active, and a spent Idempotency-Key would replay
       into the next case);
    3. DELETE the quotas rows that are seeded (by uuid: whatever a PUT moved
       or changed, and a second row forged under a seeded uuid), that step 1
       found, or that sit on one of D5_QUOTA_PROJECT_UUIDS -- so nothing
       squats a seeded (project, resource_type, unit) when the re-insert
       meets `project_resource_type_unit`, and P2 is empty again;
    4. re-INSERT all 22 of D5_SEEDED_QUOTAS in table order;
    5. set service_tokens.last_used_at back to NULL on every token row (no
       seeder stamps one), and commit. The stamp is throttled
       (`static_tokens.record_managed_token_use` writes at most once per
       window), so a token left stamped makes the next case's request write
       nothing -- and a port that never stamps would then look the same.

    Nothing else moves: not a job or an operation of any other type (the
    saga and person_refresh rows of other worlds), not the quotas rows of a
    project a test created (a fresh project_uuid; the case that made it
    removes it), and not the TRL row (revoked_cm_tokens() owns it).
    Idempotent. Row ids are
    reassigned -- the sequence is not reset -- so a test must key on uuid,
    never on id; the (resource_type, id) tie order is reproduced because the
    re-insert follows table order, the two P1 rows first.
    """
    from sqlalchemy import text

    from swagger_server.response_code.quotas_operations import (
        OPERATION_TYPE_CREATE,
        OPERATIONS_RESOURCE_TYPE,
        QUOTAS_JOB_TYPE,
    )

    with flask_app.app_context():
        born = [
            row[0]
            for row in db.session.execute(
                text(
                    "SELECT result_json #>> '{response_body,results,0,uuid}'"
                    " FROM fabric_operations"
                    " WHERE resource_type = :resource_type AND operation_type = :create"
                ),
                {
                    "resource_type": OPERATIONS_RESOURCE_TYPE,
                    "create": OPERATION_TYPE_CREATE,
                },
            ).all()
            if row[0]
        ]
        db.session.execute(
            text("DELETE FROM job_queue WHERE job_type = :job_type"),
            {"job_type": QUOTAS_JOB_TYPE},
        )
        db.session.execute(
            text("DELETE FROM fabric_operations WHERE resource_type = :resource_type"),
            {"resource_type": OPERATIONS_RESOURCE_TYPE},
        )
        db.session.execute(
            text(
                "DELETE FROM quotas WHERE uuid = ANY(:uuids)"
                " OR project_uuid = ANY(:projects)"
            ),
            {"uuids": D5_SEEDED_QUOTA_UUIDS + born, "projects": D5_QUOTA_PROJECT_UUIDS},
        )
        _insert_quotas(db, D5_SEEDED_QUOTAS)
        db.session.execute(
            text(
                "UPDATE service_tokens SET last_used_at = NULL"
                " WHERE last_used_at IS NOT NULL"
            )
        )
        db.session.commit()


@contextmanager
def revoked_cm_tokens(db, flask_app, tokens):
    """INSERT the token-revocation-list row for the block, DELETE it on exit.

    `tokens` are the Credential Manager JWTs to revoke; the row holds their
    sha256 hex digests, which is what both stacks compare. This is the
    quotas probe's revoked-CM arm, kept OUT of seed_quotas_world on purpose:

    * a CM token is signed by a keypair the module generates per run, so
      there is no fixed digest a shared seeder could hold;
    * the TRL is read on every CM-token path of every ported domain, and the
      list fails OPEN when the row is absent -- the 17e storage tests run
      without one, their statement counts assume it, and the spike module's
      own TRL fixture asserts no row exists before it inserts its own. A
      globally seeded row breaks that assert and moves those counts.

    So, as with noprofile_people(): open it around the arms that need a
    revoked token and nowhere else. It refuses to stack on an existing row,
    and the delete is committed, so a failure inside the block still hands
    the world back without a TRL row.
    """
    import hashlib
    import json
    import os

    from swagger_server.database.models.tasktracker import TaskTimeoutTracker

    name = os.getenv("TRL_NAME")
    with flask_app.app_context():
        assert TaskTimeoutTracker.query.filter_by(name=name).one_or_none() is None, (
            "a TRL row already exists; revoked_cm_tokens() does not stack"
        )
        tracker = TaskTimeoutTracker()
        tracker.name = name
        tracker.description = "pilot fixture TRL row"
        tracker.uuid = "pilot-" + name
        tracker.timeout_in_seconds = 300
        tracker.value = json.dumps(
            [hashlib.sha256(token.encode("utf-8")).hexdigest() for token in tokens]
        )
        tracker.last_updated = datetime.now(UTC)
        db.session.add(tracker)
        db.session.commit()
    try:
        yield
    finally:
        with flask_app.app_context():
            db.session.rollback()
            TaskTimeoutTracker.query.filter_by(name=name).delete()
            db.session.commit()
