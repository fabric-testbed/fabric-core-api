from swagger_server.response_code import admin_worker_controller as rc


def admin_worker_health_get():  # noqa: E501
    """Get worker and queue health

    Get aggregate worker replica liveness and queue depth/backlog health # noqa: E501


    :rtype: AdminWorkerHealth
    """
    return rc.admin_worker_health_get()
