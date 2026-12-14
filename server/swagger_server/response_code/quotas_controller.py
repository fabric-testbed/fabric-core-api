import math
import os

from swagger_server.api_logger import consoleLogger
from swagger_server.database.models.projects import FabricProjects
from swagger_server.database.models.quotas import EnumResourceTypes, EnumResourceUnits, FabricQuotas
from swagger_server.models.quotas import Quotas  # noqa: E501
from swagger_server.models.quotas_details import QuotasDetails
from swagger_server.models.quotas_one import QuotasOne, QuotasOneResourceType
from swagger_server.models.quotas_post import QuotasPost  # noqa: E501
from swagger_server.models.status200_ok_paginated import Status200OkPaginatedLinks
from swagger_server.response_code.cors_response import cors_200, cors_400, cors_401, cors_403, cors_404, cors_500
from swagger_server.response_code.decorators import login_or_token_required
from swagger_server.response_code.people_utils import get_person_by_login_claims
from swagger_server.response_code.quotas_operations import OPERATION_TYPE_CREATE, OPERATION_TYPE_DELETE, \
    OPERATION_TYPE_UPDATE, replay_quota_operation_if_present, run_quota_operation
from swagger_server.response_code.vouch_utils import IdSourceEnum

# Constants
_SERVER_URL = os.getenv('CORE_API_SERVER_URL', '')


@login_or_token_required
def quotas_get(project_uuid: str = None, offset: int = None, limit: int = None) -> Quotas:  # noqa: E501
    """Get list of Resource Quotas

    Get list of Resource Quotas # noqa: E501

    :param project_uuid: project uuid
    :type project_uuid: str
    :param offset: number of items to skip before starting to collect the result set
    :type offset: int
    :param limit: maximum number of results to return per page (1 or more)
    :type limit: int

    :rtype: Quotas
    {
        "created_at": "2024-12-20T15:59:22.559Z",
        "project_uuid": "string",
        "quota_limit": 0,
        "quota_used": 0,
        "resource_type": "string",
        "resource_unit": "string",
        "updated_at": "2024-12-20T15:59:22.559Z",
        "uuid": "string"
    }
    """
    # get api_user
    api_user, id_source = get_person_by_login_claims()
    print(id_source)
    if id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator():
        try:
            # set page to retrieve
            _page = int((offset + limit) / limit)
            # get paginated search results
            if project_uuid:
                fab_project = FabricProjects.query.filter_by(uuid=project_uuid).one_or_none()
                if fab_project:
                    results_page = FabricQuotas.query.filter(
                        FabricQuotas.project_uuid == fab_project.uuid
                    ).order_by(FabricQuotas.resource_type, FabricQuotas.id).paginate(
                        page=_page, per_page=limit, error_out=False)
                else:
                    return cors_404(details="No match for Project with uuid = '{0}'".format(project_uuid))
            else:
                results_page = FabricQuotas.query.filter(
                    FabricQuotas.project_uuid is not None
                ).order_by(
                    FabricQuotas.resource_type, FabricQuotas.id
                ).paginate(page=_page, per_page=limit, error_out=False)
            # set quotas response
            response = Quotas()
            response.results = []
            for item in results_page.items:
                quota = QuotasOne()
                quota_resource_type = QuotasOneResourceType()
                quota.created_at = item.created_at.isoformat()
                quota.project_uuid = item.project_uuid
                quota.quota_limit = item.quota_limit
                quota.quota_used = item.quota_used
                quota_resource_type.name = item.resource_type.name
                quota_resource_type.value = item.resource_type.value
                quota.resource_type = quota_resource_type
                quota.resource_unit = item.resource_unit.value
                quota.updated_at = item.updated_at.isoformat()
                quota.uuid = item.uuid
                # add quota to quotas response
                response.results.append(quota)
            # set links
            response.links = Status200OkPaginatedLinks()
            _URL_OFFSET_LIMIT = '{0}offset={1}&limit={2}'
            base = '{0}/quotas?'.format(_SERVER_URL) if not project_uuid else '{0}/quotas?project_uuid={1}&'.format(
                _SERVER_URL, project_uuid)
            response.links.first = _URL_OFFSET_LIMIT.format(base, 0, limit) if results_page.pages > 0 else None
            response.links.last = _URL_OFFSET_LIMIT.format(base, int((results_page.pages - 1) * limit),
                                                           limit) if results_page.pages > 0 else None
            response.links.next = _URL_OFFSET_LIMIT.format(base, int(offset + limit),
                                                           limit) if results_page.has_next else None
            response.links.prev = _URL_OFFSET_LIMIT.format(base, int(offset - limit),
                                                           limit) if results_page.has_prev else None
            # set offset, limit and size
            response.limit = limit
            response.offset = offset
            response.total = results_page.total
            response.size = len(response.results)
            response.type = 'quotas'
            return cors_200(response_body=response)
        except Exception as exc:
            details = 'Oops! something went wrong with quotas_get(): {0}'.format(exc)
            consoleLogger.error(details)
            return cors_500(details=details)
    else:
        return cors_401(
            details="Permission Denied: must be fabric service user or fabric facility operator",
        )


@login_or_token_required
def quotas_post(body: QuotasPost = None):  # noqa: E501
    """Create new Resource Quota

    Create new Resource Quota # noqa: E501

    :param body: Create a new Resource Quota
    :type body: dict | bytes
    {
        "project_uuid": "string",
        "quota_limit": 0,
        "quota_used": 0,
        "resource_type": "string",
        "resource_unit": "string"
    }

    :rtype: QuotasDetails
    """
    # get api_user
    api_user, id_source = get_person_by_login_claims()
    if id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator():
        try:
            # validate project_uuid
            if body.project_uuid and len(body.project_uuid) != 0:
                fab_project = FabricProjects.query.filter_by(uuid=body.project_uuid).one_or_none()
                if not fab_project:
                    return cors_404(details="No match for Project with uuid = '{0}'".format(body.project_uuid))
            else:
                details = "Quotas POST: provide a valid project uuid"
                consoleLogger.error(details)
                return cors_400(details=details)
            # validate quota_limit
            if not body.quota_limit and not math.isclose(float(body.quota_limit), 0.0):
                details = "Quotas POST: provide a valid quota limit"
                consoleLogger.error(details)
                return cors_400(details=details)
            # validate quota_used <-- optional - no check needed
            # validate resource_type
            if not body.resource_type or str(body.resource_type).casefold() not in [x.name for x in EnumResourceTypes]:
                details = "Quotas POST: provide a valid resource_type"
                consoleLogger.error(details)
                return cors_400(details=details)
            # validate resource_unit
            if not body.resource_unit or str(body.resource_unit).casefold() not in [x.name for x in EnumResourceUnits]:
                details = "Quotas POST: provide a valid resource_unit"
                consoleLogger.error(details)
                return cors_400(details=details)
            # create Quota through the operations control plane (step 11c)
            return run_quota_operation(
                operation_type=OPERATION_TYPE_CREATE,
                resource_uuid=None,
                requested_by_uuid=str(api_user.uuid) if api_user and api_user.uuid else None,
                payload=body.to_dict(),
            )
        except Exception as exc:
            details = 'Oops! something went wrong with quotas_post(): {0}'.format(exc)
            consoleLogger.error(details)
            return cors_500(details=details)
    else:
        return cors_403(
            details="Permission Denied: must be fabric service user or fabric facility operator",
        )


@login_or_token_required
def quotas_uuid_delete(uuid: str):  # noqa: E501
    """Delete single Resource Quota by UUID

    Delete single Resource Quota by UUID # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: Status200OkNoContent
    """
    # get api_user
    api_user, id_source = get_person_by_login_claims()
    if id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator():
        try:
            # get Quota by uuid
            fab_quota = FabricQuotas.query.filter_by(uuid=uuid).one_or_none()
            if not fab_quota:
                replay = replay_quota_operation_if_present(
                    operation_type=OPERATION_TYPE_DELETE,
                    resource_uuid=uuid,
                )
                if replay is not None:
                    return replay
                return cors_404(details="No match for Quota with uuid = '{0}'".format(uuid))
            # delete Quota through the operations control plane (step 11c)
            return run_quota_operation(
                operation_type=OPERATION_TYPE_DELETE,
                resource_uuid=str(fab_quota.uuid),
                requested_by_uuid=str(api_user.uuid) if api_user and api_user.uuid else None,
                payload={},
            )
        except Exception as exc:
            details = 'Oops! something went wrong with quotas_uuid_delete(): {0}'.format(exc)
            consoleLogger.error(details)
            return cors_500(details=details)
    else:
        return cors_403(
            details="Permission Denied: must be fabric service user or fabric facility operator",
        )


@login_or_token_required
def quotas_uuid_get(uuid: str):  # noqa: E501
    """Get single Resource Quota by UUID

    Get single Resource Quota by UUID # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: QuotasDetails
    {
        "created_at": "2024-12-20T15:59:22.559Z",
        "project_uuid": "string",
        "quota_limit": 0,
        "quota_used": 0,
        "resource_type": "string",
        "resource_unit": "string",
        "updated_at": "2024-12-20T15:59:22.559Z",
        "uuid": "string"
    }
    """
    # get api_user
    api_user, id_source = get_person_by_login_claims()
    if id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator():
        try:
            # get Quotas by uuid
            fab_quota = FabricQuotas.query.filter_by(uuid=uuid).one_or_none()
            if not fab_quota:
                return cors_404(details="No match for Quota with uuid = '{0}'".format(uuid))
            # set QuotasOne object
            quota_one = QuotasOne()
            quota_one_resource_type = QuotasOneResourceType()
            quota_one.created_at = fab_quota.created_at.isoformat()
            quota_one.project_uuid = fab_quota.project_uuid
            quota_one.quota_limit = fab_quota.quota_limit
            quota_one.quota_used = fab_quota.quota_used
            quota_one_resource_type.name = fab_quota.resource_type.name
            quota_one_resource_type.value = fab_quota.resource_type.value
            quota_one.resource_type = quota_one_resource_type
            quota_one.resource_unit = fab_quota.resource_unit.value
            quota_one.updated_at = fab_quota.updated_at.isoformat()
            quota_one.uuid = fab_quota.uuid
            # set quota_details response
            response = QuotasDetails()
            response.results = [quota_one]
            response.size = len(response.results)
            response.status = 200
            response.type = 'quotas.details'
            return cors_200(response_body=response)
        except Exception as exc:
            details = 'Oops! something went wrong with quotas_uuid_get(): {0}'.format(exc)
            consoleLogger.error(details)
            return cors_500(details=details)
    else:
        return cors_403(
            details="Permission Denied: must be fabric service user or fabric facility operator",
        )


@login_or_token_required
def quotas_uuid_put(uuid, body=None):  # noqa: E501
    """Update single Resource Quota by UUID

    Update single Resource Quota by UUID # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str
    :param body: Update a Resource Quota
    :type body: dict | bytes
    {
        "project_uuid": "string",
        "quota_limit": 0,
        "quota_used": 0,
        "resource_type": "string",
        "resource_unit": "string"
    }

    :rtype: Status200OkNoContent
    """
    # get api_user
    api_user, id_source = get_person_by_login_claims()
    if id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator():
        try:
            # get Announcement by uuid
            fab_quota = FabricQuotas.query.filter_by(uuid=uuid).one_or_none()
            if not fab_quota:
                return cors_404(details="No match for Quota with uuid = '{0}'".format(uuid))
            # update Quota through the operations control plane (step 11c)
            return run_quota_operation(
                operation_type=OPERATION_TYPE_UPDATE,
                resource_uuid=str(fab_quota.uuid),
                requested_by_uuid=str(api_user.uuid) if api_user and api_user.uuid else None,
                payload=body.to_dict() if body is not None else {},
            )
        except Exception as exc:
            details = 'Oops! something went wrong with quotas_uuid_put(): {0}'.format(exc)
            consoleLogger.error(details)
            return cors_500(details=details)
    else:
        return cors_403(
            details="Permission Denied: must be fabric service user or fabric facility operator",
        )
