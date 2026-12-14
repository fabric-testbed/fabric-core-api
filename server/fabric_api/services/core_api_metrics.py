"""Async core-api-metrics readers + legacy-exact serialization (17a-3).

Ported from response_code/core_api_metrics_controller.py and
response_code/core_api_utils.py. All eight operations are reads: step 13
removed the last GET side effect, and the overview row is written only by the
worker's core_api_metrics task, the db_version_updates backfill, and the admin
run-now dispatch — never on a request path.

**The date parser is copied verbatim, deliberately.** The 400 body embeds the
raw CPython exception from `datetime.fromisoformat` / `datetime.strptime`, so
byte parity comes from running the same stdlib call on the same input, not
from reimplementing the intent. Measured against the live Connexion arm on
alpha-6 2026-09-05 (docs/step17-17a-parity-cases.md §3):

    '2026-09-01'                -> time data '2026-09-01+0000' does not match
                                   format '%Y-%m-%d %H:%M:%S%z'
    '2026-09-01 16:20:15-05:00' -> unconverted data remains: +0000
    '2026-13-01 00:00:00+00:00' -> month must be in 1..12
    'garbage+00:00'             -> Invalid isoformat string: 'garbage+00:00'

A NEGATIVE utc offset is rejected because TZISO requires a literal '+', so
-05:00 falls through to the no-timezone branch and collides with the appended
+0000. That is a quirk on a parameter documented as free-form, and it ships.

Loader plans are explicit because any lazy='select' relationship touched after
an await raises MissingGreenlet. Two are worth naming:

* ``list_projects`` uses raiseload("*"). FabricProjects declares FIVE
  lazy='subquery' collections, so the legacy list emits SIX statements to read
  five scalar columns — the cleanest W13 demonstration in the API. The
  wildcard is what overrides a mapper-level eager load, and raiseload turns an
  accidental relationship touch into a loud error rather than a MissingGreenlet
  traceback.
* ``list_people`` chains selectinload(profile).selectinload(other_identities),
  taking the legacy 1+2N to 3 statements.

``list_people`` also reads ``p.profile.other_identities`` with no None guard,
exactly as legacy does: a profile-less person raises inside the handler and
becomes a 500 for the whole endpoint. Measured 2026-09-05, no tier has one
(3312/3312 on uis), so this preserves behaviour rather than papering over it.
"""

import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import raiseload, selectinload

from swagger_server.database.models.core_api_metrics import (
    CoreApiEvents,
    CoreApiMetrics,
    EnumCoreApiMetricsTypes,
    EnumEvents,
    EnumEventTypes,
)
from swagger_server.database.models.people import FabricPeople, Organizations
from swagger_server.database.models.profiles import FabricProfilesPeople
from swagger_server.database.models.projects import FabricProjects

# copied verbatim from core_api_metrics_controller.py:17-18
TZISO = r"^.+\+[\d]{2}:[\d]{2}$"
TZPYTHON = r"^.+\+[\d]{4}$"

_ADD_EVENTS = (
    EnumEvents.project_add_creator.name,
    EnumEvents.project_add_member.name,
    EnumEvents.project_add_owner.name,
    EnumEvents.project_add_tokenholder.name,
)
_REMOVE_EVENTS = (
    EnumEvents.project_remove_creator.name,
    EnumEvents.project_remove_member.name,
    EnumEvents.project_remove_owner.name,
    EnumEvents.project_remove_tokenholder.name,
)


class MetricsBadRequest(Exception):
    """A legacy cors_400: carries the details string verbatim."""

    def __init__(self, details: str):
        super().__init__(details)
        self.details = details


def _parse_stamp(raw: str) -> datetime:
    """The three-branch parse from core_api_metrics_controller.py:52-84."""
    raw = str(raw).strip()
    if re.match(TZISO, raw) is not None:
        parsed = datetime.fromisoformat(raw)
    elif re.match(TZPYTHON, raw) is not None:
        parsed = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S%z")
    else:
        parsed = datetime.strptime(raw + "+0000", "%Y-%m-%d %H:%M:%S%z")
    return parsed.astimezone(timezone.utc)


def resolve_window(start_date, end_date):
    """(s_date, e_date), or raise MetricsBadRequest with the legacy details.

    Reproduces the omitted-vs-empty asymmetry exactly: start_date is tested
    with a truthiness check and end_date with `is not None`, so an empty
    string is OMITTED for one and PARSED (and rejected) for the other.
    """
    try:
        if start_date:
            s_date = _parse_stamp(start_date)
        else:
            s_date = datetime.now(timezone.utc)
        if end_date is not None:
            e_date = _parse_stamp(end_date)
        else:
            e_date = datetime.now(timezone.utc)
    except ValueError as exc:
        raise MetricsBadRequest(
            "Exception: start_date / end_date: {0}".format(exc)
        ) from exc
    # OverflowError is NOT a ValueError, so a year-9999 start_date escapes to
    # the router's 500 handler exactly as it does on Connexion. Live defect,
    # filed not fixed: a status change is a wire change.
    if s_date + timedelta(days=90) < e_date:
        raise MetricsBadRequest(
            "Invalid Date Range: start_date --> end_date: range exceeds 90 days"
        )
    return s_date, e_date


def event_type_filter(event_type):
    """'all' (or anything unrecognised) widens to both, exactly as legacy."""
    if event_type == EnumEventTypes.people.name:
        return [EnumEventTypes.people.name]
    if event_type == EnumEventTypes.projects.name:
        return [EnumEventTypes.projects.name]
    return [EnumEventTypes.people.name, EnumEventTypes.projects.name]


def _serialize_event(row) -> dict:
    return {
        "event": row.event.name,
        "event_date": str(row.event_date),
        "event_triggered_by": row.event_triggered_by,
        "event_type": row.event_type.name,
        "people_uuid": row.people_uuid,
        "project_is_public": row.project_is_public,
        "project_uuid": row.project_uuid,
    }


def _fold_memberships(rows) -> list:
    """The add/remove fold from core_api_utils.py:110-141.

    A remove attaches to the FIRST unmatched add by list position, matching on
    (people_uuid, project_uuid, membership_type). An unmatched remove is
    logged and appended nowhere, so it must not reach the results array.
    """
    events = []
    for row in rows:
        name = row.event.name
        if name in _ADD_EVENTS:
            events.append(
                {
                    "added_by": row.event_triggered_by,
                    "added_date": str(row.event_date),
                    "membership_type": name.replace("project_add_", ""),
                    "people_uuid": row.people_uuid,
                    "project_uuid": row.project_uuid,
                    "removed_by": None,
                    "removed_date": None,
                }
            )
        elif name in _REMOVE_EVENTS:
            membership_type = name.replace("project_remove_", "")
            for item in events:
                if (
                    item["people_uuid"] == row.people_uuid
                    and item["project_uuid"] == row.project_uuid
                    and item["membership_type"] == membership_type
                    and not item["removed_by"]
                    and not item["removed_date"]
                ):
                    item["removed_by"] = row.event_triggered_by
                    item["removed_date"] = str(row.event_date)
                    break
    return events


def _envelope(results, type_name) -> dict:
    return {
        "results": results,
        "size": len(results),
        "status": 200,
        "type": type_name,
    }


# --- the eight operations --------------------------------------------------


async def get_overview(session) -> dict:
    row = (
        await session.execute(
            select(CoreApiMetrics).where(
                CoreApiMetrics.metrics_type == EnumCoreApiMetricsTypes.overview.name
            )
        )
    ).scalar_one_or_none()
    if row is None:
        results = []
    elif isinstance(row.json_data, list):
        results = row.json_data
    else:
        results = [row.json_data]
    return _envelope(results, "core_api_metrics.overview")


async def list_events(session, event_type, start_date, end_date) -> dict:
    s_date, e_date = resolve_window(start_date, end_date)
    rows = (
        (
            await session.execute(
                select(CoreApiEvents)
                .where(
                    CoreApiEvents.event_date >= s_date,
                    CoreApiEvents.event_date <= e_date,
                    CoreApiEvents.event_type.in_(event_type_filter(event_type)),
                )
                .order_by(CoreApiEvents.event_date.asc(), CoreApiEvents.id.asc())
            )
        )
        .scalars()
        .all()
    )
    return _envelope([_serialize_event(r) for r in rows], "core_api_metrics.events")


async def list_people_memberships(session, uuid) -> dict:
    rows = (
        (
            await session.execute(
                select(CoreApiEvents)
                .where(CoreApiEvents.people_uuid == uuid)
                .order_by(CoreApiEvents.event_date.asc(), CoreApiEvents.id.asc())
            )
        )
        .scalars()
        .all()
    )
    return _envelope(_fold_memberships(rows), "core_api_metrics.people_events_by_uuid")


async def list_project_memberships(session, uuid) -> dict:
    rows = (
        (
            await session.execute(
                select(CoreApiEvents)
                .where(CoreApiEvents.project_uuid == uuid)
                .order_by(CoreApiEvents.event_date.asc(), CoreApiEvents.id.asc())
            )
        )
        .scalars()
        .all()
    )
    # NOTE the legacy type string is singular: 'project_events_by_uuid'
    return _envelope(_fold_memberships(rows), "core_api_metrics.project_events_by_uuid")


def _identities(profile):
    google_scholar = None
    scopus = None
    for row in profile.other_identities:
        if row.type == "google_scholar":
            google_scholar = row.identity
        if row.type == "scopus":
            scopus = row.identity
    return google_scholar, scopus


async def list_people(session) -> dict:
    rows = (
        (
            await session.execute(
                select(FabricPeople)
                .order_by(FabricPeople.uuid)
                .options(
                    selectinload(FabricPeople.profile).selectinload(
                        FabricProfilesPeople.other_identities
                    )
                )
            )
        )
        .scalars()
        .all()
    )
    results = []
    for person in rows:
        google_scholar, scopus = _identities(person.profile)
        results.append(
            {
                "active": bool(person.active),
                "bastion_login": person.bastion_login,
                "google_scholar": google_scholar,
                "last_updated": str(person.modified),
                "scopus": scopus,
                "uuid": str(person.uuid),
            }
        )
    return _envelope(results, "core_api_metrics.people")


async def get_person(session, uuid):
    """None when no such person — the router renders the legacy 404."""
    person = (
        await session.execute(
            select(FabricPeople)
            .where(FabricPeople.uuid == uuid)
            .options(
                selectinload(FabricPeople.profile).selectinload(
                    FabricProfilesPeople.other_identities
                ),
                selectinload(FabricPeople.roles),
            )
        )
    ).scalar_one_or_none()
    if person is None:
        return None
    google_scholar, scopus = _identities(person.profile)
    roles = [{"name": r.name, "description": r.description} for r in person.roles]
    roles = sorted(roles, key=lambda d: (d.get("name")).casefold())
    organization = (
        await session.execute(
            select(Organizations).where(Organizations.id == person.org_affiliation)
        )
    ).scalar_one_or_none()
    result = {
        "active": bool(person.active),
        "affiliation": getattr(organization, "organization", None),
        "bastion_login": person.bastion_login,
        "email": person.preferred_email,
        "google_scholar": google_scholar,
        "last_updated": str(person.updated),
        "name": person.display_name,
        "registered_on": str(person.registered_on),
        "roles": roles,
        "scopus": scopus,
        "uuid": str(person.uuid),
    }
    return _envelope([result], "core_api_metrics.people_one")


async def list_projects(session) -> dict:
    rows = (
        (
            await session.execute(
                select(FabricProjects)
                .order_by(FabricProjects.uuid)
                .options(raiseload("*"))
            )
        )
        .scalars()
        .all()
    )
    results = [
        {
            "active": bool(p.active),
            "last_updated": str(p.modified),
            # the shipped typo, this operation and projects-details only
            "project_is_pubic": bool(p.is_public),
            "project_type": p.project_type.name,
            "uuid": str(p.uuid),
        }
        for p in rows
    ]
    return _envelope(results, "core_api_metrics.projects")


async def get_project(session, uuid):
    """None when no such project — the router renders the legacy 404."""
    project = (
        await session.execute(
            select(FabricProjects)
            .where(FabricProjects.uuid == uuid)
            .options(
                selectinload(FabricProjects.communities),
                selectinload(FabricProjects.project_creators),
                selectinload(FabricProjects.project_members),
                selectinload(FabricProjects.project_owners),
                selectinload(FabricProjects.project_storage),
                selectinload(FabricProjects.tags),
                selectinload(FabricProjects.token_holders),
            )
        )
    ).scalar_one_or_none()
    if project is None:
        return None
    result = {
        "active": bool(project.active),
        "communities": [c.community for c in project.communities],
        "created_date": str(project.created),
        "expires_on": str(project.expires_on),
        "last_updated": str(project.modified),
        "name": project.name,
        "project_is_pubic": bool(project.is_public),
        "project_creators": [p.uuid for p in project.project_creators],
        "project_members": [p.uuid for p in project.project_members],
        "project_owners": [p.uuid for p in project.project_owners],
        "project_type": project.project_type.name,
        # NULL retired_date is dropped by delete_none; expires_on is NOT
        # guarded the same way, so a NULL there renders the literal "None"
        "retired_date": str(project.retired_date) if project.retired_date else None,
        "storage": [s.uuid for s in project.project_storage],
        "tags": [t.tag for t in project.tags],
        "token_holders": [p.uuid for p in project.token_holders],
        "uuid": str(project.uuid),
    }
    return _envelope([result], "core_api_metrics.projects_one")
