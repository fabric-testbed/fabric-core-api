"""Lean COmanage registry client + idempotent saga step primitives (step 12a).

Named registry_client (COmanage terms the endpoint "the registry",
COMANAGE_API_URL=https://FQDN_OF_REGISTRY) deliberately WITHOUT the
"comanage" substring: the lean-import AST guard forbids that marker so the
heavy legacy chain (comanage_utils/vouch_utils construct a client at module
import and explode without deployment env) can never reach worker code.
This module is the lean replacement: the client is built LAZILY on first
use, so importing it needs no environment at all (events_utils pattern).

Step-primitive contract (the step-12 saga rules):

* **Idempotent by construction**: every create checks existence first
  (ensure_cou lists COUs by name; ensure_person_role lists the person's
  roles by COU) so a saga resumed from ``current_step`` never duplicates
  registry objects — a blind re-create surfaces as HTTP 403 "Name In Use".
* **Stage, NEVER commit**: local mirror rows (FabricGroups / FabricRoles)
  are added to the caller's session and flushed; the saga orchestration
  owns every commit boundary so external IDs land together with the
  operation record's cursor advance.
* **Errors propagate**: no sentinel returns (the legacy wrappers swallow
  failures into -1/False and callers continue with partial state — the
  exact hazard step 12 removes). requests.HTTPError raises through;
  RegistryStepError marks unexpected response shapes. The one deliberate
  absorption: remove_person_role treats HTTP 404 as already-deleted.
"""

import os

from datetime import datetime, timezone

from comanage_api import ComanageApi
from requests.exceptions import HTTPError

from swagger_server.api_logger import consoleLogger
from swagger_server.database.db import db
from swagger_server.database.models.people import FabricGroups, FabricPeople, FabricRoles

_DEFAULT_TIMEOUT_SECONDS = 30

# Lazily-constructed singleton (construction is cheap - a requests.Session
# with a retry adapter - but reads env, so it must never run at import).
_api = None

_ROLE_STATUS = 'Active'
_ROLE_AFFILIATION = 'member'


class RegistryStepError(RuntimeError):
    """A registry call returned an unexpected shape (no Id, falsy response)."""


def _client() -> ComanageApi:
    """The lazy client; tests monkeypatch this seam (or set _api directly)."""
    global _api
    if _api is None:
        _api = ComanageApi(
            co_api_url=os.getenv('COMANAGE_API_URL'),
            co_api_user=os.getenv('COMANAGE_API_USER'),
            co_api_pass=os.getenv('COMANAGE_API_PASS'),
            co_api_org_id=os.getenv('COMANAGE_API_CO_ID'),
            co_api_org_name=os.getenv('COMANAGE_API_CO_NAME'),
            co_ssh_key_authenticator_id=os.getenv('COMANAGE_API_SSH_KEY_AUTHENTICATOR_ID'),
            timeout=int(os.getenv('COMANAGE_API_TIMEOUT', _DEFAULT_TIMEOUT_SECONDS)),
        )
    return _api


def _reset_client() -> None:
    """Drop the memoized client (tests / env rotation)."""
    global _api
    _api = None


def _session_or_default(session):
    return db.session if session is None else session


def _registry_id(value):
    if value in (None, ''):
        return None
    return int(value)


def _registry_deleted(value) -> bool:
    return str(value).casefold() == 'true'


def find_cou_id(name: str) -> int:
    """Registry COU Id for an exact COU name, or None (existence pre-check)."""
    cous = (_client().cous_view_per_co() or {}).get('Cous', [])
    for cou in cous:
        if cou.get('Name') == name and not _registry_deleted(cou.get('Deleted')):
            return _registry_id(cou.get('Id'))
    return None


def find_person_role_id(co_person_id: int, co_cou_id: int) -> int:
    """Registry CoPersonRole Id for (person, COU), or None (existence pre-check)."""
    roles = (_client().coperson_roles_view_per_coperson(
        coperson_id=co_person_id) or {}).get('CoPersonRoles', [])
    for role in roles:
        if (_registry_id(role.get('CouId')) == int(co_cou_id)
                and str(role.get('Status')).casefold() != 'deleted'
                and not _registry_deleted(role.get('Deleted'))):
            return _registry_id(role.get('Id'))
    return None


def _stage_group_row(co_cou_id: int, name: str, description: str, parent_cou_id: int, session) -> FabricGroups:
    """Stage the local FabricGroups mirror row if absent (no commit)."""
    fab_group = session.query(FabricGroups).filter_by(co_cou_id=co_cou_id).one_or_none()
    if fab_group:
        return fab_group
    fab_group = FabricGroups()
    fab_group.co_cou_id = co_cou_id
    if parent_cou_id:
        fab_group.co_parent_cou_id = parent_cou_id
    # TimestampMixin.created default is evaluated once at import time
    # (frozen per process) - stamp explicitly
    fab_group.created = datetime.now(timezone.utc)
    fab_group.description = description
    fab_group.name = name
    session.add(fab_group)
    session.flush()
    consoleLogger.info("STAGE: entry in 'groups' table for co_cou_id: {0}".format(co_cou_id))
    return fab_group


def ensure_cou(name: str, description: str = None, parent_cou_id: int = None,
               session=None) -> int:
    """Idempotent COU create: return the existing COU's Id when one with this
    exact name exists, else create it. Stages the FabricGroups mirror row
    either way (no commit - the saga owns the commit)."""
    session = _session_or_default(session)
    co_cou_id = find_cou_id(name)
    if co_cou_id is None:
        if parent_cou_id:
            cou = _client().cous_add(name=name, description=description, parent_id=parent_cou_id)
        else:
            cou = _client().cous_add(name=name, description=description)
        co_cou_id = _registry_id((cou or {}).get('Id'))
        if not co_cou_id:
            raise RegistryStepError(
                'ensure_cou: cous_add({0!r}) returned no Id: {1!r}'.format(name, cou))
        consoleLogger.info('CREATE: registry COU {0!r} co_cou_id: {1}'.format(name, co_cou_id))
    else:
        consoleLogger.info('EXISTS: registry COU {0!r} co_cou_id: {1}'.format(name, co_cou_id))
    _stage_group_row(co_cou_id, name, description, parent_cou_id, session)
    return co_cou_id


def ensure_person_role(fab_person: FabricPeople, fab_group: FabricGroups,
                       session=None) -> int:
    """Idempotent role create: return the existing CoPersonRole Id for
    (person, COU) when one exists, else create it. Stages the FabricRoles
    mirror row either way (no commit). Closes the legacy split-brain where
    a retried coperson_roles_add double-created the registry role while the
    local unique constraint deduped the row."""
    session = _session_or_default(session)
    co_person_role_id = find_person_role_id(fab_person.co_person_id, fab_group.co_cou_id)
    if co_person_role_id is None:
        co_person_role = _client().coperson_roles_add(
            coperson_id=fab_person.co_person_id, cou_id=fab_group.co_cou_id,
            status=_ROLE_STATUS, affiliation=_ROLE_AFFILIATION)
        co_person_role_id = _registry_id((co_person_role or {}).get('Id'))
        if not co_person_role_id:
            raise RegistryStepError(
                'ensure_person_role: coperson_roles_add(person={0}, cou={1}) returned no Id: {2!r}'.format(
                    fab_person.co_person_id, fab_group.co_cou_id, co_person_role))
        consoleLogger.info('CREATE: registry role co_person_role_id: {0}'.format(co_person_role_id))
    else:
        consoleLogger.info('EXISTS: registry role co_person_role_id: {0}'.format(co_person_role_id))
    fab_role = session.query(FabricRoles).filter_by(
        co_cou_id=fab_group.co_cou_id, people_id=fab_person.id).one_or_none()
    if not fab_role:
        fab_role = FabricRoles()
        fab_role.affiliation = _ROLE_AFFILIATION
        fab_role.co_cou_id = fab_group.co_cou_id
        fab_role.co_person_id = fab_person.co_person_id
        fab_role.co_person_role_id = co_person_role_id
        fab_role.description = fab_group.description
        fab_role.name = fab_group.name
        fab_role.people_id = fab_person.id
        fab_role.status = _ROLE_STATUS
        session.add(fab_role)
        session.flush()
        consoleLogger.info(
            "STAGE: entry in 'roles' table for co_person_role_id: {0}".format(co_person_role_id))
    return co_person_role_id


def remove_person_role(co_person_role_id: int, session=None) -> bool:
    """Idempotent role delete: HTTP 404 (already gone) counts as removed;
    stages the local FabricRoles delete (no commit)."""
    session = _session_or_default(session)
    try:
        _client().coperson_roles_delete(coperson_role_id=co_person_role_id)
        consoleLogger.info('DELETE: registry role co_person_role_id: {0}'.format(co_person_role_id))
    except HTTPError as exc:
        if exc.response is None or exc.response.status_code != 404:
            raise
        consoleLogger.info(
            'GONE: registry role co_person_role_id: {0} (already deleted)'.format(co_person_role_id))
    fab_role = session.query(FabricRoles).filter_by(co_person_role_id=co_person_role_id).one_or_none()
    if fab_role:
        session.delete(fab_role)
        session.flush()
        consoleLogger.info(
            "STAGE: delete entry in 'roles' table for co_person_role_id: {0}".format(co_person_role_id))
    return True


def rename_cou(co_cou_id: int, name: str = None, description: str = None,
               session=None) -> bool:
    """Idempotent COU rename (cous_edit sets state); stages the FabricGroups
    mirror update (no commit). Raises when the local mirror row is missing."""
    session = _session_or_default(session)
    fab_group = session.query(FabricGroups).filter_by(co_cou_id=co_cou_id).one_or_none()
    if not fab_group:
        raise RegistryStepError(
            'rename_cou: no FabricGroups mirror row for co_cou_id: {0}'.format(co_cou_id))
    _client().cous_edit(
        cou_id=co_cou_id,
        name=name if name else None,
        description=description if description else None,
    )
    if name:
        fab_group.name = name
    if description:
        fab_group.description = description
    session.flush()
    consoleLogger.info('RENAME: registry COU co_cou_id: {0} name: {1!r}'.format(co_cou_id, name))
    return True


def list_cous() -> list:
    """All registry COUs, wire-normalized: [{'co_cou_id', 'name', 'deleted'}].
    One registry call - the reconciler's COU-side read (step 12c)."""
    cous = (_client().cous_view_per_co() or {}).get('Cous', [])
    return [
        {
            'co_cou_id': _registry_id(cou.get('Id')),
            'name': cou.get('Name'),
            'deleted': _registry_deleted(cou.get('Deleted')),
        }
        for cou in cous
    ]


def list_cou_person_roles(co_cou_id: int) -> list:
    """Registry CoPersonRoles under one COU, wire-normalized:
    [{'co_person_role_id', 'co_person_id', 'status'}]. One registry call PER
    COU (no bulk roles API) - the reconciler bounds how many COUs it scans."""
    roles = (_client().coperson_roles_view_per_cou(
        cou_id=int(co_cou_id)) or {}).get('CoPersonRoles', [])
    return [
        {
            'co_person_role_id': _registry_id(role.get('Id')),
            'co_person_id': _registry_id(role.get('PersonId') or role.get('CoPersonId')),
            'status': str(role.get('Status')),
        }
        for role in roles
        if str(role.get('Status')).casefold() != 'deleted'
        and not _registry_deleted(role.get('Deleted'))
    ]
