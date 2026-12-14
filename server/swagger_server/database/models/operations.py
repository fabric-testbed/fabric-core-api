import enum

from sqlalchemy.dialects.postgresql import JSONB

from swagger_server.database.db import db
from swagger_server.database.models.mixins import BaseMixin


# Enum for FabricOperation status
class EnumOperationStatus(enum.Enum):
    pending = 0
    running = 1
    succeeded = 2
    failed = 3
    needs_reconciliation = 4
    cancelled = 5


class FabricOperation(BaseMixin, db.Model):
    """
    FabricOperation - persisted operation control plane (step 11a)
    (* denotes required)
    - * created_at - timestamp the operation was requested (DB server_default now())
    - current_step - saga step cursor (step 12); null for single-step operations
    - error_json - JSONB failure detail (redacted + size-capped by operations_utils)
    - idempotency_key - client-supplied replay guard (Idempotency-Key header);
      replays return the original operation instead of starting a second
    - * id - primary key (BaseMixin)
    - lock_expires_at - execution lease expiry; a running row past this was
      abandoned by its executor and is recovered to needs_reconciliation
    - lock_owner - executor identity (request thread or worker host:pid)
      currently holding the lease
    - * operation_type - operation vocabulary key (e.g. quotas_create)
    - request_json - JSONB caller intent (redacted + size-capped)
    - requested_by_uuid - people uuid of the requester (null for service tokens)
    - * resource_type - what the operation targets (quotas, projects, ...)
    - resource_uuid - uuid of the target resource; null for creates until the
      resource exists
    - result_json - JSONB terminal result (redacted + size-capped); replays of
      an Idempotency-Key return this
    - * status - [pending, running, succeeded, failed, needs_reconciliation,
      cancelled]
    - updated_at - timestamp of the most recent status transition
    - * uuid - unique universal identifier (the /admin/operations handle)

    No TimestampMixin: its created/modified defaults are evaluated once at
    import time (frozen per process), which is wrong for a high-churn control
    table. created_at carries a real per-row server_default of now();
    updated_at is stamped by the guarded transitions in operations_utils.

    One ACTIVE operation per resource is enforced by the partial unique index
    uq_fabric_operations_active (resource_type, resource_uuid) WHERE status IN
    ('pending', 'running') - a second conflicting request gets 423 instead of
    interleaving (creates carry a NULL resource_uuid and never collide; the
    domain's own uniqueness rules arbitrate concurrent creates). Idempotency
    replay is served by TWO partial unique indexes because creates have no
    resource_uuid yet: mutations dedupe on (operation_type, resource_uuid,
    idempotency_key), creates on (operation_type, idempotency_key) WHERE
    resource_uuid IS NULL.
    """

    query: db.Query
    __tablename__ = "fabric_operations"
    __allow_unmapped__ = True
    __table_args__ = (
        db.Index("uq_fabric_operations_uuid", "uuid", unique=True),
        db.Index(
            "uq_fabric_operations_idem_mutation",
            "operation_type",
            "resource_uuid",
            "idempotency_key",
            unique=True,
            postgresql_where=db.text(
                "idempotency_key IS NOT NULL AND resource_uuid IS NOT NULL"
            ),
        ),
        db.Index(
            "uq_fabric_operations_idem_create",
            "operation_type",
            "idempotency_key",
            unique=True,
            postgresql_where=db.text(
                "idempotency_key IS NOT NULL AND resource_uuid IS NULL"
            ),
        ),
        db.Index(
            "uq_fabric_operations_active",
            "resource_type",
            "resource_uuid",
            unique=True,
            postgresql_where=db.text("status IN ('pending', 'running')"),
        ),
        db.Index("ix_fabric_operations_recover", "status", "lock_expires_at"),
    )

    created_at = db.Column(
        db.DateTime(timezone=True), server_default=db.func.now(), nullable=False
    )
    current_step = db.Column(db.String(), nullable=True)
    error_json = db.Column(JSONB, nullable=True)
    idempotency_key = db.Column(db.String(), nullable=True)
    lock_expires_at = db.Column(db.DateTime(timezone=True), nullable=True)
    lock_owner = db.Column(db.String(), nullable=True)
    operation_type = db.Column(db.String(), nullable=False)
    request_json = db.Column(JSONB, nullable=True)
    requested_by_uuid = db.Column(db.String(), nullable=True)
    resource_type = db.Column(db.String(), nullable=False)
    resource_uuid = db.Column(db.String(), nullable=True)
    result_json = db.Column(JSONB, nullable=True)
    status = db.Column(
        db.Enum(EnumOperationStatus),
        default=EnumOperationStatus.pending,
        nullable=False,
    )
    updated_at = db.Column(db.DateTime(timezone=True), nullable=True)
    uuid = db.Column(db.String(), primary_key=False, nullable=False)
