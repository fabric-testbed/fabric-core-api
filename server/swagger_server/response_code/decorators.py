import hashlib
import os
import re
from functools import wraps

import jwt
from flask import request

from swagger_server.api_logger import consoleLogger
from swagger_server.response_code.auth_cache_utils import (
    get_cached_public_signing_key,
    get_cached_token_revocation_list,
)
from swagger_server.response_code.cors_response import cors_401
from swagger_server.response_code.static_tokens import (
    _constant_time_equals,
    audit_bastion_accepted,
    audit_static_token,
    managed_token_operation_allowed,
    presents_managed_token,
    record_managed_token_use,
    resolve_bastion_token,
    resolve_static_token,
)
from swagger_server.response_code.vouch_utils import (
    IdSourceEnum,
    use_vouch_cookie_claims_for_request,
    vouch_get_custom_claims,
)


def _valid_vouch_cookie_claims() -> bool:
    claims = vouch_get_custom_claims()
    return bool(
        claims
        and claims.get('source') == IdSourceEnum.COOKIE.value
        and claims.get('sub')
    )


def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if os.getenv('VOUCH_COOKIE_NAME') not in request.cookies:
            details = 'Login required: {0}'.format(os.getenv('CORE_API_401_UNAUTHORIZED_TEXT'))
            consoleLogger.info("login_required(): {0}".format(details))
            return cors_401(details=details)
        # Cookie-only operations must never let an Authorization header replace
        # the identity the route contract requires. The request-local marker is
        # also observed by in-handler calls through get_person_by_login_claims.
        use_vouch_cookie_claims_for_request()
        if not _valid_vouch_cookie_claims():
            details = 'Cookie signature has expired: {0}'.format(os.getenv('CORE_API_401_UNAUTHORIZED_TEXT'))
            consoleLogger.info("login_required(): {0}".format(details))
            return cors_401(details=details)

        return f(*args, **kwargs)

    return decorated_function


def secret_required(f):
    """The bastion gate (W1d dual-accept).

    1. An Authorization header presenting a managed ``fabt_`` token is decided
       on the managed record alone: accepted only as a valid, unexpired,
       unrevoked ``bastion``-class token allowed ``bastionkeys_get``; anything
       else is a terminal 401. It is never compared to SSH_KEY_SECRET and
       never falls through to ``?secret=``, even beside a correct one.
    2. Otherwise the legacy ``?secret=`` comparison, unchanged. Any other
       Authorization header is ignored here, as it always was.

    Each acceptance writes one ``AUTHN bastion accepted: transport=...`` line
    to the metrics log; the managed line also records whether a ``secret``
    query parameter was present (``query_secret=``). A rejection logs its reason only: the managed path
    through ``AUTHN managed-token rejected: reason=``, the query path on the
    console as before. No line carries a credential.
    """
    @wraps(f)
    def decorated_function(*args, **kwargs):
        authorization = request.headers.get('Authorization')
        if presents_managed_token(authorization):
            record = resolve_bastion_token(authorization)
            if record is None:
                details = 'Secret required: invalid bastion token'
                consoleLogger.info("secret_required(): {0}".format(details))
                return cors_401(details=details)
            record_managed_token_use(record)
            audit_bastion_accepted('managed', token_uuid=record.uuid)
            return f(*args, **kwargs)
        try:
            secret = request.args.get('secret')
        except Exception as exc:
            details = 'Exception: {0}'.format(exc)
            consoleLogger.info("secret_required(): {0}".format(details))
            return cors_401(details=details)
        if not _constant_time_equals(secret, os.getenv('SSH_KEY_SECRET')):
            details = 'Secret required: incorrect secret provided' if secret \
                else 'Secret required: no credential provided'
            consoleLogger.info("secret_required(): {0}".format(details))
            return cors_401(details=details)

        audit_bastion_accepted('query')
        return f(*args, **kwargs)

    return decorated_function


def login_or_token_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'authorization' in [h.casefold() for h in request.headers.keys()]:
            if validate_authorization_token(request.headers.get('authorization')):
                return f(*args, **kwargs)
            else:
                details = 'Login or Valid Token required: {0}'.format(os.getenv('CORE_API_401_UNAUTHORIZED_TEXT'))
                consoleLogger.info("login_or_token_required(): {0}".format(details))
                return cors_401(details=details)
        if os.getenv('VOUCH_COOKIE_NAME') not in request.cookies:
            details = 'Login or Valid Token required: {0}'.format(os.getenv('CORE_API_401_UNAUTHORIZED_TEXT'))
            consoleLogger.info("login_or_token_required(): {0}".format(details))
            return cors_401(details=details)
        use_vouch_cookie_claims_for_request()
        if not _valid_vouch_cookie_claims():
            details = 'Cookie signature has expired: {0}'.format(os.getenv('CORE_API_401_UNAUTHORIZED_TEXT'))
            consoleLogger.info("login_or_token_required(): {0}".format(details))
            return cors_401(details=details)

        return f(*args, **kwargs)

    return decorated_function


def validate_authorization_token(token: str) -> bool:
    is_valid = False
    # Static service tokens (Ansible / read-only / services) accepted as a
    # bootstrap fallback until managed DB-backed tokens land - constant-time
    # compare + audit log (see static_token_class()).
    token_class, managed_record = resolve_static_token(token, expected_prefix='Bearer ')
    if token_class is not None:
        if managed_record is not None and not managed_token_operation_allowed(managed_record):
            # scoped managed token, operation outside allowed_operations
            is_valid = False
        else:
            if managed_record is not None:
                record_managed_token_use(managed_record)
            audit_static_token(
                token_class,
                token_uuid=managed_record.uuid if managed_record else None,
            )
            is_valid = True
    # Handle CM based tokens
    else:
        try:
            # worker-owned PSK cache read (step 9c) - raises when no usable
            # stored key exists, landing in the except below (fail closed)
            public_signing_key = get_cached_public_signing_key()
            token = token.replace('Bearer ', '')
            token_json = jwt.decode(
                jwt=token,
                key=public_signing_key,
                algorithms=["RS256"],
                options={"verify_aud": False}
            )
            if not is_token_revoked(token=token):
                is_valid = True
        except Exception as exc:
            consoleLogger.info(
                "validate_authorization_token(): {0}: {1} (path={2})".format(
                    type(exc).__name__, exc, request.path
                )
            )
            is_valid = False
    return is_valid


# A CM token in canonical compact-JWS form: three unpadded base64url segments
# and nothing else. The TRL holds sha256 of each token as issued, so any
# encoding variant the JWT library still verifies (PyJWT 2.15.1 accepts
# trailing '=' on the signature; <=2.13 also accepted non-canonical final
# characters) would hash differently and walk past a revocation.
_CANONICAL_JWS = re.compile(r'[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+')


def is_token_revoked(token: str) -> bool:
    """
    Check all incoming tokens against a token revocation list (TRL)
    """
    if not _CANONICAL_JWS.fullmatch(token):
        return True
    revocation_list = get_token_revocation_list()
    try:
        token_hash = hashlib.new('sha256')
        token_hash.update(token.encode())
        if token_hash.hexdigest() in revocation_list:
            return True
    except Exception as exc:
        print(exc)
        return True
    return False


def get_token_revocation_list() -> [str]:
    """
    Token Revocation List (TRL) - worker-owned cache read (step 9c, fails open)
    """
    return get_cached_token_revocation_list()
