import connexion
import six

from swagger_server.models.admin_service_tokens import AdminServiceTokens  # noqa: E501
from swagger_server.models.admin_service_tokens_created import AdminServiceTokensCreated  # noqa: E501
from swagger_server.models.admin_service_tokens_details import AdminServiceTokensDetails  # noqa: E501
from swagger_server.models.admin_service_tokens_post import AdminServiceTokensPost  # noqa: E501
from swagger_server.models.admin_service_tokens_rotate_post import AdminServiceTokensRotatePost  # noqa: E501
from swagger_server.models.status200_ok_no_content import Status200OkNoContent  # noqa: E501
from swagger_server.models.status400_bad_request import Status400BadRequest  # noqa: E501
from swagger_server.models.status401_unauthorized import Status401Unauthorized  # noqa: E501
from swagger_server.models.status403_forbidden import Status403Forbidden  # noqa: E501
from swagger_server.models.status404_not_found import Status404NotFound  # noqa: E501
from swagger_server.models.status500_internal_server_error import Status500InternalServerError  # noqa: E501
from swagger_server import util
from swagger_server.response_code import admin_service_tokens_controller as rc


def admin_service_tokens_get(offset=None, limit=None):  # noqa: E501
    """Get list of managed Service Tokens

    Get list of managed Service Tokens # noqa: E501

    :param offset: number of items to skip before starting to collect the result set
    :type offset: int
    :param limit: maximum number of results to return per page (1 or more)
    :type limit: int

    :rtype: AdminServiceTokens
    """
    return rc.admin_service_tokens_get(offset, limit)


def admin_service_tokens_post(body=None):  # noqa: E501
    """Create a managed Service Token

    Create a managed Service Token (the plaintext token is returned only in this response) # noqa: E501

    :param body: Create a managed Service Token
    :type body: dict | bytes

    :rtype: AdminServiceTokensCreated
    """
    if connexion.request.is_json:
        body = AdminServiceTokensPost.from_dict(connexion.request.get_json())  # noqa: E501
    return rc.admin_service_tokens_post(body)


def admin_service_tokens_uuid_get(uuid):  # noqa: E501
    """Get single managed Service Token by UUID

    Get single managed Service Token by UUID # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: AdminServiceTokensDetails
    """
    return rc.admin_service_tokens_uuid_get(uuid)


def admin_service_tokens_uuid_revoke_post(uuid):  # noqa: E501
    """Revoke a managed Service Token by UUID

    Revoke a managed Service Token by UUID (immediate; a revoked token cannot be rotated back) # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str

    :rtype: Status200OkNoContent
    """
    return rc.admin_service_tokens_uuid_revoke_post(uuid)


def admin_service_tokens_uuid_rotate_post(uuid, body=None):  # noqa: E501
    """Rotate a managed Service Token by UUID

    Rotate a managed Service Token by UUID (replaces the credential; the new plaintext token is returned only in this response; the prior credential stops verifying immediately). An optional body may set a new expires_on in the same step, which also renews a token that has expired but is not revoked; without it the expiry is left as it is # noqa: E501

    :param uuid: universally unique identifier
    :type uuid: str
    :param body: Optionally set a new expiry while rotating a managed Service Token
    :type body: dict | bytes

    :rtype: AdminServiceTokensCreated
    """
    if connexion.request.is_json:
        body = AdminServiceTokensRotatePost.from_dict(connexion.request.get_json())  # noqa: E501
    return rc.admin_service_tokens_uuid_rotate_post(uuid, body)
