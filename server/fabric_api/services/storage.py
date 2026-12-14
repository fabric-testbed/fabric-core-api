"""Async storage readers and writers -- step 17 domain 4 (17e-3), the first
write domain of the port.

Ported from response_code/storage_controller.py and storage_utils.py (both
unchanged on the legacy stack; the port mirrors them). The import fence
forbids ``response_code.*``, so the helpers the handlers lean on are
re-homed here from the models and the json_data files (docs/step17-17e-plan.md
§1.6, §10.5): ``normalize_date_to_utc`` (core_api_utils), ``array_difference``
(response_utils), ``_actor_uuid_and_label`` and ``_storage_one_from_row``
(storage_controller), ``create_storage_allocation_from_api`` and
``update_storage_site_list`` (storage_utils), and the ``STORAGE_SITES`` option
list (response_code/__init__.py, read from the same ``storage_sites.json``).

**One transaction per write** (plan §1.2, the operator's decision). Legacy
commits per field -- five commit sites on PATCH, so a ``400`` on
``expires_on`` or a ``409`` on ``volume_name`` returns with the earlier fields
already persisted (parity-cases §6.1 "partial commit", §6.2 "after other
fields"). Here every write is one ``commit()``: the ``400`` bound check and
the ``409`` duplicate (an ``IntegrityError`` at the single commit, rolled
back) persist NOTHING and emit NO audit line, while the response bytes stay
identical. Those two cases are the named deviations recorded in
docs/step17-17e-parity-cases.md §15; everything else -- bytes, rows, sites,
links, attribution, the audit lines in legacy order -- is byte-for-byte.

**Audit lines** go through the same ``metricsLogger`` as legacy, into the
shared ``logs/metrics`` sink (plan §10.4.vi): ``Storage event stg:<uuid>
create|delete|modify '<k>=<v>' by usr:<uuid>|tok:<uuid>|tok:env-storage-
operator`` and ``Project event prj:<uuid> modify-add storage stg:<uuid> by
...``. Emitted AFTER the commit (legacy emits each after its own commit), in
legacy order -- including the ``PATCH {}`` quirk: the ``volume_size_gb``
block logs its line outside its own guard, so EVERY successful PATCH ends
with ``modify 'volume_size_gb=<current value>'`` (parity-cases §2.c, §6.1).

**Loader plans** (legacy counts in parity-cases §9):

* ``list_storage`` -- legacy is 8N + 5 (a FabricProjects load with its five
  ``lazy='subquery'`` collections, a FabricPeople lookup and the sites per
  row). Here: the page with its sites (two statements), the count, one
  FabricProjects statement over the page's project ids (``raiseload("*")``,
  the metrics precedent), one FabricPeople statement over the requester ids,
  and -- for a caller who is neither facility operator nor storage_operator
  -- ONE statement over the three membership tables. Flat in N; the
  permission filter still runs AFTER pagination, so ``total`` is the query's
  count and ``size`` the survivors, exactly as legacy.
* ``get_storage`` -- the row with its sites, the project, the membership
  test, the requester's uuid: five statements, legacy twelve.
* the writes: the lookups legacy makes, then the DML, then one commit.

**Quirks reproduced on purpose** (W8 precedent; parity-cases §2, §4-§7):

* ``page = int((offset + limit) / limit)`` and ``OFFSET (page - 1) * limit``
  while ``offset`` and the ``next``/``prev`` links use the RAW offset;
* ``?project_uuid=`` has no ``active`` filter and lists rows on retired
  projects; ``''`` is no filter; the uuid is matched exactly;
* a POST's ``expires_on`` is IGNORED when the project has one; a bare date
  is the 400 (``normalize_date_to_utc`` cuts the string at 19 characters and
  appends ``+0000``); ``volume_size_gb`` 0 stores NULL on POST and 0 on
  PATCH; ``site_list`` is never validated and duplicates collapse to the
  first occurrence (``ON CONFLICT DO NOTHING``); an unparseable ``expires_on``
  is a silent NOP on PATCH; the storage row's own ``active``/``expires_on``
  and the project's ``active``/``retired_date`` are never consulted on a
  read; a DELETE of a row its project does not hold still succeeds (17e-1).
"""

import os
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from dateutil import parser as date_parser
from sqlalchemy import delete, func, insert, select, union
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import raiseload, selectinload

from swagger_server.api_logger import consoleLogger, metricsLogger
from swagger_server.database.models.people import FabricPeople, FabricRoles
from swagger_server.database.models.projects import (
    FabricProjects,
    projects_creators,
    projects_members,
    projects_owners,
    projects_storage,
)
from swagger_server.database.models.storage import FabricStorage, StorageSites

from fabric_api import config
from fabric_api.security.vouch import IdSource
from fabric_api.services.people import OptionList

# the same json_data file response_code/__init__.py loads as STORAGE_SITES
STORAGE_SITES = OptionList("storage_sites.json")

ENV_STORAGE_OPERATOR_LABEL = "tok:env-storage-operator"

# --- errors the router renders ---------------------------------------------


class StorageError(Exception):
    """A legacy ``cors_4xx`` return: (status, message, details)."""

    status = 400
    message = "Bad Request"

    def __init__(self, details: str):
        super().__init__(details)
        self.details = details


class BadRequest(StorageError):
    status = 400
    message = "Bad Request"


class NotFound(StorageError):
    status = 404
    message = "Not Found"


class Conflict(StorageError):
    status = 409
    message = "Conflict"


# --- re-homed helpers --------------------------------------------------------


def normalize_date_to_utc(date_str):
    """core_api_utils.normalize_date_to_utc, verbatim: the first 19
    characters plus ``+0000`` (so any offset the caller sent is discarded),
    parsed by dateutil; None on any failure -- a bare date, ``''``, garbage,
    or a non-string (``None`` on an omitted PATCH field)."""
    try:
        date_str = date_str[:19] + "+0000"
        date_parsed = date_parser.parse(date_str) + timedelta(milliseconds=100)
        date_parsed = date_parsed - timedelta(milliseconds=100)
        return date_parsed.astimezone(timezone.utc)
    except Exception as exc:
        consoleLogger.debug("normalize_date_to_utc(): {0}".format(exc))
        return None


def array_difference(a, b):
    """response_utils.array_difference: the items of ``a`` not in ``b``, in
    ``a``'s order, duplicates kept."""
    return [x for x in a if x not in b]


def _dedupe(items):
    """First-occurrence order: what ``ON CONFLICT DO NOTHING`` leaves behind
    when legacy inserts one site at a time."""
    return list(dict.fromkeys(items))


def actor_uuid_and_label(identity):
    """storage_controller._actor_uuid_and_label: (uuid to store, metrics
    label). A storage_operator token is its own actor -- a managed fabt_
    token attributes to its row uuid, the env bootstrap token stores NULL and
    is named ``tok:env-storage-operator`` (17e-1 §2.k)."""
    if identity.is_storage_operator:
        token_uuid = identity.service_token_uuid
        return token_uuid, "tok:{0}".format(token_uuid or "env-storage-operator")
    return str(identity.person.uuid), "usr:{0}".format(identity.person.uuid)


async def promote_reader(session, identity):
    """The read-path promotion (storage_get :102-108, storage_uuid_get
    :377-383): a readonly/services token -- no person of its own -- reads as
    the FIRST facility operator in ``people_roles``. Legacy takes the first
    role row in heap order; here the first by ``FabricRoles.id``. With no
    such role the identity is returned as it came (person None), and the
    active gate 403s it. Every other caller is untouched."""
    reader_sources = (IdSource.READONLY.value, IdSource.SERVICES.value)
    if identity.person is not None or identity.source not in reader_sources:
        return identity
    cou = os.getenv("COU_NAME_FACILITY_OPERATORS")
    facility_operator = await session.scalar(
        select(FabricPeople)
        .join(FabricRoles, FabricRoles.people_id == FabricPeople.id)
        .where(FabricRoles.name == cou)
        .order_by(FabricRoles.id)
        .limit(1)
        .options(selectinload(FabricPeople.roles))
    )
    if facility_operator is None:
        return identity
    return replace(
        identity,
        person=facility_operator,
        person_uuid=str(facility_operator.uuid),
        role_names=[r.name for r in facility_operator.roles],
    )


def _storage_one(row, project, requested_by_uuid, site_list) -> dict:
    """StorageOne.to_dict() as storage_controller._storage_one_from_row and
    the storage_get loop build it: every attribute, ``str(datetime)`` stamps."""
    return {
        "active": row.active,
        "created_on": str(row.created),
        "expires_on": str(row.expires_on),
        "project_name": project.name,
        "project_uuid": str(project.uuid),
        "requested_by_uuid": str(requested_by_uuid),
        "site_list": list(site_list),
        "uuid": str(row.uuid),
        "volume_name": row.volume_name,
        "volume_size_gb": row.volume_size_gb,
    }


def _details(one: dict) -> dict:
    return {"results": [one], "size": 1, "status": 200, "type": "storage.details"}


def _no_content(details: str) -> dict:
    return {
        "results": [{"details": details, "message": "No Content"}],
        "size": 1,
        "status": 200,
        "type": "no_content",
    }


def _membership_statement(person_id, project_ids):
    """One statement over the three association tables legacy tests with
    ``api_user in prj.project_creators / project_members / project_owners``."""
    return union(
        *(
            select(table.c.projects_id).where(
                table.c.people_id == person_id, table.c.projects_id.in_(project_ids)
            )
            for table in (projects_creators, projects_members, projects_owners)
        )
    )


async def _member_of(session, identity, project_ids) -> set:
    if identity.person is None or not project_ids:
        return set()
    rows = await session.execute(_membership_statement(identity.person.id, project_ids))
    return {project_id for (project_id,) in rows}


def _privileged(identity) -> bool:
    return identity.is_storage_operator or identity.is_facility_operator()


async def _project_by_id(session, project_id):
    return await session.scalar(
        select(FabricProjects)
        .where(FabricProjects.id == project_id)
        .options(raiseload("*"))
    )


# --- storage_get -------------------------------------------------------------


async def list_storage(session, identity, offset, limit, project_uuid) -> dict:
    page = int((offset + limit) / limit)
    if project_uuid:
        project = await session.scalar(
            select(FabricProjects)
            .where(FabricProjects.uuid == project_uuid)
            .options(raiseload("*"))
        )
        if project is None:
            raise NotFound(
                "No match for Project with uuid = '{0}'".format(project_uuid)
            )
        filters = [FabricStorage.project_id == project.id]
    else:
        filters = [FabricStorage.active.is_(True)]
    items = (
        (
            await session.execute(
                select(FabricStorage)
                .where(*filters)
                .order_by(FabricStorage.volume_name, FabricStorage.id)
                .limit(limit)
                .offset((page - 1) * limit)
                .options(selectinload(FabricStorage.sites))
            )
        )
        .scalars()
        .all()
    )
    total = (
        await session.scalar(
            select(func.count()).select_from(FabricStorage).where(*filters)
        )
    ) or 0

    projects = {}
    requesters = {}
    member_of = set()
    if items:
        project_ids = sorted({item.project_id for item in items})
        requester_ids = sorted({item.requested_by_id for item in items})
        projects = {
            project.id: project
            for project in (
                await session.execute(
                    select(FabricProjects)
                    .where(FabricProjects.id.in_(project_ids))
                    .options(raiseload("*"))
                )
            ).scalars()
        }
        requesters = {
            person_id: person_uuid
            for person_id, person_uuid in await session.execute(
                select(FabricPeople.id, FabricPeople.uuid).where(
                    FabricPeople.id.in_(requester_ids)
                )
            )
        }
        if not _privileged(identity):
            member_of = await _member_of(session, identity, project_ids)

    privileged = _privileged(identity)
    results = []
    for item in items:
        project = projects.get(item.project_id)
        # legacy: `if prj and (...)` -- the FK makes a missing project
        # unreachable, the row is silently withheld either way
        if project is None:
            continue
        if privileged or project.id in member_of:
            results.append(
                _storage_one(
                    item,
                    project,
                    requesters[item.requested_by_id],
                    [s.site for s in item.sites],
                )
            )

    # flask_sqlalchemy Pagination: pages = ceil(total / per_page), 0 when
    # total is 0; has_next = page < pages; has_prev = page > 1
    pages = -(-total // limit) if total else 0
    has_next = page < pages
    has_prev = page > 1
    server_url = config.server_url()
    base = (
        "{0}/storage?".format(server_url)
        if not project_uuid
        else "{0}/storage?project_uuid={1}&".format(server_url, project_uuid)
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
        "type": "storage",
    }


# --- storage_uuid_get ---------------------------------------------------------


class Forbidden(StorageError):
    status = 403
    message = "Forbidden"


async def get_storage(session, identity, uuid) -> dict:
    """The detail body; NotFound / Forbidden carry the legacy details."""
    row = await session.scalar(
        select(FabricStorage)
        .where(FabricStorage.uuid == uuid)
        .options(selectinload(FabricStorage.sites))
    )
    if row is None:
        raise NotFound("No match for Storage allocation with uuid = '{0}'".format(uuid))
    project = await _project_by_id(session, row.project_id)
    if project is None:
        # unreachable through the FK (parity-cases §3), kept for the shape
        raise NotFound(
            "No match for Project with project_id = '{0}'".format(row.project_id)
        )
    if not identity.is_facility_operator():
        if project.id not in await _member_of(session, identity, [project.id]):
            raise Forbidden(
                "User: '{0}' does not have access to this storage allocation".format(
                    identity.display_name
                )
            )
    requested_by_uuid = await session.scalar(
        select(FabricPeople.uuid).where(FabricPeople.id == row.requested_by_id)
    )
    return _details(
        _storage_one(row, project, requested_by_uuid, [s.site for s in row.sites])
    )


# --- storage_post -------------------------------------------------------------


async def create_storage(session, identity, body) -> dict:
    """storage_post + create_storage_allocation_from_api, one transaction:
    the row, its sites and the project link are committed together with
    ``active=True`` (legacy: active=False, commit, sites, link, commit,
    active=True, commit). The check order is legacy's: project 404 ->
    duplicate 409 -> requested_by 404 -> expires_on 400."""
    actor_uuid, actor_label = actor_uuid_and_label(identity)
    project = await session.scalar(
        select(FabricProjects)
        .where(FabricProjects.uuid == body.project_uuid)
        .options(raiseload("*"))
    )
    if project is None:
        raise NotFound(
            "No match for project_uuid with uuid = '{0}'".format(body.project_uuid)
        )
    # exact-case precheck (a case-flipped name creates a second row)
    duplicate = await session.scalar(
        select(FabricStorage.id)
        .where(
            FabricStorage.project_id == project.id,
            FabricStorage.volume_name == body.volume_name,
        )
        .limit(1)
    )
    if duplicate is not None:
        raise Conflict(
            "Storage already exists (Duplicate): project_uuid='{0}', volume_name='{1}'".format(
                body.project_uuid, body.volume_name
            )
        )
    requester = (
        await session.execute(
            select(FabricPeople.id, FabricPeople.uuid).where(
                FabricPeople.uuid == body.requested_by_uuid
            )
        )
    ).first()
    if requester is None:
        raise NotFound(
            "No match for requested_by_uuid= '{0}'".format(body.requested_by_uuid)
        )
    expires_on = normalize_date_to_utc(body.expires_on)
    if not expires_on:
        raise BadRequest(
            "Malformed input for expires_on = '{0}'".format(body.expires_on)
        )

    now = datetime.now(timezone.utc)
    row = FabricStorage()
    row.active = True
    row.created = now
    row.created_by_uuid = actor_uuid
    # align storage expiry with project expiry if the project has one
    row.expires_on = project.expires_on if project.expires_on else expires_on
    row.modified = now
    row.modified_by_uuid = actor_uuid
    row.project_id = project.id
    row.requested_by_id = requester.id
    row.uuid = str(uuid4())
    row.volume_name = body.volume_name
    row.volume_size_gb = body.volume_size_gb if body.volume_size_gb else None
    # an omitted site_list is an empty one (17e-1 §2.e)
    sites = _dedupe(array_difference(body.site_list or [], []))
    session.add(row)
    try:
        await session.flush()
        if sites:
            await session.execute(
                pg_insert(StorageSites)
                .values([{"storage_id": row.id, "site": site} for site in sites])
                .on_conflict_do_nothing()
            )
        await session.execute(
            insert(projects_storage).values(storage_id=row.id, projects_id=project.id)
        )
        await session.commit()
    except IntegrityError as exc:
        # a concurrent POST slipped past the precheck; constraint_storage
        # (project_id, volume_name) makes the duplicate deterministic
        await session.rollback()
        details = "Storage already exists (Duplicate): project_uuid='{0}', volume_name='{1}' ({2})".format(
            body.project_uuid, body.volume_name, type(exc).__name__
        )
        consoleLogger.error(details)
        raise Conflict(details)
    metricsLogger.info(
        "Storage event stg:{0} create by {1}".format(str(row.uuid), actor_label)
    )
    metricsLogger.info(
        "Project event prj:{0} modify-add storage stg:{1} by {2}".format(
            str(project.uuid), str(row.uuid), actor_label
        )
    )
    return _details(_storage_one(row, project, requester.uuid, sites))


# --- storage_uuid_patch -------------------------------------------------------


async def patch_storage(session, identity, uuid, body) -> dict:
    """storage_uuid_patch, one transaction. The five field blocks run in
    legacy order (active, expires_on, site_list, volume_name,
    volume_size_gb) and collect their audit lines; nothing is committed
    before the last block, and the lines are emitted only after the commit
    -- so the expires_on 400 and the duplicate-name 409 leave no row changed
    and no line written (the §15 deviations)."""
    _actor_uuid, actor_label = actor_uuid_and_label(identity)
    row = await session.scalar(
        select(FabricStorage)
        .where(FabricStorage.uuid == uuid)
        .options(selectinload(FabricStorage.sites))
    )
    if row is None:
        raise NotFound("No match for Storage allocation with uuid = '{0}'".format(uuid))
    lines = []
    line = "Storage event stg:{0} modify '{1}={2}' by {3}"

    # active -- an omitted field is None and skips the block
    if body.active is not None:
        row.active = bool(body.active)
        consoleLogger.info(
            "UPDATE: FabricStorage: uuid={0}, active={1}".format(row.uuid, row.active)
        )
        lines.append(line.format(str(row.uuid), "active", str(row.active), actor_label))

    # expires_on -- unparseable (or omitted) is a silent NOP; beyond the
    # project's bound is the 400 (checked BEFORE any persistence here)
    expires_on = normalize_date_to_utc(body.expires_on)
    if expires_on:
        project_expires_on = await session.scalar(
            select(FabricProjects.expires_on).where(FabricProjects.id == row.project_id)
        )
        if project_expires_on and expires_on > project_expires_on:
            await session.rollback()
            raise BadRequest(
                "Storage expires_on ({0}) cannot exceed project expires_on ({1})".format(
                    str(expires_on), str(project_expires_on)
                )
            )
        row.expires_on = expires_on
        consoleLogger.info(
            "UPDATE: FabricStorage: uuid={0}, expires_on={1}".format(
                row.uuid, str(row.expires_on)
            )
        )
        lines.append(
            line.format(str(row.uuid), "expires_on", str(row.expires_on), actor_label)
        )
    else:
        consoleLogger.info("NOP: storage_uuid_patch(): 'expires_on'")

    # site_list -- omitted is legacy's len(None) NOP; [] empties the list;
    # the audit value is str(list) of the sites AFTER the diff, in id order
    # (survivors first, then the additions in insertion order)
    if body.site_list is not None:
        sites_orig = [s.site for s in row.sites]
        sites_add = _dedupe(array_difference(body.site_list, sites_orig))
        sites_remove = array_difference(sites_orig, body.site_list)
        if sites_add:
            await session.execute(
                pg_insert(StorageSites)
                .values([{"storage_id": row.id, "site": site} for site in sites_add])
                .on_conflict_do_nothing()
            )
        if sites_remove:
            await session.execute(
                delete(StorageSites).where(
                    StorageSites.storage_id == row.id,
                    StorageSites.site.in_(sites_remove),
                )
            )
        sites_after = [s for s in sites_orig if s not in sites_remove] + sites_add
        consoleLogger.info(
            "UPDATE: FabricStorage: uuid={0}, site_list={1}".format(
                row.uuid, str(row.expires_on)
            )
        )
        lines.append(
            line.format(str(row.uuid), "site_list", str(sites_after), actor_label)
        )
    else:
        consoleLogger.info("NOP: storage_uuid_patch(): 'site_list' - omitted")

    # volume_name -- set last, so the duplicate surfaces at the one commit
    if body.volume_name is not None:
        row.volume_name = body.volume_name
        consoleLogger.info(
            "UPDATE: FabricStorage: uuid={0}, volume_name={1}".format(
                row.uuid, row.volume_name
            )
        )
        lines.append(
            line.format(str(row.uuid), "volume_name", row.volume_name, actor_label)
        )

    # volume_size_gb -- the line is logged outside the guard (the `{}` quirk)
    if isinstance(body.volume_size_gb, int):
        row.volume_size_gb = body.volume_size_gb
    consoleLogger.info(
        "UPDATE: FabricStorage: uuid={0}, volume_size_gb={1}".format(
            row.uuid, row.volume_size_gb
        )
    )
    lines.append(
        line.format(str(row.uuid), "volume_size_gb", row.volume_size_gb, actor_label)
    )

    try:
        await session.commit()
    except IntegrityError as exc:
        # duplicate (project_id, volume_name): step 13a's 409, now with
        # nothing else of the PATCH persisted
        await session.rollback()
        details = "Storage volume_name is not unique (Duplicate): uuid='{0}', volume_name='{1}' ({2})".format(
            uuid, body.volume_name, type(exc).__name__
        )
        consoleLogger.error(details)
        raise Conflict(details)
    for message in lines:
        metricsLogger.info(message)
    return _no_content(
        "Storage: '{0}' has been successfully updated".format(str(row.uuid))
    )


# --- storage_uuid_delete ------------------------------------------------------


async def delete_storage(session, identity, uuid) -> dict:
    """storage_uuid_delete, one transaction: sites, the project link (absent
    is tolerated, 17e-1 §2.f) and the row; the audit line after the commit."""
    _actor_uuid, actor_label = actor_uuid_and_label(identity)
    row = (
        await session.execute(
            select(FabricStorage.id, FabricStorage.uuid).where(
                FabricStorage.uuid == uuid
            )
        )
    ).first()
    if row is None:
        raise NotFound("No match for Storage allocation with uuid = '{0}'".format(uuid))
    await session.execute(delete(StorageSites).where(StorageSites.storage_id == row.id))
    unlinked = await session.execute(
        delete(projects_storage).where(projects_storage.c.storage_id == row.id)
    )
    if unlinked.rowcount == 0:
        consoleLogger.info(
            "storage_uuid_delete(): Storage: '{0}' is not held by its project".format(
                uuid
            )
        )
    details = "Storage: '{0}' has been successfully deleted".format(row.uuid)
    consoleLogger.info(details)
    await session.execute(delete(FabricStorage).where(FabricStorage.id == row.id))
    await session.commit()
    metricsLogger.info(
        "Storage event stg:{0} delete by {1}".format(str(row.uuid), actor_label)
    )
    return _no_content(details)
