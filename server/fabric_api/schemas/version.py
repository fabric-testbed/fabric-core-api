"""Pydantic shapes for version_get (documentation/openapi export only —
wire serialization goes through fabric_api.responses for byte parity)."""

from typing import List, Optional

from pydantic import BaseModel


class VersionResults(BaseModel):
    reference: Optional[str] = None
    version: Optional[str] = None


class Version(BaseModel):
    results: Optional[List[VersionResults]] = None
    size: Optional[int] = 1
    status: Optional[int] = 200
    type: Optional[str] = None
