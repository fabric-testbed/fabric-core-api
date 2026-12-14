"""Pydantic shapes for the seven people reads (step 17 domain 3, 17d-3).

Documentation and OpenAPI export only -- wire serialization goes through
fabric_api.responses for byte parity, exactly as the earlier domains do.

Where these disagree with `swagger.yaml`, the wire wins (D6 keeps the spec
canonical only until step 18; docs/step17-17d-parity-cases.md §3):

* ``registered_on``, ``created_on``, ``expires_on``, ``deactivated_on`` are
  ``str(datetime)`` -- a SPACE separator with a ``+00:00`` offset, not RFC
  3339 -- so they are typed ``str`` and nothing re-renders them.
* ``preferences`` are dicts dumped ``sort_keys=True``; position never
  reaches the wire.
* The other view leaves every gated field at its PeopleOne default: absent
  at indent 0 (delete_none), an explicit null at indent 2 (every tier). So
  every projection-gated field is Optional here.
"""

from typing import Dict, List, Optional

from pydantic import BaseModel


class ApiOptions(BaseModel):
    results: List[str] = []
    size: int = 0
    status: int = 200
    type: str = ""


class Status200OkPaginatedLinks(BaseModel):
    first: Optional[str] = None
    last: Optional[str] = None
    next: Optional[str] = None
    prev: Optional[str] = None


class Person(BaseModel):
    email: Optional[str] = None
    name: Optional[str] = None
    uuid: Optional[str] = None


class People(BaseModel):
    limit: int = 5
    links: Status200OkPaginatedLinks = Status200OkPaginatedLinks()
    offset: int = 0
    results: List[Person] = []
    size: int = 0
    status: int = 200
    total: int = 0
    type: str = "people"


class ProfilePeopleOtherIdentities(BaseModel):
    identity: Optional[str] = None
    type: Optional[str] = None


class ProfilePeoplePersonalPages(BaseModel):
    type: Optional[str] = None
    url: Optional[str] = None


class ProfilePeople(BaseModel):
    bio: Optional[str] = None
    cv: Optional[str] = None
    job: Optional[str] = None
    other_identities: Optional[List[ProfilePeopleOtherIdentities]] = None
    personal_pages: Optional[List[ProfilePeoplePersonalPages]] = None
    preferences: Optional[Dict[str, bool]] = None
    pronouns: Optional[str] = None
    website: Optional[str] = None


class PeopleRole(BaseModel):
    description: Optional[str] = None
    name: Optional[str] = None


class SshkeysOne(BaseModel):
    comment: Optional[str] = None
    created_on: Optional[str] = None
    deactivated_on: Optional[str] = None
    deactivated_reason: Optional[str] = None
    description: Optional[str] = None
    expires_on: Optional[str] = None
    fabric_key_type: Optional[str] = None
    fingerprint: Optional[str] = None
    public_key: Optional[str] = None
    ssh_key_type: Optional[str] = None
    uuid: Optional[str] = None


class PeopleOne(BaseModel):
    active: Optional[bool] = None
    affiliation: Optional[str] = None
    bastion_login: Optional[str] = None
    cilogon_email: Optional[str] = None
    cilogon_family_name: Optional[str] = None
    cilogon_given_name: Optional[str] = None
    cilogon_id: Optional[str] = None
    cilogon_name: Optional[str] = None
    email: Optional[str] = None
    email_addresses: Optional[List[str]] = None
    eppn: Optional[str] = None
    fabric_id: Optional[str] = None
    gecos: Optional[str] = None
    name: Optional[str] = None
    preferences: Optional[Dict[str, bool]] = None
    profile: Optional[ProfilePeople] = None
    project_lead_approved: Optional[bool] = None
    receive_promotional_email: Optional[bool] = None
    registered_on: Optional[str] = None
    roles: Optional[List[PeopleRole]] = None
    sshkeys: Optional[List[SshkeysOne]] = None
    user_org_affiliations: Optional[List[str]] = None
    user_sub_identities: Optional[List[str]] = None
    uuid: Optional[str] = None


class PeopleDetails(BaseModel):
    results: List[PeopleOne] = []
    size: int = 0
    status: int = 200
    type: str = "people.details"


class ServiceAuthOne(BaseModel):
    bastion_login: Optional[str] = None
    email: Optional[str] = None
    name: Optional[str] = None
    roles: List[PeopleRole] = []
    uuid: Optional[str] = None


class ServiceAuthDetails(BaseModel):
    results: List[ServiceAuthOne] = []
    size: int = 0
    status: int = 200
    type: str = "service.auth.details"
