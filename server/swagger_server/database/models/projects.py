import os
import enum

from swagger_server.database.db import db
from swagger_server.database.models.mixins import BaseMixin, TimestampMixin, TrackingMixin


class EnumProjectTypes(enum.Enum):
    educational = 1
    industry = 2
    maintenance = 3
    research = 4
    tutorial = 5
    service = 6
    infrastructure = 7


projects_creators = db.Table('projects_creators',
                             db.Model.metadata,
                             db.Column('people_id', db.Integer, db.ForeignKey('people.id'), primary_key=True),
                             db.Column('projects_id', db.Integer, db.ForeignKey('projects.id'), primary_key=True)
                             )

projects_members = db.Table('projects_members',
                            db.Model.metadata,
                            db.Column('people_id', db.Integer, db.ForeignKey('people.id'), primary_key=True),
                            db.Column('projects_id', db.Integer, db.ForeignKey('projects.id'), primary_key=True)
                            )

projects_owners = db.Table('projects_owners',
                           db.Model.metadata,
                           db.Column('people_id', db.Integer, db.ForeignKey('people.id'), primary_key=True),
                           db.Column('projects_id', db.Integer, db.ForeignKey('projects.id'), primary_key=True)
                           )

projects_storage = db.Table('projects_storage',
                            db.Model.metadata,
                            db.Column('storage_id', db.Integer, db.ForeignKey('storage.id'), primary_key=True),
                            db.Column('projects_id', db.Integer, db.ForeignKey('projects.id'), primary_key=True)
                            )

token_holders = db.Table('token_holders',
                         db.Model.metadata,
                         db.Column('people_id', db.Integer, db.ForeignKey('people.id'), primary_key=True),
                         db.Column('projects_id', db.Integer, db.ForeignKey('projects.id'), primary_key=True)
                         )


class FabricProjects(BaseMixin, TimestampMixin, TrackingMixin, db.Model):
    """
    - active - project status
    - communities - array of community strings
    - created - timestamp created (TimestampMixin)
    - created_by_uuid - uuid of person created_by (TrackingMixin)
    - description - project description
    - expires_on - project expiry date - petition to add extension
    - facility - project facility (default = FABRIC)
    - id - primary key (BaseMixin)
    - is_locked - lock project from PUT/PATCH while being updated (default: False)
    - is_public - show/hide project in all public interfaces (default: True)
    - modified - timestamp modified (TimestampMixin)
    - modified_by_uuid - uuid of person modified_by (TrackingMixin)
    - name - project name
    - preferences - array of preference booleans
    - profile - foreignkey link to profile_projects
    - project_creators - one-to-many people (initially one person)
    - project_members - one-to-many people
    - project_owners - one-to-many people
    - projects_storage - one-to-many storage
    - project_topics - array of topics as string
    - project_type - project type as string from EnumProjectTypes
    - retired_date - timestamp retired
    - review_required - boolean
    - tags - array of tag strings
    - token_holders - one-to-many people
    - uuid - unique universal identifier
    """
    query: db.Query
    __tablename__ = 'projects'
    __allow_unmapped__ = True

    active = db.Column(db.Boolean, default=True, nullable=False)
    co_cou_id_pc = db.Column(db.Integer, nullable=True)
    co_cou_id_pm = db.Column(db.Integer, nullable=True)
    co_cou_id_po = db.Column(db.Integer, nullable=True)
    co_cou_id_tk = db.Column(db.Integer, nullable=True)
    communities = db.relationship('ProjectsCommunities', backref='projects', lazy=True,
                                  order_by='ProjectsCommunities.id')
    description = db.Column(db.Text, nullable=False)
    expires_on = db.Column(db.DateTime(timezone=True), nullable=True)
    facility = db.Column(db.String(), default=os.getenv('CORE_API_DEFAULT_FACILITY'), nullable=False)
    is_locked = db.Column(db.Boolean, default=False, nullable=False)
    is_public = db.Column(db.Boolean, default=True, nullable=False)
    name = db.Column(db.String(), nullable=False)
    preferences = db.relationship('FabricPreferences', backref='projects', lazy=True)
    profile = db.relationship('FabricProfilesProjects', backref='projects', uselist=False, lazy=True)
    project_creators = db.relationship('FabricPeople', secondary=projects_creators, lazy='subquery',
                                       order_by='FabricPeople.id',
                                       backref=db.backref('project_creators', lazy=True))
    project_funding = db.relationship('ProjectsFunding', backref='projects', lazy=True,
                                      order_by='ProjectsFunding.id')
    project_lead_id = db.Column(db.Integer, db.ForeignKey('people.id'), nullable=True)
    project_lead = db.relationship('FabricPeople', backref='people', uselist=False)
    project_members = db.relationship('FabricPeople', secondary=projects_members, lazy='subquery',
                                      order_by='FabricPeople.id',
                                      backref=db.backref('project_members', lazy=True))
    project_owners = db.relationship('FabricPeople', secondary=projects_owners, lazy='subquery',
                                     order_by='FabricPeople.id',
                                     backref=db.backref('project_owners', lazy=True))
    project_storage = db.relationship('FabricStorage', secondary=projects_storage, lazy='subquery',
                                      order_by='FabricStorage.id',
                                      backref=db.backref('projects_storage', lazy=True))
    project_type = db.Column(db.Enum(EnumProjectTypes), default=EnumProjectTypes.research, nullable=False)
    retired_date = db.Column(db.DateTime(timezone=True), nullable=True)
    review_required = db.Column(db.Boolean, default=True, nullable=False)
    tags = db.relationship('ProjectsTags', backref='projects', lazy=True, order_by='ProjectsTags.id')
    token_holders = db.relationship('FabricPeople', secondary=token_holders, lazy='subquery',
                                    order_by='FabricPeople.id',
                                    backref=db.backref('token_holders', lazy=True))
    topics = db.relationship('ProjectsTopics', backref='projects', lazy=True,
                             order_by='ProjectsTopics.id')
    uuid = db.Column(db.String(), primary_key=False, nullable=False)

    def is_active(self) -> bool:
        return self.active

    def is_project_lead(self, people_uuid: str = None) -> bool:
        return people_uuid == str(self.project_lead.uuid)


class ProjectsTags(BaseMixin, db.Model):
    """
    - id - primary key (BaseMixin)
    - projects_id - foreignkey link to projects table
    - tag - tag as string
    """
    query: db.Query
    __tablename__ = 'projects_tags'
    __table_args__ = (db.UniqueConstraint('projects_id', 'tag', name='constraint_projects_tags'),)
    __allow_unmapped__ = True

    projects_id = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    tag = db.Column(db.Text, nullable=False)


class ProjectsCommunities(BaseMixin, db.Model):
    """
    - id - primary key (BaseMixin)
    - projects_id - foreignkey link to projects table
    - community - community as string
    """
    query: db.Query
    __tablename__ = 'projects_communities'
    __table_args__ = (db.UniqueConstraint('projects_id', 'community', name='constraint_projects_communities'),)
    __allow_unmapped__ = True

    projects_id = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    community = db.Column(db.Text, nullable=False)


class ProjectsFunding(BaseMixin, db.Model):
    """
    - id - primary key (BaseMixin)
    - projects_id - foreignkey link to projects table
    - agency - agency as string
    - award_amount - award amount as string
    - award_number - award number as string
    - directorate - directorate as string
    """
    query: db.Query
    __tablename__ = 'projects_funding'
    __table_args__ = (db.UniqueConstraint('projects_id', 'agency', 'award_amount', 'award_number',
                                          name='constraint_projects_funding_source'),)
    __allow_unmapped__ = True

    projects_id = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    agency = db.Column(db.Text, nullable=False)
    agency_other = db.Column(db.Text, nullable=True)
    award_amount = db.Column(db.Text, nullable=True)
    award_number = db.Column(db.Text, nullable=True)
    directorate = db.Column(db.Text, nullable=True)


class ProjectsTopics(BaseMixin, db.Model):
    """
    - id - primary key (BaseMixin)
    - projects_id - foreignkey link to projects table
    - topic - topic as string
    """
    query: db.Query
    __tablename__ = 'projects_topics'
    __table_args__ = (db.UniqueConstraint('projects_id', 'topic', name='constraint_projects_topics'),)
    __allow_unmapped__ = True

    projects_id = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    topic = db.Column(db.Text, nullable=False)
