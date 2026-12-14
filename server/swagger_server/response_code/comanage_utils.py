import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone

from comanage_api import ComanageApi
from requests.exceptions import ChunkedEncodingError, ConnectionError as RequestsConnectionError, HTTPError, \
    JSONDecodeError, RequestException, RetryError, Timeout
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError

from swagger_server.api_logger import consoleLogger, metricsLogger
from swagger_server.database.db import db
from swagger_server.database.models.people import EmailAddresses, FabricGroups, FabricPeople, FabricRoles, \
    Organizations, UserOrgAffiliations, UserSubjectIdentifiers
from swagger_server.response_code.response_utils import array_difference

# COmanage OrgIdentity.Affiliation is eduPersonAffiliation (faculty/staff/
# student/member/...), which many IdPs never release through CILogon. It was
# previously required before an OrgIdentity could be stored, which discarded
# the organization NAME along with it and left the person's affiliation
# unresolvable ('Unknown' in people_uuid_get). Nothing reads
# Organizations.affiliation -- every consumer reads .organization -- so the
# column takes an explicit placeholder rather than an invented
# eduPersonAffiliation value, and the org name resolves as it should.
UNSPECIFIED_ORG_AFFILIATION = 'unspecified'

api = ComanageApi(
    co_api_url=os.getenv('COMANAGE_API_URL'),
    co_api_user=os.getenv('COMANAGE_API_USER'),
    co_api_pass=os.getenv('COMANAGE_API_PASS'),
    co_api_org_id=os.getenv('COMANAGE_API_CO_ID'),
    co_api_org_name=os.getenv('COMANAGE_API_CO_NAME'),
    co_ssh_key_authenticator_id=os.getenv('COMANAGE_API_SSH_KEY_AUTHENTICATOR_ID')
)


class IncompleteRefresh(RuntimeError):
    """Strict update_fabric_person() stopped; ``failed_steps`` names why."""

    def __init__(self, failed_steps: list):
        super().__init__('update_fabric_person() incomplete refresh steps: {0}'.format(', '.join(failed_steps)))
        self.failed_steps = list(failed_steps)


# The refresh steps swallow their exceptions and return False, which is the
# contract every request-path caller relies on, so the cause has to reach a
# strict caller some other way. This is {step: repr(exc)} for each step that
# failed on transport, or None when nobody is recording. The value is a scrubbed
# cause, not the repr: see _transport_cause.
_transport_failed_steps = ContextVar('transport_failed_steps', default=None)


@contextmanager
def recording_transport_failures():
    """Collect, for the caller, which refresh steps failed on transport."""
    noted = {}
    token = _transport_failed_steps.set(noted)
    try:
        yield noted
    finally:
        _transport_failed_steps.reset(token)


def is_transport_failure(exc: Exception) -> bool:
    """True when ``exc`` says the registry could not be reached, not what it holds.

    The client retries 429 and most 5xx on GET/PUT/DELETE itself and then
    raises RetryError, not HTTPError, so that is what a registry outage looks
    like on a read. POST is never retried (fabric-comanage-api >= 0.3.0, so a
    create cannot be replayed into a duplicate), so a POST outage arrives as
    HTTPError after one request, as do 501 and its like. A maintenance page answers 200 with HTML, hence
    JSONDecodeError. A 4xx is the registry answering about this person, so it
    stays a data failure. A non-requests OSError is included because the failure
    can be ours: on 2026-10-29 the storage underneath the worker went away and
    requests raised a bare OSError for the CA bundle it could no longer read.
    """
    if isinstance(exc, HTTPError):
        return exc.response is not None and (exc.response.status_code >= 500 or exc.response.status_code == 429)
    if isinstance(exc, (ChunkedEncodingError, JSONDecodeError, RequestsConnectionError, RetryError, Timeout)):
        return True
    return isinstance(exc, OSError) and not isinstance(exc, RequestException)


def _transport_cause(exc: Exception) -> str:
    """Say why the registry failed, in text that is the same for every person.

    A dead letter is grouped on its error string, and the raw repr carries the
    request URL with the person's id, which would split one outage into a row per
    person. It also buries the reason hundreds of characters in. urllib3's
    MaxRetryError holds the underlying reason, so prefer that.
    """
    reason = getattr(exc.args[0], 'reason', None) if exc.args else None
    text = str(exc if reason is None else reason)
    return '{0}: {1}'.format(type(exc).__name__, re.sub(r'0x[0-9a-fA-F]+|\?\S*', '', text))[:160]


def _note_transport_failure(step: str, exc: Exception) -> None:
    noted = _transport_failed_steps.get()
    if noted is not None and is_transport_failure(exc):
        noted[step] = _transport_cause(exc)


def failed_on_transport(step: str) -> bool:
    """True when a recording caller has ``step`` down as a transport failure."""
    return step in (_transport_failed_steps.get() or {})


def import_comanage_group(co_cou_id: int) -> bool:
    """
    __tablename__ = 'groups'

    co_cou_id = db.Column(db.Integer)
    co_parent_cou_id = db.Column(db.Integer, nullable=True)
    name = db.Column(db.String())
    description = db.Column(db.Text)
    deleted = db.Column(db.Boolean, default=False)
    """
    try:
        cous = api.cous_view_one(cou_id=co_cou_id).get('Cous', [])
        for co_cou in cous:
            co_cou_id = co_cou.get('Id')
            fab_group = FabricGroups.query.filter_by(co_cou_id=co_cou_id).one_or_none()
            if not fab_group:
                consoleLogger.info(
                    "CREATE: entry in 'groups' table for co_cou_id: {0}".format(co_cou_id))
                fab_group = FabricGroups()
                fab_group.co_cou_id = co_cou_id
                fab_group.co_parent_cou_id = co_cou.get('ParentId', None)
                fab_group.created = datetime.now(timezone.utc)
                fab_group.name = co_cou.get('Name')
                fab_group.description = co_cou.get('Description')
                fab_group.deleted = co_cou.get('Deleted')
                db.session.add(fab_group)
                db.session.commit()
            else:
                modified = False
                if fab_group.name != co_cou.get('Name'):
                    consoleLogger.info("UPDATE: entry in 'groups' table for co_cou_id: {0}, name = '{1}'".format(
                        co_cou_id, fab_group.name))
                    fab_group.name = co_cou.get('Name')
                    db.session.commit()
                    modified = True
                if fab_group.description != co_cou.get('Description'):
                    consoleLogger.info("UPDATE: entry in 'groups' table for co_cou_id: {0}, description = '{1}'".format(
                        co_cou_id, fab_group.description))
                    fab_group.description = co_cou.get('Description')
                    db.session.commit()
                    modified = True
                if fab_group.deleted != co_cou.get('Deleted'):
                    consoleLogger.info("UPDATE: entry in 'groups' table for co_cou_id: {0}, deleted = '{1}'".format(
                        co_cou_id, fab_group.deleted))
                    fab_group.deleted = co_cou.get('Deleted')
                    db.session.commit()
                    modified = True
                if not modified:
                    consoleLogger.info("NO CHANGE: entry in 'groups' table for co_cou_id: {0}, name = '{1}'".format(
                        co_cou_id, fab_group.name))
        return True
    except Exception as exc:
        consoleLogger.debug(exc)
        return False


def create_comanage_group(name: str, description: str = None, parent_cou_id: int = None) -> int:
    try:
        if parent_cou_id:
            cou = api.cous_add(name=name, description=description, parent_id=parent_cou_id)
        else:
            cou = api.cous_add(name=name, description=description)
        if cou:
            fab_group = FabricGroups()
            fab_group.co_cou_id = cou.get('Id')
            if parent_cou_id:
                fab_group.co_parent_cou_id = parent_cou_id
            fab_group.description = description
            fab_group.name = name
            db.session.add(fab_group)
            db.session.commit()
            consoleLogger.info(
                "CREATE: entry in 'groups' table for co_cou_id: {0}".format(cou.get('Id')))
            return cou.get('Id')
        else:
            return -1
    except Exception as exc:
        details = 'Oops! something went wrong with create_comanage_group(): {0}'.format(exc)
        consoleLogger.error(details)
        return -1


def delete_comanage_group(co_cou_id: int) -> bool:
    try:
        co_cou = FabricGroups.query.filter_by(co_cou_id=co_cou_id).one_or_none()
        if co_cou:
            # delete roles associated to the FABRIC group
            roles = FabricRoles.query.filter_by(co_cou_id=co_cou_id)
            for role in roles:
                delete_comanage_role(co_person_role_id=role.co_person_role_id)
            # delete COU in COmanage
            is_deleted = api.cous_delete(cou_id=co_cou_id)
            # delete group in FABRIC
            if is_deleted:
                consoleLogger.info(
                    "DELETE: entry in 'groups' table for co_cou_id: {0}".format(
                        co_cou.co_cou_id))
                FabricGroups.query.filter_by(id=co_cou.id).delete()
                db.session.commit()
            return is_deleted
    except Exception as exc:
        details = 'Oops! something went wrong with delete_comanage_group(): {0}'.format(exc)
        consoleLogger.error(details)
        return False


def update_comanage_group(co_cou_id: int, name: str = None, description: str = None, parent_cou_id: int = None) -> bool:
    try:
        fab_group = FabricGroups.query.filter_by(co_cou_id=co_cou_id).one_or_none()
        if fab_group:
            # update COmanage COU
            is_updated = api.cous_edit(
                cou_id=co_cou_id,
                name=name if name else None,
                description=description if description else None,
                parent_id=parent_cou_id if parent_cou_id else None
            )
            # update FabricGroup
            if is_updated:
                if description:
                    fab_group.description = description
                if name:
                    fab_group.name = name
                if parent_cou_id:
                    fab_group.co_parent_cou_id = parent_cou_id
                db.session.commit()
            return is_updated
        else:
            return False
    except Exception as exc:
        details = 'Oops! something went wrong with update_comanage_group(): {0}'.format(exc)
        consoleLogger.error(details)
        return False


def create_comanage_role(fab_person: FabricPeople, fab_group: FabricGroups) -> bool:
    status = 'Active'
    affiliation = 'member'
    try:
        co_person_role = api.coperson_roles_add(
            coperson_id=fab_person.co_person_id, cou_id=fab_group.co_cou_id, status=status, affiliation=affiliation)
        if co_person_role:
            fab_role = FabricRoles()
            fab_role.affiliation = affiliation
            fab_role.co_cou_id = fab_group.co_cou_id
            fab_role.co_person_id = fab_person.co_person_id
            fab_role.co_person_role_id = co_person_role.get('Id')
            fab_role.name = fab_group.name
            fab_role.description = fab_group.description
            fab_role.people_id = fab_person.id
            fab_role.status = status
            try:
                db.session.add(fab_role)
                db.session.commit()
                consoleLogger.info(
                    "CREATE: entry in 'roles' table for co_person_role_id: {0}".format(co_person_role.get('Id')))
            except Exception as exc:
                consoleLogger.error('DUPLICATE ROLE: {0}'.format(exc))
                db.session.rollback()
                return False

            return True
    except Exception as exc:
        details = 'Oops! something went wrong with create_comanage_role(): {0}'.format(exc)
        consoleLogger.error(details)
        return False


def delete_comanage_role(co_person_role_id: int) -> bool:
    try:
        co_person_role = FabricRoles.query.filter_by(co_person_role_id=co_person_role_id).one_or_none()
        if co_person_role:
            # delete co_person_role in COmanage
            is_deleted = api.coperson_roles_delete(coperson_role_id=co_person_role_id)
            # delete co_person_role in FABRIC
            if is_deleted:
                consoleLogger.info(
                    "DELETE: entry in 'roles' table for co_person_role_id: {0}".format(
                        co_person_role.co_person_role_id))
                FabricRoles.query.filter_by(id=co_person_role.id).delete()
                db.session.commit()
            return is_deleted
    except Exception as exc:
        details = 'Oops! something went wrong with delete_comanage_role(): {0}'.format(exc)
        consoleLogger.error(details)
        return False


def update_people_identifiers(fab_person_id: int, co_person_id: int) -> None:
    try:
        fab_person = FabricPeople.query.filter_by(id=fab_person_id).one_or_none()
        co_identifiers = api.identifiers_view_per_entity(
            entity_type='copersonid', entity_id=co_person_id).get('Identifiers', [])
        for ident in co_identifiers:
            if ident.get('Type', None) == 'eppn':
                fab_person.eppn = ident.get('Identifier', '')
            if ident.get('Type', None) == os.getenv('CORE_API_CO_USER_IDENTIFIER', 'fabricid'):
                fab_person.fabric_id = ident.get('Identifier', '')
            if ident.get('Type', None) == 'oidcsub':
                fab_person.oidc_claim_sub = ident.get('Identifier', '')
        db.session.commit()
    except Exception as exc:
        details = 'Oops! something went wrong with update_people_identifiers(): {0}'.format(exc)
        consoleLogger.error(details)


def org_identities_for_link(org_identity_id) -> list:
    """OrgIdentities behind one CoOrgIdentityLink; [] when COmanage has hard-deleted it.

    A link can outlive the OrgIdentity it points at. A soft delete still returns
    the row (with Deleted set, which the callers' guard skips); a HARD delete
    answers 404 "OrgIdentity Unknown". Raised inside a caller's link loop, that
    404 aborted the whole step, so one dangling link discarded every other
    link's work and person_refresh dead-lettered on a condition no retry can
    fix (alpha-6, 2026-09-17). Only 404 is absorbed: any other failure still
    raises, because skipping a link on a transient error would drop its
    organization from the add/remove diff.
    """
    try:
        return api.org_identities_view_one(org_identity_id=org_identity_id).get('OrgIdentities', [])
    except HTTPError as exc:
        if exc.response is None or exc.response.status_code != 404:
            raise
        consoleLogger.warning(
            '[NEEDS REVIEW] org_identity_id = {0} (dangling link: OrgIdentity not found in COmanage)'.format(
                org_identity_id))
        return []


def update_org_affiliation(fab_person_id: int, co_person_id: int) -> None:
    try:
        fab_person = FabricPeople.query.filter_by(id=fab_person_id).one_or_none()
        co_orgidentity_links = api.coorg_identity_links_view_by_identity(
            identity_type='copersonid',
            identity_id=co_person_id
        ).get('CoOrgIdentityLinks', [])
        for org_link in co_orgidentity_links:
            org_identity_id = org_link.get('OrgIdentityId')
            fab_org = Organizations.query.filter_by(org_identity_id=org_identity_id).one_or_none()
            if not fab_org:
                org_identity = org_identities_for_link(org_identity_id)
                for oi in org_identity:
                    organization = oi.get('O', None)
                    affiliation = oi.get('Affiliation', None)
                    if org_identity_id and organization and not oi.get('Deleted'):
                        try:
                            fab_org = Organizations()
                            fab_org.org_identity_id = org_identity_id
                            fab_org.organization = organization
                            fab_org.affiliation = affiliation or UNSPECIFIED_ORG_AFFILIATION
                            db.session.add(fab_org)
                            db.session.commit()
                            fab_person.org_affiliation = fab_org.id
                            db.session.commit()
                            consoleLogger.info(
                                "CREATE: entry in 'organizations' table for org_identity_id: {0}".format(
                                    oi.get('Id', None)))
                        except Exception as exc:
                            consoleLogger.error(exc)
                            continue
                    else:
                        consoleLogger.warning('[NEEDS REVIEW] org_identity_id = {0}'.format(org_identity_id))
            else:
                fab_person.org_affiliation = fab_org.id
                db.session.commit()

    except Exception as exc:
        details = 'Oops! something went wrong with update_org_affiliation(): {0}'.format(exc)
        consoleLogger.error(details)


# people_roles is unique on (co_cou_id, people_id) -- one row per COU
# membership -- while the refresh loop looks a role up by co_person_role_id.
# COmanage can hold TWO live CoPersonRoles for one person in one COU, so the
# second one misses the lookup and collides on insert. update_people_roles
# skips it rather than reporting a failed step -- see the comment at that skip.
ROLES_UNIQUE_CONSTRAINT = 'constraint_fabric_roles'


def is_duplicate_cou_membership(exc) -> bool:
    """True when exc is the (co_cou_id, people_id) unique violation.

    Read from psycopg2's diagnostics where available so a second unique index
    on this table could never be mistaken for this one; the string fallback
    covers drivers that do not populate diag.
    """
    if not isinstance(exc, IntegrityError):
        return False
    diag = getattr(getattr(exc, 'orig', None), 'diag', None)
    constraint_name = getattr(diag, 'constraint_name', None)
    if constraint_name:
        return constraint_name == ROLES_UNIQUE_CONSTRAINT
    return ROLES_UNIQUE_CONSTRAINT in str(exc)


def update_people_roles(fab_person_id: int, co_person_id: int) -> bool:
    """
    CoPersonRoles - from COmanage
    - affiliation - role affiliation type
    - co_cou_id - COmanage COU Id
    - co_person_id - CoPerson Id
    - co_person_role_id - CoPersonRoles Id
    - name - COU name
    - description - COU description
    - people_id - foreignkey link to people table
    - status - role status
    """
    success = True
    try:
        fab_person = FabricPeople.query.filter_by(id=fab_person_id).one_or_none()
        if not fab_person:
            consoleLogger.error("update_people_roles(): no FabricPeople row for id={0}".format(fab_person_id))
            return False
        co_roles = api.coperson_roles_view_per_coperson(coperson_id=co_person_id).get('CoPersonRoles', [])
        fab_roles = fab_person.roles
        co_role_ids = [int(r.get('Id')) for r in co_roles]
        fab_role_ids = [int(r.co_person_role_id) for r in fab_roles]
        roles_added = array_difference(co_role_ids, fab_role_ids)
        roles_removed = array_difference(fab_role_ids, co_role_ids)
        # remove old Fabric roles
        for role_id in roles_removed:
            fab_role = FabricRoles.query.filter_by(co_person_role_id=int(role_id)).one_or_none()
            if fab_role:
                consoleLogger.info("DELETE: entry in 'roles' table for fabric_role_id: {0}".format(fab_role.id))
                FabricRoles.query.filter_by(id=fab_role.id).delete()
                db.session.commit()
        # add new COmanage roles
        for co_role in co_roles:
            co_person_role_id = co_role.get('Id', None)
            co_cou_id = co_role.get('CouId')
            if co_cou_id is None:
                # A CoPersonRole with no CouId is a CO-level membership, not a
                # COU-backed role: there is no group to resolve and never will
                # be (import_comanage_group would GET cous/None.json and take a
                # 404 on every single refresh). FABRIC mirrors only COU-backed
                # roles, so skipping it loses nothing.
                #
                # Deliberately NOT success = False. Reporting an unsatisfiable
                # role as a failed step makes strict refresh
                # (update_fabric_person(fail_on_partial=True), the worker's
                # person_refresh job) raise before it stamps
                # fab_person.updated -- so the person stays permanently stale,
                # every login re-enqueues, and each job burns its five attempts
                # into dead_letter. A genuine co_cou_id that cannot be imported
                # still sets success = False below: that one is transient and
                # worth a retry.
                consoleLogger.debug(
                    'SKIP: CoPersonRole {0} has no CouId (CO-level role, not COU-backed)'.format(
                        co_person_role_id))
                continue
            fab_role = FabricRoles.query.filter_by(co_person_role_id=co_person_role_id).one_or_none()
            fab_group = FabricGroups.query.filter_by(co_cou_id=co_cou_id).one_or_none()
            if not fab_group:
                # if group isn't in local database try to import it from COmanage
                import_group = import_comanage_group(co_cou_id=co_cou_id)
                if import_group:
                    fab_group = FabricGroups.query.filter_by(co_cou_id=co_cou_id).one_or_none()
            if fab_group:
                if not fab_role:
                    if co_person_role_id in roles_added and str(co_role.get('Status')).casefold() == 'active':
                        # A second live CoPersonRole in a COU this person already
                        # holds. people_roles is unique on (co_cou_id, people_id),
                        # so the row that exists ALREADY mirrors this membership
                        # and the duplicate carries nothing the model can hold.
                        #
                        # Deliberately NOT success = False, for the same reason as
                        # the CouId-null skip above: reporting an unsatisfiable
                        # role as a failed step makes strict refresh
                        # (update_fabric_person(fail_on_partial=True), the worker's
                        # person_refresh job) raise before it stamps
                        # fab_person.updated -- so the person stays permanently
                        # stale, every login re-enqueues, and each job burns its
                        # five attempts into dead_letter. This is a durable
                        # COmanage state, not a transient error: no retry fixes it.
                        #
                        # Nor is the row rewritten to adopt the duplicate's
                        # co_person_role_id -- COmanage keeps returning both ids,
                        # so each refresh would hand the row to whichever came
                        # last and flap it forever.
                        if FabricRoles.query.filter_by(
                                co_cou_id=co_cou_id, people_id=fab_person_id).one_or_none():
                            consoleLogger.info(
                                'DUPLICATE ROLE: skipping CoPersonRole {0} - people_id {1} already holds '
                                'co_cou_id {2}'.format(co_person_role_id, fab_person_id, co_cou_id))
                            continue
                        fab_role = FabricRoles()
                        fab_role.affiliation = co_role.get('Affiliation', 'member')
                        fab_role.co_cou_id = co_cou_id
                        fab_role.co_person_id = co_person_id
                        fab_role.co_person_role_id = co_person_role_id
                        fab_role.name = fab_group.name
                        fab_role.description = fab_group.description
                        fab_role.people_id = fab_person_id
                        fab_role.status = co_role.get('Status')
                        try:
                            db.session.add(fab_role)
                            db.session.commit()
                            consoleLogger.info(
                                "CREATE: entry in 'roles' table for co_person_role_id: {0}".format(co_person_role_id))
                        except Exception as exc:
                            db.session.rollback()
                            if is_duplicate_cou_membership(exc):
                                # lost the race with a concurrent refresh of the
                                # same person; the winner wrote the membership, so
                                # the outcome is the intended one, not a failure.
                                consoleLogger.info(
                                    'DUPLICATE ROLE: CoPersonRole {0} raced an existing co_cou_id {1} row '
                                    'for people_id {2}'.format(co_person_role_id, co_cou_id, fab_person_id))
                                continue
                            consoleLogger.error('ROLE CREATE FAILED: {0}'.format(exc))
                            success = False
                            continue
                        # metrics log - User role added:
                        # 2022-09-06 19:45:56,022 User event usr:dead-beef-dead-beef modify-add role ROLE
                        log_msg = 'User event usr:{0} modify-add role \'{1}\''.format(
                            str(fab_person.uuid),
                            fab_role.name)
                        metricsLogger.info(log_msg)
                else:
                    fab_role.affiliation = co_role.get('Affiliation', 'member')
                    fab_role.name = fab_group.name
                    fab_role.description = fab_group.description
                    fab_role.status = co_role.get('Status', 'Pending')
                    db.session.commit()
                    consoleLogger.info(
                        "UPDATE: entry in 'roles' table for co_person_role_id: {0}".format(co_person_role_id))
                    if fab_role.status == 'Deleted':
                        consoleLogger.info(
                            "DELETE: entry in 'roles' table for co_person_role_id: {0}".format(co_person_role_id))
                        # metrics log - User role removed:
                        # 2022-09-06 19:45:56,022 User event usr:dead-beef-dead-beef modify-remove role ROLE
                        log_msg = 'User event usr:{0} modify-remove role \'{1}\''.format(
                            str(fab_person.uuid),
                            fab_role.name)
                        metricsLogger.info(log_msg)
                        FabricRoles.query.filter_by(id=fab_role.id).delete()
                        db.session.commit()
            else:
                consoleLogger.warning(
                    "ERROR: unable to locate co_cou_id {0} in the 'groups' table".format(co_cou_id))
                success = False
        return success
    except Exception as exc:
        db.session.rollback()
        details = 'Oops! something went wrong with update_people_roles(): {0}'.format(exc)
        consoleLogger.error(details)
        _note_transport_failure('update_people_roles', exc)
        return False


def update_email_addresses(fab_person_id: int, co_person_id: int) -> bool:
    """
    EmailAddresses - from COmanage
    - co_email_address_id - EmailAddress Id as integer in COmanage
    - email - email address as string
    - people_id - foreignkey link to people table
    - type - type of email address as string
    """
    try:
        co_email_addresses = api.email_addresses_view_per_person(
            person_type='copersonid', person_id=co_person_id).get('EmailAddresses', [])
        for co_email in co_email_addresses:
            fab_email = EmailAddresses.query.filter_by(
                co_email_address_id=co_email.get('Id')
            ).one_or_none()
            if not fab_email:
                fab_email = EmailAddresses()
                fab_email.co_email_address_id = co_email.get('Id')
                fab_email.email = co_email.get('Mail')
                fab_email.people_id = fab_person_id
                fab_email.type = co_email.get('Type')
                db.session.add(fab_email)
                db.session.commit()
                consoleLogger.info(
                    'CREATE EmailAddress: email={0}, fab_person_id={1}'.format(fab_email.email, fab_email.people_id))
            else:
                fab_email.email = co_email.get('Mail')
                fab_email.type = co_email.get('Type')
                db.session.commit()
                consoleLogger.info(
                    'UPDATE EmailAddress: email={0}, fab_person_id={1}'.format(fab_email.email, fab_email.people_id))
        return True
    except Exception as exc:
        db.session.rollback()
        details = 'Oops! something went wrong with update_email_addresses(): {0}'.format(exc)
        consoleLogger.error(details)
        _note_transport_failure('update_email_addresses', exc)
        return False


def update_groups():
    """
    Cous - from COmanage
    - co_cou_id - Cous Id
    - co_parent_cou_id - Cous Parent Id
    - deleted - COU status (false == active)
    - description - COU description
    - name - COU name
    """
    try:
        cous = api.cous_view_per_co().get('Cous', [])
        for co_cou in cous:
            co_cou_id = co_cou.get('Id')
            fab_group = FabricGroups.query.filter_by(co_cou_id=co_cou_id).one_or_none()
            if not fab_group:
                fab_group = FabricGroups()
                fab_group.co_cou_id = co_cou_id
                fab_group.co_parent_cou_id = co_cou.get('ParentId', None)
                fab_group.created = datetime.strptime(co_cou.get('Created'), '%Y-%m-%d %H:%M:%S')
                fab_group.deleted = co_cou.get('Deleted')
                fab_group.description = co_cou.get('Description')
                fab_group.name = co_cou.get('Name')
                db.session.add(fab_group)
                db.session.commit()
                consoleLogger.info("CREATE: entry in 'groups' table for co_cou_id: {0}".format(co_cou_id))
            else:
                fab_group.co_parent_cou_id = co_cou.get('ParentId', None)
                fab_group.deleted = co_cou.get('Deleted')
                fab_group.description = co_cou.get('Description')
                fab_group.name = co_cou.get('Name')
                db.session.commit()
                consoleLogger.info("UPDATE: entry in 'groups' table for co_cou_id: {0}".format(co_cou_id))
                if fab_group.deleted:
                    consoleLogger.info("DELETE: entry in 'groups' table for co_cou_id: {0}".format(co_cou_id))
                    FabricGroups.query.filter_by(id=fab_group.id).delete()
                    db.session.commit()
    except Exception as exc:
        details = 'Oops! something went wrong with update_groups(): {0}'.format(exc)
        consoleLogger.error(details)


def update_organizations() -> None:
    """
    OrgIdentities - from COmanage
    - affiliation - type of affiliation
    - org_identitiy_id - COmanage Id
    - organization - name
    """
    try:
        co_orgs = api.org_identities_view_per_co().get('OrgIdentities', [])
        for org in co_orgs:
            org_identity_id = org.get('Id', None)
            organization = org.get('O', None)
            affiliation = org.get('Affiliation', None)
            if org_identity_id and organization and not org.get('Deleted'):
                fab_org = Organizations.query.filter_by(org_identity_id=org_identity_id).one_or_none()
                if not fab_org:
                    consoleLogger.info(
                        "CREATE: entry in 'organizations' table for org_identity_id: {0}".format(org_identity_id))
                    fab_org = Organizations()
                    fab_org.org_identity_id = org_identity_id
                    fab_org.organization = organization
                    fab_org.affiliation = affiliation or UNSPECIFIED_ORG_AFFILIATION
                    db.session.add(fab_org)
                    db.session.commit()
                else:
                    consoleLogger.info(
                        "FOUND: entry in 'organizations' table for org_identity_id: {0}".format(org_identity_id))
    except Exception as exc:
        details = 'Oops! something went wrong with update_organizations(): {0}'.format(exc)
        consoleLogger.error(details)


def update_user_subject_identities(fab_person: FabricPeople) -> bool:
    try:
        entity_identifiers = api.identifiers_view_per_entity(
            entity_type='copersonid',
            entity_id=fab_person.co_person_id
        ).get('Identifiers', [])
        sub_new = []
        for i in entity_identifiers:
            if i.get('Type') == 'oidcsub':
                sub_new.append(i.get('Identifier'))

        sub_orig = [p.sub for p in fab_person.user_sub_identities]
        sub_add = array_difference(sub_new, sub_orig)
        sub_remove = array_difference(sub_orig, sub_new)
        # add user subject identities
        for sub in sub_add:
            fab_sub = UserSubjectIdentifiers.query.filter(
                UserSubjectIdentifiers.people_id == fab_person.id, UserSubjectIdentifiers.sub == sub).one_or_none()
            if not fab_sub:
                # ON CONFLICT DO NOTHING closes the check-then-insert race
                result = db.session.execute(
                    pg_insert(UserSubjectIdentifiers).values(
                        people_id=fab_person.id, sub=sub).on_conflict_do_nothing())
                db.session.commit()
                if result.rowcount == 0:
                    # uq_user_subject_identifiers_sub is GLOBAL - the sub belongs to
                    # another person (COmanage duplicate CoPeople); skip, do not adopt
                    consoleLogger.warning(
                        "update_user_subject_identities(): sub '{0}' already belongs to another person; "
                        "skipped for usr:{1}".format(sub, str(fab_person.uuid)))
                    continue
                # metrics log - People sub added:
                # 2022-09-06 19:45:56,022 People event usr:dead-beef-dead-beef modify-add sub <sub> by usr:fead-beaf-fead-beaf
                log_msg = 'People event usr:{0} modify-add sub \'{1}\' by usr:{2}'.format(str(fab_person.uuid), sub,
                                                                                          str(fab_person.uuid))
                metricsLogger.info(log_msg)
        # remove user subject identities
        for sub in sub_remove:
            fab_sub = UserSubjectIdentifiers.query.filter(
                UserSubjectIdentifiers.people_id == fab_person.id, UserSubjectIdentifiers.sub == sub).one_or_none()
            if fab_sub:
                fab_person.user_sub_identities.remove(fab_sub)
                db.session.delete(fab_sub)
                db.session.commit()
                # metrics log - People sub removed:
                # 2022-09-06 19:45:56,022 People event usr:dead-beef-dead-beef modify-remove sub <sub> by usr:fead-beaf-fead-beaf
                log_msg = 'People event usr:{0} modify-remove sub \'{1}\' by usr:{2}'.format(str(fab_person.uuid), sub,
                                                                                             str(fab_person.uuid))
                metricsLogger.info(log_msg)
        return True
    except Exception as exc:
        db.session.rollback()
        details = 'Oops! something went wrong with update_user_subject_identities(): {0}'.format(exc)
        consoleLogger.error(details)
        _note_transport_failure('update_user_subject_identities', exc)
        return False


def update_user_org_affiliations(fab_person: FabricPeople) -> bool:
    success = True
    try:
        co_orgidentity_links = api.coorg_identity_links_view_by_identity(
            identity_type='copersonid',
            identity_id=fab_person.co_person_id
        ).get('CoOrgIdentityLinks', [])
        org_new = []
        for org_link in co_orgidentity_links:
            org_identity_id = org_link.get('OrgIdentityId')
            fab_org = Organizations.query.filter_by(org_identity_id=org_identity_id).one_or_none()
            if not fab_org:
                org_identity = org_identities_for_link(org_identity_id)
                for oi in org_identity:
                    organization = oi.get('O', None)
                    affiliation = oi.get('Affiliation', None)
                    if org_identity_id and organization and not oi.get('Deleted'):
                        try:
                            fab_org = Organizations()
                            fab_org.org_identity_id = org_identity_id
                            fab_org.organization = organization
                            fab_org.affiliation = affiliation or UNSPECIFIED_ORG_AFFILIATION
                            db.session.add(fab_org)
                            db.session.commit()
                            consoleLogger.info(
                                "CREATE: entry in 'organizations' table for org_identity_id: {0}".format(
                                    oi.get('Id', None)))
                            org_new.append(fab_org.organization)
                        except Exception as exc:
                            consoleLogger.error(exc)
                            success = False
                            continue
                    else:
                        consoleLogger.warning('[NEEDS REVIEW] org_identity_id = {0}'.format(org_identity_id))
            else:
                org_new.append(fab_org.organization)
        org_orig = [p.affiliation for p in fab_person.user_org_affiliations]
        org_add = array_difference(org_new, org_orig)
        org_remove = array_difference(org_orig, org_new)
        # add user subject identities
        for org in org_add:
            fab_org = UserOrgAffiliations.query.filter(
                UserOrgAffiliations.people_id == fab_person.id, UserOrgAffiliations.affiliation == org).one_or_none()
            if not fab_org:
                # ON CONFLICT DO NOTHING closes the check-then-insert race
                # against constraint_user_org_affiliations (people_id, affiliation)
                result = db.session.execute(
                    pg_insert(UserOrgAffiliations).values(
                        people_id=fab_person.id, affiliation=org).on_conflict_do_nothing())
                db.session.commit()
                if result.rowcount == 0:
                    continue
                # metrics log - People affiliation added:
                # 2022-09-06 19:45:56,022 People event usr:dead-beef-dead-beef modify-add affiliation <sub> by usr:fead-beaf-fead-beaf
                log_msg = 'People event usr:{0} modify-add affiliation \'{1}\' by usr:{2}'.format(str(fab_person.uuid),
                                                                                                  org,
                                                                                                  str(fab_person.uuid))
                metricsLogger.info(log_msg)
        # remove user subject identities
        for org in org_remove:
            fab_org = UserOrgAffiliations.query.filter(
                UserOrgAffiliations.people_id == fab_person.id, UserOrgAffiliations.affiliation == org).one_or_none()
            if fab_org:
                fab_person.user_org_affiliations.remove(fab_org)
                db.session.delete(fab_org)
                db.session.commit()
                # metrics log - People affiliation removed:
                # 2022-09-06 19:45:56,022 People event usr:dead-beef-dead-beef modify-remove affiliation <sub> by usr:fead-beaf-fead-beaf
                log_msg = 'People event usr:{0} modify-remove affiliation \'{1}\' by usr:{2}'.format(
                    str(fab_person.uuid), org,
                    str(fab_person.uuid))
                metricsLogger.info(log_msg)
        return success
    except Exception as exc:
        db.session.rollback()
        details = 'Oops! something went wrong with update_user_org_affiliations(): {0}'.format(exc)
        consoleLogger.error(details)
        _note_transport_failure('update_user_org_affiliations', exc)
        return False


def is_fabric_active_user(co_person_id: int) -> bool:
    """
    Check for active fabric-active-users role in COmanage
    """
    try:
        co_roles = api.coperson_roles_view_per_coperson(coperson_id=co_person_id).get('CoPersonRoles', [])
        for co_role in co_roles:
            if int(co_role.get('CouId')) == int(os.getenv('COU_ID_ACTIVE_USERS')) and str(
                    co_role.get('Status')).casefold() == 'active':
                return True
        return False

    except Exception as exc:
        details = 'Oops! something went wrong with is_fabric_active_user(): {0}'.format(exc)
        consoleLogger.error(details)
        return False
