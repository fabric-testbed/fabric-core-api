"""Async database plumbing for the pilot.

Reuses the flask_sqlalchemy declarative catalog WITHOUT Flask: importing the
model modules is enough (the db singleton builds its base at instantiation —
the test_retention_live precedent), and the pilot drives the same tables
through its own asyncpg engine. Only announcements is imported here; it maps
no relationships, so the full __main__ import fence is not needed for 14a.
"""

from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from starlette.requests import Request

# The declarative registry resolves relationship targets by STRING name, so
# every model module in the closure must be imported before the first mapper
# use — the same import fence swagger_server/__main__.py performs. Importing
# them here (the pilot's single DB entry point) keeps every service safe.
from swagger_server.database.models import announcements as _m_announcements  # noqa: F401
from swagger_server.database.models import core_api_metrics as _m_metrics  # noqa: F401
from swagger_server.database.models import events as _m_events  # noqa: F401
from swagger_server.database.models import job_queue as _m_job_queue  # noqa: F401
from swagger_server.database.models import operations as _m_operations  # noqa: F401
from swagger_server.database.models import people as _m_people  # noqa: F401
from swagger_server.database.models import preferences as _m_preferences  # noqa: F401
from swagger_server.database.models import profiles as _m_profiles  # noqa: F401
from swagger_server.database.models import projects as _m_projects  # noqa: F401
from swagger_server.database.models import quotas as _m_quotas  # noqa: F401
from swagger_server.database.models import sshkeys as _m_sshkeys  # noqa: F401
from swagger_server.database.models import storage as _m_storage  # noqa: F401
from swagger_server.database.models import tasks as _m_tasks  # noqa: F401
from swagger_server.database.models import tasktracker as _m_tasktracker  # noqa: F401

from fabric_api import config


def build_engine(dsn: str = None):
    return create_async_engine(dsn or config.database_dsn())


def build_session_factory(engine) -> async_sessionmaker:
    return async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


async def get_session(request: Request):
    """FastAPI dependency: one AsyncSession per request."""
    factory = request.app.state.session_factory
    async with factory() as session:
        yield session
