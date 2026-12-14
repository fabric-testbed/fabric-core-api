"""Core API metrics computation, worker-owned as of step 9a.

``get_core_api_metrics_overview()`` moved here from
``core_api_metrics_controller.py`` when the overview refresh moved off the
anonymous GET and onto the leader-elected worker (``task_monitor.run_cam_task``).
This module deliberately imports only the DB layer: the controller module pulls
in the COmanage client chain, which cannot even be imported without full
deployment env, and the worker/test import path must stay clean of it.
"""

from datetime import datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from swagger_server.database.advisory_lock import advisory_key
from swagger_server.database.db import db
from swagger_server.database.models.core_api_metrics import (
    CoreApiMetrics as CoreApiMetricsModel,
)
from swagger_server.database.models.core_api_metrics import EnumCoreApiMetricsTypes
# Register string relationship targets for this lean worker import path, which
# does not go through swagger_server.__main__'s full model-import block.
from swagger_server.database.models.preferences import FabricPreferences  # noqa: F401
from swagger_server.database.models.profiles import (  # noqa: F401
    FabricProfilesPeople,
    FabricProfilesProjects,
)
from swagger_server.database.models.sshkeys import FabricSshKeys  # noqa: F401
from swagger_server.database.models.storage import FabricStorage  # noqa: F401
from swagger_server.database.models.people import FabricPeople
from swagger_server.database.models.projects import FabricProjects

CAM_OVERVIEW_REFRESH_LOCK_KEY = advisory_key(
    "fabric-core-api/core-api-metrics", "overview"
)


def _lock_core_api_metrics_overview_refresh():
    """Serialize overview refreshes across periodic, run-now, and deploy paths."""
    db.session.execute(
        text("SELECT pg_advisory_xact_lock(:key)"),
        {"key": CAM_OVERVIEW_REFRESH_LOCK_KEY},
    )


def get_core_api_metrics_overview():
    """Recompute and persist the Core API metrics overview row.

    Upsert (INSERT ... ON CONFLICT (metrics_type) DO UPDATE) of the single
    ``overview`` row — idempotent, so it is safe to re-run on any cadence or via
    admin run-now. uq_core_api_metrics_type owns row uniqueness (step 13a); the
    advisory lock stays to serialize the recompute itself across periodic,
    run-now, and deploy paths so overlapping refreshes do not waste work.

    json_data shape (one element of the API response's ``results``)::

        {
            "last_updated": "2024-04-02 19:50:00.00+00",
            "projects": {"active_cumulative": 164, "non_active_cumulative": 0},
            "users": {
                "active_within_24_hours": 95,
                "active_within_7_days": 218,
                "active_within_30_days": 374,
                "active_within_90_days": 640,
                "active_within_180_days": 959,
                "active_cumulative": 1392,
                "non_active_cumulative": 31
            }
        }
    """
    _lock_core_api_metrics_overview_refresh()
    # recompute the Core API metrics overview
    now = datetime.now(timezone.utc)
    projects_active_cumulative = FabricProjects.query.filter_by(active=True).count()
    projects_non_active_cumulative = FabricProjects.query.filter_by(
        active=False
    ).count()
    users_active_within_24_hours = FabricPeople.query.filter(
        FabricPeople.updated >= (now - timedelta(hours=24))
    ).count()
    users_active_within_7_days = FabricPeople.query.filter(
        FabricPeople.updated >= (now - timedelta(days=7))
    ).count()
    users_active_within_30_days = FabricPeople.query.filter(
        FabricPeople.updated >= (now - timedelta(days=30))
    ).count()
    users_active_within_90_days = FabricPeople.query.filter(
        FabricPeople.updated >= (now - timedelta(days=90))
    ).count()
    users_active_within_180_days = FabricPeople.query.filter(
        FabricPeople.updated >= (now - timedelta(days=180))
    ).count()
    users_active_cumulative = FabricPeople.query.filter_by(active=True).count()
    users_non_active_cumulative = FabricPeople.query.filter_by(active=False).count()
    json_data = {
        "last_updated": str(now),
        "projects": {
            "active_cumulative": projects_active_cumulative,
            "non_active_cumulative": projects_non_active_cumulative,
        },
        "users": {
            "active_within_24_hours": users_active_within_24_hours,
            "active_within_7_days": users_active_within_7_days,
            "active_within_30_days": users_active_within_30_days,
            "active_within_90_days": users_active_within_90_days,
            "active_within_180_days": users_active_within_180_days,
            "active_cumulative": users_active_cumulative,
            "non_active_cumulative": users_non_active_cumulative,
        },
    }
    db.session.execute(
        pg_insert(CoreApiMetricsModel)
        .values(
            json_data=json_data,
            last_updated=now,
            metrics_type=EnumCoreApiMetricsTypes.overview.name,
        )
        .on_conflict_do_update(
            constraint="uq_core_api_metrics_type",
            set_={"json_data": json_data, "last_updated": now},
        )
    )
    db.session.commit()

    return CoreApiMetricsModel.query.filter_by(
        metrics_type=EnumCoreApiMetricsTypes.overview.name
    ).one()
