from swagger_server.database.db import db
from swagger_server.database.models.mixins import BaseMixin, TimestampMixin, TrackingMixin
from sqlalchemy.dialects.postgresql import JSONB


class FabricTestbedInfo(BaseMixin, TimestampMixin, TrackingMixin, db.Model):
    """
    TestbedInfo - Read only information regarding testbed state for remote tools (* denotes required)
    - * created - timestamp created (TimestampMixin)
    - * created_by_uuid - string (TrackingMixin)
    - * is_active - boolean
    - * json_data - JSON field data
    - modified - timestamp modified (TimestampMixin)
    - modified_by_uuid - string (TrackingMixin)
    - * uuid - unique universal identifier
    """
    query: db.Query
    __tablename__ = 'testbed_info'
    __allow_unmapped__ = True
    # step 13a: at most one active row - the readers use .one_or_none() on
    # is_active, which raises MultipleResultsFound if a POST race ever lands two
    __table_args__ = (
        db.Index('uq_testbed_info_single_active', 'is_active', unique=True,
                 postgresql_where=db.text('is_active')),
    )

    is_active = db.Column(db.Boolean, default=True)
    json_data = db.Column(JSONB, nullable=False)
    uuid = db.Column(db.String(), primary_key=False, nullable=False)
