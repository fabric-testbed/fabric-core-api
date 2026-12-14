from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy.dialects.postgresql import insert as pg_insert

from swagger_server.api_logger import metricsLogger
from swagger_server.database.db import db
from swagger_server.database.models.people import FabricPeople
from swagger_server.database.models.projects import FabricProjects
from swagger_server.database.models.storage import FabricStorage, StorageSites
from swagger_server.models.storage_post import StoragePost
from swagger_server.response_code.core_api_utils import normalize_date_to_utc
from swagger_server.response_code.response_utils import array_difference


def create_storage_allocation_from_api(body: StoragePost, storage_creator: FabricPeople,
                                       actor_uuid: str = None, actor_label: str = None) -> FabricStorage:
    """
    StoragePost - request body
    {
        "expires_on": "<string>",         <-- required
        "project_uuid": "<string>",       <-- required
        "requested_by_uuid": "<string>",  <-- required
        "site_list": [ "<string>", ... ], <-- optional
        "volume_name": "<string>",        <-- required
        "volume_size_gb": <integer>       <-- optional
    }

    FabricStorage - database object
    - active            - boolean
    - created           - datetime
    - created_by_uuid   - string
    - expires_on        - datetime
    - id                - int:pk
    - modified          - datetime
    - modified_by_uuid  - string
    - project_id        - FabricProject FK
    - requested_by      - FabricPeople FK
    - sites             - array of string
    - volume_name       - string
    - volume_size_gb    - int

    actor_uuid / actor_label carry the caller's attribution when the actor is
    not a person: a storage_operator token (W1b) has no FabricPeople row, so it
    stores its own token uuid (None -> NULL for the env bootstrap token) and
    names itself 'tok:<uuid>' in the metrics log. The pair is taken or
    defaulted TOGETHER: with no actor_label both default to storage_creator
    (an actor_uuid passed alone is overwritten), so a None uuid beside a
    label is stored as NULL rather than laundered into someone's uuid.
    """
    # 17e-1 (k): attribution is supplied as a pair and the uuid is stored as
    # given -- the env storage_operator token passes None and must land as
    # NULL, not as str(None); only a caller that names no actor defaults
    if actor_label is None:
        actor_uuid = str(storage_creator.uuid)
        actor_label = 'usr:{0}'.format(storage_creator.uuid)
    # create FabricStorage object
    fab_project = FabricProjects.query.filter_by(uuid=body.project_uuid).one_or_none()
    fab_person = FabricPeople.query.filter_by(uuid=body.requested_by_uuid).one_or_none()
    now = datetime.now(timezone.utc)
    fab_storage = FabricStorage()
    fab_storage.active = False
    fab_storage.created = now
    fab_storage.created_by_uuid = actor_uuid
    # align storage expiry with project expiry if the project has one
    if fab_project.expires_on:
        fab_storage.expires_on = fab_project.expires_on
    else:
        fab_storage.expires_on = normalize_date_to_utc(body.expires_on)
    fab_storage.modified = now
    fab_storage.modified_by_uuid = actor_uuid
    fab_storage.project_id = fab_project.id
    fab_storage.requested_by_id = fab_person.id
    fab_storage.uuid = uuid4()
    fab_storage.volume_name = body.volume_name
    fab_storage.volume_size_gb = body.volume_size_gb if body.volume_size_gb else None
    db.session.add(fab_storage)
    db.session.commit()
    # update storage site list -- an omitted site_list is an empty one (17e-1,
    # §2.e: array_difference(None, ...) used to raise after the first commit
    # and leave an inactive, unheld orphan row)
    site_list = body.site_list if body.site_list is not None else []
    update_storage_site_list(fab_storage=fab_storage, site_list=site_list)
    # add storage to project
    fab_project.project_storage.append(fab_storage)
    db.session.commit()
    # metrics log - Storage allocation was created:
    # 2022-09-06 19:45:56,022 Storage event stg:dead-beef-dead-beef create by usr:dead-beef-dead-beef
    log_msg = 'Storage event stg:{0} create by {1}'.format(str(fab_storage.uuid), actor_label)
    metricsLogger.info(log_msg)
    # metrics log - Project storage was added:
    # 2022-09-06 19:45:56,022 Project event prj:dead-beef-dead-beef modify-add storage stg:feed-beef-feed-beef by usr:0000-0000-0000-0002
    log_msg = 'Project event prj:{0} modify-add storage stg:{1} by {2}'.format(str(fab_project.uuid),
                                                                              str(fab_storage.uuid),
                                                                              actor_label)
    metricsLogger.info(log_msg)

    return fab_storage


def update_storage_site_list(fab_storage: FabricStorage = None, site_list: [str] = None) -> None:
    sites_orig = [s.site for s in fab_storage.sites]
    sites_new = site_list
    sites_add = array_difference(sites_new, sites_orig)
    sites_remove = array_difference(sites_orig, sites_new)
    # add storage sites - ON CONFLICT DO NOTHING closes the check-then-insert
    # race against constraint_storage_sites (storage_id, site)
    for site in sites_add:
        db.session.execute(
            pg_insert(StorageSites).values(
                storage_id=fab_storage.id, site=site).on_conflict_do_nothing())
        db.session.commit()
    # remove projects tags
    for site in sites_remove:
        fab_site = StorageSites.query.filter(
            StorageSites.storage_id == fab_storage.id, StorageSites.site == site).one_or_none()
        if fab_site:
            fab_storage.sites.remove(fab_site)
            db.session.delete(fab_site)
            db.session.commit()
