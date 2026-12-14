"""Lean quotas mutation core (step 11c).

The single implementation of the quotas create/update/delete mutations,
executed by BOTH the request path (sync default) and the worker's job
handler (Prefer: respond-async) - so it may import only the DB layer
(events_utils/metrics_utils pattern: people_utils/decorators/vouch_utils
instantiate the COmanage client at import time and can never be on the
worker path).

Contract:

* ``validate_*`` raise a typed ``QuotaOperationError`` subclass mapping to
  the legacy HTTP vocabulary (400 validation, 404 missing target). Only
  POST is pre-validated on the request path BEFORE an operation record is
  admitted, so an invalid POST never consumes an Idempotency-Key. PUT is
  not: beyond the target's existence check, its 400/404s are raised inside
  ``execute_quota_update``, after admission, so an invalid PUT records a
  ``failed`` operation, consumes its key, and returns 202 under
  ``Prefer: respond-async`` (a frozen deviation, parity-cases Q3).
  ``execute_*`` re-validate because the async path runs later, from stored
  request_json, against a database that may have moved.
* ``execute_*`` stage the mutation on the caller's session and FLUSH, but
  NEVER commit - the producer commits the mutation together with the
  operation record's terminal transition so state + outcome land atomically
  (the step-10c rule: the bookkeeping rides the state's commit).
* The (project_uuid, resource_type, resource_unit) unique constraint is
  surfaced as ``QuotaConflictError`` (HTTP 409 with deterministic details) -
  legacy returned it through a broken cors_500 chain ("duplicate quota ->
  500" bug: create_fabric_quota_from_api returned a cors_500 RESPONSE object
  that quotas_post then dereferenced as a quota row).
* Legacy PUT field semantics are preserved exactly: None/empty values are
  skipped, quota_limit/quota_used apply only when the payload value is a
  float, enum text is casefolded, and only a modified row gets a fresh
  updated_at. Over HTTP an integer JSON number IS applied: the codegen
  ``QuotasPut.from_dict`` coerces it to float in the controller, before the
  payload reaches this module (parity-cases Q4). A caller that hands
  ``execute_quota_update`` a raw JSON dict would silently drop integers.
"""

from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy.exc import IntegrityError

from swagger_server.database.db import db
from swagger_server.database.models.projects import FabricProjects
from swagger_server.database.models.quotas import EnumResourceTypes, EnumResourceUnits, FabricQuotas


class QuotaOperationError(Exception):
    """Base domain error; http_status maps to the legacy response vocabulary."""
    http_status = 500

    def __init__(self, details: str):
        super().__init__(details)
        self.details = details


class QuotaValidationError(QuotaOperationError):
    http_status = 400


class QuotaNotFoundError(QuotaOperationError):
    http_status = 404


class QuotaConflictError(QuotaOperationError):
    # step 13a status hygiene: duplicates are 409 Conflict with deterministic
    # details (they were a 500 through the legacy bare except, then 400 while
    # the quotas spec had no 409)
    http_status = 409


def quota_details_dict(fab_quota: FabricQuotas) -> dict:
    """quotas.details response body for one quota (legacy shape/format)."""
    return {
        'results': [{
            'created_at': fab_quota.created_at.isoformat(),
            'project_uuid': fab_quota.project_uuid,
            'quota_limit': fab_quota.quota_limit,
            'quota_used': fab_quota.quota_used,
            'resource_type': {
                'name': fab_quota.resource_type.name,
                'value': fab_quota.resource_type.value,
            },
            'resource_unit': fab_quota.resource_unit.value,
            'updated_at': fab_quota.updated_at.isoformat(),
            'uuid': fab_quota.uuid,
        }],
        'size': 1,
        'status': 200,
        'type': 'quotas.details',
    }


def no_content_dict(details: str) -> dict:
    """status_200_ok_no_content response body (legacy shape)."""
    return {
        'results': [{'details': details}],
        'size': 1,
        'status': 200,
        'type': 'no_content',
    }


def _require_project(project_uuid):
    if not project_uuid or len(str(project_uuid)) == 0:
        raise QuotaValidationError("Quotas: provide a valid project uuid")
    fab_project = FabricProjects.query.filter_by(uuid=project_uuid).one_or_none()
    if not fab_project:
        raise QuotaNotFoundError("No match for Project with uuid = '{0}'".format(project_uuid))
    return fab_project


def _validate_resource_type(value):
    """Return the EnumResourceTypes member (a staged row must hold the member,
    not the name string - flush does not refresh, and the response mapper
    reads .name/.value straight off the in-session object)."""
    if not value or str(value).casefold() not in [x.name for x in EnumResourceTypes]:
        raise QuotaValidationError("Quotas: provide a valid resource_type")
    return EnumResourceTypes[str(value).casefold()]


def _validate_resource_unit(value):
    """Return the EnumResourceUnits member (same in-session rule as above)."""
    if not value or str(value).casefold() not in [x.name for x in EnumResourceUnits]:
        raise QuotaValidationError("Quotas: provide a valid resource_unit")
    return EnumResourceUnits[str(value).casefold()]


def _conflict_details(project_uuid, resource_type, resource_unit) -> str:
    return ("Quotas: a quota for project_uuid = '{0}' with resource_type = '{1}' and "
            "resource_unit = '{2}' already exists").format(project_uuid, resource_type, resource_unit)


def validate_quota_create(payload: dict) -> None:
    """Raise a typed error unless the create payload is executable now."""
    _require_project(payload.get('project_uuid'))
    quota_limit = payload.get('quota_limit')
    if quota_limit is None:
        raise QuotaValidationError("Quotas: provide a valid quota limit")
    _validate_resource_type(payload.get('resource_type'))
    _validate_resource_unit(payload.get('resource_unit'))


def execute_quota_create(payload: dict) -> dict:
    """Stage a new quota row; returns the quotas.details body (no commit)."""
    validate_quota_create(payload)
    now = datetime.now(timezone.utc)
    fab_quota = FabricQuotas()
    fab_quota.created_at = now
    fab_quota.project_uuid = payload.get('project_uuid')
    fab_quota.quota_limit = payload.get('quota_limit')
    fab_quota.quota_used = payload.get('quota_used') if payload.get('quota_used') else 0.0
    fab_quota.resource_type = _validate_resource_type(payload.get('resource_type'))
    fab_quota.resource_unit = _validate_resource_unit(payload.get('resource_unit'))
    fab_quota.updated_at = now
    fab_quota.uuid = str(uuid4())
    db.session.add(fab_quota)
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        raise QuotaConflictError(_conflict_details(
            fab_quota.project_uuid, fab_quota.resource_type.name, fab_quota.resource_unit.name))
    return quota_details_dict(fab_quota)


def execute_quota_update(uuid: str, payload: dict) -> dict:
    """Stage legacy PUT field updates; returns the no_content body (no commit)."""
    fab_quota = FabricQuotas.query.filter_by(uuid=uuid).one_or_none()
    if not fab_quota:
        raise QuotaNotFoundError("No match for Quota with uuid = '{0}'".format(uuid))
    fab_quota_modified = False
    # project_uuid: skip None/empty (legacy NOP), 404 a missing target project
    project_uuid = payload.get('project_uuid')
    if project_uuid not in (None, ''):
        _require_project(project_uuid)
        fab_quota.project_uuid = project_uuid
        fab_quota_modified = True
    # quota_limit / quota_used: apply only floats. The HTTP path always
    # delivers floats (QuotasPut.from_dict coerces ints), so ints are applied
    if isinstance(payload.get('quota_limit'), float):
        fab_quota.quota_limit = payload.get('quota_limit')
        fab_quota_modified = True
    if isinstance(payload.get('quota_used'), float):
        fab_quota.quota_used = payload.get('quota_used')
        fab_quota_modified = True
    # resource_type / resource_unit: skip None/empty, 400 invalid enum text
    resource_type = payload.get('resource_type')
    if resource_type not in (None, ''):
        fab_quota.resource_type = _validate_resource_type(resource_type)
        fab_quota_modified = True
    resource_unit = payload.get('resource_unit')
    if resource_unit not in (None, ''):
        fab_quota.resource_unit = _validate_resource_unit(resource_unit)
        fab_quota_modified = True
    if fab_quota_modified:
        fab_quota.updated_at = datetime.now(timezone.utc)
        # capture the ATTEMPTED key before the flush: the rollback below
        # expires the instance, and reading it afterwards reloads the row's
        # pre-update values (the 409 then named the wrong quota)
        attempted = (fab_quota.project_uuid, fab_quota.resource_type.name, fab_quota.resource_unit.name)
        try:
            db.session.flush()
        except IntegrityError:
            db.session.rollback()
            raise QuotaConflictError(_conflict_details(*attempted))
    return no_content_dict("Quotas: '{0}' has been successfully updated".format(str(fab_quota.uuid)))


def execute_quota_delete(uuid: str) -> dict:
    """Stage a quota delete; returns the no_content body (no commit)."""
    fab_quota = FabricQuotas.query.filter_by(uuid=uuid).one_or_none()
    if not fab_quota:
        raise QuotaNotFoundError("No match for Quota with uuid = '{0}'".format(uuid))
    details = "Quota: '{0}' has been successfully deleted".format(str(fab_quota.uuid))
    db.session.delete(fab_quota)
    db.session.flush()
    return no_content_dict(details)
