import base64
import gzip
import logging
import os
from enum import Enum

import jwt
from flask import g, request

from swagger_server.response_code.auth_cache_utils import get_cached_public_signing_key
from swagger_server.response_code.static_tokens import (
    audit_static_token,
    managed_token_operation_allowed,
    record_managed_token_use,
    resolve_static_token,
)


class IdSourceEnum(Enum):
    COOKIE = 'cookie-vouch-proxy'
    READONLY = 'token-readonly'
    SERVICES = 'token-services'
    STORAGE_OPERATOR = 'token-storage-operator'
    USER = 'token-user'


def _empty_claims() -> dict:
    return {
        'aud': None,
        'email': None,
        'family_name': None,
        'given_name': None,
        'iss': None,
        'name': None,
        'source': None,
        'sub': None
    }


def use_vouch_cookie_claims_for_request() -> None:
    """Pin identity resolution to the signed cookie for a cookie-only route."""
    g.fabric_auth_cookie_only = True


def vouch_get_custom_claims() -> dict:
    """
    Claim source - cookie-vouch-proxy

    Vouch Proxy requested CustomClaims
    - aud - the audience of the id_token, which is the client_id of the OIDC client
    - email - an email address
    - family_name - last name
    - given_name - first name
    - iss - the issuer of the id_token
    - name - display/full name
    - sub - a unique identifier for the user
    - token_id - an identifier for the returned id_token
    """
    try:
        token = None if getattr(g, 'fabric_auth_cookie_only', False) else request.headers.get('Authorization', None)
        if token:
            claims = token_get_custom_claims(token=token.replace('Bearer ', ''))
        else:
            # get base64 encoded gzipped vouch JWT
            base64_encoded_gzip_vouch_jwt = request.cookies.get(os.getenv('VOUCH_COOKIE_NAME'))
            # decode base64
            encoded_gzip_vouch_jwt_bytes = base64.urlsafe_b64decode(base64_encoded_gzip_vouch_jwt)
            # gzip decompress
            vouch_jwt_bytes = gzip.decompress(encoded_gzip_vouch_jwt_bytes)
            # decode bytes
            vouch_jwt = vouch_jwt_bytes.decode('utf-8')
            # decode JWT using Vouch Proxy secret key (do not verify aud)
            vouch_json = jwt.decode(
                jwt=vouch_jwt,
                key=os.getenv('VOUCH_JWT_SECRET'),
                algorithms=["HS256"],
                options={"verify_aud": False}
            )
            claims = vouch_json.get('CustomClaims')
            claims.update(source=IdSourceEnum.COOKIE.value)
    except Exception as exc:
        logging.warning("Missing cookie: {0} - {1}".format(os.getenv('VOUCH_COOKIE_NAME'), exc))
        claims = _empty_claims()
    return claims


def token_get_custom_claims(token: str) -> dict:
    """
    Map CM token claim to format of vouch claim and return

    Claims sources
    - token-user
    - token-services
    - token-storage-operator

    CM token claims
    {
        "acr": "urn:oasis:names:tc:SAML:2.0:ac:classes:PasswordProtectedTransport",
        "email": "stealey@unc.edu",
        "given_name": "Michael",
        "family_name": "Stealey",
        "name": "Michael Stealey",
        "iss": "https://cilogon.org",
        "sub": "http://cilogon.org/serverA/users/242181",
        "aud": "cilogon:/client_id/297ddfadc5eaba5eba9c89868aa9627d",
        "jti": "https://cilogon.org/oauth2/idToken/2687221d4c70648bb40c5aad214ede85/1684771926776",
        "auth_time": 1684771926,
        "exp": 1684775543,
        "iat": 1684771943,
        "projects": [...],
        "roles": [...],
        "scope": "all",
        "uuid": "b12b961d-98ec-46f1-a938-af7a5ec0410b"
    }

    Example vouch claims
    {
        'aud': 'cilogon:/client_id/617cecdd74e32be4d818ca1151531dff',
        'email': 'michael.j.stealey@gmail.com',
        'family_name': 'J. Stealey',
        'given_name': 'Michael',
        'iss': 'https://cilogon.org',
        'name': 'Michael J. Stealey',
        'sub': 'http://cilogon.org/serverA/users/2911496'
    }
    """
    try:
        token_class, managed_record = resolve_static_token(token)
        managed_uuid = managed_record.uuid if managed_record else None
        if managed_record is not None:
            if not managed_token_operation_allowed(managed_record):
                return _empty_claims()
            record_managed_token_use(managed_record)
        # the credential itself is the actor for every service-token class:
        # remember which managed record authenticated the request so write
        # handlers can attribute the row to a token instead of a person (W1b).
        # Claim resolution must not start depending on an app context -- outside
        # one there is simply nothing to attribute to.
        try:
            g.fabric_service_token_uuid = str(managed_uuid) if managed_uuid else None
        except RuntimeError:
            pass
        if token_class == 'storage_operator':
            audit_static_token(token_class, token_uuid=managed_uuid)
            # W1b: synthetic claims, never a borrowed human identity. 'sub' is
            # None, so the token resolves to an empty FabricPeople and each of
            # its five granted operations must authorize it explicitly by
            # id_source -- exactly how 'services' and 'readonly' already work.
            claims = {
                'aud': 'FABRIC',
                'email': None,
                'family_name': 'Operator',
                'given_name': 'STORAGE',
                'iss': 'core-api',
                'name': 'FABRIC Storage Operator',
                'source': IdSourceEnum.STORAGE_OPERATOR.value,
                'sub': None
            }
        elif token_class == 'readonly':
            audit_static_token(token_class, token_uuid=managed_uuid)
            claims = {
                'aud': 'FABRIC',
                'email': None,
                'family_name': 'Services',
                'given_name': 'READONLY',
                'iss': 'core-api',
                'name': 'FABRIC Read Only',
                'source': IdSourceEnum.READONLY.value,
                'sub': None
            }
        elif token_class == 'services':
            audit_static_token(token_class, token_uuid=managed_uuid)
            claims = {
                'aud': 'FABRIC',
                'email': None,
                'family_name': 'Services',
                'given_name': 'FABRIC',
                'iss': 'core-api',
                'name': 'FABRIC Services',
                'source': IdSourceEnum.SERVICES.value,
                'sub': None
            }
        # process normal user tokens
        else:
            # worker-owned PSK cache read (step 9c) - raises when no usable
            # stored key exists, landing in the except below (empty claims)
            public_signing_key = get_cached_public_signing_key()
            token_json = jwt.decode(
                jwt=token,
                key=public_signing_key,
                algorithms=["RS256"],
                options={"verify_aud": False}
            )
            claims = {
                'aud': token_json.get('aud'),
                'email': token_json.get('email'),
                'family_name': token_json.get('family_name'),
                'given_name': token_json.get('given_name'),
                'iss': token_json.get('iss'),
                'name': token_json.get('name'),
                'source': IdSourceEnum.USER.value,
                'sub': token_json.get('sub')
            }
    except Exception as exc:
        print(exc)
        claims = _empty_claims()
    return claims


def service_token_actor_uuid() -> str | None:
    """UUID of the managed service token that authenticated this request.

    None for a request authenticated by the env bootstrap token (no managed
    record exists to attribute to) or by a human credential.
    """
    return getattr(g, 'fabric_service_token_uuid', None)
