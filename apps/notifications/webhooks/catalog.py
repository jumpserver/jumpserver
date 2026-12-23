"""The events that webhooks can subscribe to.

Only events that happen at a human pace are listed: each one is a fact an
administrator may want to act on. Streams such as every command or every login
belong in syslog or log storage, not here.
"""
from django.utils.translation import gettext_lazy as _

from .events import WebhookEventType, register_event_type

USER = 'user', _('User')
SESSION = 'session', _('Session')
COMMAND = 'command', _('Command')
FILE = 'file', _('File transfer')
TICKET = 'ticket', _('Ticket')
PERMISSION = 'permission', _('Asset permission')
ACCOUNT = 'account', _('Account')
JOB = 'job', _('Job')
SYSTEM = 'system', _('System')


def _event(code, label, category, *, detail_fields=(), summary_fields=(), sample_data=None):
    return register_event_type(WebhookEventType(
        code=code, label=label, category=category[0], category_label=category[1],
        detail_fields=tuple(detail_fields), summary_fields=tuple(summary_fields),
        sample_data=sample_data or {},
    ))


IP = ('ip', _('IP'))
CITY = ('city', _('City'))
ASSET = ('asset', _('Asset'))
ACCOUNT_NAME = ('account', _('Account'))
REASON = ('reason', _('Reason'))

# Users
USER_LOGIN_BLOCKED = _event(
    'user.login.blocked', _('User login blocked'), USER,
    summary_fields=(IP, ('username', _('Username'))),
    sample_data={'username': 'alice', 'ip': '203.0.113.10'},
)
USER_LOGIN_DIFFERENT_CITY = _event(
    'user.login.different_city', _('Login from a different city'), USER,
    summary_fields=(IP, CITY, ('last_city', _('Previous city'))),
    sample_data={'ip': '203.0.113.10', 'city': 'Shanghai', 'last_city': 'Beijing'},
)
USER_LOGIN_ACL_REJECTED = _event(
    'user.login.acl_rejected', _('Login rejected by ACL'), USER,
    summary_fields=(IP, CITY, ('acl', _('Rule'))),
    sample_data={'ip': '203.0.113.10', 'city': 'Shanghai', 'acl': 'Office network only'},
)
USER_PASSWORD_CHANGED = _event(
    'user.password.changed', _('User password changed'), USER,
    summary_fields=(IP,),
    sample_data={'ip': '203.0.113.10'},
)
USER_MFA_RESET = _event(
    'user.mfa.reset', _('User MFA reset'), USER,
    summary_fields=(('reset_by', _('Reset by')),),
    sample_data={'reset_by': 'admin'},
)
USER_PASSWORD_EXPIRING = _event(
    'user.password.expiring', _('User password expiring'), USER,
    summary_fields=(('days_left', _('Days left')), ('date_expired', _('Expiration date'))),
    sample_data={'days_left': 3, 'date_expired': '2026-01-04T00:00:00+00:00'},
)

# Sessions
_SESSION_FIELDS = (ASSET, ACCOUNT_NAME, ('protocol', _('Protocol')), ('remote_addr', _('Remote address')))
_SESSION_SAMPLE = {
    'asset': 'web-01', 'account': 'root', 'protocol': 'ssh',
    'login_from': 'WT', 'remote_addr': '203.0.113.10',
}
SESSION_STARTED = _event(
    'session.started', _('Session started'), SESSION,
    summary_fields=_SESSION_FIELDS, sample_data=_SESSION_SAMPLE,
)
SESSION_FINISHED = _event(
    'session.finished', _('Session finished'), SESSION,
    summary_fields=_SESSION_FIELDS + (('duration', _('Duration (s)')),),
    sample_data={**_SESSION_SAMPLE, 'duration': 600},
)
SESSION_TERMINATED = _event(
    'session.terminated', _('Session terminated'), SESSION,
    summary_fields=_SESSION_FIELDS + (('terminated_by', _('Terminated by')),),
    sample_data={**_SESSION_SAMPLE, 'terminated_by': 'admin'},
)

# Commands. The command text is a detail: bots leave it out by default.
_COMMAND_FIELDS = (ASSET, ACCOUNT_NAME, ('command', _('Command')), ('rule', _('Rule')))
_COMMAND_SAMPLE = {
    'asset': 'web-01', 'account': 'root', 'command': 'rm -rf /data',
    'rule': 'Block deletions', 'session_id': '9b2f1c7e-0000-0000-0000-000000000000',
}
COMMAND_REJECTED = _event(
    'command.rejected', _('Command rejected'), COMMAND,
    detail_fields=('command',), summary_fields=_COMMAND_FIELDS, sample_data=_COMMAND_SAMPLE,
)
COMMAND_REVIEW_REJECTED = _event(
    'command.review_rejected', _('Command review rejected'), COMMAND,
    detail_fields=('command',), summary_fields=_COMMAND_FIELDS, sample_data=_COMMAND_SAMPLE,
)
COMMAND_WARNING = _event(
    'command.warning', _('Command warning'), COMMAND,
    detail_fields=('command',), summary_fields=_COMMAND_FIELDS, sample_data=_COMMAND_SAMPLE,
)

# File transfers
# Components record a failed transfer without its cause, so this covers both
# denied and failed operations.
FILE_TRANSFER_FAILED = _event(
    'file.transfer.failed', _('File transfer failed'), FILE,
    detail_fields=('filename',),
    summary_fields=(ASSET, ACCOUNT_NAME, ('operate', _('Operation')), ('filename', _('File name'))),
    sample_data={'asset': 'web-01', 'account': 'root', 'operate': 'download', 'filename': '/etc/passwd'},
)

# Tickets
_TICKET_FIELDS = (('ticket_type', _('Type')), ('applicant', _('Applicant')), ('title', _('Title')))
_TICKET_SAMPLE = {
    'title': 'Access web-01', 'ticket_type': 'Asset permission', 'serial_num': '202601010001',
    'applicant': 'alice', 'state': 'pending',
}
TICKET_CREATED = _event(
    'ticket.created', _('Ticket created'), TICKET,
    summary_fields=_TICKET_FIELDS, sample_data=_TICKET_SAMPLE,
)
TICKET_APPROVED = _event(
    'ticket.approved', _('Ticket approved'), TICKET,
    summary_fields=_TICKET_FIELDS, sample_data={**_TICKET_SAMPLE, 'state': 'approved'},
)
TICKET_REJECTED = _event(
    'ticket.rejected', _('Ticket rejected'), TICKET,
    summary_fields=_TICKET_FIELDS, sample_data={**_TICKET_SAMPLE, 'state': 'rejected'},
)
TICKET_CLOSED = _event(
    'ticket.closed', _('Ticket closed'), TICKET,
    summary_fields=_TICKET_FIELDS, sample_data={**_TICKET_SAMPLE, 'state': 'closed'},
)

# Asset permissions
PERMISSION_CREATED = _event(
    'permission.created', _('Asset permission created'), PERMISSION,
    sample_data={'date_start': '2026-01-01T00:00:00+00:00', 'date_expired': '2027-01-01T00:00:00+00:00'},
)
PERMISSION_DELETED = _event(
    'permission.deleted', _('Asset permission deleted'), PERMISSION,
)
PERMISSION_EXPIRING = _event(
    'permission.expiring', _('Asset permission expiring'), PERMISSION,
    summary_fields=(('days_left', _('Days left')), ('date_expired', _('Expiration date'))),
    sample_data={'days_left': 3, 'date_expired': '2026-01-04T00:00:00+00:00'},
)

# Accounts
ACCOUNT_SECRET_CHANGE_FAILED = _event(
    'account.secret_change.failed', _('Account secret change failed'), ACCOUNT,
    summary_fields=(ASSET, ACCOUNT_NAME, ('error', _('Error'))),
    sample_data={'asset': 'web-01', 'account': 'root', 'error': 'Authentication failed'},
)
ACCOUNT_RISK_DETECTED = _event(
    'account.risk.detected', _('Account risk detected'), ACCOUNT,
    summary_fields=(('count', _('Risks found')), ASSET, ACCOUNT_NAME, ('risk', _('Risk'))),
    sample_data={
        'count': 1, 'asset': 'web-01', 'account': 'backup', 'risk': 'New account found',
        'risks': [{'asset': 'web-01', 'account': 'backup', 'risk': 'New account found'}],
    },
)

# Jobs
JOB_EXECUTION_FAILED = _event(
    'job.execution.failed', _('Job execution failed'), JOB,
    summary_fields=(('job', _('Job')), ('job_type', _('Type'))),
    sample_data={'job': 'Rotate logs', 'job_type': 'playbook', 'status': 'failed', 'revision': 3, 'draft_run': False},
)

# System
COMPONENT_PERFORMANCE_ALERT = _event(
    'system.component.performance_alert', _('Component performance alert'), SYSTEM,
    summary_fields=(('component', _('Component')), ('alert', _('Alert'))),
    sample_data={'component': 'koko-01', 'alert': 'Memory used 92%'},
)
STORAGE_CONNECTIVITY_FAILED = _event(
    'system.storage.connectivity_failed', _('Storage connectivity failed'), SYSTEM,
    summary_fields=(('storage', _('Storage')), ('storage_type', _('Type'))),
    sample_data={'storage': 'es-commands', 'storage_type': 'es'},
)
