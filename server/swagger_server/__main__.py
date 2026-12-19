#!/usr/bin/env python3
import os

import connexion
import yaml
from connexion.exceptions import BadRequestProblem, Forbidden, Unauthorized, ValidationError
from flask_migrate import Migrate

from swagger_server import encoder
from swagger_server.database.db import db
from swagger_server.database.dsn import database_uri
from swagger_server.openapi_servers import serve_root_relative_servers
from swagger_server.response_code.cors_response import cors_400, cors_401, cors_403, problem_detail

"""
---------------------------------------------------------------------------------
BEGIN: Imports needed for alembic and flask using multiple model definition files
---------------------------------------------------------------------------------
"""
from swagger_server.database.models.announcements import FabricAnnouncements
from swagger_server.database.models.mixins import BaseMixin, TimestampMixin, TrackingMixin
from swagger_server.database.models.people import EmailAddresses, Organizations, FabricGroups, FabricPeople, \
    FabricRoles
from swagger_server.database.models.preferences import FabricPreferences
from swagger_server.database.models.profiles import FabricProfilesPeople, FabricProfilesProjects, \
    ProfilesPersonalPages, ProfilesKeywords, ProfilesOtherIdentities, ProfilesReferences
from swagger_server.database.models.projects import FabricProjects, ProjectsTags
from swagger_server.database.models.storage import FabricStorage, StorageSites
from swagger_server.database.models.tasks import TaskDefinition, TaskRun
from swagger_server.database.models.service_tokens import ServiceToken
from swagger_server.database.models.job_queue import JobQueue
from swagger_server.database.models.worker_heartbeats import WorkerHeartbeat
from swagger_server.database.models.events import DomainEvent, EmailOutbox, EmailTemplate
from swagger_server.database.models.operations import FabricOperation
from swagger_server.database.models.tasktracker import TaskTimeoutTracker
from swagger_server.database.models.core_api_metrics import CoreApiMetrics
from swagger_server.database.models.quotas import FabricQuotas
"""
-------------------------------------------------------------------------------
END: Imports needed for alembic and flask using multiple model definition files
-------------------------------------------------------------------------------
"""


def flask_bad_request(exception):
    return cors_400(
        details='Validation error or other malformed request type: {0}'.format(problem_detail(exception)))


def flask_unauthorized(exception):
    return cors_401(details='Not authorized to access this endpoint: {0}'.format(exception))


def flask_forbidden(exception):
    return cors_403(details='Forbidden to access this endpoint: {0}'.format(exception))


def load_api_specification() -> dict:
    """Load swagger.yaml with the per-operation ``security`` blocks removed.

    The security/x-fabric-authz blocks are governance artifacts: auth_policy.yaml
    documents the contract, the drift suite reconciles them against the ON-DISK
    spec, and RUNTIME enforcement is the response_code decorators. They must not
    reach Connexion 2.x, whose security layer would otherwise reject EVERY
    request to a secured operation with 401 -- the schemes define no
    x-apikeyInfoFunc/x-bearerInfoFunc (and cannot usefully do so: the vouch
    cookie name is env-driven and may be split into VouchCookie_1/_2, which
    Connexion's literal cookie lookup cannot reassemble). Revisit at the FastAPI
    cutover, where auth dependencies become the spec-native gate.
    """
    spec_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'swagger', 'swagger.yaml')
    with open(spec_path, 'r') as fh:
        specification = yaml.safe_load(fh)
    for path_item in (specification.get('paths') or {}).values():
        if not isinstance(path_item, dict):
            continue
        for operation in path_item.values():
            if isinstance(operation, dict):
                operation.pop('security', None)
    return specification


def main():
    connex_app = connexion.App(__name__, specification_dir='./swagger/')
    connex_app.app.json_encoder = encoder.JSONEncoder
    api = connex_app.add_api(load_api_specification(), arguments={'title': 'FABRIC Core API'}, pythonic_params=True)
    serve_root_relative_servers(api)
    connex_app.add_error_handler(BadRequestProblem, flask_bad_request)
    connex_app.add_error_handler(ValidationError, flask_bad_request)
    connex_app.add_error_handler(Unauthorized, flask_unauthorized)
    connex_app.add_error_handler(Forbidden, flask_forbidden)

    app = connex_app.app

    app.config['SQLALCHEMY_DATABASE_URI'] = database_uri()
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    app.config['PROPAGATE_EXCEPTIONS'] = True

    db.init_app(app)
    migrate = Migrate(app, db)

    logger = app.logger
    logger.info("Starting FABRIC Core API")

    return app


app = main()


@app.before_first_request
def create_tables():
    db.create_all()


if __name__ == '__main__':
    app = main()
    app.run(port=6000, debug=os.getenv('FLASK_DEBUG', 'false').lower() in ('1', 'true'))
