"""Legacy email template catalog (seed source only since step 10c).

Nothing sends mail from here any more: request-path producers stage domain
events (events_utils.emit_project_email_event) and the worker's email_outbox
task renders and delivers them (email_outbox_utils.send_rendered_email).
EMAIL_TEMPLATES remains as the INSERT-if-missing seed source for the
email_templates table (database/utils/init_email_templates.py) and as the
byte-parity reference pinned by tests -- operators edit live template text
via the email_templates table, not here.
"""

"""
Email Template
- {0} = project_info: project_name (project_uuid)
- {1} = people_info: people_name (people_uuid)
- {2} = sshkey_info: sshkey_name (sshkey_uuid)
"""
EMAIL_TEMPLATES = {
    'project_create': {
        'subject': '[FABRIC] Project Created - {0}',
        'body': '{1} has created project: {0}',
    },
    'project_retire': {
        'subject': '[FABRIC] Project Retired - {0}',
        'body': '{1} has retired project: {0}',
    },
    'project_add_lead': {
        'subject': '[FABRIC] Project Add Lead - {0}',
        'body': '{1} has added you as the project lead for project: {0}',
    },
    'project_remove_lead': {
        'subject': '[FABRIC] Project Remove Lead - {0}',
        'body': '{1} has removed you as the project lead for project: {0}',
    },
    'project_add_member': {
        'subject': '[FABRIC] Project Add Member - {0}',
        'body': '{1} has added you as a member of project: {0}',
    },
    'project_remove_member': {
        'subject': '[FABRIC] Project Remove Member - {0}',
        'body': '{1} has removed you as a member of project: {0}',
    },
    'project_add_owner': {
        'subject': '[FABRIC] Project Add Owner - {0}',
        'body': '{1} has added you as a owner of project: {0}',
    },
    'project_remove_owner': {
        'subject': '[FABRIC] Project Remove Owner - {0}',
        'body': '{1} has removed you as a owner of project: {0}',
    },
    'project_add_tokenholder': {
        'subject': '[FABRIC] Project Add Token Holder - {0}',
        'body': '{1} has added you as a token holder of project: {0}',
    },
    'project_remove_tokenholder': {
        'subject': '[FABRIC] Project Remove Token Holder - {0}',
        'body': '{1} has removed you as a token holder of project: {0}',
    },
    'people_sshkey_expiry_30_day': {
        'subject': '[FABRIC] SSH Key Expiry 30 days notice - {2}',
        'body': '{1} has alerted you to SSH key expiry in 30 days: {2}\r\n\r\nLog into portal to manage your SSH keys',
    },
    'people_sshkey_expiry_7_day': {
        'subject': '[FABRIC] SSH Key Expiry 7 days notice - {2}',
        'body': '{1} has alerted you to SSH key expiry in 7 days: {2}\r\n\r\nLog into portal to manage your SSH keys',
    },
    'people_sshkey_expiry_1_day': {
        'subject': '[FABRIC] SSH Key Expiry 1 day notice - {2}',
        'body': '{1} has alerted you to SSH key expiry in 1 day: {2}\r\n\r\nLog into portal to manage your SSH keys',
    },
}
