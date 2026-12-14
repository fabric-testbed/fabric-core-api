"""Pydantic shapes for journey_tracker_people_get (step 17 domain 2, 17c-3).

Documentation and OpenAPI export only — wire serialization goes through
fabric_api.responses for byte parity, exactly as the metrics port does.

Two fields disagree with `swagger.yaml`, and the wire wins (D6 keeps the spec
canonical only until step 18; docs/step17-17c-parity-cases.md §4):

* ``fabric_last_seen`` / ``fabric_registered_on`` — the spec says
  ``format: date-time``; the handler emits ``str(datetime)``, a SPACE
  separator with a ``+00:00`` offset (``2026-01-01 00:00:00+00:00``), which is
  not RFC 3339. Typed ``str`` here so nothing re-renders them.
* ``deactivated_date`` — declared, always None, so it never reaches an
  indent-0 body (delete_none). Kept for the indent-2 branch, where it is a
  literal ``null``.
"""

from typing import List, Optional

from pydantic import BaseModel


class JourneyTrackerPeopleOne(BaseModel):
    active: Optional[bool] = None
    affiliation: Optional[str] = None
    deactivated_date: Optional[str] = None
    email_address: Optional[str] = None
    fabric_last_seen: Optional[str] = None
    fabric_registered_on: Optional[str] = None
    fabric_roles: List[str] = []
    fabric_uuid: Optional[str] = None
    name: Optional[str] = None


class JourneyTrackerPeople(BaseModel):
    results: List[JourneyTrackerPeopleOne] = []
    size: int = 0
    status: int = 200
    type: str = "journey_tracker_people"
