import os

from swagger_server.api_logger import consoleLogger
from swagger_server.database.models.people import FabricPeople, UserSubjectIdentifiers
from swagger_server.models.check_cookie import CheckCookie, CheckCookieResults  # noqa: E501
from swagger_server.response_code.cors_response import cors_200, cors_500
from swagger_server.response_code.people_utils import bootstrap_person_from_login_claims
from swagger_server.response_code.person_refresh import enqueue_person_refresh, person_is_stale
from swagger_server.response_code.vouch_utils import vouch_get_custom_claims


def check_cookie_get():  # noqa: E501
    """Check FABRIC Service Cookie

    Check FABRIC Service Cookie # noqa: E501


    :rtype: CheckCookie
    """
    try:
        # get claims from cookie
        claims = vouch_get_custom_claims()
        check_cookie = CheckCookieResults()
        if claims:
            check_cookie.cookie_name = os.getenv('VOUCH_COOKIE_NAME')
            cookie_attributes = {
                'email': claims.get('email') if claims.get('email') else 'CLAIM_NOT_FOUND',
                'family_name': claims.get('family_name') if claims.get('family_name') else 'CLAIM_NOT_FOUND',
                'given_name': claims.get('given_name') if claims.get('given_name') else 'CLAIM_NOT_FOUND',
                'name': claims.get('name') if claims.get('name') else 'CLAIM_NOT_FOUND',
                'sub': claims.get('sub') if claims.get('sub') else 'CLAIM_NOT_FOUND'
            }
            check_cookie.cookie_attributes = cookie_attributes
            check_cookie.fabric_attributes = get_fabric_attributes(oidc_sub=claims.get('sub'), claims=claims)
        else:
            check_cookie.cookie_name = 'COOKIE_NOT_FOUND'
            check_cookie.cookie_attributes = {}
            check_cookie.fabric_attributes = {}
        # set CheckCookie object and return
        response = CheckCookie()
        response.results = [check_cookie]
        response.size = len(response.results)
        response.status = 200
        response.type = 'check-cookie'
        return cors_200(response_body=response)
    except Exception as exc:
        details = 'Oops! something went wrong with check_cookie_get(): {0}'.format(exc)
        consoleLogger.error(details)
        return cors_500(details=details)


def get_fabric_attributes(oidc_sub: str = None, claims: dict = None) -> dict:
    sub_identifier = UserSubjectIdentifiers.query.filter(
        UserSubjectIdentifiers.sub == oidc_sub
    ).one_or_none()
    if sub_identifier:
        # is a FABRIC user - local inspect only (step 13c): a stale COmanage
        # mirror is refreshed by the worker person_refresh job (the legacy
        # path ran a sync COmanage refresh on EVERY check-cookie)
        fab_person = FabricPeople.query.filter_by(
            id=sub_identifier.people_id
        ).one_or_none()
        if fab_person and person_is_stale(fab_person):
            enqueue_person_refresh(str(fab_person.uuid), reason='check_cookie')
    else:
        # might be a new FABRIC user, or a returning user with a new sub -
        # bootstrap creates or heals synchronously (step 13c: sync creation is
        # confined to check-cookie/whoami)
        fab_person = bootstrap_person_from_login_claims()
        if fab_person is not None and not fab_person.id:
            # not an enrolled COmanage user
            fab_person = None
    if fab_person:
        roles = [r.name for r in fab_person.roles]
        roles.sort(key=str.casefold)
        fabric_attributes = {
            'affiliation': [p.affiliation for p in fab_person.user_org_affiliations],
            'roles': roles,
            'sub': [p.sub for p in fab_person.user_sub_identities],
            'uuid': str(fab_person.uuid)
        }
    else:
        fabric_attributes = {}

    return fabric_attributes
