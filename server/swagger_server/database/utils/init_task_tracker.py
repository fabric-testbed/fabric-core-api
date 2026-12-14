import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert

from swagger_server.__main__ import app, db
from swagger_server.api_logger import consoleLogger
from swagger_server.database.models.tasks import TaskDefinition
from swagger_server.database.models.tasktracker import TaskTimeoutTracker


def init_task_timeout_tracker():
    """
    Initialize/Update the TaskTimeoutTracker table
    - author_refresh_check
    - public_signing_key
    - token_revocation_list
    """
    try:
        now = datetime.now(timezone.utc)
        # core_api_metrics
        cam = TaskTimeoutTracker.query.filter_by(name=os.getenv('CAM_NAME')).one_or_none()
        if not cam:
            stmt = insert(db.Table('task_timeout_tracker')).values(
                description=os.getenv('CAM_DESCRIPTION'),
                id=1,
                last_updated=(now - timedelta(seconds=(int(os.getenv('CAM_TIMEOUT_IN_SECONDS')) + 1))),
                name=os.getenv('CAM_NAME'),
                timeout_in_seconds=int(os.getenv('CAM_TIMEOUT_IN_SECONDS')),
                uuid=str(uuid4()),
                value=None,
            ).on_conflict_do_nothing()
            db.session.execute(stmt)
            db.session.commit()
            consoleLogger.info(
                "CREATE: entry in 'task_timeout_tracker' table for name: {0}".format(os.getenv('CAM_NAME')))
        else:
            cam.description = os.getenv('CAM_DESCRIPTION')
            cam.name = os.getenv('CAM_NAME')
            cam.timeout_in_seconds = os.getenv('CAM_TIMEOUT_IN_SECONDS')
            db.session.commit()
        # public_signing_key
        psk = TaskTimeoutTracker.query.filter_by(name=os.getenv('PSK_NAME')).one_or_none()
        if not psk:
            stmt = insert(db.Table('task_timeout_tracker')).values(
                description=os.getenv('PSK_DESCRIPTION'),
                id=2,
                last_updated=(now - timedelta(seconds=(int(os.getenv('PSK_TIMEOUT_IN_SECONDS')) + 1))),
                name=os.getenv('PSK_NAME'),
                timeout_in_seconds=int(os.getenv('PSK_TIMEOUT_IN_SECONDS')),
                uuid=str(uuid4()),
                value=None,
            ).on_conflict_do_nothing()
            db.session.execute(stmt)
            db.session.commit()
            consoleLogger.info(
                "CREATE: entry in 'task_timeout_tracker' table for name: {0}".format(os.getenv('PSK_NAME')))
        else:
            psk.description = os.getenv('PSK_DESCRIPTION')
            psk.name = os.getenv('PSK_NAME')
            psk.timeout_in_seconds = os.getenv('PSK_TIMEOUT_IN_SECONDS')
            db.session.commit()
        # token_revocation_list
        trl = TaskTimeoutTracker.query.filter_by(name=os.getenv('TRL_NAME')).one_or_none()
        if not trl:
            stmt = insert(db.Table('task_timeout_tracker')).values(
                description=os.getenv('TRL_DESCRIPTION'),
                id=3,
                last_updated=(now - timedelta(seconds=(int(os.getenv('TRL_TIMEOUT_IN_SECONDS')) + 1))),
                name=os.getenv('TRL_NAME'),
                timeout_in_seconds=int(os.getenv('TRL_TIMEOUT_IN_SECONDS')),
                uuid=str(uuid4()),
                value=None,
            ).on_conflict_do_nothing()
            db.session.execute(stmt)
            db.session.commit()
            consoleLogger.info(
                "CREATE: entry in 'task_timeout_tracker' table for name: {0}".format(os.getenv('TRL_NAME')))
        else:
            trl.description = os.getenv('TRL_DESCRIPTION')
            trl.name = os.getenv('TRL_NAME')
            trl.timeout_in_seconds = os.getenv('TRL_TIMEOUT_IN_SECONDS')
            db.session.commit()
        # ssh_key_expiry
        ske = TaskTimeoutTracker.query.filter_by(name=os.getenv('SKE_NAME')).one_or_none()
        if not ske:
            stmt = insert(db.Table('task_timeout_tracker')).values(
                description=os.getenv('SKE_DESCRIPTION'),
                id=4,
                last_updated=(now - timedelta(seconds=(int(os.getenv('SKE_TIMEOUT_IN_SECONDS')) + 1))),
                name=os.getenv('SKE_NAME'),
                timeout_in_seconds=int(os.getenv('SKE_TIMEOUT_IN_SECONDS')),
                uuid=str(uuid4()),
                value=None,
            ).on_conflict_do_nothing()
            db.session.execute(stmt)
            db.session.commit()
            consoleLogger.info(
                "CREATE: entry in 'task_timeout_tracker' table for name: {0}".format(os.getenv('SKE_NAME')))
        else:
            ske.description = os.getenv('SKE_DESCRIPTION')
            ske.name = os.getenv('SKE_NAME')
            ske.timeout_in_seconds = os.getenv('SKE_TIMEOUT_IN_SECONDS')
            ske.value = None
            db.session.commit()
        reset_serial_sequence(db_table='task_timeout_tracker', seq_value=4)
    except Exception as exc:
        consoleLogger.error(exc)


def init_task_definitions():
    """
    Seed/Update the task_definitions catalog (idempotent)
    - ssh_key_expiry (SKE)
    - core_api_metrics (CAM) - worker-owned overview refresh (9a); scheduled
      generically by the leader from this row (enabled + schedule_expr)
    - ssh_key_maintenance (SKM) - worker-owned expired-key deactivation + GC
      (9b), replacing the inline cleanup in GET /bastionkeys; scheduled
      generically by the leader from this row (enabled + schedule_expr)
    - public_signing_key (PSK) - worker-owned CM signing-key cache refresh
      (9c), replacing the lazy refresh inside token validation; scheduled
      generically by the leader from this row (enabled + schedule_expr)
    - token_revocation_list (TRL) - worker-owned CM revocation-list cache
      refresh (9c), same replacement; TRL staleness is the fail-open window,
      hence the tight cadence (TRL_TIMEOUT_IN_SECONDS)
    - email_outbox (10a) - dispatches committed domain events into rendered
      outbox rows and drains due rows over SMTP with retry/backoff; scheduled
      generically by the leader from this row (enabled + schedule_expr)

    10b: every periodic worker task, including SKE, is scheduled generically
    from its task_definitions row. The TaskTimeoutTracker SKE row remains
    seeded only for rollback; this catalog row supplies SKE's enabled flag,
    schedule_expr, and TaskRun association. last_run_at is left NULL here and
    backfilled from the tracker by db_version_updates on upgrades.
    """
    try:
        ske = TaskDefinition.query.filter_by(singleton_key='ssh_key_expiry').one_or_none()
        if not ske:
            stmt = insert(TaskDefinition.__table__).values(
                created=datetime.now(timezone.utc),
                description=os.getenv('SKE_DESCRIPTION'),
                enabled=True,
                name=os.getenv('SKE_NAME'),
                schedule_expr=os.getenv('SKE_TIMEOUT_IN_SECONDS'),
                schedule_kind='interval',
                singleton_key='ssh_key_expiry',
                uuid=str(uuid4()),
            ).on_conflict_do_nothing()
            db.session.execute(stmt)
            db.session.commit()
            consoleLogger.info(
                "CREATE: entry in 'task_definitions' table for singleton_key: ssh_key_expiry")
        else:
            ske.description = os.getenv('SKE_DESCRIPTION')
            ske.name = os.getenv('SKE_NAME')
            ske.schedule_expr = os.getenv('SKE_TIMEOUT_IN_SECONDS')
            db.session.commit()
        cam = TaskDefinition.query.filter_by(singleton_key='core_api_metrics').one_or_none()
        if not cam:
            stmt = insert(TaskDefinition.__table__).values(
                created=datetime.now(timezone.utc),
                description=os.getenv('CAM_DESCRIPTION'),
                enabled=True,
                name=os.getenv('CAM_NAME'),
                schedule_expr=os.getenv('CAM_TIMEOUT_IN_SECONDS'),
                schedule_kind='interval',
                singleton_key='core_api_metrics',
                uuid=str(uuid4()),
            ).on_conflict_do_nothing()
            db.session.execute(stmt)
            db.session.commit()
            consoleLogger.info(
                "CREATE: entry in 'task_definitions' table for singleton_key: core_api_metrics")
        else:
            cam.description = os.getenv('CAM_DESCRIPTION')
            cam.name = os.getenv('CAM_NAME')
            cam.schedule_expr = os.getenv('CAM_TIMEOUT_IN_SECONDS')
            db.session.commit()
        skm = TaskDefinition.query.filter_by(singleton_key='ssh_key_maintenance').one_or_none()
        if not skm:
            stmt = insert(TaskDefinition.__table__).values(
                created=datetime.now(timezone.utc),
                description=os.getenv('SKM_DESCRIPTION'),
                enabled=True,
                name=os.getenv('SKM_NAME'),
                schedule_expr=os.getenv('SKM_TIMEOUT_IN_SECONDS'),
                schedule_kind='interval',
                singleton_key='ssh_key_maintenance',
                uuid=str(uuid4()),
            ).on_conflict_do_nothing()
            db.session.execute(stmt)
            db.session.commit()
            consoleLogger.info(
                "CREATE: entry in 'task_definitions' table for singleton_key: ssh_key_maintenance")
        else:
            skm.description = os.getenv('SKM_DESCRIPTION')
            skm.name = os.getenv('SKM_NAME')
            skm.schedule_expr = os.getenv('SKM_TIMEOUT_IN_SECONDS')
            db.session.commit()
        psk = TaskDefinition.query.filter_by(singleton_key='public_signing_key').one_or_none()
        if not psk:
            stmt = insert(TaskDefinition.__table__).values(
                created=datetime.now(timezone.utc),
                description=os.getenv('PSK_DESCRIPTION'),
                enabled=True,
                name=os.getenv('PSK_NAME'),
                schedule_expr=os.getenv('PSK_TIMEOUT_IN_SECONDS'),
                schedule_kind='interval',
                singleton_key='public_signing_key',
                uuid=str(uuid4()),
            ).on_conflict_do_nothing()
            db.session.execute(stmt)
            db.session.commit()
            consoleLogger.info(
                "CREATE: entry in 'task_definitions' table for singleton_key: public_signing_key")
        else:
            psk.description = os.getenv('PSK_DESCRIPTION')
            psk.name = os.getenv('PSK_NAME')
            psk.schedule_expr = os.getenv('PSK_TIMEOUT_IN_SECONDS')
            db.session.commit()
        trl = TaskDefinition.query.filter_by(singleton_key='token_revocation_list').one_or_none()
        if not trl:
            stmt = insert(TaskDefinition.__table__).values(
                created=datetime.now(timezone.utc),
                description=os.getenv('TRL_DESCRIPTION'),
                enabled=True,
                name=os.getenv('TRL_NAME'),
                schedule_expr=os.getenv('TRL_TIMEOUT_IN_SECONDS'),
                schedule_kind='interval',
                singleton_key='token_revocation_list',
                uuid=str(uuid4()),
            ).on_conflict_do_nothing()
            db.session.execute(stmt)
            db.session.commit()
            consoleLogger.info(
                "CREATE: entry in 'task_definitions' table for singleton_key: token_revocation_list")
        else:
            trl.description = os.getenv('TRL_DESCRIPTION')
            trl.name = os.getenv('TRL_NAME')
            trl.schedule_expr = os.getenv('TRL_TIMEOUT_IN_SECONDS')
            db.session.commit()
        emo = TaskDefinition.query.filter_by(singleton_key='email_outbox').one_or_none()
        if not emo:
            stmt = insert(TaskDefinition.__table__).values(
                created=datetime.now(timezone.utc),
                description=os.getenv('EMAIL_OUTBOX_DESCRIPTION'),
                enabled=True,
                name=os.getenv('EMAIL_OUTBOX_NAME'),
                schedule_expr=os.getenv('EMAIL_OUTBOX_POLL_SECONDS'),
                schedule_kind='interval',
                singleton_key='email_outbox',
                uuid=str(uuid4()),
            ).on_conflict_do_nothing()
            db.session.execute(stmt)
            db.session.commit()
            consoleLogger.info(
                "CREATE: entry in 'task_definitions' table for singleton_key: email_outbox")
        else:
            emo.description = os.getenv('EMAIL_OUTBOX_DESCRIPTION')
            emo.name = os.getenv('EMAIL_OUTBOX_NAME')
            emo.schedule_expr = os.getenv('EMAIL_OUTBOX_POLL_SECONDS')
            db.session.commit()
        rec = TaskDefinition.query.filter_by(singleton_key='operation_reconciler').one_or_none()
        if not rec:
            stmt = insert(TaskDefinition.__table__).values(
                created=datetime.now(timezone.utc),
                description=os.getenv('RECONCILER_DESCRIPTION'),
                enabled=True,
                name=os.getenv('RECONCILER_NAME'),
                schedule_expr=os.getenv('RECONCILER_TIMEOUT_IN_SECONDS'),
                schedule_kind='interval',
                singleton_key='operation_reconciler',
                uuid=str(uuid4()),
            ).on_conflict_do_nothing()
            db.session.execute(stmt)
            db.session.commit()
            consoleLogger.info(
                "CREATE: entry in 'task_definitions' table for singleton_key: operation_reconciler")
        else:
            rec.description = os.getenv('RECONCILER_DESCRIPTION')
            rec.name = os.getenv('RECONCILER_NAME')
            rec.schedule_expr = os.getenv('RECONCILER_TIMEOUT_IN_SECONDS')
            db.session.commit()
        pl = TaskDefinition.query.filter_by(singleton_key='project_lifecycle').one_or_none()
        if not pl:
            stmt = insert(TaskDefinition.__table__).values(
                created=datetime.now(timezone.utc),
                description=os.getenv('PROJECT_LIFECYCLE_DESCRIPTION'),
                enabled=True,
                name=os.getenv('PROJECT_LIFECYCLE_NAME'),
                schedule_expr=os.getenv('PROJECT_LIFECYCLE_TIMEOUT_IN_SECONDS'),
                schedule_kind='interval',
                singleton_key='project_lifecycle',
                uuid=str(uuid4()),
            ).on_conflict_do_nothing()
            db.session.execute(stmt)
            db.session.commit()
            consoleLogger.info(
                "CREATE: entry in 'task_definitions' table for singleton_key: project_lifecycle")
        else:
            pl.description = os.getenv('PROJECT_LIFECYCLE_DESCRIPTION')
            pl.name = os.getenv('PROJECT_LIFECYCLE_NAME')
            pl.schedule_expr = os.getenv('PROJECT_LIFECYCLE_TIMEOUT_IN_SECONDS')
            db.session.commit()
    except Exception as exc:
        db.session.rollback()
        consoleLogger.error(exc)
        raise


def reset_serial_sequence(db_table: str, seq_value: int):
    try:
        stmt = text('SELECT setval(pg_get_serial_sequence(\'{0}\',\'id\'),{1});'.format(db_table, str(seq_value)))
        db.session.execute(stmt)
        db.session.commit()
        consoleLogger.info('  - Table: {0}, sequence_id: {1}'.format(db_table, str(seq_value)))
    except Exception as exc:
        consoleLogger.error(exc)


if __name__ == '__main__':
    app.app_context().push()

    #  public | task_timeout_tracker      | table | postgres
    consoleLogger.info('restore task_timeout_tracker table')
    init_task_timeout_tracker()

    #  public | task_definitions          | table | postgres
    consoleLogger.info('seed task_definitions table')
    init_task_definitions()
