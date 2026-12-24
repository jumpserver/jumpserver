from django.db import models
from django.utils.translation import gettext_lazy as _, pgettext_lazy

from common.utils import string_punctuation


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


class ProjectSourceType(models.TextChoices):
    builtin = 'builtin', _('Built-in files')
    git = 'git', _('Git repository')


class GitRefType(models.TextChoices):
    branch = 'branch', _('Branch')
    tag = 'tag', _('Tag')
    commit = 'commit', _('Commit')


class GitSyncStatus(models.TextChoices):
    never = 'never', _('Never synced')
    running = 'running', _('Syncing')
    success = 'success', _('Synced')
    failed = 'failed', _('Sync failed')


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
    textarea = 'textarea', _('Multi-line text')
    number = 'number', _('Number')
    bool = 'bool', _('Switch')
    select = 'select', _('Select')
    multi_select = 'multi_select', _('Multiple select')
    secret = 'secret', _('Secret')


class JobRunAs(models.TextChoices):
    """Identity of scheduled runs."""
    owner = 'owner', _('Owner')
    system = 'system', _('System')


class JobTrigger(models.TextChoices):
    manual = 'manual', _('Manual')
    scheduled = 'scheduled', _('Scheduled')


class JobHostStatus(models.TextChoices):
    ok = 'ok', _('OK')
    changed = 'changed', _('Changed')
    failed = 'failed', _('Failed')
    unreachable = 'unreachable', _('Unreachable')
    skipped = 'skipped', _('Skipped')


class JobRetryScope(models.TextChoices):
    all = 'all', _('All hosts')
    failed = 'failed', _('Failed hosts')


class LibraryResourceType(models.TextChoices):
    script = 'script', _('Script')
    project = 'project', _('Playbook project')
    job_template = 'job_template', _('Job template')


# Market items published before R6 stored the old resource names; the publish API still accepts them.
LEGACY_LIBRARY_RESOURCE_TYPES = {'adhoc': LibraryResourceType.script, 'playbook': LibraryResourceType.project}


class RevisionResourceType(models.TextChoices):
    script = 'script', _('Script')
    project = 'project', _('Playbook project')
    job_template = 'job_template', _('Job template')
    inventory = 'inventory', _('Inventory')
