"""Pydantic shapes for projects_uuid_get (documentation/openapi export only —
wire serialization goes through fabric_api.responses for byte parity)."""

from typing import Dict, List, Optional

from pydantic import BaseModel


class PersonSchema(BaseModel):
    email: Optional[str] = None
    name: Optional[str] = None
    uuid: Optional[str] = None


class ProjectMembershipSchema(BaseModel):
    is_creator: bool = False
    is_lead: bool = False
    is_member: bool = False
    is_owner: bool = False
    is_token_holder: bool = False


class ReferenceSchema(BaseModel):
    description: Optional[str] = None
    url: Optional[str] = None


class ProfileProjectsSchema(BaseModel):
    award_information: Optional[str] = None
    goals: Optional[str] = None
    keywords: Optional[List[str]] = None
    notebooks: Optional[List[object]] = None
    preferences: Optional[Dict[str, bool]] = None
    project_status: Optional[str] = None
    purpose: Optional[str] = None
    references: Optional[List[ReferenceSchema]] = None


class ProjectFundingSchema(BaseModel):
    agency: Optional[str] = None
    agency_other: Optional[str] = None
    award_amount: Optional[str] = None
    award_number: Optional[str] = None
    directorate: Optional[str] = None


class StorageOneSchema(BaseModel):
    active: Optional[bool] = None
    created_on: Optional[str] = None
    expires_on: Optional[str] = None
    project_name: Optional[str] = None
    project_uuid: Optional[str] = None
    requested_by_uuid: Optional[str] = None
    site_list: Optional[List[str]] = None
    uuid: Optional[str] = None
    volume_name: Optional[str] = None
    volume_size_gb: Optional[int] = None


class QuotasOneSchema(BaseModel):
    created_at: Optional[str] = None
    project_uuid: Optional[str] = None
    quota_limit: Optional[float] = None
    quota_used: Optional[float] = None
    resource_type: Optional[str] = None
    resource_unit: Optional[str] = None
    updated_at: Optional[str] = None
    uuid: Optional[str] = None


class ProjectsOneSchema(BaseModel):
    active: Optional[bool] = True
    communities: Optional[List[str]] = None
    created: Optional[str] = None
    description: Optional[str] = None
    expires_on: Optional[str] = None
    fabric_matrix: Optional[ReferenceSchema] = None
    facility: Optional[str] = None
    is_locked: Optional[bool] = False
    is_public: Optional[bool] = True
    memberships: Optional[ProjectMembershipSchema] = None
    modified: Optional[str] = None
    name: Optional[str] = None
    preferences: Optional[Dict[str, bool]] = None
    profile: Optional[ProfileProjectsSchema] = None
    project_creators: Optional[List[PersonSchema]] = None
    project_funding: Optional[List[ProjectFundingSchema]] = None
    project_lead: Optional[PersonSchema] = None
    project_members: Optional[List[PersonSchema]] = None
    project_owners: Optional[List[PersonSchema]] = None
    project_storage: Optional[List[StorageOneSchema]] = None
    project_type: Optional[str] = None
    quotas: Optional[List[QuotasOneSchema]] = None
    retired_date: Optional[str] = None
    review_required: Optional[bool] = True
    tags: Optional[List[str]] = None
    token_holders: Optional[List[PersonSchema]] = None
    topics: Optional[List[str]] = None
    uuid: Optional[str] = None


class ProjectsDetails(BaseModel):
    results: Optional[List[ProjectsOneSchema]] = None
    size: Optional[int] = 1
    status: Optional[int] = 200
    type: Optional[str] = None
