"""Pydantic shapes for the six storage operations (step 17 domain 4, 17e-3).

Documentation, OpenAPI export and REQUEST-BODY validation. Wire
serialization of the responses still goes through ``fabric_api.responses``
for byte parity, as every earlier domain does.

The two request bodies are shaped from ``swagger.yaml`` (``storage_post``
:8322-8344, ``storage_patch`` :8345-8360) and validated **strict**: pydantic's
lax mode would coerce ``"70"`` to ``70`` and ``1.0`` to ``1`` where jsonschema
Draft 4 -- what Connexion runs -- answers ``'70' is not of type 'integer'``.
Strict mode makes the pass/fail verdict agree; the 400 MESSAGE is then
produced by Connexion's own validator in ``fabric_api.validation``
(``body_validation_verdict``), never by pydantic, so the bytes cannot drift.
A field that the spec lists as optional is declared with ``default=None``
and a NON-optional type: an omitted field is a default, an explicit ``null``
is the measured 400 (``None is not of type 'array' - 'site_list'``,
docs/step17-17e-parity-cases.md §2).

Where the response shapes disagree with ``swagger.yaml``, the wire wins
(D6): ``created_on``/``expires_on`` are ``str(datetime)`` -- a SPACE
separator with ``+00:00`` -- so they are typed ``str``.
"""

from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field

from fabric_api.schemas.people import ApiOptions, Status200OkPaginatedLinks

__all__ = [
    "ApiOptions",
    "Status200OkNoContent",
    "Status200OkNoContentResults",
    "Status200OkPaginatedLinks",
    "Storage",
    "StorageMany",
    "StorageOne",
    "StoragePatch",
    "StoragePost",
]

VOLUME_NAME_MIN_LENGTH = 5


class StorageOne(BaseModel):
    active: Optional[bool] = None
    created_on: Optional[str] = None
    expires_on: Optional[str] = None
    project_name: Optional[str] = None
    project_uuid: Optional[str] = None
    requested_by_uuid: Optional[str] = None
    site_list: Optional[List[str]] = None
    uuid: Optional[str] = None
    volume_name: Optional[str] = None
    # NULL in the row (a POST with size 0 or no size, parity-cases §5.2):
    # absent at indent 0, an explicit null at indent 2
    volume_size_gb: Optional[int] = None


class Storage(BaseModel):
    results: List[StorageOne] = []
    size: int = 1
    status: int = 200
    type: str = "storage.details"


class StorageMany(BaseModel):
    limit: int = 5
    links: Status200OkPaginatedLinks = Status200OkPaginatedLinks()
    offset: int = 0
    results: List[StorageOne] = []
    size: int = 0
    status: int = 200
    total: int = 0
    type: str = "storage"


class Status200OkNoContentResults(BaseModel):
    details: Optional[str] = None
    message: str = "No Content"


class Status200OkNoContent(BaseModel):
    results: List[Status200OkNoContentResults] = []
    size: int = 1
    status: int = 200
    type: str = "no_content"


class StoragePost(BaseModel):
    """``payload_storage_post``: four required strings, two optional fields."""

    model_config = ConfigDict(strict=True)

    expires_on: str
    project_uuid: str
    requested_by_uuid: str
    site_list: List[str] = None
    volume_name: str = Field(min_length=VOLUME_NAME_MIN_LENGTH)
    volume_size_gb: int = None


class StoragePatch(BaseModel):
    """``payload_storage_patch``: every field optional; ``{}`` is valid."""

    model_config = ConfigDict(strict=True)

    active: bool = None
    expires_on: str = None
    site_list: List[str] = None
    volume_name: str = Field(default=None, min_length=VOLUME_NAME_MIN_LENGTH)
    volume_size_gb: int = None
