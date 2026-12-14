"""Async journey-tracker reader + legacy-exact serialization (17c-3).

Ported from response_code/journey_tracker_controller.py and
response_code/journey_tracker_utils.py. A pure read: the op's policy declares
every side effect false and the legacy handler makes no write.

**Dates reuse domain 1's parser rather than copying it again.** The legacy
journey handler's three-branch parse, its start-truthy / end-is-not-None
asymmetry, its 90-day check and both 400 strings are character-for-character
the metrics controller's, so `resolve_window` already reproduces them —
including a year-9999 start escaping as OverflowError to the router's 500.
A second copy would be two places for one wire contract to drift.

**Loader plan: three statements, not 1 + 2N.** Legacy runs the people query,
then per person one Organizations lookup and one FabricRoles query. Here:

1. people in the window, ``(updated desc, id desc)`` — the 17c-1 pin —
   with raiseload("*") so an accidental relationship touch is loud;
2. every role for those people, ordered ``(name, id)`` **by the database**;
3. every organization named by their FK set.

Roles are NOT loaded with selectinload(FabricPeople.roles), though the plan
named it. That relationship orders by ``id`` (17a-1), so it would need a
Python re-sort by name — and Python sorts by code point while PostgreSQL
sorts by the database collation. Production role names include
``Jupyterhub`` next to ``fabric-active-users``: code point puts the capital
first, en_US.utf8 does not. Sorting in SQL makes the port's order the legacy
query's order by construction, whatever the tier's collation.

Statements 2 and 3 key on id lists bound as ONE array parameter
(``= ANY($1)``), not an expanding IN: a wide window returns every person on
the tier, and an IN list costs one bind parameter per id against asyncpg's
32767 cap. They key on ids rather than repeating the window predicate, so a
person whose ``updated`` moves between statements keeps their roles.

The legacy per-row ``try/except`` that logs and DROPS a row is not
reproduced: its only statements are the two lookups above plus attribute
reads, and parity-cases §6 records no trigger on well-formed data. A failure
here surfaces as the endpoint's 500 instead of a silently shorter array.
"""

from collections import defaultdict

from sqlalchemy import ARRAY, Integer, any_, bindparam, select
from sqlalchemy.orm import raiseload

from fabric_api.services.core_api_metrics import resolve_window
from swagger_server.database.models.people import (
    FabricPeople,
    FabricRoles,
    Organizations,
)


def _ids_param(name, ids):
    return any_(bindparam(name, list(ids), type_=ARRAY(Integer)))


async def list_people(session, start_date, end_date) -> dict:
    s_date, e_date = resolve_window(start_date, end_date)
    people = (
        (
            await session.execute(
                select(FabricPeople)
                .where(FabricPeople.updated >= s_date, FabricPeople.updated <= e_date)
                .order_by(FabricPeople.updated.desc(), FabricPeople.id.desc())
                .options(raiseload("*"))
            )
        )
        .scalars()
        .all()
    )

    roles = defaultdict(list)
    orgs = {}
    if people:
        role_rows = await session.execute(
            select(FabricRoles.people_id, FabricRoles.name)
            .where(
                FabricRoles.people_id
                == _ids_param("people_ids", {p.id for p in people})
            )
            .order_by(FabricRoles.name, FabricRoles.id)
        )
        for people_id, name in role_rows:
            roles[people_id].append(name)

        org_ids = {p.org_affiliation for p in people if p.org_affiliation is not None}
        if org_ids:
            org_rows = await session.execute(
                select(Organizations.id, Organizations.organization).where(
                    Organizations.id == _ids_param("org_ids", org_ids)
                )
            )
            orgs = dict(org_rows.all())

    results = [
        {
            "active": p.active,
            "affiliation": orgs.get(p.org_affiliation),
            "deactivated_date": None,
            "email_address": p.preferred_email,
            "fabric_last_seen": str(p.updated),
            "fabric_registered_on": str(p.registered_on),
            "fabric_roles": roles.get(p.id, []),
            "fabric_uuid": p.uuid,
            "name": p.display_name,
        }
        for p in people
    ]
    return {
        "results": results,
        "size": len(results),
        "status": 200,
        "type": "journey_tracker_people",
    }
