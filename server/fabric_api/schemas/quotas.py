"""Pydantic shapes for the five quotas operations (step 17 domain 5, 17f-3).

Documentation, OpenAPI export and REQUEST-BODY validation. Wire
serialization still goes through ``fabric_api.responses`` for byte parity.

The two request bodies are ``swagger.yaml``'s ``quotas_post`` and
``quotas_put`` and must AGREE with jsonschema Draft 4 -- what Connexion runs
before the auth decorator -- on pass/fail; the 400 MESSAGE comes from
Connexion's own validator (``fabric_api.validation.body_validation_verdict``),
never from pydantic:

* strings are strict (``1`` is not a string; ``null`` is the measured 400);
* the four numbers are jsonschema ``number``: an int or a float, NEVER a
  bool, bounded at +-1e15 inclusive (parity-cases §12.7). ``JsonNumber``
  implements exactly that comparison on the RAW parsed value -- pydantic's
  own float type would coerce first and could disagree at the edges -- and
  it leaves the value untouched. ``NaN`` passes, as it passes jsonschema
  (every comparison with it is false): legacy answers it with a post-auth
  500 at the admission INSERT, and so does the port (the named deviation of
  §12.7 is shared, not introduced);
* unknown keys are ignored (``uuid``, ``created_at`` of a broker echo).

The int -> float coercion is NOT pydantic's: the routers apply
``codegen_payload`` (the ``QuotasPost``/``QuotasPut.from_dict`` +
``to_dict`` round trip legacy's generated controller performs after
validation and before auth), so an integer ``quota_used`` is applied as a
float exactly as on legacy (parity-cases Q4).
"""

from typing import Annotated, List, Optional

from pydantic import BaseModel, ConfigDict, PlainValidator, WithJsonSchema

from fabric_api.schemas.people import Status200OkPaginatedLinks
from fabric_api.schemas.storage import (
    Status200OkNoContent,
    Status200OkNoContentResults,
)

__all__ = [
    "NUMBER_MAXIMUM",
    "NUMBER_MINIMUM",
    "JsonNumber",
    "Quotas",
    "QuotasDetails",
    "QuotasOne",
    "QuotasOneResourceType",
    "QuotasPost",
    "QuotasPut",
    "Status200OkNoContent",
    "Status200OkNoContentResults",
    "Status200OkPaginatedLinks",
    "codegen_payload",
]

# swagger.yaml quotas_post / quotas_put: maximum / minimum, written as
# INTEGERS (jsonschema prints the bound as written in the 400 text)
NUMBER_MAXIMUM = 1000000000000000
NUMBER_MINIMUM = -1000000000000000


def _json_number(value):
    """jsonschema Draft 4 ``number`` + ``maximum``/``minimum`` on the raw value."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("not a number")
    if value > NUMBER_MAXIMUM or value < NUMBER_MINIMUM:
        raise ValueError("out of range")
    return value


JsonNumber = Annotated[
    float,
    PlainValidator(_json_number),
    WithJsonSchema(
        {"type": "number", "maximum": NUMBER_MAXIMUM, "minimum": NUMBER_MINIMUM}
    ),
]


class QuotasPost(BaseModel):
    """``payload_quotas_post``: four required fields, ``quota_used`` optional."""

    model_config = ConfigDict(strict=True)

    project_uuid: str
    quota_limit: JsonNumber
    quota_used: JsonNumber = None
    resource_type: str
    resource_unit: str


class QuotasPut(BaseModel):
    """``payload_quotas_put``: every field optional; ``{}`` is valid."""

    model_config = ConfigDict(strict=True)

    project_uuid: str = None
    quota_limit: JsonNumber = None
    quota_used: JsonNumber = None
    resource_type: str = None
    resource_unit: str = None


# the codegen models' swagger_types, in their declaration order (to_dict
# order), and the __init__ defaults (QuotasPost.quota_used = 0.0)
_CODEGEN_TYPES = (
    ("project_uuid", str),
    ("quota_limit", float),
    ("quota_used", float),
    ("resource_type", str),
    ("resource_unit", str),
)
_CODEGEN_DEFAULTS = {
    QuotasPost: {"quota_used": 0.0},
    QuotasPut: {},
}


def codegen_payload(body: BaseModel) -> dict:
    """``Model.from_dict(get_json()).to_dict()`` for QuotasPost/QuotasPut.

    ``util.deserialize_model`` sets only the keys PRESENT in the JSON,
    through ``_deserialize_primitive`` -- ``klass(data)``, i.e. ``float(7)``
    is ``7.0`` and ``str(s)`` is ``s`` -- and ``None`` stays ``None``. Absent
    keys keep the ``__init__`` default. ``to_dict`` then lists all five.
    """
    defaults = _CODEGEN_DEFAULTS[type(body)]
    present = body.model_fields_set
    payload = {}
    for name, klass in _CODEGEN_TYPES:
        if name in present:
            value = getattr(body, name)
            payload[name] = None if value is None else klass(value)
        else:
            payload[name] = defaults.get(name)
    return payload


# --- response shapes (documentation only) -----------------------------------


class QuotasOneResourceType(BaseModel):
    name: Optional[str] = None
    value: Optional[str] = None


class QuotasOne(BaseModel):
    created_at: Optional[str] = None
    project_uuid: Optional[str] = None
    quota_limit: Optional[float] = None
    quota_used: Optional[float] = None
    resource_type: Optional[QuotasOneResourceType] = None
    resource_unit: Optional[str] = None
    updated_at: Optional[str] = None
    uuid: Optional[str] = None


class Quotas(BaseModel):
    limit: int = 5
    links: Status200OkPaginatedLinks = Status200OkPaginatedLinks()
    offset: int = 0
    results: List[QuotasOne] = []
    size: int = 0
    status: int = 200
    total: int = 0
    type: str = "quotas"


class QuotasDetails(BaseModel):
    results: List[QuotasOne] = []
    size: int = 1
    status: int = 200
    type: str = "quotas.details"
