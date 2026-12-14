import os

from swagger_server.api_logger import consoleLogger
from swagger_server.models.whoami import Whoami, WhoamiResults  # noqa: E501
from swagger_server.response_code.cors_response import cors_200, cors_401, cors_500
from swagger_server.response_code.decorators import login_or_token_required
from swagger_server.response_code.people_utils import bootstrap_person_from_login_claims, \
    get_person_by_login_claims
from swagger_server.response_code.person_refresh import enqueue_person_refresh, person_is_stale
from swagger_server.response_code.whoami_utils import get_vouch_session_expiry
from swagger_server.response_code.vouch_utils import IdSourceEnum


@login_or_token_required
def whoami_get() -> Whoami:  # noqa: E501
    """Who am I?

    Who am I? # noqa: E501


    :rtype: Whoami
    """
    try:
        # get person from people table
        api_user, id_source = get_person_by_login_claims()
        if id_source in ['exception']:
            consoleLogger.info('WARNING: Exception detected: get_person_by_login_claims')
        if not api_user.co_person_id:
            # step 13c bootstrap: the shared helper no longer creates on miss -
            # first-login creation and sub-drift healing happen HERE (and in
            # check-cookie), synchronously, as the enrollment transition
            api_user = bootstrap_person_from_login_claims()
        if not api_user or not api_user.co_person_id:
            details = 'Enrollment required: {0}'.format(os.getenv('CORE_API_401_UNAUTHORIZED_TEXT'))
            consoleLogger.info("unauthorized_access(): {0}".format(details))
            return cors_401(details=details)
        # step 13c: local state only - a stale COmanage mirror is refreshed by
        # the worker person_refresh job (singleton per person). A None updated
        # stamp is one enqueue, not the legacy refresh-every-call fallback.
        if person_is_stale(api_user):
            consoleLogger.info(
                'ENQUEUE person_refresh: name={0}, last_updated={1}'.format(
                    api_user.display_name, api_user.updated))
            enqueue_person_refresh(str(api_user.uuid), reason='whoami')
        # set WhoamiResults object
        whoami = WhoamiResults()
        whoami.active = api_user.active if api_user.active else False
        whoami.email = api_user.preferred_email if api_user.preferred_email else ''
        whoami.enrolled = True if api_user.co_person_id else False
        whoami.name = api_user.display_name if api_user.display_name else ''
        whoami.uuid = str(api_user.uuid) if api_user.uuid else ''
        whoami.vouch_expiry = get_vouch_session_expiry()
        # set Whoami object and return
        response = Whoami()
        response.results = [whoami]
        response.size = len(response.results)
        response.status = 200
        response.type = 'whoami'
        return cors_200(response_body=response)
    except Exception as exc:
        details = 'Oops! something went wrong with whoami_get(): {0}'.format(exc)
        consoleLogger.error(details)
        return cors_500(details=details)
