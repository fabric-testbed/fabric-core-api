"""Project lifecycle sweep (step 13b) - the worker-owned replacement for the
GET-path ``projects_set_active`` recompute.

Singleton key ``project_lifecycle`` (9c recipe: task_definitions row seeded by
init_task_tracker, scheduled generically by the leader, run-now-able via
POST /admin/tasks/project_lifecycle/runs). The sweep is SET-BASED - four
UPDATE statements over the whole projects table, mirroring the legacy
per-project ordering exactly:

  1. expired but not retired            -> review_required = TRUE
  2. retired but not locked             -> is_locked = TRUE, review_required = FALSE
  3. expired past the grace window      -> AUTO-RETIRE (is_locked, review off,
     (PROJECTS_RETIRE_POST_EXPIRY_IN_DAYS)  retired_date = now())
  4. active = NOT review_required AND NOT is_locked AND retired_date IS NULL

Deliberate semantics (confirmed step-13 plan decisions):

* Every time comparison uses the DB clock (``func.now()``), never the Python
  clock - the legacy per-request recompute used ``datetime.now()``, which
  silently skips rows under client/DB clock skew when run in batch.
* Auto-retire is SILENT PARITY with the legacy GET-path recompute: no
  project_retire email, no domain event (the first sweep over a never-GET-ed
  backlog could mass-mail). Counts land in the TaskRun's result_json via
  _run_recorded_task; emission is a later, deliberate change. The audited
  retire remains the explicit retire operation (project_mutations._retire_step).
* NULL expires_on is safe here: SQL comparisons against NULL are simply
  false, where the legacy Python comparison raised TypeError (a 500).
* WHERE guards make each UPDATE touch only rows that actually transition, so
  the returned counts are true transition counts and unchanged rows are not
  rewritten. No advisory lock: each statement is atomic, and racing a
  request-path per-project recompute is last-write-wins on the same derived
  values - identical exposure to the retired GET-path recompute.

Lean module: worker-imported; stdlib + db + the projects model only.
"""

import os
from datetime import datetime, timezone

from sqlalchemy import and_, func, not_, text, update

from swagger_server.api_logger import consoleLogger
from swagger_server.database.db import db
from swagger_server.database.models.projects import FabricProjects

PROJECT_LIFECYCLE_SINGLETON_KEY = "project_lifecycle"

_DEFAULT_RETIRE_POST_EXPIRY_IN_DAYS = 365.0


def retire_post_expiry_days() -> float:
    return float(
        os.getenv(
            "PROJECTS_RETIRE_POST_EXPIRY_IN_DAYS",
            _DEFAULT_RETIRE_POST_EXPIRY_IN_DAYS,
        )
    )


def project_lifecycle_sweep() -> dict:
    """Recompute project lifecycle state for ALL projects; return sweep counts.

    The four statements run in ONE transaction (one commit), in the legacy
    projects_set_active order, so later steps see earlier steps' transitions.
    """
    projects = FabricProjects.__table__
    now = func.now()

    # 1. expired, not yet retired -> flag for review
    review_flagged = db.session.execute(
        update(projects)
        .where(
            projects.c.expires_on < now,
            projects.c.retired_date.is_(None),
            projects.c.review_required.is_(False),
        )
        .values(review_required=True)
    ).rowcount

    # 2. retired, not yet locked -> lock
    locked_after_retire = db.session.execute(
        update(projects)
        .where(
            projects.c.retired_date.isnot(None),
            projects.c.retired_date < now,
            projects.c.is_locked.is_(False),
        )
        .values(is_locked=True, review_required=False)
    ).rowcount

    # 3. expired past the grace window -> auto-retire (SILENT, see docstring)
    grace = text("make_interval(secs => :grace_secs)").bindparams(
        grace_secs=retire_post_expiry_days() * 86400.0
    )
    auto_retired = db.session.execute(
        update(projects)
        .where(
            projects.c.expires_on + grace < now,
            projects.c.retired_date.is_(None),
        )
        .values(is_locked=True, review_required=False, retired_date=now)
    ).rowcount

    # 4. derive active; touch only rows whose flag actually changes
    active_expr = and_(
        not_(projects.c.review_required),
        not_(projects.c.is_locked),
        projects.c.retired_date.is_(None),
    )
    active_recomputed = db.session.execute(
        update(projects)
        .where(projects.c.active.is_distinct_from(active_expr))
        .values(active=active_expr)
    ).rowcount

    db.session.commit()

    report = {
        "swept_at": datetime.now(timezone.utc).isoformat(),
        "summary": {
            "review_flagged": review_flagged,
            "locked_after_retire": locked_after_retire,
            "auto_retired": auto_retired,
            "active_recomputed": active_recomputed,
        },
    }
    consoleLogger.info(
        "PROJECT_LIFECYCLE sweep: review_flagged={0}, locked_after_retire={1}, "
        "auto_retired={2}, active_recomputed={3}".format(
            review_flagged, locked_after_retire, auto_retired, active_recomputed
        )
    )
    return report
