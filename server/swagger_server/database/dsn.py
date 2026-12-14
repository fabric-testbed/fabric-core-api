"""Single source of truth for the Postgres connection URI (step W5a).

Extracted from ``__main__.py`` so the worker health probe can build the same
URI **without importing the Connexion app**. The probe runs as a short-lived
``docker exec`` process on every healthcheck interval; building the app there
would load the OpenAPI spec and the whole controller tree to answer a question
that needs one row.

A probe that computes its DSN differently from the app it is probing is a
probe that can report healthy against the wrong database, so both callers go
through this function.
"""

import os


def database_uri() -> str:
    """Build the SQLAlchemy URI from the deployment's ``POSTGRES_*`` env vars."""
    return "postgresql://{0}:{1}@{2}:{3}/{4}".format(
        os.getenv("POSTGRES_USER"),
        os.getenv("POSTGRES_PASSWORD"),
        os.getenv("POSTGRES_SERVER"),
        os.getenv("POSTGRES_PORT"),
        os.getenv("POSTGRES_DB"),
    )
