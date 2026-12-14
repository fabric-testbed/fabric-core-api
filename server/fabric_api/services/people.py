"""Async people readers + legacy-exact serialization (step 17 domain 3, 17d-3).

Ported from response_code/people_controller.py, people_utils.py
(get_people_roles_as_self/other), profiles_utils.py (get_profile_people and
its two array helpers), sshkeys_utils.py (sshkeys_from_fab_person) and
response_utils.py (CoreApiOptions). The import fence forbids
``response_code.*``, so every helper is re-implemented from the models; the
option lists are read from the SAME json_data files the legacy package loads
at import (``swagger_server/response_code/json_data``), so the two stacks
cannot disagree on an option while both are live.

Pure reads: every op's policy declares all three side effects false and no
legacy handler writes.

**Loader plans** (docs/step17-17d-parity-cases.md §8 has the legacy counts):

* ``list_people`` -- legacy is 2N + 5 (a FabricPeople re-fetch by uuid and a
  preferences load per row). Here: the page (one statement, preferences
  selectinloaded = two), plus the count. Three statements at any ``limit``.
* ``get_person`` -- legacy full view is 15-16, the other view of a person
  with three project roles **32** (one FabricProjects lookup per
  ``-pm/-po/-tk`` role). Here: the person with every collection the two
  views read eager-loaded, one Organizations lookup, and -- other view only
  -- ONE FabricProjects statement over the set of project uuids named by the
  roles. Bounded, independent of the role count.
* ``services_auth`` -- the caller's subs (one), the target through its sub
  with roles (two). Legacy is three as well.

**Quirks reproduced on purpose** (W8 precedent: record, do not fix in parity;
each is filed from the 17d-0 list):

* ``people_get`` pages are truncated to a page boundary --
  ``page = int((offset + limit) / limit)`` and ``OFFSET (page - 1) * limit``
  -- while ``offset`` and the ``next``/``prev`` links use the RAW offset, so
  ``offset=3&limit=5`` serves rows 1-5 and links to ``offset=8``.
* the ilike arm wraps ``search`` in ``%...%`` with NO escaping: ``%`` and
  ``_`` in the term are wildcards; the exact arm is lower-cased equality on
  five columns including ``uuid``, while the ilike arm's ``uuid == search``
  is case-sensitive.
* ``links`` embed ``search`` un-encoded and never carry ``exact_match``.
* a row whose person has NO ``show_email`` preference row is a 500 for every
  caller who is not facility operator/viewer (legacy reads
  ``prefs.__getattribute__('show_email')`` on a codegen model with no
  attributes); reproduced as ``_LegacyPreferenceMissing`` so the router's
  500 path renders the same sanitized body.
* an inactive TARGET is served by ``get_person`` (only the caller is gated);
  ``affiliation`` is the literal ``"Unknown"`` when the FK is NULL or
  dangling; the full view 500s on a person with no profile row, the other
  view only when the target's ``show_profile`` is truthy; ``as_self=true`` on
  someone else's uuid silently falls to the other view.
* ``email_addresses`` is the first-occurrence dedupe in ``EmailAddresses.id``
  order (the 17d-1 pin, ``dict.fromkeys``); every other nested collection is
  in id order through the relationship ``order_by`` 17d-1 added; roles are
  a stable sort by ``name.casefold()`` over the id-ordered relationship.
"""

import json
import math
import os

from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

import swagger_server
from swagger_server.database.models.people import (
    FabricPeople,
    Organizations,
    UserSubjectIdentifiers,
)
from swagger_server.database.models.profiles import FabricProfilesPeople
from swagger_server.database.models.projects import FabricProjects
from swagger_server.database.models.sshkeys import EnumSshKeyStatus, EnumSshKeyTypes

from fabric_api import config

# --- option lists -----------------------------------------------------------

_JSON_DATA_DIR = os.path.join(
    os.path.dirname(os.path.abspath(swagger_server.__file__)),
    "response_code",
    "json_data",
)


class OptionList:
    """The read-only half of response_code.response_utils.CoreApiOptions."""

    def __init__(self, file_name: str):
        with open(os.path.join(_JSON_DATA_DIR, file_name)) as fh:
            data = json.load(fh)
        self.name = data["name"]
        self.options = sorted(data["key_value_pairs"].keys(), key=lambda s: s.casefold())

    def results(self, search) -> list:
        if search:
            return [o for o in self.options if search.casefold() in o.casefold()]
        return list(self.options)

    def envelope(self, search) -> dict:
        results = self.results(search)
        return {
            "results": results,
            "size": len(results),
            "status": 200,
            "type": self.name,
        }


PEOPLE_PREFERENCES = OptionList("people_preferences.json")
PEOPLE_PROFILE_OTHER_IDENTITY_TYPES = OptionList("people_profile_other_identity_types.json")
PEOPLE_PROFILE_PERSONALPAGE_TYPES = OptionList("people_profile_personal_page_types.json")
PEOPLE_PROFILE_PREFERENCES = OptionList("people_profile_preferences.json")


# --- shared serialization ---------------------------------------------------


class _LegacyPreferenceMissing(AttributeError):
    """The legacy people_get 500: a listed person with no show_email row."""


def _prefs(rows) -> dict:
    return {p.key: p.value for p in rows}


def _roles_as_self(roles) -> list:
    out = [{"name": r.name, "description": r.description} for r in roles]
    return sorted(out, key=lambda d: (d.get("name")).casefold())


def _roles_as_other(roles, public_project_uuids) -> list:
    """Global roles pass; project roles only when their project is public.

    `public_project_uuids` is the set of uuids among the roles' projects
    whose row exists AND is_public -- a missing project drops the role, as
    legacy's `fab_project and fab_project.is_public` does.
    """
    out = []
    for r in roles:
        if r.name[-3:] in ["-pm", "-po", "-tk"]:
            if r.name[0:-3] in public_project_uuids:
                out.append({"name": r.name, "description": r.description})
        else:
            out.append({"name": r.name, "description": r.description})
    return sorted(out, key=lambda d: (d.get("name")).casefold())


def _sshkeys(person, is_self: bool) -> list:
    """sshkeys_from_fab_person: sliver active to anyone; + bastion active to self."""
    key_types = [EnumSshKeyTypes.sliver]
    key_status = [EnumSshKeyStatus.active]
    if is_self:
        key_types.append(EnumSshKeyTypes.bastion)
    out = []
    for k in person.sshkeys:
        if k.fabric_key_type in key_types and k.status in key_status:
            out.append(
                {
                    "comment": k.comment,
                    "created_on": str(k.created),
                    "deactivated_on": str(k.deactivated_on) if k.deactivated_on else None,
                    "deactivated_reason": k.deactivated_reason,
                    "description": k.description,
                    "expires_on": str(k.expires_on),
                    "fabric_key_type": k.fabric_key_type.name,
                    "fingerprint": k.fingerprint,
                    "public_key": k.public_key,
                    "ssh_key_type": k.ssh_key_type,
                    "uuid": str(k.uuid),
                }
            )
    return out


def _other_identities(profile) -> list:
    return [{"identity": oi.identity, "type": oi.type} for oi in profile.other_identities]


def _personal_pages(profile) -> list:
    return [{"url": p.url, "type": p.type} for p in profile.personal_pages]


def _profile(profile, as_self: bool) -> dict:
    """get_profile_people. `profile` is the loaded row; the CALLER decides
    whether a None profile is reachable (it raises, as legacy's
    `fab_person.profile.id` does)."""
    prefs = _prefs(profile.preferences)
    if as_self:
        return {
            "bio": profile.bio,
            "cv": profile.cv,
            "job": profile.job,
            "other_identities": _other_identities(profile),
            "personal_pages": _personal_pages(profile),
            "preferences": prefs,
            "pronouns": profile.pronouns,
            "website": profile.website,
        }
    return {
        "bio": profile.bio if prefs.get("show_bio") else None,
        "cv": profile.cv if prefs.get("show_cv") else None,
        "job": profile.job if prefs.get("show_job") else None,
        "other_identities": _other_identities(profile)
        if prefs.get("show_other_identities")
        else None,
        "personal_pages": _personal_pages(profile)
        if prefs.get("show_personal_pages")
        else None,
        "preferences": None,
        "pronouns": profile.pronouns if prefs.get("show_pronouns") else None,
        "website": profile.website if prefs.get("show_website") else None,
    }


def _privileged(identity) -> bool:
    return identity.is_facility_operator() or identity.is_facility_viewer()


# --- people_get -------------------------------------------------------------


def _people_filters(search, exact_match):
    active = FabricPeople.active.is_(True)
    if not search:
        return [active]
    if exact_match:
        term = func.lower(search)
        return [
            active,
            (func.lower(FabricPeople.display_name) == term)
            | (func.lower(FabricPeople.oidc_claim_family_name) == term)
            | (func.lower(FabricPeople.oidc_claim_given_name) == term)
            | (func.lower(FabricPeople.preferred_email) == term)
            | (func.lower(FabricPeople.uuid) == term),
        ]
    pattern = "%" + search + "%"
    return [
        active,
        (FabricPeople.display_name.ilike(pattern))
        | (FabricPeople.oidc_claim_family_name.ilike(pattern))
        | (FabricPeople.oidc_claim_given_name.ilike(pattern))
        | (FabricPeople.preferred_email.ilike(pattern))
        | (FabricPeople.uuid == search),
    ]


async def list_people(session, identity, search, exact_match, offset, limit) -> dict:
    filters = _people_filters(search, exact_match)
    page = int((offset + limit) / limit)
    items = (
        (
            await session.execute(
                select(FabricPeople)
                .where(*filters)
                .order_by(FabricPeople.display_name, FabricPeople.id)
                .limit(limit)
                .offset((page - 1) * limit)
                .options(selectinload(FabricPeople.preferences))
            )
        )
        .scalars()
        .all()
    )
    total = (
        await session.scalar(select(func.count()).select_from(FabricPeople).where(*filters))
    ) or 0

    privileged = _privileged(identity)
    results = []
    for item in items:
        if privileged:
            email = item.preferred_email
        else:
            prefs = _prefs(item.preferences)
            if "show_email" not in prefs:
                raise _LegacyPreferenceMissing(
                    "'Preferences' object has no attribute 'show_email'"
                )
            email = item.preferred_email if prefs["show_email"] else None
        results.append({"email": email, "name": item.display_name, "uuid": str(item.uuid)})

    pages = math.ceil(total / limit) if limit else 0
    has_next = page < pages
    has_prev = page > 1
    server_url = config.server_url()
    base = (
        "{0}/people?".format(server_url)
        if not search
        else "{0}/people?search={1}&".format(server_url, search)
    )
    url_offset_limit = "{0}offset={1}&limit={2}"
    links = {
        "first": url_offset_limit.format(base, 0, limit) if pages > 0 else None,
        "last": url_offset_limit.format(base, int((pages - 1) * limit), limit)
        if pages > 0
        else None,
        "next": url_offset_limit.format(base, int(offset + limit), limit)
        if has_next
        else None,
        "prev": url_offset_limit.format(base, int(offset - limit), limit)
        if has_prev
        else None,
    }
    return {
        "limit": limit,
        "links": links,
        "offset": offset,
        "results": results,
        "size": len(results),
        "status": 200,
        "total": total,
        "type": "people",
    }


# --- people_uuid_get --------------------------------------------------------

_PERSON_LOAD = (
    selectinload(FabricPeople.email_addresses),
    selectinload(FabricPeople.preferences),
    selectinload(FabricPeople.roles),
    selectinload(FabricPeople.sshkeys),
    selectinload(FabricPeople.user_org_affiliations),
    selectinload(FabricPeople.user_sub_identities),
    selectinload(FabricPeople.profile).options(
        selectinload(FabricProfilesPeople.other_identities),
        selectinload(FabricProfilesPeople.personal_pages),
        selectinload(FabricProfilesPeople.preferences),
    ),
)


async def _affiliation(session, person) -> str:
    """Organizations.organization through the FK, else the literal 'Unknown'
    (legacy catches the AttributeError on `one_or_none().organization`)."""
    if person.org_affiliation is None:
        return "Unknown"
    organization = (
        await session.execute(
            select(Organizations.organization).where(
                Organizations.id == person.org_affiliation
            )
        )
    ).scalar_one_or_none()
    return organization if organization is not None else "Unknown"


async def _public_project_uuids(session, roles) -> set:
    wanted = {r.name[0:-3] for r in roles if r.name[-3:] in ["-pm", "-po", "-tk"]}
    if not wanted:
        return set()
    rows = await session.execute(
        select(FabricProjects.uuid).where(
            FabricProjects.uuid.in_(sorted(wanted)), FabricProjects.is_public.is_(True)
        )
    )
    return {uuid for (uuid,) in rows}


# swagger_server/models/people_one.py PeopleOne.__init__: every attribute
# defaults to None except project_lead_approved (False). Pinned against the
# model by test_people_one_defaults_match_the_legacy_model.
_PEOPLE_ONE_DEFAULTS = {
    "active": None,
    "affiliation": None,
    "bastion_login": None,
    "cilogon_email": None,
    "cilogon_family_name": None,
    "cilogon_given_name": None,
    "cilogon_id": None,
    "cilogon_name": None,
    "email": None,
    "email_addresses": None,
    "eppn": None,
    "fabric_id": None,
    "gecos": None,
    "name": None,
    "preferences": None,
    "profile": None,
    "project_lead_approved": False,
    "receive_promotional_email": None,
    "registered_on": None,
    "roles": None,
    "sshkeys": None,
    "user_sub_identities": None,
    "user_org_affiliations": None,
    "uuid": None,
}


async def get_person(session, identity, uuid, as_self):
    """None when no such person -- the router renders the legacy 404."""
    person = (
        await session.execute(
            select(FabricPeople).where(FabricPeople.uuid == uuid).options(*_PERSON_LOAD)
        )
    ).scalar_one_or_none()
    if person is None:
        return None

    # Every PeopleOne attribute, at its codegen default: legacy's to_dict()
    # emits all of them, so at CORE_API_JSON_RESPONSE_INDENT != 0 (every tier)
    # the other view carries each field it never assigns as an explicit null.
    # Indent 0 runs delete_none and the nulls vanish -- which is why an
    # indent-0-only A/B could not see this.
    one = dict(_PEOPLE_ONE_DEFAULTS)
    one.update(
        {
            "active": person.active,
            "affiliation": await _affiliation(session, person),
            "name": person.display_name,
            "registered_on": str(person.registered_on),
            "user_org_affiliations": [a.affiliation for a in person.user_org_affiliations],
            "uuid": person.uuid,
        }
    )
    full_view = (as_self and identity.person_uuid == uuid) or _privileged(identity)
    if full_view:
        one.update(
            {
                "bastion_login": person.bastion_login,
                "cilogon_email": person.oidc_claim_email,
                "cilogon_family_name": person.oidc_claim_family_name,
                "cilogon_given_name": person.oidc_claim_given_name,
                "cilogon_id": person.oidc_claim_sub,
                "cilogon_name": person.oidc_claim_name,
                "email": person.preferred_email,
                "email_addresses": list(dict.fromkeys(e.email for e in person.email_addresses)),
                "eppn": person.eppn,
                "fabric_id": person.fabric_id,
                "gecos": person.gecos,
                "preferences": _prefs(person.preferences),
                # legacy: fab_person.profile.id on a person with no profile row
                "profile": _profile(person.profile, as_self=True),
                "project_lead_approved": person.project_lead_approved,
                "receive_promotional_email": person.receive_promotional_email,
                "roles": _roles_as_self(person.roles),
                "sshkeys": _sshkeys(person, is_self=True),
                "user_sub_identities": [i.sub for i in person.user_sub_identities],
            }
        )
    else:
        prefs = _prefs(person.preferences)
        roles = None
        if prefs.get("show_roles"):
            roles = _roles_as_other(
                person.roles, await _public_project_uuids(session, person.roles)
            )
        one.update(
            {
                "email": person.preferred_email if prefs.get("show_email") else None,
                "eppn": person.eppn if prefs.get("show_eppn") else None,
                "profile": _profile(person.profile, as_self=False)
                if prefs.get("show_profile")
                else None,
                "roles": roles,
                "sshkeys": _sshkeys(person, is_self=False)
                if prefs.get("show_sshkeys")
                else None,
            }
        )
    return {"results": [one], "size": 1, "status": 200, "type": "people.details"}


# --- people_services_auth_get -----------------------------------------------


async def caller_subs(session, identity) -> list:
    """The subs the rule at people_controller.py:266 compares against:
    collected only when the caller is an ACTIVE person, else empty."""
    if not identity.active:
        return []
    rows = await session.execute(
        select(UserSubjectIdentifiers.sub)
        .where(UserSubjectIdentifiers.people_id == identity.person.id)
        .order_by(UserSubjectIdentifiers.id)
    )
    return [sub for (sub,) in rows]


async def services_auth(session, sub):
    """None when no person holds `sub` -- the router renders the legacy 404.

    Legacy wraps the lookup in its own `try/except Exception` and treats ANY
    failure as "no person" (people_controller.py:272-278): a `sub` carrying a
    NUL byte is a driver error there and a 404 on the wire, not a 500. The
    same shape here; the session's aborted transaction simply closes.
    """
    try:
        person = (
            await session.execute(
                select(FabricPeople)
                .join(
                    UserSubjectIdentifiers,
                    UserSubjectIdentifiers.people_id == FabricPeople.id,
                )
                .where(UserSubjectIdentifiers.sub == sub)
                .order_by(UserSubjectIdentifiers.id)
                .limit(1)
                .options(selectinload(FabricPeople.roles))
            )
        ).scalar_one_or_none()
    except Exception:
        person = None
    if person is None:
        return None
    one = {
        "bastion_login": person.bastion_login,
        "email": person.preferred_email,
        "name": person.display_name,
        "roles": _roles_as_self(person.roles),
        "uuid": person.uuid,
    }
    return {"results": [one], "size": 1, "status": 200, "type": "service.auth.details"}
