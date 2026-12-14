"""Pydantic shapes for the announcements read operations
(documentation/openapi export only — wire serialization goes through
fabric_api.responses for byte parity)."""

from typing import List, Optional

from pydantic import BaseModel


class AnnouncementOne(BaseModel):
    announcement_type: Optional[str] = None
    background_image_url: Optional[str] = None
    button: Optional[str] = None
    content: Optional[str] = None
    display_date: Optional[str] = None
    end_date: Optional[str] = None
    is_active: Optional[bool] = None
    link: Optional[str] = None
    sequence: Optional[int] = None
    start_date: Optional[str] = None
    title: Optional[str] = None
    uuid: Optional[str] = None


class PaginatedLinks(BaseModel):
    first: Optional[str] = None
    last: Optional[str] = None
    next: Optional[str] = None
    prev: Optional[str] = None


class Announcements(BaseModel):
    results: Optional[List[AnnouncementOne]] = None
    limit: Optional[int] = None
    links: Optional[PaginatedLinks] = None
    offset: Optional[int] = None
    size: Optional[int] = None
    status: Optional[int] = 200
    total: Optional[int] = None
    type: Optional[str] = None


class AnnouncementsDetails(BaseModel):
    results: Optional[List[AnnouncementOne]] = None
    size: Optional[int] = 1
    status: Optional[int] = 200
    type: Optional[str] = None
