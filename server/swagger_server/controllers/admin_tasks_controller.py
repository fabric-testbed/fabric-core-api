import connexion
import six

from swagger_server.models.admin_task_runs import AdminTaskRuns  # noqa: E501
from swagger_server.models.admin_task_runs_details import AdminTaskRunsDetails  # noqa: E501
from swagger_server.models.admin_tasks import AdminTasks  # noqa: E501
from swagger_server.models.admin_tasks_details import AdminTasksDetails  # noqa: E501
from swagger_server.models.admin_tasks_patch import AdminTasksPatch  # noqa: E501
from swagger_server.models.status200_ok_no_content import Status200OkNoContent  # noqa: E501
from swagger_server.models.status400_bad_request import Status400BadRequest  # noqa: E501
from swagger_server.models.status401_unauthorized import Status401Unauthorized  # noqa: E501
from swagger_server.models.status403_forbidden import Status403Forbidden  # noqa: E501
from swagger_server.models.status404_not_found import Status404NotFound  # noqa: E501
from swagger_server.models.status500_internal_server_error import Status500InternalServerError  # noqa: E501
from swagger_server import util
from swagger_server.response_code import admin_tasks_controller as rc


def admin_task_runs_get(task=None, status=None, offset=None, limit=None):  # noqa: E501
    """Get list of Task Runs

    Get list of Task Runs # noqa: E501

    :param task: task singleton key
    :type task: str
    :param status: task run status
    :type status: str
    :param offset: number of items to skip before starting to collect the result set
    :type offset: int
    :param limit: maximum number of results to return per page (1 or more)
    :type limit: int

    :rtype: AdminTaskRuns
    """
    return rc.admin_task_runs_get(task, status, offset, limit)


def admin_task_runs_uuid_get(uuid):  # noqa: E501
    """Get single Task Run by UUID

    Get single Task Run by UUID # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: AdminTaskRunsDetails
    """
    return rc.admin_task_runs_uuid_get(uuid)


def admin_tasks_get(offset=None, limit=None):  # noqa: E501
    """Get list of Task Definitions

    Get list of Task Definitions # noqa: E501

    :param offset: number of items to skip before starting to collect the result set
    :type offset: int
    :param limit: maximum number of results to return per page (1 or more)
    :type limit: int

    :rtype: AdminTasks
    """
    return rc.admin_tasks_get(offset, limit)


def admin_tasks_name_get(name):  # noqa: E501
    """Get single Task Definition by name

    Get single Task Definition by name # noqa: E501

    :param name: task name
    :type name: str

    :rtype: AdminTasksDetails
    """
    return rc.admin_tasks_name_get(name)


def admin_tasks_name_patch(name, body=None):  # noqa: E501
    """Update single Task Definition by name

    Update single Task Definition by name # noqa: E501

    :param name: task name
    :type name: str
    :param body: Update a Task Definition
    :type body: dict | bytes

    :rtype: Status200OkNoContent
    """
    if connexion.request.is_json:
        body = AdminTasksPatch.from_dict(connexion.request.get_json())  # noqa: E501
    return rc.admin_tasks_name_patch(name, body)


def admin_tasks_name_runs_post(name):  # noqa: E501
    """Request an immediate run of a Task Definition by name

    Request an immediate run of a Task Definition by name (enqueues a job_queue job consumed by the worker; works even when the task is disabled) # noqa: E501

    :param name: task name
    :type name: str

    :rtype: Status200OkNoContent
    """
    return rc.admin_tasks_name_runs_post(name)
