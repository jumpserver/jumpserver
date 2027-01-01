"""Credentials and variable sets bound to inventories and job templates: validation and run injection.

A credential holds encrypted inputs and says how a run receives them: as environment
variables, extra vars, or files whose path goes into an environment variable or an
extra var. Vault credentials always become the vault password file of the run. A
variable set is an ordered list of literal variables, some of them secret.

Precedence of run variables, lowest first: inventory sets, then job sets (later wins),
global target vars, target group vars, template and inherited parameter defaults,
schedule presets, run input. Variable sets and target vars are inventory variables, the
others extra vars (see ops.targets). Parameters left empty do not hide an inventory
value. Credential extra vars sit outside that order: they may not share a name with a
parameter, a variable set variable, a target variable or another credential (checked
when a template is saved and again when a run starts).

Files go to `<private_dir>/credentials/` (0700, files 0600) and are removed when the
run ends. Their paths are relative to the run's working directory, which is the
staged project for playbooks and the private data dir for ad hoc commands, in both
the native and the SSH executor (the executor moves the private data dir elsewhere,
so absolute paths would not survive). Environment variables are the controller's
(Ansible's own, lookups); managed hosts only see values a playbook passes on.

Every secret value of the bound resources joins the run's SecretMasker.
"""
import os
import re
import shutil
import stat
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Iterable

from django.utils.translation import gettext as _

from ops.const import Types
from ops.models import (
    Credential, CredentialKind, Inventory, JobTemplate, JobTemplateCredential, JobTemplateVariableSet, VariableSet,
)
from ops.models.inventory import InventoryCredential, InventoryVariableSet
from ops.parameters import ParameterError, SECRET_MASK, check_var_name, is_empty, prefixed

if TYPE_CHECKING:
    from ops.models import JobExecution

__all__ = [
    'INJECTOR_TYPES', 'ENV_NAME_RE', 'DENIED_ENV_NAMES', 'DENIED_ENV_PREFIXES', 'RESERVED_VAR_NAMES',
    'BindingError', 'check_env_name', 'check_binding_var_name', 'kind_fields', 'kinds_metadata',
    'clean_credential_inputs', 'clean_injectors', 'clean_variables', 'credential_input_state',
    'set_inventory_bindings', 'inventory_resources', 'merge_environment_ids',
    'binding_ids', 'set_template_bindings', 'RunBindings', 'resolve_bindings', 'resolve_execution_bindings', 'check_template_bindings',
    'CREDENTIALS_DIR', 'PLAYBOOK_HIDDEN_WORDS', 'hidden_in_playbooks',
]

CREDENTIALS_DIR = 'credentials'
ENV_NAME_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,63}$')
FIELD_NAME_RE = ENV_NAME_RE
INJECTOR_TYPES = ('env', 'extra_vars', 'file_env', 'file_extra_vars')
MAX_INJECTORS = 50
MAX_FIELDS = 30
MAX_VARIABLES = 200
SECRET_MAX_LENGTH = 4096
MULTILINE_MAX_LENGTH = 65536
VALUE_MAX_LENGTH = 65536

# Environment variables a credential may not set, because they change which programs,
# libraries or configuration the controller loads, or where its traffic goes:
# - PATH, LD_*, DYLD_*, PYTHON*, PERL*, RUBY*, NODE_*, GCONV_PATH, MALLOC_*: program
#   and library lookup, interpreter start-up code;
# - ANSIBLE_*: Ansible's configuration (plugins, callbacks, connection, logging, host
#   key checks); the vault password file is set only by vault credentials;
# - BASH_ENV, ENV, BASH_FUNC_*, IFS, PS4, PROMPT_COMMAND, SHELLOPTS, BASHOPTS, CDPATH,
#   GLOBIGNORE: code that shells run on their own;
# - HOME, USER, LOGNAME, SHELL, PWD, OLDPWD, TMPDIR, TMP, TEMP: identity, working and
#   temporary directories (configuration files are found through them);
# - SSH_*, GIT_SSH, GIT_SSH_COMMAND, GIT_ASKPASS, GIT_EXEC_PATH, GIT_CONFIG*, KRB5*,
#   EDITOR, VISUAL, PAGER: commands and agents that tools start, and their keys;
# - *_PROXY, REQUESTS_CA_BUNDLE, SSL_CERT_*, CURL_CA_BUNDLE: network routes and trust;
# - LANG, LANGUAGE, LC_*, TERM, TZ: output formats that log parsing relies on;
# - JMS_*: reserved for JumpServer.
DENIED_ENV_NAMES = frozenset({
    'PATH', 'HOME', 'USER', 'LOGNAME', 'SHELL', 'PWD', 'OLDPWD', 'TMPDIR', 'TMP', 'TEMP',
    'IFS', 'ENV', 'BASH_ENV', 'PS4', 'PROMPT_COMMAND', 'SHELLOPTS', 'BASHOPTS', 'CDPATH', 'GLOBIGNORE',
    'GIT_SSH', 'GIT_SSH_COMMAND', 'GIT_ASKPASS', 'GIT_EXEC_PATH', 'EDITOR', 'VISUAL', 'PAGER',
    'HTTP_PROXY', 'HTTPS_PROXY', 'FTP_PROXY', 'ALL_PROXY', 'NO_PROXY',
    'REQUESTS_CA_BUNDLE', 'CURL_CA_BUNDLE', 'GCONV_PATH',
    'LANG', 'LANGUAGE', 'TERM', 'TZ',
})
DENIED_ENV_PREFIXES = (
    'LD_', 'DYLD_', 'PYTHON', 'PERL', 'RUBY', 'NODE_', 'MALLOC_', 'ANSIBLE_', 'BASH_FUNC_', 'SSH_',
    'GIT_CONFIG', 'KRB5', 'SSL_CERT_', 'LC_', 'JMS_',
)
# JumpServer's Ansible shows variables whose names contain these words (or start with
# js_) as ******** in playbook tasks, so playbooks cannot print account secrets. The
# rule applies to variable sets and credential extra vars too: name a value meant for a
# playbook without them (ad hoc commands are rendered before Ansible and unaffected).
PLAYBOOK_HIDDEN_WORDS = ('password', 'secret', 'token', 'key', 'passphrase', 'become_pass', 'private')


def hidden_in_playbooks(name: str) -> bool:
    name = str(name)
    return name.startswith('js_') or any(word in name.lower() for word in PLAYBOOK_HIDDEN_WORDS)


# Extra vars that would hide what JumpServer sets for each host or run.
RESERVED_VAR_NAMES = frozenset({'jms_username', 'jms_job_id', 'jms_job_name', 'jms_asset', 'jms_account', 'jms_gateway'})
RESERVED_VAR_PREFIXES = ('jms_custom_become',)


class BindingError(ParameterError):
    """A credential or variable set cannot be used; `args[0]` is a message or a dict."""


@dataclass(frozen=True)
class KindField:
    name: str
    label: str
    secret: bool = False
    required: bool = False
    multiline: bool = False
    default: str = ''

    def as_dict(self) -> dict:
        return {
            'name': self.name, 'label': self.label, 'secret': self.secret, 'required': self.required,
            'multiline': self.multiline, 'default': self.default,
        }


def _kinds() -> dict[str, dict]:
    return {
        CredentialKind.username_password: {
            'fields': [
                KindField('username', _('Username'), required=True),
                KindField('password', _('Password'), secret=True, required=True),
            ],
            'injectors': {'env': {'AUTH_USERNAME': 'username', 'AUTH_PASSWORD': 'password'}},
            'help': '',
        },
        CredentialKind.ssh_key: {
            'fields': [
                KindField('ssh_key', _('SSH private key'), secret=True, required=True, multiline=True),
                KindField('ssh_key_passphrase', _('SSH key passphrase'), secret=True),
            ],
            'injectors': {
                'file_env': {'AUTH_KEY_FILE': 'ssh_key'},
                'env': {'AUTH_KEY_PASSPHRASE': 'ssh_key_passphrase'},
            },
            'help': '',
        },
        CredentialKind.git: {
            'fields': [
                KindField('username', _('Username')),
                KindField('password', _('Password'), secret=True),
                KindField('ssh_key', _('SSH private key'), secret=True, multiline=True),
                KindField('ssh_key_passphrase', _('SSH key passphrase'), secret=True),
            ],
            'injectors': {
                'env': {'GIT_USERNAME': 'username', 'GIT_PASSWORD': 'password',
                        'GIT_SSH_KEY_PASSPHRASE': 'ssh_key_passphrase'},
                'file_env': {'GIT_SSH_KEY_FILE': 'ssh_key'},
            },
            'help': _('A user name and password, or an SSH private key with an optional passphrase'),
        },
        CredentialKind.http_token: {
            'fields': [
                KindField('token', _('Token'), secret=True, required=True),
                KindField('header', _('Header name'), default='Authorization'),
            ],
            # Names with token, key, password... are hidden from playbook tasks (see below).
            'injectors': {'extra_vars': {'http_auth': 'token', 'http_auth_header': 'header'}},
            'help': _('A token for HTTP APIs, with the name of the header that carries it'),
        },
        CredentialKind.vault: {
            'fields': [
                KindField('vault_password', _('Vault password'), secret=True, required=True),
                KindField('vault_id', _('Vault ID')),
            ],
            'injectors': {},
            'help': _('Lets playbooks read files encrypted with ansible-vault; set a vault ID to use several'),
        },
        CredentialKind.generic: {
            'fields': [],
            'injectors': {},
            'help': _('Secret fields of your own, injected as you choose'),
        },
    }


def kind_fields(kind: str, inputs: dict | None = None) -> list[KindField]:
    """The fields of a kind; generic credentials have one secret field per input."""
    if kind == CredentialKind.generic:
        return [KindField(name, name, secret=True) for name in sorted(inputs or {})]
    return list(_kinds().get(kind, {}).get('fields', []))


def kinds_metadata() -> list[dict]:
    return [
        {
            'value': value, 'label': str(CredentialKind(value).label), 'help': str(data['help']),
            'fields': [f.as_dict() for f in data['fields']], 'injectors': data['injectors'],
            'user_fields': value == CredentialKind.generic,
            'user_injectors': value != CredentialKind.vault,
            'playbook_hidden_words': list(PLAYBOOK_HIDDEN_WORDS),
        }
        for value, data in _kinds().items()
    ]


# ---------------------------------------------------------------- names


def check_env_name(name: str) -> str:
    name = (name or '').strip()
    if not ENV_NAME_RE.match(name):
        raise BindingError(_('Use letters, digits and underscores, starting with a letter or underscore'))
    upper = name.upper()
    if upper in DENIED_ENV_NAMES or upper.startswith(DENIED_ENV_PREFIXES) or upper.endswith('_PROXY'):
        raise BindingError(_('The environment variable {name} cannot be set by a credential').format(name=name))
    return name


def check_binding_var_name(name: str) -> str:
    """Names of variable set variables and credential extra vars: the rules of
    parameters, and never a variable JumpServer sets itself."""
    try:
        name = check_var_name(name)
    except ParameterError as e:
        raise BindingError(str(e))
    key = prefixed(name).lower()
    if key in RESERVED_VAR_NAMES or key.startswith(RESERVED_VAR_PREFIXES):
        raise BindingError(_('{name} is a variable of JumpServer').format(name=name))
    return name


# ---------------------------------------------------------------- credentials


def _is_kept(value: Any) -> bool:
    return value is None or value == '' or value == SECRET_MASK


def clean_credential_inputs(kind: str, given: dict | None, current: dict | None = None,
                            clear: Iterable[str] = ()) -> dict:
    """The inputs to store. Secrets left empty (or masked) keep their stored value;
    `clear` removes optional ones."""
    given = dict(given or {})
    current = dict(current or {})
    clear = set(clear or ())
    errors: dict[str, str] = {}
    if kind == CredentialKind.generic:
        names = set(current) | set(given)
        fields = []
        for name in sorted(names):
            if not FIELD_NAME_RE.match(str(name)):
                errors[str(name)] = _('Use letters, digits and underscores, starting with a letter or underscore')
                continue
            fields.append(KindField(name, name, secret=True))
        if len(fields) > MAX_FIELDS:
            raise BindingError({'inputs': _('Add at most {count} fields').format(count=MAX_FIELDS)})
    else:
        fields = kind_fields(kind)
        known = {f.name for f in fields}
        for name in given:
            if name not in known:
                errors[str(name)] = _('Unknown field')
    inputs: dict[str, str] = {}
    for f in fields:
        if f.name in clear:
            if f.required:
                errors[f.name] = _('{name} is required').format(name=f.label)
            continue
        value = given.get(f.name)
        if f.secret and _is_kept(value):
            value = current.get(f.name, '')
        elif value is None:
            # Kept on updates; new credentials start from the default.
            value = current.get(f.name, '') if current else f.default
        if not isinstance(value, str):
            errors[f.name] = _('Enter text')
            continue
        limit = MULTILINE_MAX_LENGTH if f.multiline else SECRET_MAX_LENGTH
        if len(value) > limit:
            errors[f.name] = _('The value is longer than {count} characters').format(count=limit)
            continue
        if value:
            inputs[f.name] = value
        elif f.required:
            errors[f.name] = _('{name} is required').format(name=f.label)
    if kind == CredentialKind.git and not errors:
        if not inputs.get('password') and not inputs.get('ssh_key'):
            errors['password'] = _('Enter a password or an SSH private key')
        if inputs.get('ssh_key_passphrase') and not inputs.get('ssh_key'):
            errors['ssh_key_passphrase'] = _('A passphrase needs an SSH private key')
    if kind == CredentialKind.generic and not inputs and not errors:
        errors['inputs'] = _('Add at least one field')
    if errors:
        raise BindingError(errors)
    return inputs


def clean_injectors(kind: str, injectors: dict | None, inputs: dict) -> dict:
    if kind == CredentialKind.vault:
        if injectors and any(injectors.get(t) for t in INJECTOR_TYPES):
            raise BindingError({'injectors': _('Vault credentials are always used as the vault password')})
        return {}
    if injectors is None:
        injectors = dict(_kinds()[kind]['injectors'])
    if not isinstance(injectors, dict):
        raise BindingError({'injectors': _('Invalid injectors')})
    unknown = set(injectors) - set(INJECTOR_TYPES)
    if unknown:
        raise BindingError({'injectors': _('Unknown injector type: {name}').format(name=', '.join(sorted(unknown)))})
    fields = {f.name for f in kind_fields(kind, inputs)}
    cleaned: dict[str, dict[str, str]] = {}
    env_names: set[str] = set()
    var_names: set[str] = set()
    count = 0
    for kind_name in INJECTOR_TYPES:
        mapping = injectors.get(kind_name) or {}
        if not isinstance(mapping, dict):
            raise BindingError({'injectors': _('Invalid injectors')})
        items = {}
        for target, source in mapping.items():
            count += 1
            if source not in fields:
                raise BindingError({'injectors': _('{name}: unknown field {field}').format(name=target, field=source)})
            if kind_name in ('env', 'file_env'):
                target = check_env_name(str(target))
                if target.upper() in env_names:
                    raise BindingError({'injectors': _('{name} is set twice').format(name=target)})
                env_names.add(target.upper())
            else:
                target = check_binding_var_name(str(target))
                key = prefixed(target)
                if key in var_names:
                    raise BindingError({'injectors': _('{name} is set twice').format(name=target)})
                var_names.add(key)
            items[target] = source
        if items:
            cleaned[kind_name] = items
    if count > MAX_INJECTORS:
        raise BindingError({'injectors': _('Add at most {count} injectors').format(count=MAX_INJECTORS)})
    return cleaned


def credential_input_state(credential: Credential) -> tuple[dict, list[str]]:
    """What the API shows of the inputs: non-secret values, and which fields are set."""
    inputs = credential.inputs if isinstance(credential.inputs, dict) else {}
    shown = {f.name: inputs.get(f.name, '') for f in kind_fields(credential.kind, inputs) if not f.secret}
    return shown, sorted(name for name, value in inputs.items() if value)


def extra_var_names(credential: Credential) -> set[str]:
    injectors = credential.injectors if isinstance(credential.injectors, dict) else {}
    names = set()
    for kind_name in ('extra_vars', 'file_extra_vars'):
        names.update(prefixed(str(name)) for name in (injectors.get(kind_name) or {}))
    return names


def secret_inputs(credential: Credential) -> list[str]:
    inputs = credential.inputs if isinstance(credential.inputs, dict) else {}
    return [inputs[f.name] for f in kind_fields(credential.kind, inputs) if f.secret and inputs.get(f.name)]


# ---------------------------------------------------------------- variable sets


def clean_variables(items: Any, current_secrets: dict | None = None) -> tuple[list[dict], dict]:
    """The `(variables, secret_values)` to store. Secret values left empty (or masked)
    keep the stored value of the same name."""
    if not isinstance(items, list):
        raise BindingError({'variables': _('Invalid variables')})
    if len(items) > MAX_VARIABLES:
        raise BindingError({'variables': _('Add at most {count} variables').format(count=MAX_VARIABLES)})
    current_secrets = dict(current_secrets or {})
    variables: list[dict] = []
    secrets: dict[str, str] = {}
    seen: set[str] = set()
    errors: dict[str, str] = {}
    for item in items:
        if not isinstance(item, dict):
            raise BindingError({'variables': _('Invalid variables')})
        try:
            name = check_binding_var_name(str(item.get('name') or ''))
        except BindingError as e:
            errors[str(item.get('name') or '')] = str(e)
            continue
        key = prefixed(name)
        if key in seen:
            errors[name] = _('{name} is set twice').format(name=name)
            continue
        seen.add(key)
        secret = bool(item.get('secret'))
        value = item.get('value')
        if secret:
            if _is_kept(value):
                value = current_secrets.get(name, '')
            if not isinstance(value, str) or not value:
                errors[name] = _('Enter the value of the secret {name}').format(name=name)
                continue
            if len(value) > SECRET_MAX_LENGTH:
                errors[name] = _('The value is longer than {count} characters').format(count=SECRET_MAX_LENGTH)
                continue
            secrets[name] = value
            variables.append({'name': name, 'value': '', 'secret': True})
            continue
        if value is None:
            value = ''
        if not isinstance(value, (str, int, float, bool)):
            errors[name] = _('Enter text')
            continue
        if isinstance(value, str) and len(value) > VALUE_MAX_LENGTH:
            errors[name] = _('The value is longer than {count} characters').format(count=VALUE_MAX_LENGTH)
            continue
        variables.append({'name': name, 'value': value, 'secret': False})
    if errors:
        raise BindingError(errors)
    return variables, secrets


# ---------------------------------------------------------------- bindings of templates


def binding_ids(job: Any) -> tuple[list[str], list[str]]:
    """The variable set ids (in order) and credential ids (sorted) of a template draft.
    Historical models (in migrations) have no bindings."""
    links = getattr(job, 'variable_set_links', None)
    cred_links = getattr(job, 'credential_links', None)
    if links is None or cred_links is None or getattr(job, 'pk', None) is None:
        return [], []
    if isinstance(job, Inventory):
        return ([str(link.variable_set_id) for link in job.variable_set_links.all()],
                sorted(str(link.credential_id) for link in job.credential_links.all()))
    variable_sets = [str(pk) for pk in links.order_by('order').values_list('variable_set_id', flat=True)]
    credentials = sorted(str(pk) for pk in cred_links.values_list('credential_id', flat=True))
    return variable_sets, credentials


def set_inventory_bindings(inventory: Inventory, variable_sets: list[VariableSet] | None,
                           credentials: list[Credential] | None) -> None:
    if variable_sets is not None:
        inventory.variable_set_links.all().delete()
        InventoryVariableSet.objects.bulk_create([
            InventoryVariableSet(inventory=inventory, variable_set=item, order=i)
            for i, item in enumerate(variable_sets)
        ])
    if credentials is not None:
        inventory.credential_links.all().delete()
        InventoryCredential.objects.bulk_create([
            InventoryCredential(inventory=inventory, credential=item) for item in credentials
        ])
    cache = getattr(inventory, '_prefetched_objects_cache', {})
    for key in ('variable_set_links', 'credential_links', 'credentials', 'variable_sets'):
        cache.pop(key, None)


def inventory_resources(inventory: Inventory, content: dict | None = None) -> tuple[list[VariableSet], list[Credential]]:
    """Resolve draft or published references in order, never across workspaces."""
    if content is None:
        return ([link.variable_set for link in inventory.variable_set_links.all()],
                [link.credential for link in inventory.credential_links.all()])
    groups = _fetch_in_order(VariableSet, content.get('variable_sets') or [], _('Variable set'))
    credentials = _fetch_in_order(Credential, content.get('credentials') or [], _('Credential'))
    if any(resource.workspace_id != inventory.workspace_id for resource in [*groups, *credentials]):
        raise BindingError(_('The inventory is not in this workspace'))
    return groups, credentials


def merge_environment_ids(
        environment: tuple[list[str], list[str]], selected: list[str],
        variable_sets: list[str], credentials: list[str],
) -> tuple[list[str], list[str]]:
    """Job sets come last. An inventory can offer credentials but cannot opt a job into using them."""
    defaults, available = environment
    if not set(selected).issubset(available):
        raise BindingError({'inventory_credentials': _('Select credentials from the chosen inventory revision')})
    if len(set(selected)) != len(selected) or set(selected).intersection(credentials):
        raise BindingError({'inventory_credentials': _('Each one can be bound once')})
    explicit = set(variable_sets)
    return [pk for pk in defaults if pk not in explicit] + variable_sets, selected + credentials


def set_template_bindings(job: JobTemplate, variable_sets: list[VariableSet] | None,
                          credentials: list[Credential] | None, order: list[str] | None = None) -> None:
    """Replace the bindings of a template draft; None leaves that kind as it is.
    Variable sets keep the order of the list (or of `order`, ids)."""
    if variable_sets is not None:
        if order:
            position = {pk: i for i, pk in enumerate(order)}
            variable_sets = sorted(variable_sets, key=lambda v: position.get(str(v.pk), len(position)))
        JobTemplateVariableSet.objects.filter(job_template=job).delete()
        JobTemplateVariableSet.objects.bulk_create([
            JobTemplateVariableSet(job_template=job, variable_set=v, order=i) for i, v in enumerate(variable_sets)
        ])
    if credentials is not None:
        JobTemplateCredential.objects.filter(job_template=job).delete()
        JobTemplateCredential.objects.bulk_create([
            JobTemplateCredential(job_template=job, credential=c) for c in credentials
        ])


@dataclass
class RunBindings:
    variable_sets: list[VariableSet] = field(default_factory=list)
    credentials: list[Credential] = field(default_factory=list)
    # Variable set values by prefixed name, and the set each one comes from.
    variables: dict[str, Any] = field(default_factory=dict)
    variable_sources: dict[str, VariableSet] = field(default_factory=dict)
    extra_vars: dict[str, Any] = field(default_factory=dict)
    defaults: dict[str, Any] = field(default_factory=dict)
    required: set[str] = field(default_factory=set)
    parameter_names: set[str] = field(default_factory=set)
    remote_names: set[str] = field(default_factory=set)
    env: dict[str, str] = field(default_factory=dict)
    # (file name in the credentials directory, content)
    files: list[tuple[str, str]] = field(default_factory=list)
    secrets: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.variable_sets or self.credentials)

    @property
    def snapshot(self) -> dict:
        if not self:
            return {}
        return {
            'variable_sets': [{'id': str(v.id), 'name': v.name} for v in self.variable_sets],
            'credentials': [{'id': str(c.id), 'name': c.name, 'kind': c.kind} for c in self.credentials],
        }

    def merge_extra_vars(self, parameters: dict, inventory_names: Iterable[str] = ()) -> dict:
        """The extra vars of a run: parameters, then credential extra vars. Variable set
        values go to the inventory (ops.targets), so parameters left empty are dropped
        when the inventory sets that name, instead of hiding its value."""
        provided = set(self.variables) | set(inventory_names)
        merged = {}
        for key, value in parameters.items():
            if key in provided and is_empty(value):
                continue
            merged[key] = value
        for key, value in self.defaults.items():
            if is_empty(merged.get(key)):
                merged[key] = value
        for key in self.required:
            if is_empty(merged.get(key)):
                raise BindingError(_('{name} is required').format(name=key))
        merged.update(self.extra_vars)
        return merged

    def write_files(self, private_dir: str) -> None:
        if not self.files:
            return
        directory = os.path.join(private_dir, CREDENTIALS_DIR)
        self.remove_files(private_dir)
        os.makedirs(directory, mode=0o700)
        os.chmod(directory, 0o700)
        for name, content in self.files:
            path = os.path.join(directory, name)
            # Never executable: Ansible runs an executable vault password file.
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, stat.S_IRUSR | stat.S_IWUSR)
            with os.fdopen(fd, 'w') as stream:
                stream.write(content)

    @staticmethod
    def remove_files(private_dir: str) -> None:
        """Remove the credential files, and what ansible-runner keeps of the run's
        environment, extra vars and raw output (env/, artifacts/), since the private dir
        may outlive the run (DEBUG_DEV) and those are not masked."""
        for name in (CREDENTIALS_DIR, 'artifacts'):
            directory = os.path.join(private_dir, name)
            if os.path.islink(directory):
                os.unlink(directory)
            elif os.path.isdir(directory):
                shutil.rmtree(directory, ignore_errors=True)
        for name in ('envvars', 'extravars'):
            path = os.path.join(private_dir, 'env', name)
            if os.path.lexists(path) and not os.path.isdir(path):
                os.unlink(path)


def _fetch_in_order(model: type, ids: list[str], label: str) -> list:
    objects = {str(o.pk): o for o in model.objects.filter(pk__in=ids)}
    missing = [pk for pk in ids if pk not in objects]
    if missing:
        raise BindingError(_('{label} {ids} no longer exists; bind another one to the job and publish it').format(
            label=label, ids=', '.join(missing)))
    return [objects[pk] for pk in ids]


def resolve_bindings(
        variable_set_ids: list[str], credential_ids: list[str], *, workspace_id: Any, job_type: str,
        parameter_names: Iterable[str] = (), target_var_names: Iterable[str] = (),
) -> RunBindings:
    """Read the current values of the bound resources and plan their injection."""
    bindings = RunBindings()
    if not variable_set_ids and not credential_ids:
        return bindings
    if job_type == Types.upload_file:
        raise BindingError(_('File transfers cannot use credentials or variable sets'))
    bindings.variable_sets = _fetch_in_order(VariableSet, list(variable_set_ids), _('Variable set'))
    bindings.credentials = _fetch_in_order(Credential, list(credential_ids), _('Credential'))
    for resource in [*bindings.variable_sets, *bindings.credentials]:
        if workspace_id is None or str(resource.workspace_id) != str(workspace_id):
            raise BindingError(_('{name} is not in the workspace of the job').format(name=resource.pk))

    for variable_set in bindings.variable_sets:
        values, secret_names = variable_set.resolved()
        for name, value in values.items():
            key = prefixed(name)
            bindings.variables[key] = value
            bindings.variable_sources[key] = variable_set
            if name in secret_names and isinstance(value, str) and value:
                bindings.secrets.append(value)

    # Files are relative to the working directory of the run (see the module doc).
    prefix = f'{CREDENTIALS_DIR}/' if job_type == Types.adhoc else f'../{CREDENTIALS_DIR}/'
    taken = set(parameter_names) | set(bindings.variables) | set(target_var_names)
    owners: dict[str, str] = {}
    vaults: list[tuple[str, str]] = []
    for credential in bindings.credentials:
        inputs = credential.inputs if isinstance(credential.inputs, dict) else {}
        bindings.secrets.extend(secret_inputs(credential))
        fields = {f.name: f for f in kind_fields(credential.kind, inputs)}

        def file_of(source: str) -> str:
            name = f'{credential.id.hex[:12]}_{source}'
            content = inputs.get(source, '')
            if fields.get(source) is not None and fields[source].multiline and not content.endswith('\n'):
                content += '\n'
            if name not in {n for n, _c in bindings.files}:
                bindings.files.append((name, content))
            return prefix + name

        if credential.kind == CredentialKind.vault:
            vaults.append((inputs.get('vault_id', ''), file_of('vault_password')))
            continue
        injectors = credential.injectors if isinstance(credential.injectors, dict) else {}
        for kind_name in INJECTOR_TYPES:
            for target, source in (injectors.get(kind_name) or {}).items():
                if not inputs.get(source):
                    continue
                value = file_of(source) if kind_name.startswith('file_') else inputs[source]
                if kind_name in ('env', 'file_env'):
                    target = check_env_name(target)
                    if target in bindings.env:
                        raise BindingError(_('Credentials {a} and {b} both set {name}').format(
                            a=owners[target], b=credential.name, name=target))
                    owners[target] = credential.name
                    bindings.env[target] = value
                else:
                    key = prefixed(check_binding_var_name(target))
                    if key in bindings.extra_vars:
                        raise BindingError(_('Credentials {a} and {b} both set {name}').format(
                            a=owners[key], b=credential.name, name=key))
                    if key in taken:
                        raise BindingError(_(
                            'The extra var {name} of credential {credential} is also a parameter, a variable '
                            'set variable or a target variable; rename one of them').format(
                            name=key, credential=credential.name))
                    owners[key] = credential.name
                    bindings.extra_vars[key] = value

    if vaults:
        ids = [vault_id or 'default' for vault_id, _path in vaults]
        if len(set(ids)) != len(ids):
            raise BindingError(_('Vault credentials of one job need different vault IDs'))
        if len(vaults) == 1 and not vaults[0][0]:
            bindings.env['ANSIBLE_VAULT_PASSWORD_FILE'] = vaults[0][1]
        else:
            bindings.env['ANSIBLE_VAULT_IDENTITY_LIST'] = ','.join(
                f'{vault_id}@{path}' for vault_id, (_v, path) in zip(ids, vaults))
    return bindings


def check_template_bindings(workspace_id: Any, job_type: str, variable_sets: list[VariableSet],
                            credentials: list[Credential], parameter_names: Iterable[str],
                            target_var_names: Iterable[str] = (), *, alternatives: bool = False) -> None:
    """Validate workspace and injection targets. Inventory credentials are alternatives
    until a job chooses which ones to inject together."""
    errors: dict[str, str] = {}
    for name, resources in (('variable_sets', variable_sets), ('credentials', credentials)):
        ids = [str(r.pk) for r in resources]
        if len(set(ids)) != len(ids):
            errors[name] = _('Each one can be bound once')
        for resource in resources:
            if workspace_id is None or str(resource.workspace_id) != str(workspace_id):
                # By id: names of other workspaces are not shown.
                errors[name] = _('{name} is not in the workspace of the job').format(name=resource.pk)
    if errors:
        raise BindingError(errors)
    if job_type == Types.upload_file and (variable_sets or credentials):
        raise BindingError({'credentials': _('File transfers cannot use credentials or variable sets')})
    taken = {prefixed(n) for n in parameter_names} | {prefixed(n) for n in target_var_names}
    for variable_set in variable_sets:
        taken.update(prefixed(item.get('name', '')) for item in variable_set.variables or [] if item.get('name'))
    seen: dict[str, str] = {}
    vault_ids: set[str] = set()
    for credential in credentials:
        if alternatives:
            seen.clear()
            vault_ids.clear()
        if credential.kind == CredentialKind.vault:
            vault_id = (credential.inputs or {}).get('vault_id') or 'default'
            if vault_id in vault_ids:
                raise BindingError({'credentials': _('Vault credentials of one job need different vault IDs')})
            vault_ids.add(vault_id)
        for key in extra_var_names(credential):
            if key in taken:
                raise BindingError({'credentials': _(
                    'The extra var {name} of credential {credential} is also a parameter, a variable set '
                    'variable or a target variable; rename one of them').format(name=key, credential=credential.name)})
            if key in seen:
                raise BindingError({'credentials': _('Credentials {a} and {b} both set {name}').format(
                    a=seen[key], b=credential.name, name=key)})
            seen[key] = credential.name
        injectors = credential.injectors if isinstance(credential.injectors, dict) else {}
        for kind_name in ('env', 'file_env'):
            for target in injectors.get(kind_name) or {}:
                env_key = f'env:{target}'
                if env_key in seen:
                    raise BindingError({'credentials': _('Credentials {a} and {b} both set {name}').format(
                        a=seen[env_key], b=credential.name, name=target)})
                seen[env_key] = credential.name


def resolve_execution_bindings(execution: 'JobExecution') -> RunBindings:
    """The bindings of a run: those of its template revision, or the template draft's for
    draft runs, quick commands and executions recorded before revisions."""
    if execution.job_type == Types.upload_file or not execution.job_template_id:
        return RunBindings()
    job = execution.job_template
    if job is None:
        return RunBindings()
    from ops.job_inputs import input_resources
    from ops.revisions import run_parameter_definitions
    revisions = execution.revisions
    _, variable_set_ids, credential_ids, _globals = input_resources(job, revisions)
    parameters = execution.parameters if isinstance(execution.parameters, dict) else {}
    try:
        target_var_names = execution.target_plan.var_names
    except Exception:  # The run fails on the same error when it builds the inventory.
        target_var_names = set()
    bindings = resolve_bindings(
        variable_set_ids, credential_ids, workspace_id=job.workspace_id, job_type=execution.current_job.type,
        parameter_names=parameters.keys(), target_var_names=target_var_names,
    )
    run_parameter_definitions(job, revisions, bindings=bindings)
    return bindings
