"""Environment-driven configuration for the FastAPI pilot.

Env var names are preserved from the Connexion deployment (CORE_API_*,
POSTGRES_*, NGINX_ACCESS_CONTROL_ALLOW_ORIGIN, CORS_ALLOWED_ORIGINS); the
only pilot-new vars are FASTAPI_PILOT_*. Values are read at call time so
tests can steer them per-case; the legacy app reads some at import time,
which is equivalent whenever both processes share a stable environment.
"""

import os


def json_response_indent() -> int:
    return int(os.getenv("CORE_API_JSON_RESPONSE_INDENT", "0"))


def server_url() -> str:
    return os.getenv("CORE_API_SERVER_URL", "")


def _as_asyncpg(dsn: str) -> str:
    """Normalize any postgresql DSN to the asyncpg driver."""
    if dsn.startswith("postgresql+asyncpg://"):
        return dsn
    for prefix in ("postgresql+psycopg2://", "postgresql://", "postgres://"):
        if dsn.startswith(prefix):
            return "postgresql+asyncpg://" + dsn[len(prefix) :]
    return dsn


def database_dsn() -> str:
    explicit = os.getenv("FASTAPI_PILOT_DATABASE_URI")
    if explicit:
        return _as_asyncpg(explicit)
    return "postgresql+asyncpg://{0}:{1}@{2}:{3}/{4}".format(
        os.getenv("POSTGRES_USER"),
        os.getenv("POSTGRES_PASSWORD"),
        os.getenv("POSTGRES_SERVER"),
        os.getenv("POSTGRES_PORT"),
        os.getenv("POSTGRES_DB"),
    )


def pilot_port() -> int:
    return int(os.getenv("FASTAPI_PILOT_PORT", "6001"))
