import os
import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fss_utils.sshkey import FABRICSSHKey, FABRICSSHKeyException, KEY_ALGORITHMS

from swagger_server.api_logger import consoleLogger, metricsLogger
from swagger_server.database.db import db
from swagger_server.database.models.people import FabricPeople
from swagger_server.database.models.sshkeys import EnumSshKeyStatus, EnumSshKeyTypes, FabricSshKeys
from swagger_server.models.bastionkeys import BastionkeysOne
from swagger_server.models.sshkey_pair import SshkeyPairResults
from swagger_server.models.sshkeys_one import SshkeysOne
from swagger_server.models.sshkeys_post import SshkeysPost
from swagger_server.models.sshkeys_put import SshkeysPut
from sqlalchemy.exc import IntegrityError

from swagger_server.response_code.cors_response import cors_500
from swagger_server.response_code.events_utils import emit_domain_event_idempotent

# constants
TZISO = r"^.+\+[\d]{2}:[\d]{2}$"
TZPYTHON = r"^.+\+[\d]{4}$"
DESCRIPTION_REGEX = r"^[\w\s\-'\.@_()/]{5,255}$"
COMMENT_LENGTH = 100


class InvalidPublicKey(Exception):
    """W18: an uploaded public key the service will not accept. The message is
    the 400 details text, so it names the cause and never echoes key material."""


def normalize_public_openssh(public_openssh: str) -> str:
    """W18: normalise an uploaded OpenSSH public key line before it is parsed.

    Strip the line, split it on any whitespace at most twice, and replace each
    whitespace run inside the comment with '_'. fss_utils splits on a single
    space and accepts only two or three parts, so a comment with a space, a tab
    separator or a trailing newline either fails to parse or leaks into the
    stored comment. The comment is cosmetic, so it is normalised, not rejected.
    A canonical 'type base64 comment' or 'type base64' line is returned as is.

    Text that still contains a CR or LF after the strip is rejected: two keys
    pasted together would otherwise parse as the first key with the second
    folded into its comment. Only CR and LF count as line breaks; any other
    whitespace in the comment (vertical tab, form feed, U+2028 ...) was accepted
    before W18 and is normalised to '_' with the rest.
    """
    stripped = public_openssh.strip()
    if "\r" in stripped or "\n" in stripped:
        raise InvalidPublicKey("Invalid SSH public key: only one public key line is accepted")
    parts = stripped.split(None, 2)
    if len(parts) == 3:
        parts[2] = re.sub(r"\s+", "_", parts[2])
    return " ".join(parts)


def _accepted_key_types() -> str:
    return "accepted types are RSA ({0} bits or more) and ECDSA ({1} bits or more)".format(
        KEY_ALGORITHMS["rsa"][2], KEY_ALGORITHMS["ecdsa"][2])


# fss_utils (>=1.7.0) rejection messages. The unsupported-type message embeds
# the first 50 characters of the caller's line, so each pattern is matched
# against the WHOLE message with its fixed prefix and suffix: user text in the
# middle can never select a reason on its own.
_UNSUPPORTED_TYPE = re.compile(
    r"SSH Key exception: Provided public key starting with .* is not of supported type", re.DOTALL)
_TOO_SHORT = re.compile(
    r"SSH Key exception: Provided (RSA|ECDSA) public key length (\d+) is not satisfactory")


def _rejection_details(line: str, exc: Exception) -> str:
    """Map a parser rejection to a 400 details string that names the cause.
    Anything unrecognised, a bare ValueError included, gets the generic reason."""
    message = str(exc) if isinstance(exc, FABRICSSHKeyException) else ""
    key_type = line.split(" ", 1)[0][:40] if line else ""
    if _UNSUPPORTED_TYPE.fullmatch(message):
        return "Invalid SSH public key: unsupported key type '{0}'; {1}".format(key_type, _accepted_key_types())
    short = _TOO_SHORT.fullmatch(message)
    if short:
        algorithm, length = short.group(1), short.group(2)
        return "Invalid SSH public key: key too short ({0}, {1} bits); minimum is {2} bits".format(
            algorithm, length, KEY_ALGORITHMS[algorithm.lower()][2])
    return "Invalid SSH public key: not an OpenSSH public key line (expected '<type> <base64-key> [comment]')"


def parse_uploaded_public_key(public_openssh: str) -> FABRICSSHKey:
    """W18: normalise the line and parse it. Raises InvalidPublicKey, and only
    that, for more than one line or a key the parser rejects; any other error
    propagates unchanged."""
    line = normalize_public_openssh(public_openssh)
    try:
        return FABRICSSHKey(line)
    except (FABRICSSHKeyException, ValueError) as exc:
        raise InvalidPublicKey(_rejection_details(line, exc)) from exc


def create_sshkey(body: SshkeysPost, fab_person: FabricPeople) -> SshkeyPairResults:
    """
    comment = db.Column(db.String())
    deactivated_on = db.Column(db.DateTime(timezone=True), nullable=True)
    deactivated_reason = db.Column(db.String())
    description = db.Column(db.String())
    expires_on = db.Column(db.DateTime(timezone=True), nullable=False)
    fabric_key_type = db.Column(db.Enum(EnumSshKeyTypes), default=EnumSshKeyTypes.sliver, nullable=False)
    fingerprint = db.Column(db.String())
    people_id = db.Column(db.Integer, db.ForeignKey('people.id'), nullable=False)
    public_key = db.Column(db.String())
    ssk_key_type = db.Column(db.Enum(EnumSshKeyTypes), default=EnumSshKeyTypes.sliver, nullable=False)
    status = db.Column(db.Enum(EnumSshKeyStatus), default=EnumSshKeyStatus.active, nullable=False)
    uuid = db.Column(db.String(), primary_key=False, nullable=False)
    """
    try:
        response = SshkeyPairResults()
        if str(body.store_pubkey).casefold() == 'false':
            sshkey = FABRICSSHKey.generate('ephemeral_' + fab_person.bastion_login, os.getenv('SSH_KEY_ALGORITHM'))
            store_key = False
            consoleLogger.info("Generating key of type 'unsaved' for '{0}' with comment '{1}'".format(
                fab_person.display_name, body.comment))
        else:
            sshkey = FABRICSSHKey.generate(body.comment, os.getenv('SSH_KEY_ALGORITHM'))
            store_key = True
            consoleLogger.info("Generating key of type '{0}' for '{1}' with comment '{2}'".format(
                body.keytype, fab_person.display_name, body.comment))
        if sshkey:
            if store_key:
                now = datetime.now(timezone.utc)
                fab_sshkey = FabricSshKeys()
                fab_sshkey.comment = sshkey.comment
                fab_sshkey.created = now
                fab_sshkey.description = body.description
                if body.keytype == EnumSshKeyTypes.sliver.name:
                    fab_sshkey.expires_on = datetime.now(timezone.utc) + \
                                            timedelta(days=float(os.getenv('SSH_SLIVER_KEY_VALIDITY_DAYS')))
                    fab_sshkey.fabric_key_type = EnumSshKeyTypes.sliver
                else:
                    fab_sshkey.expires_on = datetime.now(timezone.utc) + \
                                            timedelta(days=float(os.getenv('SSH_BASTION_KEY_VALIDITY_DAYS')))
                    fab_sshkey.fabric_key_type = EnumSshKeyTypes.bastion
                fab_sshkey.fingerprint = sshkey.get_fingerprint()
                fab_sshkey.modified = now
                fab_sshkey.people_id = fab_person.id
                fab_sshkey.public_key = sshkey.public_key
                fab_sshkey.ssh_key_type = sshkey.name
                fab_sshkey.status = EnumSshKeyStatus.active
                fab_sshkey.uuid = uuid4()
                db.session.add(fab_sshkey)
                db.session.commit()
                # add sshkey to Fabric Person
                fab_person.sshkeys.append(fab_sshkey)
                db.session.commit()
                # metrics log - User SSH Key created:
                # 2022-09-06 19:45:56,022 User event usr:0000-0000-0000-0001 create sshkey KEYTYPE key:feed-beef-feed-beef
                log_msg = 'User event usr:{0} create sshkey \'{1}\' key:{2}'.format(
                    str(fab_person.uuid),
                    fab_sshkey.fabric_key_type.name,
                    str(fab_sshkey.uuid))
            else:
                # metrics log - User SSH Key created:
                # 2022-09-06 19:45:56,022 User event usr:0000-0000-0000-0001 create sshkey KEYTYPE key:feed-beef-feed-beef
                log_msg = 'User event usr:{0} create sshkey \'unsaved\' key:not-stored-by-core-api'.format(
                    str(fab_person.uuid))
            response.private_openssh = sshkey.as_keypair()[0]
            response.public_openssh = sshkey.as_keypair()[1]
            metricsLogger.info(log_msg)
        return response
    except Exception as exc:
        details = 'Oops! something went wrong with create_sshkey(): {0}'.format(exc)
        consoleLogger.error(details)
        return cors_500(details=details)


def put_sshkey(body: SshkeysPut, fab_person: FabricPeople) -> FabricSshKeys:
    # keytype: str, public_openssh: str, description: str
    consoleLogger.info("PUT key of type '{0}'".format(body.keytype))
    try:
        fssh = parse_uploaded_public_key(body.public_openssh)
        # create new fabric key object
        fab_sshkey = FabricSshKeys()
        fab_sshkey.comment = fssh.comment
        fab_sshkey.created = datetime.now(timezone.utc)
        fab_sshkey.description = body.description
        if body.keytype == EnumSshKeyTypes.sliver.name:
            fab_sshkey.expires_on = datetime.now(timezone.utc) + \
                                    timedelta(days=float(os.getenv('SSH_SLIVER_KEY_VALIDITY_DAYS')))
            fab_sshkey.fabric_key_type = EnumSshKeyTypes.sliver
        else:
            fab_sshkey.expires_on = datetime.now(timezone.utc) + \
                                    timedelta(days=float(os.getenv('SSH_BASTION_KEY_VALIDITY_DAYS')))
        fab_sshkey.fabric_key_type = body.keytype
        fab_sshkey.fingerprint = fssh.get_fingerprint()
        fab_sshkey.people_id = fab_person.id
        fab_sshkey.public_key = fssh.public_key
        fab_sshkey.ssh_key_type = fssh.name
        fab_sshkey.uuid = uuid4()
        db.session.add(fab_sshkey)
        db.session.commit()
        return fab_sshkey
    except IntegrityError:
        db.session.rollback()
        raise
    except Exception as exc:
        details = 'Oops! something went wrong with put_sshkey(): {0}'.format(exc)
        consoleLogger.error(details)
        return cors_500(details=details)


def delete_sshkey(fab_person: FabricPeople, fab_sshkey: FabricSshKeys):
    """
    comment = db.Column(db.String())
    deactivated_on = db.Column(db.DateTime(timezone=True), nullable=True)
    deactivated_reason = db.Column(db.String())
    description = db.Column(db.String())
    expires_on = db.Column(db.DateTime(timezone=True), nullable=False)
    fabric_key_type = db.Column(db.Enum(EnumSshKeyTypes), default=EnumSshKeyTypes.sliver, nullable=False)
    fingerprint = db.Column(db.String())
    people_id = db.Column(db.Integer, db.ForeignKey('people.id'), nullable=False)
    public_key = db.Column(db.String())
    ssk_key_type = db.Column(db.Enum(EnumSshKeyTypes), default=EnumSshKeyTypes.sliver, nullable=False)
    status = db.Column(db.Enum(EnumSshKeyStatus), default=EnumSshKeyStatus.active, nullable=False)
    uuid = db.Column(db.String(), primary_key=False, nullable=False)
    """
    consoleLogger.info("Delete key '{0}'".format(fab_sshkey.uuid))
    try:
        now = datetime.now(timezone.utc)
        # deactivate key
        fab_sshkey.deactivated_on = now
        fab_sshkey.deactivated_reason = 'User deactivated on {0}'.format(now)
        fab_sshkey.active = False
        fab_sshkey.status = EnumSshKeyStatus.deactivated
        # save db
        db.session.commit()
        # metrics log - User SSH Key deactivated:
        # 2022-09-06 19:45:56,022 User event usr:0000-0000-0000-0001 deactivate sshkey KEYTYPE key:feed-beef-feed-beef
        log_msg = 'User event usr:{0} deactivate sshkey \'{1}\' key:{2}'.format(
            str(fab_person.uuid),
            fab_sshkey.fabric_key_type.name,
            str(fab_sshkey.uuid))
        metricsLogger.info(log_msg)
    except Exception as exc:
        details = 'Oops! something went wrong with delete_sshkey(): {0}'.format(exc)
        consoleLogger.error(details)
        return cors_500(details=details)


def sshkey_from_fab_sshkey(fab_sshkey: FabricSshKeys) -> SshkeysOne:
    sshkey = SshkeysOne()
    sshkey.comment = fab_sshkey.comment
    sshkey.created_on = str(fab_sshkey.created)
    sshkey.deactivated_on = str(fab_sshkey.deactivated_on) if fab_sshkey.deactivated_on else None
    sshkey.deactivated_reason = fab_sshkey.deactivated_reason
    sshkey.description = fab_sshkey.description
    sshkey.expires_on = str(fab_sshkey.expires_on)
    sshkey.fabric_key_type = fab_sshkey.fabric_key_type.name
    sshkey.fingerprint = fab_sshkey.fingerprint
    sshkey.public_key = fab_sshkey.public_key
    sshkey.ssh_key_type = fab_sshkey.ssh_key_type
    sshkey.uuid = str(fab_sshkey.uuid)
    return sshkey


def sshkeys_from_fab_person(fab_person: FabricPeople, is_self: bool = False) -> [SshkeysOne]:
    """
    Return
    - sliver:active to authenticated users
    - sliver:active/deactivated/expired to owner
    - bastion:active/deactivated/expired to owner
    """
    sshkeys = []
    fab_key_types = [EnumSshKeyTypes.sliver]
    fab_key_status = [EnumSshKeyStatus.active]
    if is_self:
        fab_key_types.append(EnumSshKeyTypes.bastion)
        # fab_key_status.append(EnumSshKeyStatus.deactivated)
        # fab_key_status.append(EnumSshKeyStatus.expired)
    for k in fab_person.sshkeys:
        if k.fabric_key_type in fab_key_types and k.status in fab_key_status:
            sshkey = SshkeysOne()
            sshkey.comment = k.comment
            sshkey.created_on = str(k.created)
            sshkey.deactivated_on = str(k.deactivated_on) if k.deactivated_on else None
            sshkey.deactivated_reason = k.deactivated_reason
            sshkey.description = k.description
            sshkey.expires_on = str(k.expires_on)
            sshkey.fabric_key_type = k.fabric_key_type.name
            sshkey.fingerprint = k.fingerprint
            sshkey.public_key = k.public_key
            sshkey.ssh_key_type = k.ssh_key_type
            sshkey.uuid = str(k.uuid)
            sshkeys.append(sshkey)
    return sshkeys


def sskeys_count_by_fabric_key_type(fab_person: FabricPeople, keytype: EnumSshKeyTypes) -> int:
    key_count = FabricSshKeys.query.filter(
        FabricSshKeys.fabric_key_type == keytype,
        FabricSshKeys.status == EnumSshKeyStatus.active,
        FabricSshKeys.people_id == fab_person.id
    ).count()
    return key_count


def bastionkeys_by_since_date(since_date: datetime = None) -> [BastionkeysOne]:
    bastionkeys = []
    results = FabricSshKeys.query.filter(
        FabricSshKeys.fabric_key_type == EnumSshKeyTypes.bastion,
        ((FabricSshKeys.created >= since_date) | (FabricSshKeys.deactivated_on >= since_date))
    ).order_by('created').all()
    for r in results:
        try:
            fab_person = FabricPeople.query.filter_by(id=r.people_id).one_or_none()
            if fab_person:
                bkey = BastionkeysOne()
                bkey.status = r.status.name
                bkey.login = fab_person.bastion_login
                bkey.gecos = fab_person.gecos
                ts = r.expires_on.strftime("_(%Y-%m-%d_%H:%M:%S%z)_")
                bastion_comment = r.comment.strip()[0:COMMENT_LENGTH - len(ts)] + ts
                bkey.public_openssh = " ".join([r.ssh_key_type, r.public_key, bastion_comment])
                bastionkeys.append(bkey)
        except Exception as exc:
            consoleLogger.error('sshkeys_utils.bastionkeys_by_since_date: {0}'.format(exc))
    consoleLogger.info('sshkeys_utils.bastionkeys_by_since_date: {0} keys returned'.format(len(bastionkeys)))
    return bastionkeys


def deactivate_expired_keys():
    """
    Scan the keys and deactivate those that are expired.
    """
    now = datetime.now(timezone.utc)
    expired_keys = FabricSshKeys.query.filter(
        FabricSshKeys.expires_on < now,
        FabricSshKeys.active.__eq__(True)
    ).order_by('created').all()
    for k in expired_keys:
        try:
            fab_person = FabricPeople.query.filter(FabricPeople.id == k.people_id).one_or_none()
            k.deactivated_on = now
            k.deactivated_reason = 'Key automatically expired on {0}'.format(now)
            k.active = False
            k.status = EnumSshKeyStatus.expired
            # save db
            db.session.commit()
            consoleLogger.info('deactivate sshkey:{0} from usr:{1}'.format(str(k.uuid), str(fab_person.uuid)))
            # metrics log - User SSH Key deactivated:
            # 2022-09-06 19:45:56,022 User event usr:0000-0000-0000-0001 deactivate sshkey KEYTYPE key:feed-beef-feed-beef
            log_msg = 'User event usr:{0} deactivate sshkey \'{1}\' key:{2}'.format(
                str(fab_person.uuid),
                k.fabric_key_type.name,
                str(k.uuid))
            metricsLogger.info(log_msg)
        except Exception as exc:
            consoleLogger.error('sshkeys_utils.deactivate_expired_keys: {0}'.format(exc))


def garbage_collect_expired_keys():
    """
    Delete deactivated keys older than specified period
    """
    now = datetime.now(timezone.utc)
    gc_delta = timedelta(days=float(os.getenv('SSH_GARBAGE_COLLECT_AFTER_DAYS')))
    check_instant = now - gc_delta
    garbage_keys = FabricSshKeys.query.filter(
        FabricSshKeys.deactivated_on < check_instant,
        FabricSshKeys.active.__eq__(False)
    ).order_by('created').all()
    for k in garbage_keys:
        try:
            fab_person = FabricPeople.query.filter(FabricPeople.id == k.people_id).one_or_none()
            # remove key from person
            fab_person.sshkeys.remove(k)
            consoleLogger.info('garbage collect sshkey:{0} from usr:{1}'.format(str(k.uuid), str(fab_person.uuid)))
            # metrics log - User SSH Key deleted:
            # 2022-09-06 19:45:56,022 User event usr:0000-0000-0000-0001 delete sshkey KEYTYPE key:feed-beef-feed-beef
            log_msg = 'User event usr:{0} delete sshkey \'{1}\' key:{2}'.format(
                str(fab_person.uuid),
                k.fabric_key_type.name,
                str(k.uuid))
            metricsLogger.info(log_msg)
            # delete key
            db.session.delete(k)
            # save db
            db.session.commit()
        except Exception as exc:
            consoleLogger.error('sshkeys_utils.garbage_collect_expired_keys: {0}'.format(exc))


def ssh_key_expiry_check():
    """
    Emit dedupe-keyed expiry-warning domain events (step 10b) - IDEMPOTENT.

    Replaced the direct send_fabric_email calls (one SMTP send per key per
    fire, no dedup - the reason SKE needed anchored, never-at-boot scheduling
    since step 7). Each key in a warning window now emits ONE domain event
    whose idempotency key is (event_type, key uuid, expires_on), inserted
    ON CONFLICT DO NOTHING, so re-fires and restarts are no-ops and the email
    outbox renders/sends exactly once per warning window. Context strings
    mirror the legacy send_fabric_email lookups so the rendered mail is
    byte-identical. Expiry warnings are operational (promotional=False):
    they always send regardless of receive_promotional_email.

    The TaskTimeoutTracker SKE row is no longer read or written here - it is
    vestigial (kept seeded for rollback), like the CAM row since step 9a.
    """
    now = datetime.now(timezone.utc)
    actor_uuid = os.getenv('SERVICE_ACCOUNT_UUID')
    people_info = 'FABRIC Service Account (' + str(actor_uuid) + ')'
    emitted = 0
    for days, event_type in [(30, 'people_sshkey_expiry_30_day'),
                             (7, 'people_sshkey_expiry_7_day'),
                             (1, 'people_sshkey_expiry_1_day')]:
        consoleLogger.info('ssh_key_expiry_check: {0}'.format(event_type))
        ssh_keys = FabricSshKeys.query.filter(
            FabricSshKeys.expires_on > now + timedelta(days=days),
            FabricSshKeys.expires_on < now + timedelta(days=days + 1),
        ).order_by('uuid').all()
        for k in ssh_keys:
            p = FabricPeople.query.filter(FabricPeople.id == k.people_id).one_or_none()
            if not p:
                continue
            sshkey_info = str(k.fabric_key_type.name) + ' key - ' + str(k.comment) + ' ({})'.format(str(k.uuid))
            dedupe_key = '{0}:{1}:{2}'.format(event_type, str(k.uuid), k.expires_on.isoformat())
            if emit_domain_event_idempotent(
                    event_type=event_type,
                    subject_type='sshkeys',
                    subject_uuid=str(k.uuid),
                    actor_uuid=actor_uuid,
                    payload={'email': {
                        'template_key': event_type,
                        'recipients': [{'email': p.preferred_email, 'people_uuid': str(p.uuid)}],
                        'context': {'people_info': people_info, 'sshkey_info': sshkey_info},
                        'promotional': False,
                        'dedupe_key': dedupe_key,
                    }},
                    idempotency_key=dedupe_key):
                emitted += 1
    db.session.commit()
    if emitted:
        consoleLogger.info('ssh_key_expiry_check: emitted {0} expiry event(s)'.format(emitted))
