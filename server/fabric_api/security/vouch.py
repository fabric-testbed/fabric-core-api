"""Vouch-proxy cookie decoding (step 16a) — the pure half of the cookie path.

Byte-exact port of the legacy decode chain (response_code/vouch_utils.py):
urlsafe_b64decode -> gzip.decompress -> utf-8 decode -> jwt.decode(HS256,
VOUCH_JWT_SECRET, verify_aud disabled), claims under CustomClaims. Same
secret, same cookie — invisible to Vouch Proxy and peer services
(core-api-plan.md Phase 2). Any failure yields the legacy empty-claims
dict, never an exception. No DB, no framework imports: callers resolve the
person separately (deps/auth.py).
"""

import base64
import gzip
import logging
import os
from enum import Enum

import jwt


class IdSource(Enum):
    """Identity sources — values byte-identical to legacy IdSourceEnum."""

    COOKIE = "cookie-vouch-proxy"
    READONLY = "token-readonly"
    SERVICES = "token-services"
    STORAGE_OPERATOR = "token-storage-operator"
    USER = "token-user"


def empty_claims() -> dict:
    """The legacy all-None claim shape returned on every decode failure."""
    return {
        "aud": None,
        "email": None,
        "family_name": None,
        "given_name": None,
        "iss": None,
        "name": None,
        "source": None,
        "sub": None,
    }


def decode_vouch_cookie(cookie_value: str) -> dict:
    """Decode a vouch cookie value to its CustomClaims (+ source), or empty claims.

    exp is enforced by PyJWT's default verify_exp, exactly as legacy.
    """
    try:
        encoded_gzip_vouch_jwt_bytes = base64.urlsafe_b64decode(cookie_value)
        vouch_jwt_bytes = gzip.decompress(encoded_gzip_vouch_jwt_bytes)
        vouch_jwt = vouch_jwt_bytes.decode("utf-8")
        vouch_json = jwt.decode(
            jwt=vouch_jwt,
            key=os.getenv("VOUCH_JWT_SECRET"),
            algorithms=["HS256"],
            options={"verify_aud": False},
        )
        claims = vouch_json.get("CustomClaims")
        claims.update(source=IdSource.COOKIE.value)
    except Exception as exc:
        logging.warning(
            "Missing cookie: {0} - {1}".format(os.getenv("VOUCH_COOKIE_NAME"), exc)
        )
        claims = empty_claims()
    return claims


def valid_cookie_claims(claims: dict) -> bool:
    """Legacy decorators._valid_vouch_cookie_claims predicate."""
    return bool(
        claims and claims.get("source") == IdSource.COOKIE.value and claims.get("sub")
    )
