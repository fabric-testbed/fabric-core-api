"""Async projects_uuid_get: the step-14b worst-case ORM spike.

Port of response_code/projects_controller.projects_uuid_get plus its helper
chain (get_project_membership, get_projects_personnel, get_profile_projects,
get_fabric_matrix, get_projects_storage, get_projects_quotas) with the
legacy's implicit lazy loading replaced by EXPLICIT eager plans:

* the legacy relies on lazy='subquery' junctions plus per-person preference
  N+1s (one SELECT per listed person), a per-storage requester lookup, and
  re-queries for profile/matrix/quotas;
* the pilot loads one selectinload plan per tier, batches the storage
  requester lookup into a single IN select, and keeps matrix/quotas as the
  same standalone queries the legacy issues.

Wire-parity quirks preserved (probe-captured):
* expires_on/created/modified serialize via str() -- a NULL expires_on
  becomes the string "None" in the authenticated tiers;
* the privileged branch requires is_creator/is_owner/is_member (or a
  facility role): a pure token holder or non-member lead gets the LIMITED
  branch with its preference gates and tags=[];
* membership is_owner/is_member/is_token_holder come from '<uuid>-po/-pm/-tk'
  role names; is_creator from the creators junction; is_lead from the lead FK.

Two behaviours the step-14 pilot DID preserve are corrected here and on the
legacy stack in the same change (W8, gate decision D7 -- they were latent
defects, not quirks, and are not inherited into this framework):
* the anonymous branch now checks is_public, and sets is_locked/
  review_required from the row instead of letting the ProjectsOne
  constructor defaults (false/true) reach the wire;
* _fabric_matrix joins through profiles_projects instead of comparing
  profiles_projects_id against the PROJECT id.
"""

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from swagger_server.database.models.people import FabricPeople
from swagger_server.database.models.profiles import (
    FabricProfilesProjects,
    ProfilesReferences,
)
from swagger_server.database.models.projects import FabricProjects
from swagger_server.database.models.quotas import FabricQuotas
from swagger_server.database.models.storage import FabricStorage


def _person_dict(person, show_email: bool) -> dict:
    return {
        "email": person.preferred_email if show_email else None,
        "name": person.display_name,
        "uuid": str(person.uuid),
    }


def _personnel(people) -> list:
    out = []
    for person in people:
        prefs = {p.key: p.value for p in person.preferences}
        out.append(_person_dict(person, prefs.get("show_email")))
    return out


def _profile_dict(profile, as_owner: bool) -> dict:
    prefs = {p.key: p.value for p in profile.preferences}
    if as_owner:
        return {
            "award_information": profile.award_information,
            "goals": profile.goals,
            "keywords": [k.keyword for k in profile.keywords],
            "notebooks": [],
            "preferences": prefs,
            "project_status": profile.project_status,
            "purpose": profile.purpose,
            "references": [
                {"description": r.description, "url": r.url} for r in profile.references
            ],
        }
    return {
        "award_information": profile.award_information
        if prefs.get("show_award_information")
        else None,
        "goals": profile.goals if prefs.get("show_goals") else None,
        "keywords": [k.keyword for k in profile.keywords]
        if prefs.get("show_keywords")
        else None,
        "notebooks": [] if prefs.get("show_notebooks") else None,
        "preferences": None,
        "project_status": profile.project_status
        if prefs.get("show_project_status")
        else None,
        "purpose": profile.purpose if prefs.get("show_purpose") else None,
        "references": [
            {"description": r.description, "url": r.url} for r in profile.references
        ]
        if prefs.get("show_references")
        else None,
    }


def _funding(project) -> list:
    return [
        {
            "agency": pf.agency,
            "agency_other": pf.agency_other,
            "award_amount": pf.award_amount,
            "award_number": pf.award_number,
            "directorate": pf.directorate,
        }
        for pf in project.project_funding
    ]


async def _fabric_matrix(session, project_id: int):
    # W8: join through profiles_projects (unique on projects_id) rather than
    # comparing profiles_projects_id against the PROJECT id. Kept as one
    # standalone query, matching the legacy shape.
    references = (
        await session.scalars(
            select(ProfilesReferences)
            .join(
                FabricProfilesProjects,
                ProfilesReferences.profiles_projects_id
                == FabricProfilesProjects.id,
            )
            .where(FabricProfilesProjects.projects_id == project_id)
        )
    ).all()
    for ref in references:
        if str(ref.description).casefold() == "fabric-matrix":
            return {"description": ref.description, "url": ref.url}
    return None


async def _quotas(session, project_uuid: str) -> list:
    rows = (
        await session.scalars(
            select(FabricQuotas)
            .where(FabricQuotas.project_uuid == project_uuid)
            .order_by("resource_type")
        )
    ).all()
    return [
        {
            "created_at": None,
            "project_uuid": None,
            "quota_limit": q.quota_limit,
            "quota_used": q.quota_used,
            "resource_type": q.resource_type.value,
            "resource_unit": q.resource_unit.value,
            "updated_at": None,
            "uuid": None,
        }
        for q in rows
    ]


async def _storage(session, project) -> list:
    requester_ids = {stg.requested_by_id for stg in project.project_storage}
    requesters = {}
    if requester_ids:
        rows = (
            await session.scalars(
                select(FabricPeople).where(FabricPeople.id.in_(requester_ids))
            )
        ).all()
        requesters = {p.id: str(p.uuid) for p in rows}
    return [
        {
            "active": stg.active,
            "created_on": str(stg.created),
            "expires_on": str(stg.expires_on),
            "project_name": project.name,
            "project_uuid": str(project.uuid),
            "requested_by_uuid": requesters.get(stg.requested_by_id),
            "site_list": [s.site for s in stg.sites],
            "uuid": str(stg.uuid),
            "volume_name": stg.volume_name,
            "volume_size_gb": stg.volume_size_gb,
        }
        for stg in project.project_storage
    ]


def _membership(project, identity) -> dict:
    person = identity.person
    return {
        "is_creator": person is not None
        and any(p.id == person.id for p in project.project_creators),
        "is_lead": person is not None
        and str(project.project_lead.uuid) == str(person.uuid),
        "is_member": str(project.uuid) + "-pm" in identity.role_names,
        "is_owner": str(project.uuid) + "-po" in identity.role_names,
        "is_token_holder": str(project.uuid) + "-tk" in identity.role_names,
    }


def _base_project_one() -> dict:
    """ProjectsOne with its constructor defaults.

    Still the starting point for both tiers, but the anonymous branch now
    overwrites is_locked/review_required from the row (W8) instead of letting
    these defaults stand in for state.
    """
    return {
        "active": True,
        "communities": None,
        "created": None,
        "description": None,
        "expires_on": None,
        "fabric_matrix": None,
        "facility": None,
        "is_locked": False,
        "is_public": True,
        "memberships": None,
        "modified": None,
        "name": None,
        "preferences": None,
        "profile": None,
        "project_creators": None,
        "project_funding": None,
        "project_lead": None,
        "project_members": None,
        "project_owners": None,
        "project_storage": None,
        "project_type": None,
        "quotas": None,
        "retired_date": None,
        "review_required": True,
        "tags": None,
        "token_holders": None,
        "topics": None,
        "uuid": None,
    }


_ANONYMOUS_LOAD = (
    selectinload(FabricProjects.communities),
    selectinload(FabricProjects.project_funding),
)

_AUTHENTICATED_LOAD = _ANONYMOUS_LOAD + (
    selectinload(FabricProjects.topics),
    selectinload(FabricProjects.tags),
    selectinload(FabricProjects.preferences),
    selectinload(FabricProjects.project_lead).selectinload(FabricPeople.preferences),
    selectinload(FabricProjects.project_creators).selectinload(
        FabricPeople.preferences
    ),
    selectinload(FabricProjects.project_members).selectinload(FabricPeople.preferences),
    selectinload(FabricProjects.project_owners).selectinload(FabricPeople.preferences),
    selectinload(FabricProjects.token_holders).selectinload(FabricPeople.preferences),
    selectinload(FabricProjects.project_storage).selectinload(FabricStorage.sites),
    selectinload(FabricProjects.profile).options(
        selectinload(FabricProfilesProjects.preferences),
        selectinload(FabricProfilesProjects.keywords),
        selectinload(FabricProfilesProjects.references),
    ),
)


class ProjectForbidden(Exception):
    def __init__(self, details: str):
        self.details = details


async def get_project_details(session, uuid: str, identity) -> dict:
    """Return the ProjectsDetails envelope, or None (404). Raises
    ProjectForbidden for the three 403 contracts: inactive user, authenticated
    non-member on a private project, and anonymous on a private project."""
    if not identity.is_anonymous and not identity.active:
        raise ProjectForbidden(
            "User: '{0}' is not registered as an active FABRIC user".format(
                identity.display_name
            )
        )

    load = _ANONYMOUS_LOAD if identity.is_anonymous else _AUTHENTICATED_LOAD
    project = await session.scalar(
        select(FabricProjects).where(FabricProjects.uuid == uuid).options(*load)
    )
    if project is None:
        return None

    one = _base_project_one()
    if not identity.is_anonymous:
        membership = _membership(project, identity)
        one["active"] = bool(project.active)
        one["communities"] = [c.community for c in project.communities]
        one["created"] = str(project.created)
        one["description"] = project.description
        one["expires_on"] = str(project.expires_on)
        one["fabric_matrix"] = await _fabric_matrix(session, project.id)
        one["facility"] = project.facility
        one["is_locked"] = project.is_locked
        one["is_public"] = project.is_public
        one["memberships"] = membership
        one["name"] = project.name
        one["project_funding"] = _funding(project)
        one["project_lead"] = _personnel([project.project_lead])[0]
        one["project_type"] = project.project_type.name
        one["retired_date"] = (
            str(project.retired_date) if project.retired_date else None
        )
        one["review_required"] = bool(project.review_required)
        one["topics"] = [t.topic for t in project.topics]
        one["uuid"] = project.uuid
        privileged = (
            membership["is_creator"]
            or membership["is_owner"]
            or membership["is_member"]
            or identity.is_facility_operator()
            or identity.is_facility_viewer()
            or identity.is_project_admin()
        )
        as_owner = membership["is_creator"] or membership["is_owner"]
        if privileged:
            one["active"] = project.active
            one["modified"] = str(project.modified)
            one["preferences"] = {p.key: p.value for p in project.preferences}
            one["profile"] = _profile_dict(project.profile, as_owner=as_owner)
            one["project_creators"] = _personnel(project.project_creators)
            one["project_members"] = _personnel(project.project_members)
            one["project_owners"] = _personnel(project.project_owners)
            one["project_storage"] = await _storage(session, project)
            one["quotas"] = await _quotas(session, project.uuid)
            one["tags"] = [t.tag for t in project.tags]
            one["token_holders"] = _personnel(project.token_holders)
        else:
            if not project.is_public:
                raise ProjectForbidden(
                    "User: '{0}' does not have access to this private project".format(
                        identity.display_name
                    )
                )
            project_prefs = {p.key: p.value for p in project.preferences}
            one["active"] = project.active
            one["modified"] = str(project.modified)
            one["profile"] = (
                _profile_dict(project.profile, as_owner=as_owner)
                if project_prefs.get("show_profile")
                else None
            )
            one["project_creators"] = _personnel(project.project_creators)
            one["project_members"] = (
                _personnel(project.project_members)
                if project_prefs.get("show_project_members")
                else None
            )
            one["project_owners"] = (
                _personnel(project.project_owners)
                if project_prefs.get("show_project_owners")
                else None
            )
            one["tags"] = []
    else:
        # W8: a private project is not disclosed to an unauthenticated caller.
        # Mirrors the authenticated non-member branch above, which already
        # raises for the same condition.
        if not project.is_public:
            raise ProjectForbidden(
                "Anonymous user does not have access to this private project"
            )
        one["active"] = bool(project.active)
        one["communities"] = [c.community for c in project.communities]
        one["description"] = project.description
        one["fabric_matrix"] = await _fabric_matrix(session, project.id)
        one["is_locked"] = bool(project.is_locked)
        one["is_public"] = project.is_public
        one["name"] = project.name
        one["project_funding"] = _funding(project)
        one["project_type"] = project.project_type.name
        one["review_required"] = bool(project.review_required)
        one["uuid"] = project.uuid

    return {
        "results": [one],
        "size": 1,
        "status": 200,
        "type": "projects.details",
    }
