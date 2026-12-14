"""A revoked CM token stays revoked under every encoding PyJWT still verifies.

The TRL holds sha256 of each token as the Credential Manager issued it, and
both bearer paths (legacy ``decorators.validate_authorization_token`` and the
FastAPI ``cm_token`` pair) hash the presented string. Any re-encoding the JWT
library accepts therefore re-mints a revoked token (Dependabot #33,
CVE-2026-102269): PyJWT <=2.13 verified signatures with altered unused low
bits in the final base64url character, and 2.15.1 verifies a signature with
trailing ``=`` padding. These drive the real decode + revocation chain on both
stacks with a locally generated RS256 key — no DB, no network.
"""

import asyncio
import hashlib

import flask
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from swagger_server.response_code import decorators

_B64URL = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_TOKEN = jwt.encode({"sub": "revoked-user", "iss": "cm"}, _KEY, algorithm="RS256")


def _altered_signature(token: str) -> str:
    # A 256-byte RS256 signature is 342 base64url chars: the last one carries
    # 4 unused low bits, so changing them leaves the decoded bytes identical.
    header, payload, sig = token.split(".")
    i = _B64URL.index(sig[-1])
    alt = _B64URL[(i & ~0xF) | ((i + 1) & 0xF)]
    return f"{header}.{payload}.{sig[:-1]}{alt}"


def _padded_header(token: str) -> str:
    header, payload, sig = token.split(".")
    return f"{header}=.{payload}.{sig}"


VARIANTS = {
    "signature-padded-==": lambda t: t + "==",
    "signature-padded-=": lambda t: t + "=",
    "signature-altered-low-bits": _altered_signature,
    "header-padded": _padded_header,
    "trailing-space": lambda t: t + " ",
    "trailing-newline": lambda t: t + "\n",
}


def _trl(*tokens):
    return [hashlib.sha256(t.encode()).hexdigest() for t in tokens]


# ---------------------------------------------------------------------------
# legacy (Flask/Connexion) bearer path
# ---------------------------------------------------------------------------


@pytest.fixture
def legacy(monkeypatch):
    for var in (
        "ANSIBLE_AUTHORIZATION_TOKEN",
        "READONLY_AUTHORIZATION_TOKEN",
        "SERVICES_AUTHORIZATION_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(
        decorators, "get_cached_public_signing_key", lambda: _KEY.public_key()
    )
    trl = []
    monkeypatch.setattr(decorators, "get_token_revocation_list", lambda: trl)

    def validate(token):
        with flask.Flask(__name__).test_request_context("/projects"):
            return decorators.validate_authorization_token("Bearer " + token)

    return validate, trl


def test_legacy_accepts_canonical_unrevoked_token(legacy):
    validate, _ = legacy
    assert validate(_TOKEN) is True


def test_legacy_denies_canonical_revoked_token(legacy):
    validate, trl = legacy
    trl.extend(_trl(_TOKEN))
    assert validate(_TOKEN) is False


@pytest.mark.parametrize("variant", VARIANTS)
def test_legacy_denies_reencoded_revoked_token(legacy, variant):
    validate, trl = legacy
    trl.extend(_trl(_TOKEN))
    assert validate(VARIANTS[variant](_TOKEN)) is False


# ---------------------------------------------------------------------------
# FastAPI bearer path (decode_cm_token + is_token_revoked, as deps/auth.py)
# ---------------------------------------------------------------------------


@pytest.fixture
def fastapi_path(monkeypatch):
    # fabric_api needs the pilot group; the legacy arms above run without it
    pytest.importorskip("fastapi")
    from fabric_api.security import auth_cache, cm_token

    async def psk(engine, session_factory):
        return _KEY.public_key()

    trl = []

    async def get_trl(engine, session_factory):
        return trl

    monkeypatch.setattr(auth_cache, "get_cached_public_signing_key", psk)
    monkeypatch.setattr(auth_cache, "get_cached_token_revocation_list", get_trl)

    async def chain(token):
        if await cm_token.decode_cm_token(None, None, token) is None:
            return False
        return not await cm_token.is_token_revoked(None, None, token)

    return (lambda token: asyncio.run(chain(token))), trl, cm_token


def test_fastapi_accepts_canonical_unrevoked_token(fastapi_path):
    validate, _, _ = fastapi_path
    assert validate(_TOKEN) is True


def test_fastapi_denies_canonical_revoked_token(fastapi_path):
    validate, trl, _ = fastapi_path
    trl.extend(_trl(_TOKEN))
    assert validate(_TOKEN) is False


@pytest.mark.parametrize("variant", VARIANTS)
def test_fastapi_denies_reencoded_revoked_token(fastapi_path, variant):
    validate, trl, _ = fastapi_path
    trl.extend(_trl(_TOKEN))
    assert validate(VARIANTS[variant](_TOKEN)) is False


# ---------------------------------------------------------------------------
# the guard itself, independent of what the library tolerates
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("variant", ["signature-padded-==", "header-padded"])
def test_is_token_revoked_denies_non_canonical_even_with_empty_trl(
    legacy, fastapi_path, variant
):
    token = VARIANTS[variant](_TOKEN)
    assert decorators.is_token_revoked(token) is True
    _, _, cm_token = fastapi_path
    assert asyncio.run(cm_token.is_token_revoked(None, None, token)) is True


def test_altered_low_bits_rejected_by_library():
    # Not caught by _CANONICAL_JWS (every char is still base64url): this
    # variant is closed only by PyJWT >= 2.14 enforcing canonical encoding,
    # so a downgrade below the pyproject floor fails here.
    with pytest.raises(jwt.DecodeError):
        jwt.decode(_altered_signature(_TOKEN), _KEY.public_key(), algorithms=["RS256"])
