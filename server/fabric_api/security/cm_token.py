"""Credential Manager JWT validation + claim shaping (step 16a).

Ports the CM half of the legacy bearer path: RS256 verify against the
worker-cached public signing key (verify_aud disabled — signature + exp
only, as legacy), revocation check against the cached TRL (sha256 of the
bare JWT; any hashing failure denies), and the vouch-shaped claim mapping.
The synthetic claim dicts for the three service-token classes are
byte-identical to legacy token_get_custom_claims (pinned by
test_fastapi_auth_unit.py).
"""

import hashlib
import re

from swagger_server.api_logger import consoleLogger

from fabric_api.security import auth_cache
from fabric_api.security.vouch import IdSource

import jwt

# Synthetic claims per service-token class (W1b): never a borrowed human
# identity — sub is None, so the token resolves to a blank person and each
# granted operation must authorize it explicitly by id_source.
_SYNTHETIC_CLAIMS = {
    "storage_operator": {
        "aud": "FABRIC",
        "email": None,
        "family_name": "Operator",
        "given_name": "STORAGE",
        "iss": "core-api",
        "name": "FABRIC Storage Operator",
        "source": IdSource.STORAGE_OPERATOR.value,
        "sub": None,
    },
    "readonly": {
        "aud": "FABRIC",
        "email": None,
        "family_name": "Services",
        "given_name": "READONLY",
        "iss": "core-api",
        "name": "FABRIC Read Only",
        "source": IdSource.READONLY.value,
        "sub": None,
    },
    "services": {
        "aud": "FABRIC",
        "email": None,
        "family_name": "Services",
        "given_name": "FABRIC",
        "iss": "core-api",
        "name": "FABRIC Services",
        "source": IdSource.SERVICES.value,
        "sub": None,
    },
}


def synthetic_claims(token_class: str) -> dict:
    """Claims for an env/managed service token of the given class."""
    return dict(_SYNTHETIC_CLAIMS[token_class])


def cm_claims(token_json: dict) -> dict:
    """Map decoded CM token claims to the vouch claim shape (source=token-user)."""
    return {
        "aud": token_json.get("aud"),
        "email": token_json.get("email"),
        "family_name": token_json.get("family_name"),
        "given_name": token_json.get("given_name"),
        "iss": token_json.get("iss"),
        "name": token_json.get("name"),
        "source": IdSource.USER.value,
        "sub": token_json.get("sub"),
    }


async def decode_cm_token(engine, session_factory, bare_token: str, path: str = "n/a"):
    """Decode a bare CM JWT. Returns the raw token_json dict, or None.

    PSK read fails CLOSED (raises inside, lands here as None -> 401 on the
    strict path, empty claims on the optional path — both as legacy).
    """
    try:
        public_signing_key = await auth_cache.get_cached_public_signing_key(
            engine, session_factory
        )
        return jwt.decode(
            jwt=bare_token,
            key=public_signing_key,
            algorithms=["RS256"],
            options={"verify_aud": False},
        )
    except Exception as exc:
        consoleLogger.info(
            "decode_cm_token(): {0}: {1} (path={2})".format(
                type(exc).__name__, exc, path
            )
        )
        return None


# A CM token in canonical compact-JWS form: three unpadded base64url segments
# and nothing else. The TRL holds sha256 of each token as issued, so any
# encoding variant the JWT library still verifies (PyJWT 2.15.1 accepts
# trailing '=' on the signature; <=2.13 also accepted non-canonical final
# characters) would hash differently and walk past a revocation.
_CANONICAL_JWS = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


async def is_token_revoked(engine, session_factory, bare_token: str) -> bool:
    """Check a bare CM JWT against the cached TRL. Hash failure denies."""
    if not _CANONICAL_JWS.fullmatch(bare_token):
        consoleLogger.info("is_token_revoked(): non-canonical token; denying")
        return True
    revocation_list = await auth_cache.get_cached_token_revocation_list(
        engine, session_factory
    )
    try:
        token_hash = hashlib.new("sha256")
        token_hash.update(bare_token.encode())
        if token_hash.hexdigest() in revocation_list:
            return True
    except Exception as exc:
        consoleLogger.warning("is_token_revoked(): {0!r}; denying".format(exc))
        return True
    return False
