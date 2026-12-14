"""Pydantic shapes for the core-api-metrics read operations (step 17 domain 1).

Documentation and OpenAPI export only — wire serialization goes through
fabric_api.responses for byte parity, exactly as the announcements port does.

Two fields here disagree with `swagger.yaml` on purpose, because the wire
wins and D6 keeps the spec canonical only until step 18:

* ``project_is_pubic`` — the handler emits the typo
  (core_api_metrics_controller.py:419, :497) while swagger.yaml:8613,8642
  declares ``project_is_public``. Measured on alpha-6 2026-09-05: the typo is
  live. It is also **per-operation** — the events shape below spells it
  correctly — so a single shared field would silently fix two operations and
  break parity on both.
* ``roles`` — the spec declares array-of-string; the handler emits
  ``{description, name}`` objects (:350-353).

Both are recorded in docs/step17-17a-parity-cases.md §1.
"""

from typing import Any, Dict, List, Optional

from pydantic import BaseModel


class CoreApiMetricsEventOne(BaseModel):
    event: Optional[str] = None
    event_date: Optional[str] = None
    event_triggered_by: Optional[str] = None
    event_type: Optional[str] = None
    people_uuid: Optional[str] = None
    # correctly spelled in THIS operation only — see the module docstring
    project_is_public: Optional[bool] = None
    project_uuid: Optional[str] = None


class CoreApiMetricsMembershipOne(BaseModel):
    added_by: Optional[str] = None
    added_date: Optional[str] = None
    membership_type: Optional[str] = None
    people_uuid: Optional[str] = None
    project_uuid: Optional[str] = None
    removed_by: Optional[str] = None
    removed_date: Optional[str] = None


class CoreApiMetricsPersonOne(BaseModel):
    active: Optional[bool] = None
    bastion_login: Optional[str] = None
    google_scholar: Optional[str] = None
    last_updated: Optional[str] = None
    scopus: Optional[str] = None
    uuid: Optional[str] = None


class CoreApiMetricsRole(BaseModel):
    description: Optional[str] = None
    name: Optional[str] = None


class CoreApiMetricsPersonDetails(BaseModel):
    active: Optional[bool] = None
    affiliation: Optional[str] = None
    bastion_login: Optional[str] = None
    email: Optional[str] = None
    google_scholar: Optional[str] = None
    last_updated: Optional[str] = None
    name: Optional[str] = None
    registered_on: Optional[str] = None
    roles: Optional[List[CoreApiMetricsRole]] = None
    scopus: Optional[str] = None
    uuid: Optional[str] = None


class CoreApiMetricsProjectOne(BaseModel):
    active: Optional[bool] = None
    last_updated: Optional[str] = None
    project_is_pubic: Optional[bool] = None  # the shipped typo — see docstring
    project_type: Optional[str] = None
    uuid: Optional[str] = None


class CoreApiMetricsProjectDetails(BaseModel):
    active: Optional[bool] = None
    communities: Optional[List[str]] = None
    created_date: Optional[str] = None
    expires_on: Optional[str] = None
    last_updated: Optional[str] = None
    name: Optional[str] = None
    project_creators: Optional[List[str]] = None
    project_is_pubic: Optional[bool] = None  # the shipped typo — see docstring
    project_members: Optional[List[str]] = None
    project_owners: Optional[List[str]] = None
    project_type: Optional[str] = None
    retired_date: Optional[str] = None
    storage: Optional[List[str]] = None
    tags: Optional[List[str]] = None
    token_holders: Optional[List[str]] = None
    uuid: Optional[str] = None


# --- envelopes -------------------------------------------------------------
# All eight operations share one envelope shape: results/size/status/type.
# CoreApiMetrics and CoreApiMetricsEvents have identical to_dict() output in
# the generated models, so the split below is documentation, not behaviour.


class CoreApiMetricsOverview(BaseModel):
    results: Optional[List[Dict[str, Any]]] = None
    size: Optional[int] = None
    status: Optional[int] = 200
    type: Optional[str] = None


class CoreApiMetricsEvents(BaseModel):
    results: Optional[List[CoreApiMetricsEventOne]] = None
    size: Optional[int] = None
    status: Optional[int] = 200
    type: Optional[str] = None


class CoreApiMetricsMemberships(BaseModel):
    results: Optional[List[CoreApiMetricsMembershipOne]] = None
    size: Optional[int] = None
    status: Optional[int] = 200
    type: Optional[str] = None


class CoreApiMetricsPeople(BaseModel):
    results: Optional[List[CoreApiMetricsPersonOne]] = None
    size: Optional[int] = None
    status: Optional[int] = 200
    type: Optional[str] = None


class CoreApiMetricsPeopleOne(BaseModel):
    results: Optional[List[CoreApiMetricsPersonDetails]] = None
    size: Optional[int] = 1
    status: Optional[int] = 200
    type: Optional[str] = None


class CoreApiMetricsProjects(BaseModel):
    results: Optional[List[CoreApiMetricsProjectOne]] = None
    size: Optional[int] = None
    status: Optional[int] = 200
    type: Optional[str] = None


class CoreApiMetricsProjectsOne(BaseModel):
    results: Optional[List[CoreApiMetricsProjectDetails]] = None
    size: Optional[int] = 1
    status: Optional[int] = 200
    type: Optional[str] = None
