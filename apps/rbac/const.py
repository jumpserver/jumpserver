from django.db import models
from django.utils.translation import gettext_lazy as _


class Scope(models.TextChoices):
    system = 'system', _('System')
    org = 'org', _('Organization')


# Shared by built-in components. Only exact app_label.codename pairs are
# accepted. Endpoints using IsServiceAccount still check their own constraints.
# TODO: Narrow Kael and Tinker permissions by component type. Both temporarily
# inherit user lookup and super connection token creation and renewal here.
# Keep Tinker's RDP ticket requirement for credential retrieval in place.
COMPONENT_PERMISSIONS = frozenset({
    # Registration follow-up, heartbeat and task acknowledgements.
    'terminal.view_terminalconfig',
    'terminal.add_status',
    'terminal.change_task',
    # SSH, database and desktop connections, including token checks and renewal.
    'users.view_user',
    'users.match_user',
    'perms.view_userassets',
    'authentication.add_superconnectiontoken',
    'authentication.view_superconnectiontoken',
    'authentication.view_superconnectiontokensecret',
    # Sessions, file transfers, command audit and replay uploads.
    'terminal.add_session',
    'terminal.view_session',
    'terminal.change_session',
    'terminal.upload_sessionreplay',
    'terminal.add_command',
    'audits.add_ftplog',
    'audits.change_ftplog',
    # Session sharing and monitoring authorization.
    'terminal.validate_sessionactionperm',
    'terminal.add_supersessionsharing',
    'terminal.add_sessionjoinrecord',
    'terminal.change_sessionjoinrecord',
    # Login and command approvals, including polling and cancellation.
    'tickets.add_superticket',
    'tickets.view_superticket',
    'tickets.change_superticket',
    'tickets.add_ticketsession',
    # Tinker applet downloads and Panda provider discovery/status.
    'terminal.view_applet',
    'terminal.view_appprovider',
})


LEGACY_REPORT_PERMISSION_CODENAMES = tuple(
    f'{action}_{resource}'
    for resource in (
        'userloginreport', 'userchangepasswordreport',
        'assetstatisticsreport', 'assetactivityreport',
        'accountstatisticsreport', 'accountautomationreport',
    )
    for action in ('view', 'add', 'delete')
)


exclude_permissions = (
    # ('App', 'Model', 'Action', 'Resource') Model 和 Resource 可能不同
    # users.add_user
    ('auth', '*', '*', '*'),
    ('captcha', '*', '*', '*'),
    ('contenttypes', '*', '*', '*'),
    ('django_cas_ng', '*', '*', '*'),
    ('django_celery_beat', '*', '*', '*'),
    ('jms_oidc_rp', '*', '*', '*'),
    ('admin', '*', '*', '*'),
    ('sessions', '*', '*', '*'),
    ('notifications', 'systemmsgsubscription', '*', '*'),
    ('notifications', 'usermsgsubscription', '*', '*'),
    ('notifications', 'sitemessage', '*', '*'),
    ('notifications', 'messagecontent', '*', '*'),
    ('notifications', 'webhookattempt', '*', '*'),
    ('notifications', 'webhookdelivery', 'add,delete', 'webhookdelivery'),
    ('common', 'setting', '*', '*'),
    ('reports', 'report', '*', '*'),
    ('reports', 'reportexecution', '*', '*'),

    ('authentication', 'privatetoken', '*', '*'),
    ('authentication', 'connectiontoken', 'delete,change', 'connectiontoken'),
    ('authentication', 'connectiontoken', 'view', 'connectiontokensecret'),
    ('authentication', 'ssotoken', 'change,delete', 'ssotoken'),
    ('authentication', 'superconnectiontoken', 'change,delete', 'superconnectiontoken'),
    ('authentication', 'temptoken', 'delete', 'temptoken'),
    ('users', 'userpasswordhistory', '*', '*'),
    ('users', 'usersession', '*', '*'),
    ('assets', 'adminuser', '*', '*'),
    ('assets', 'label', '*', '*'),
    ('assets', 'assetgroup', '*', '*'),
    ('assets', 'cluster', '*', '*'),
    ('assets', 'systemuser', '*', '*'),
    ('assets', 'favoriteasset', '*', '*'),
    ('assets', 'favoritefolder', '*', '*'),
    ('assets', 'assetuser', '*', '*'),
    ('assets', 'web', '*', '*'),
    ('assets', 'host', '*', '*'),
    ('assets', 'cloud', '*', '*'),
    ('assets', 'device', '*', '*'),
    ('assets', 'database', '*', '*'),
    ('assets', 'gpt', '*', '*'),
    ('assets', 'custom', '*', '*'),
    ('assets', 'protocol', '*', '*'),
    ('assets', 'baseautomation', '*', '*'),
    ('assets', 'assetbaseautomation', '*', '*'),
    ('assets', 'automationexecution', '*', '*'),
    ('assets', 'platformprotocol', '*', '*'),
    ('assets', 'platformautomation', '*', '*'),
    ('assets', 'verifyaccountautomation', '*', '*'),
    ('assets', 'gatherfactsautomation', '*', '*'),
    ('assets', 'commandfilter', '*', '*'),
    ('assets', 'commandfilterrule', '*', '*'),
    ('assets', 'asset', 'add,move', 'assettonode'),
    ('assets', 'asset', 'remove', 'assetfromnode'),
    ('assets', 'asset', 'test', 'account'),
    ('assets', 'asset', 'push', 'assetaccount'),

    ('accounts', 'historicalaccount', '*', '*'),
    ('accounts', 'serviceintegration', '*', '*'),
    ('accounts', 'accountbaseautomation', '*', '*'),
    ('accounts', 'accountbackupautomation', '*', '*'),
    ('accounts', 'pushsecretrecord', 'add,change,delete', '*'),
    ('accounts', 'gatheredaccount', 'add,change', '*'),
    ('accounts', 'automationexecution', '*', 'automationexecution'),
    ('accounts', 'accountbackupexecution', 'delete,change', 'accountbackupexecution'),
    ('accounts', 'changesecretrecord', 'add,delete,change', 'changesecretrecord'),
    ('accounts', 'account', 'change', 'accountsecret'),
    ('accounts', 'account', 'view', 'historyaccount'),
    ('accounts', 'account', 'view', 'historyaccountsecret'),
    ('accounts', 'accounttemplate', 'change_accounttemplatesecret', 'accounttemplate'),
    ('accounts', 'accountrisk', 'add', 'accountrisk'),
    ('accounts', 'virtualaccount', 'add,delete', 'virtualaccount'),
    ('accounts', 'checkaccountengine', 'add,change,delete', 'checkaccountengine'),

    ('perms', 'userassetgrantedtreenoderelation', '*', '*'),
    ('perms', 'permedaccount', '*', '*'),
    ('perms', 'permedasset', 'view', 'usergroupassets'),
    ('perms', 'usergrantedmappingnode', '*', '*'),
    ('perms', 'permnode', '*', '*'),
    ('perms', 'rebuildusertreetask', '*', '*'),
    ('perms', 'permedasset', '*', 'permedasset'),
    ('perms', 'permedapplication', 'add,change,delete', 'permedapplication'),
    ('rbac', 'contenttype', 'add,change,delete', '*'),
    ('rbac', 'permission', 'add,delete,change', 'permission'),
    ('rbac', 'rolebinding', '*', '*'),
    ('rbac', 'systemrolebinding', 'change', 'systemrolebinding'),
    ('rbac', 'orgrolebinding', 'change', 'orgrolebinding'),
    ('rbac', 'menupermission', '*', 'menupermission'),
    ('ops', 'adhocexecution', 'view,add,delete,change', '*'),
    ('ops', 'jobexecution', 'change,delete', 'jobexecution'),
    ('ops', 'historicaljobtemplate', '*', '*'),
    # Bindings are managed through job templates and inventories.
    ('ops', 'inventoryvariableset', '*', '*'),
    ('ops', 'inventorycredential', '*', '*'),
    ('ops', 'jobtemplatevariableset', '*', '*'),
    ('ops', 'jobtemplatecredential', '*', '*'),
    ('workspaces', 'workspacemember', '*', '*'),
    ('workspaces', 'workspaceassetrequest', 'add,change,delete', 'workspaceassetrequest'),
    ('ops', 'celerytask', 'add,change,delete', 'celerytask'),
    ('ops', 'celerytaskexecution', 'add,change,delete', 'celerytaskexecution'),
    ('orgs', 'organizationmember', '*', '*'),
    ('settings', 'setting', 'add,change,delete', 'setting'),
    ('audits', 'joblog', 'add,delete,change', '*'),
    ('audits', 'operatelog', 'add,delete,change', 'operatelog'),
    ('audits', 'activitylog', 'add,delete,change', 'activitylog'),
    ('audits', 'passwordchangelog', 'add,change,delete', 'passwordchangelog'),
    ('audits', 'userloginlog', 'add,change,delete,change', 'userloginlog'),
    ('audits', 'usersession', 'add,delete,change', 'usersession'),
    ('audits', 'ftplog', 'delete', 'ftplog'),
    ('tickets', 'ticketassignee', '*', 'ticketassignee'),
    ('tickets', 'comment', '*', '*'),
    ('tickets', 'ticket', 'add,delete,change', 'ticket'),
    ('tickets', 'ticketstep', '*', '*'),
    ('tickets', 'approvalrule', '*', '*'),
    ('tickets', 'superticket', 'delete', 'superticket'),
    ('tickets', 'ticketsession', 'view,delete', 'ticketsession'),
    ('xpack', 'interface', '*', '*'),
    ('xpack', 'license', '*', '*'),
    ('xpack', 'cloudassetbinding', '*', '*'),
    ('xpack', 'cloudsyncexecutionitem', '*', '*'),
    ('xpack', 'syncinstancedetail', 'add,delete,change', 'syncinstancedetail'),
    ('xpack', 'syncinstancetaskexecution', 'delete,change', 'syncinstancetaskexecution'),
    ('common', 'permission', 'add,delete,view,change', 'permission'),
    ('terminal', 'command', 'delete,change', 'command'),
    ('terminal', 'status', 'delete,change', 'status'),
    ('terminal', 'task', 'add,delete', 'task'),
    ('terminal', 'sessionjoinrecord', 'delete', 'sessionjoinrecord'),
    ('terminal', 'sessionreplay', 'add,change,delete', 'sessionreplay'),
    ('terminal', 'sessionsharing', 'view,add,change,delete', 'sessionsharing'),
    ('terminal', 'session', 'delete,share', 'session'),
    ('terminal', 'session', 'delete,change', 'command'),
    ('applications', '*', '*', '*'),
    ('oauth2_provider', 'grant', '*', '*'),
    ('oauth2_provider', 'devicegrant', '*', '*'),
    ('oauth2_provider', 'refreshtoken', '*', '*'),
    ('oauth2_provider', 'idtoken', '*', '*'),
    ('oauth2_provider', 'application', '*', '*'),
    ('oauth2_provider', 'accesstoken', 'add,change', 'accesstoken')
)

only_system_permissions = (
    ('assets', 'platform', 'add,change,delete', 'platform'),
    ('users', 'user', 'delete', 'user'),
    ('rbac', 'role', 'delete,add,change', 'role'),
    ('rbac', 'menupermission', 'view', 'jdmc'),
    ('rbac', 'systemrole', '*', '*'),
    ('rbac', 'rolebinding', '*', '*'),
    ('rbac', 'systemrolebinding', '*', '*'),
    ('rbac', 'orgrole', 'delete,add,change', 'orgrole'),
    ('orgs', 'organization', '*', '*'),
    ('xpack', 'license', '*', '*'),
    ('settings', 'setting', 'add,change,delete', '*'),
    # New workflow definitions and instance audit permissions are organization
    # scoped. Other legacy ticket internals are already excluded globally.
    ('tickets', 'ticket', '*', '*'),
    ('tickets', 'ticketflow', '*', '*'),
    ('tickets', 'superticket', '*', '*'),
    ('tickets', 'ticketsession', '*', '*'),
    ('ops', 'celerytask', 'view', 'taskmonitor'),
    # The template market is shared by all organizations.
    ('ops', 'libraryitem', 'add,change,delete', 'libraryitem'),
    ('ops', 'celerytask', 'stop', 'taskmonitor'),
    ('terminal', 'terminal', '*', '*'),
    ('terminal', 'commandstorage', '*', '*'),
    ('terminal', 'replaystorage', '*', '*'),
    ('terminal', 'status', '*', '*'),
    ('terminal', 'task', '*', '*'),
    ('terminal', 'endpoint', '*', '*'),
    ('terminal', 'endpointrule', '*', '*'),
    ('authentication', 'accesskey', '*', '*'),
    ('authentication', 'superconnectiontoken', '*', '*'),
    ('authentication', 'temptoken', '*', '*'),
    ('authentication', 'passkey', '*', '*'),
    ('authentication', 'ssotoken', '*', '*'),
    ('oauth2_provider', 'accesstoken', '*', '*'),
    ('orgs', 'organization', 'view', 'rootorg'),
    ('terminal', 'applet', '*', '*'),
    ('terminal', 'applethost', '*', '*'),
    ('terminal', 'appletpublication', '*', '*'),
    ('terminal', 'applethostdeployment', '*', '*'),
    ('terminal', 'virtualapp', '*', '*'),
    ('terminal', 'virtualapppublication', '*', '*'),
    ('terminal', 'appprovider', '*', '*'),
    ('terminal', 'appproviderdeployment', '*', '*'),
    ('acls', 'loginacl', '*', '*'),
    ('acls', 'connectmethodacl', '*', '*'),
    ('notifications', 'webhook', '*', '*'),
    ('notifications', 'webhookdelivery', '*', '*'),
)

only_org_permissions = (
)

system_exclude_permissions = list(exclude_permissions) + list(only_org_permissions)
org_exclude_permissions = list(exclude_permissions) + list(only_system_permissions)
