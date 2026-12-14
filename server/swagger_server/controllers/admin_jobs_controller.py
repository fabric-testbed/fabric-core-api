from swagger_server.response_code import admin_jobs_controller as rc


def admin_jobs_get(status=None, job_type=None, offset=None, limit=None):  # noqa: E501
    """Get list of Jobs

    Get list of durable worker queue Jobs # noqa: E501

    :param status: job status
    :type status: str
    :param job_type: job type discriminator
    :type job_type: str
    :param offset: number of items to skip before starting to collect the result set
    :type offset: int
    :param limit: maximum number of results to return per page (1 or more)
    :type limit: int

    :rtype: AdminJobs
    """
    return rc.admin_jobs_get(status, job_type, offset, limit)


def admin_jobs_uuid_get(uuid):  # noqa: E501
    """Get single Job by UUID

    Get single durable worker queue Job by UUID # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: AdminJobsDetails
    """
    return rc.admin_jobs_uuid_get(uuid)


def admin_jobs_uuid_cancel_post(uuid):  # noqa: E501
    """Cancel a queued Job by UUID

    Cancel a queued Job by UUID (queued-only guarded transition to a terminal failed state) # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: Status200OkNoContent
    """
    return rc.admin_jobs_uuid_cancel_post(uuid)


def admin_jobs_uuid_retry_post(uuid):  # noqa: E501
    """Retry a dead-lettered or failed Job by UUID

    Retry a dead-lettered or failed Job by UUID (requeued with a fresh attempt budget) # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: Status200OkNoContent
    """
    return rc.admin_jobs_uuid_retry_post(uuid)
