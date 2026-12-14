"""Error envelope schemas used by the pilot's generated OpenAPI contract."""

from typing import List

from pydantic import BaseModel


class ErrorOne(BaseModel):
    details: str
    message: str


class ErrorResponse(BaseModel):
    errors: List[ErrorOne]
    size: int = 1
    status: int
    type: str = "error"


class BadRequestResponse(ErrorResponse):
    status: int = 400


class UnauthorizedResponse(ErrorResponse):
    status: int = 401


class ForbiddenResponse(ErrorResponse):
    status: int = 403


class NotFoundResponse(ErrorResponse):
    status: int = 404


class ConflictResponse(ErrorResponse):
    """The legacy cors_409 envelope (step 17 domain 4: the storage writes)."""

    status: int = 409


class InternalServerErrorResponse(ErrorResponse):
    status: int = 500


class LockedResponse(ErrorResponse):
    """The legacy cors_423 envelope (step 17 domain 5: an active quotas
    operation holds the row)."""

    status: int = 423
