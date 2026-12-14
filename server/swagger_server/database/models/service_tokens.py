import enum

from sqlalchemy.dialects.postgresql import JSONB

from swagger_server.database.db import db
from swagger_server.database.models.mixins import (
    BaseMixin,
    TimestampMixin,
    TrackingMixin,
)


# Enum for ServiceToken class — mirrors the env static-token vocabulary
# (static_tokens._STATIC_TOKEN_ENV) plus 'bastion', reserved here so the W1d
# bastion dual-accept does not need a second enum migration. Member 0 was
# named 'ansible' before W1b renamed the class to what the credential is: an
# operator storage tool, not a deploy identity.
class EnumServiceTokenClass(enum.Enum):
    storage_operator = 0
    readonly = 1
    services = 2
    bastion = 3


class ServiceToken(BaseMixin, TimestampMixin, TrackingMixin, db.Model):
    """
    ServiceToken - managed service-token record (* denotes required)
    - allowed_operations - JSONB list of permitted operationIds (null = class default)
    - * created - timestamp created (TimestampMixin)
    - created_by_uuid - string (TrackingMixin)
    - expires_on - timestamp after which the token no longer authenticates
    - * id - primary key (BaseMixin)
    - last_used_at - timestamp of most recent accepted use
    - modified - timestamp modified (TimestampMixin)
    - modified_by_uuid - string (TrackingMixin)
    - * name - display name
    - revoked_at - timestamp revoked (null = active)
    - revoked_by_uuid - uuid of the revoking person
    - * token_class - [storage_operator, readonly, services, bastion]
    - * token_hash - SHA-256 hex digest of the full token string (never plaintext)
    - * token_id - public token identifier embedded in the fabt_ token prefix
    - * uuid - unique universal identifier

    The plaintext token (fabt_<token_id>_<secret>) exists only in the create /
    rotate response; verification is lookup by token_id then a constant-time
    compare against token_hash.
    """

    query: db.Query
    __tablename__ = "service_tokens"
    __allow_unmapped__ = True
    __table_args__ = (
        db.CheckConstraint(
            "allowed_operations IS NULL OR CASE "
            "WHEN jsonb_typeof(allowed_operations) = 'array' "
            "THEN jsonb_array_length(allowed_operations) > 0 ELSE false END",
            name="check_service_tokens_allowed_operations",
        ),
        db.UniqueConstraint("uuid", name="constraint_service_tokens_uuid"),
        db.UniqueConstraint("token_id", name="constraint_service_tokens_token_id"),
    )

    # Store Python None as SQL NULL, not JSON ``null``.  The distinction is
    # security-significant: only SQL NULL means class-default privileges, and
    # the table constraint rejects every other non-array JSON value.
    allowed_operations = db.Column(JSONB(none_as_null=True), nullable=True)
    expires_on = db.Column(db.DateTime(timezone=True), nullable=True)
    last_used_at = db.Column(db.DateTime(timezone=True), nullable=True)
    name = db.Column(db.String(), nullable=False)
    revoked_at = db.Column(db.DateTime(timezone=True), nullable=True)
    revoked_by_uuid = db.Column(db.String(), nullable=True)
    token_class = db.Column(db.Enum(EnumServiceTokenClass), nullable=False)
    token_hash = db.Column(db.String(), nullable=False)
    token_id = db.Column(db.String(), nullable=False)
    uuid = db.Column(db.String(), primary_key=False, nullable=False)
