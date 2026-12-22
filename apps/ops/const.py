from django.db import models
from django.utils.translation import gettext_lazy as _, pgettext_lazy

from common.db.fields import BitChoices
from common.utils import string_punctuation
from common.utils.integer import bit


class StrategyChoice(models.TextChoices):
    push = 'push', _('Push')
    verify = 'verify', _('Verify')
    collect = 'collect', _('Collect')
    change_secret = 'change_secret', _('Change secret')


class SSHKeyStrategy(models.TextChoices):
    add = 'add', _('Append SSH KEY')
    set = 'set', _('Empty and append SSH KEY')
    set_jms = 'set_jms', _('Replace (Replace only keys pushed by system) ')


class PasswordStrategy(models.TextChoices):
    custom = 'custom', _('Custom password')
    random_one = 'random_one', _('All assets use the same random password')
    random_all = 'random_all', _('All assets use different random password')


DEFAULT_PASSWORD_LENGTH = 30
DEFAULT_PASSWORD_RULES = {
    'length': DEFAULT_PASSWORD_LENGTH,
    'symbol_set': string_punctuation
}


class CreateMethods(models.TextChoices):
    blank = 'blank', _('Blank')
    vcs = 'vcs', _('VCS')


class Types(models.TextChoices):
    adhoc = 'adhoc', _('Adhoc')
    playbook = 'playbook', _('Playbook')
    upload_file = 'upload_file', _('Upload File')


class RunasPolicies(models.TextChoices):
    privileged_only = 'privileged_only', _('Privileged only')
    privileged_first = 'privileged_first', _('Privileged first')
    skip = 'skip', _('Skip')


class JobModules(models.TextChoices):
    shell = 'shell', _('Shell')
    winshell = 'win_shell', _('Powershell')
    python = 'python', _('Python')
    mysql = 'mysql', _('MySQL')
    mariadb = 'mariadb', _('MariaDB')
    postgresql = 'postgresql', _('PostgreSQL')
    sqlserver = 'sqlserver', _('SQLServer')
    oracle = 'oracle', _('Oracle')
    dameng = 'dameng', _('Dameng')
    oceanbase = 'oceanbase', _('OceanBase')
    db2 = 'db2', _('DB2')
    clickhouse = 'clickhouse', _('ClickHouse')
    raw = 'raw', _('Raw')
    huawei = 'huawei', _('HUAWEI')


class AdHocModules(models.TextChoices):
    shell = 'shell', _('Shell')
    winshell = 'win_shell', _('Powershell')
    python = 'python', _('Python')
    mysql = 'mysql', _('MySQL')
    mariadb = 'mariadb', _('MariaDB')
    postgresql = 'postgresql', _('PostgreSQL')
    sqlserver = 'sqlserver', _('SQLServer')
    oracle = 'oracle', _('Oracle')
    dameng = 'dameng', _('Dameng')
    oceanbase = 'oceanbase', _('OceanBase')
    db2 = 'db2', _('DB2')
    clickhouse = 'clickhouse', _('ClickHouse')
    raw = 'raw', _('Raw')


class JobStatus(models.TextChoices):
    running = 'running', _('Running')
    success = 'success', _('Success')
    timeout = 'timeout', _('Timeout')
    failed = 'failed', _('Failed')


# celery 日志完成之后，写入的魔法字符，作为结束标记
CELERY_LOG_MAGIC_MARK = b'\x00\x00\x00\x00\x00'

COMMAND_EXECUTION_DISABLED = _('Command execution disabled')
LOGIN_ASSET_ACL_DENIED = _(
    'Access to asset {asset} ({address}) is denied by a login control policy. '
    'Contact your administrator.'
)


class Scope(models.TextChoices):
    public = 'public', pgettext_lazy("scope", 'Public')
    private = 'private', _('Private')


class FieldType(models.TextChoices):
    text = 'text', _('Text')
    select = 'select', _('Select')


class WorkspaceType(models.TextChoices):
    personal = 'personal', _('Personal')
    team = 'team', _('Team')


class WorkspaceRole(models.TextChoices):
    owner = 'owner', _('Owner')
    maintainer = 'maintainer', _('Maintainer')
    operator = 'operator', _('Operator')
    viewer = 'viewer', _('Viewer')


class WorkspaceAction(models.TextChoices):
    view = 'view', _('View')
    run = 'run', _('Run')
    edit = 'edit', _('Edit')
    stop = 'stop', _('Stop')
    manage = 'manage', _('Manage')


class JobRunAs(models.TextChoices):
    """Identity of scheduled runs."""
    owner = 'owner', _('Owner')
    system = 'system', _('System')


class JobTrigger(models.TextChoices):
    manual = 'manual', _('Manual')
    scheduled = 'scheduled', _('Scheduled')


class LibraryResourceType(models.TextChoices):
    adhoc = 'adhoc', _('Command')
    playbook = 'playbook', _('Playbook')


class WorkspaceSetting:
    """Keys of `Workspace.settings`."""
    allow_operator_quick_run = 'allow_operator_quick_run'


WORKSPACE_ROLE_PRIORITY = {
    WorkspaceRole.viewer: 1,
    WorkspaceRole.operator: 2,
    WorkspaceRole.maintainer: 3,
    WorkspaceRole.owner: 4,
}

WORKSPACE_ROLE_ACTIONS = {
    WorkspaceRole.viewer: {WorkspaceAction.view},
    WorkspaceRole.operator: {WorkspaceAction.view, WorkspaceAction.run},
    WorkspaceRole.maintainer: {
        WorkspaceAction.view, WorkspaceAction.run, WorkspaceAction.edit, WorkspaceAction.stop,
    },
    WorkspaceRole.owner: set(WorkspaceAction),
}


class WorkspaceAssetAction(BitChoices):
    execute = bit(1), _('Execute (commands and playbooks)')
    upload = bit(2), _('Upload files')

    @classmethod
    def all(cls) -> int:
        return cls.execute | cls.upload


class WorkspaceAssetGrantOrigin(models.TextChoices):
    admin = 'admin', _('Added by administrator')
    request = 'request', _('Approved request')


class WorkspaceAssetApproveType(models.TextChoices):
    manual = 'manual', _('Manual approval')
    auto = 'auto', _('Automatic approval')


class WorkspaceAssetRequestStatus(models.TextChoices):
    pending = 'pending', _('Pending')
    approved = 'approved', _('Approved')
    rejected = 'rejected', _('Rejected')
    canceled = 'canceled', _('Canceled')


WORKSPACE_ALL_ACCOUNTS = '@ALL'
WORKSPACE_ASSET_REQUEST_MAX_ASSETS = 500
