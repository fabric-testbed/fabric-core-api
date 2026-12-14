import connexion
import six

from swagger_server.models.admin_operations import AdminOperations  # noqa: E501
from swagger_server.models.admin_operations_details import AdminOperationsDetails  # noqa: E501
from swagger_server.models.status200_ok_no_content import Status200OkNoContent  # noqa: E501
from swagger_server.models.status400_bad_request import Status400BadRequest  # noqa: E501
from swagger_server.models.status401_unauthorized import Status401Unauthorized  # noqa: E501
from swagger_server.models.status403_forbidden import Status403Forbidden  # noqa: E501
from swagger_server.models.status404_not_found import Status404NotFound  # noqa: E501
from swagger_server.models.status500_internal_server_error import Status500InternalServerError  # noqa: E501
from swagger_server import util
from swagger_server.response_code import admin_operations_controller as rc


def admin_operations_get(status=None, operation_type=None, resource_uuid=None, offset=None, limit=None):  # noqa: E501
    """Get list of Fabric Operations

    Get list of Fabric Operations # noqa: E501

    :param status: operation status
    :type status: str
    :param operation_type: operation vocabulary key (e.g. quotas_create)
    :type operation_type: str
    :param resource_uuid: uuid of the resource the operation targets
    :type resource_uuid: str
    :param offset: number of items to skip before starting to collect the result set
    :type offset: int
    :param limit: maximum number of results to return per page (1 or more)
    :type limit: int

    :rtype: AdminOperations
    """
    return rc.admin_operations_get(status, operation_type, resource_uuid, offset, limit)


def admin_operations_uuid_get(uuid):  # noqa: E501
    """Get single Fabric Operation by UUID

    Get single Fabric Operation by UUID # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: AdminOperationsDetails
    """
    return rc.admin_operations_uuid_get(uuid)


def admin_operations_uuid_cancel_post(uuid):  # noqa: E501
    """Cancel a pending Fabric Operation by UUID

    Cancel a pending Fabric Operation by UUID (pending-only; a running operation&#x27;s fate is decided by its execution lease and the recovery sweep, not this endpoint) # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: Status200OkNoContent
    """
    return rc.admin_operations_uuid_cancel_post(uuid)


def admin_operations_uuid_retry_post(uuid):  # noqa: E501
    """Retry a failed Fabric Operation by UUID

    Retry a failed Fabric Operation by UUID (failed-only; the operation&#x27;s job is re-enqueued and the worker resumes from current_step) # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: Status200OkNoContent
    """
    return rc.admin_operations_uuid_retry_post(uuid)
