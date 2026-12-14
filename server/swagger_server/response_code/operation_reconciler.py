"""Operation reconciler (step 12c) - REPORT-ONLY drift detection.

Scheduled worker task (singleton_key 'operation_reconciler', 9c recipe)
that answers the Phase-6 question "do local mirror state and the COmanage
registry still agree?" without mutating either side:

* **needs_reconciliation inbox**: every operation the lease sweep parked
  (executor died mid-flight; outcome unknown) is listed with its cursor and
  recorded failure so an operator can decide retry/cancel/manual repair.
* **COU drift** (one registry call): mirror FabricGroups rows whose COU is
  gone or renamed in the registry; project-suffixed registry COUs
  ('<uuid>-pm/-po/-tk') with no mirror row (the orphan fingerprint of a
  partial create); project rows whose co_cou_id_* link is broken.
* **Role drift** (one registry call PER COU - there is no bulk roles API):
  scanned only for IMPLICATED COUs (those referenced by inbox operations or
  already drifting), bounded by RECONCILER_ROLE_SCAN_LIMIT; anything
  skipped is counted in the report, never silently dropped.

The report dict becomes the TaskRun's result_json (via _run_recorded_task)
and a compact summary is merged into each inbox operation's error_json
under the 'reconciliation' key - writes to the OPERATION RECORD are
reporting, not repair. Repairs stay operator-triggered (retry endpoint /
manual) until this report has earned confidence (confirmed decision +
review addendum: report-only until the first saga proves itself).

Lean module: worker-imported; registry reached only through registry_client.
"""

import os
import re
from datetime import datetime, timezone

from swagger_server.api_logger import consoleLogger
from swagger_server.database.db import db
from swagger_server.database.models.operations import EnumOperationStatus, FabricOperation
from swagger_server.database.models.people import FabricGroups, FabricRoles
from swagger_server.database.models.projects import FabricProjects
from swagger_server.response_code.registry_client import list_cou_person_roles, list_cous

RECONCILER_SINGLETON_KEY = 'operation_reconciler'

_DEFAULT_ROLE_SCAN_LIMIT = 25
_PROJECT_COU_NAME = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}-(pm|po|tk)$')
_PROJECT_COU_ATTRS = ('co_cou_id_pm', 'co_cou_id_po', 'co_cou_id_tk')


def role_scan_limit() -> int:
    return int(os.getenv('RECONCILER_ROLE_SCAN_LIMIT', _DEFAULT_ROLE_SCAN_LIMIT))


def _inbox() -> list:
    """Every needs_reconciliation operation, oldest first."""
    operations = FabricOperation.query.filter_by(
        status=EnumOperationStatus.needs_reconciliation
    ).order_by(FabricOperation.id.asc()).all()
    items = []
    for operation in operations:
        error_json = operation.error_json if isinstance(operation.error_json, dict) else {}
        items.append({
            'uuid': operation.uuid,
            'operation_type': operation.operation_type,
            'resource_uuid': operation.resource_uuid,
            'current_step': operation.current_step,
            'details': error_json.get('reason') or error_json.get('details'),
        })
    return items


def _cou_drift(registry_cous: list) -> dict:
    registry_by_id = {c['co_cou_id']: c for c in registry_cous if not c['deleted']}
    drift = {
        'registry_missing': [],
        'mirror_missing': [],
        'name_mismatch': [],
        'project_link_broken': [],
    }
    mirror_ids = set()
    for group in FabricGroups.query.order_by(FabricGroups.id.asc()).all():
        mirror_ids.add(group.co_cou_id)
        registry_cou = registry_by_id.get(group.co_cou_id)
        if registry_cou is None:
            drift['registry_missing'].append(
                {'co_cou_id': group.co_cou_id, 'name': group.name})
        elif registry_cou['name'] != group.name:
            drift['name_mismatch'].append({
                'co_cou_id': group.co_cou_id,
                'mirror_name': group.name,
                'registry_name': registry_cou['name'],
            })
    for cou in registry_cous:
        if not cou['deleted'] and cou['co_cou_id'] not in mirror_ids \
                and cou['name'] and _PROJECT_COU_NAME.match(cou['name']):
            drift['mirror_missing'].append(
                {'co_cou_id': cou['co_cou_id'], 'name': cou['name']})
    for project in FabricProjects.query.filter(
            FabricProjects.retired_date.is_(None)).order_by(FabricProjects.id.asc()).all():
        for attr in _PROJECT_COU_ATTRS:
            co_cou_id = getattr(project, attr)
            if co_cou_id is not None and co_cou_id not in registry_by_id:
                drift['project_link_broken'].append({
                    'project_uuid': project.uuid, 'attr': attr, 'co_cou_id': co_cou_id})
    return drift


def _implicated_cou_ids(inbox: list, cou_drift: dict) -> list:
    """COUs worth a per-COU role scan: those tied to inbox operations'
    projects plus those already drifting."""
    implicated = []
    for finding in (
            cou_drift['registry_missing'] +
            cou_drift['name_mismatch'] +
            cou_drift['mirror_missing']):
        implicated.append(finding['co_cou_id'])
    for finding in cou_drift['project_link_broken']:
        implicated.append(finding['co_cou_id'])
    project_uuids = {item['resource_uuid'] for item in inbox if item['resource_uuid']}
    for item in inbox:
        request_json_uuid = None
        operation = FabricOperation.query.filter_by(uuid=item['uuid']).one_or_none()
        if operation is not None and isinstance(operation.request_json, dict):
            request_json_uuid = operation.request_json.get('project_uuid')
        if request_json_uuid:
            project_uuids.add(request_json_uuid)
    if project_uuids:
        for project in FabricProjects.query.filter(
                FabricProjects.uuid.in_(list(project_uuids))).all():
            for attr in _PROJECT_COU_ATTRS:
                co_cou_id = getattr(project, attr)
                if co_cou_id is not None:
                    implicated.append(co_cou_id)
    seen = set()
    ordered = []
    for co_cou_id in implicated:
        if co_cou_id not in seen:
            seen.add(co_cou_id)
            ordered.append(co_cou_id)
    return ordered


def _role_drift(implicated: list) -> dict:
    limit = role_scan_limit()
    to_scan, skipped = implicated[:limit], implicated[limit:]
    drift = {
        'scanned_cous': len(to_scan),
        'skipped_cous': len(skipped),
        'mirror_missing': [],
        'registry_missing': [],
    }
    if skipped:
        consoleLogger.warning(
            'operation_reconciler: role scan truncated at RECONCILER_ROLE_SCAN_LIMIT=%s '
            '(%s implicated COUs skipped)', limit, len(skipped))
    for co_cou_id in to_scan:
        registry_role_ids = {
            role['co_person_role_id'] for role in list_cou_person_roles(co_cou_id)}
        mirror_role_ids = {
            role.co_person_role_id
            for role in FabricRoles.query.filter_by(co_cou_id=co_cou_id).all()}
        for role_id in sorted(registry_role_ids - mirror_role_ids):
            drift['mirror_missing'].append(
                {'co_cou_id': co_cou_id, 'co_person_role_id': role_id})
        for role_id in sorted(mirror_role_ids - registry_role_ids):
            drift['registry_missing'].append(
                {'co_cou_id': co_cou_id, 'co_person_role_id': role_id})
    return drift


def _annotate_inbox(inbox: list, report_time: str) -> None:
    """Merge a compact reconciler marker into each inbox operation's
    error_json (reporting on the record, never repairing it)."""
    for item in inbox:
        operation = FabricOperation.query.filter_by(uuid=item['uuid']).one_or_none()
        if operation is None:
            continue
        error_json = dict(operation.error_json) if isinstance(operation.error_json, dict) else {}
        error_json['reconciliation'] = {
            'reported_at': report_time,
            'current_step': operation.current_step,
        }
        operation.error_json = error_json
    db.session.commit()


def reconcile_operations() -> dict:
    """The task body: build and return the drift report (-> TaskRun
    result_json). Registry reads only; the sole writes are the report
    markers on needs_reconciliation operation records."""
    report_time = datetime.now(timezone.utc).isoformat()
    inbox = _inbox()
    registry_cous = list_cous()
    cou_drift = _cou_drift(registry_cous)
    role_drift = _role_drift(_implicated_cou_ids(inbox, cou_drift))
    _annotate_inbox(inbox, report_time)
    report = {
        'reported_at': report_time,
        'needs_reconciliation': inbox,
        'cou_drift': cou_drift,
        'role_drift': role_drift,
        'summary': {
            'needs_reconciliation': len(inbox),
            'cou_registry_missing': len(cou_drift['registry_missing']),
            'cou_mirror_missing': len(cou_drift['mirror_missing']),
            'cou_name_mismatch': len(cou_drift['name_mismatch']),
            'project_link_broken': len(cou_drift['project_link_broken']),
            'role_mirror_missing': len(role_drift['mirror_missing']),
            'role_registry_missing': len(role_drift['registry_missing']),
        },
    }
    consoleLogger.info('operation_reconciler: %s', report['summary'])
    return report
