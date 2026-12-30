"""Ansible run options of jobs: forks, check (dry run), diff, tags, limit, verbosity.

Jobs keep default options; a run may override them and its execution keeps the options it
used. Nothing typed by users reaches the Ansible command line as text: forks, tags and
verbosity become ansible-runner arguments after validation, check and diff are fixed flags,
and limit narrows the generated inventory instead of becoming an Ansible host pattern
(asset names may contain pattern syntax such as ``:``, ``,`` or ``!``).
"""
import fnmatch
import json
import os
from typing import Any

from django.core.validators import RegexValidator
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from .const import Types

MAX_FORKS = 100
MAX_VERBOSITY = 4
MAX_TAGS = 32
MAX_LIMIT_PATTERNS = 1000
# Ansible tag names; commas separate tags on the command line, so they are refused.
TAG_PATTERN = r'^[\w.\-]{1,64}$'

# Limit patterns starting with this match target groups instead of hosts.
GROUP_PATTERN_PREFIX = '@'

PLAYBOOK_ONLY_OPTIONS = ('tags', 'skip_tags')
RUN_OPTION_KEYS = ('forks', 'check', 'diff', 'tags', 'skip_tags', 'limit', 'verbosity', 'target_group')
# Job types that run Ansible with these options; file uploads have none.
RUN_OPTION_JOB_TYPES = (Types.adhoc, Types.playbook)


class RunOptionsSerializer(serializers.Serializer):
    # Only a template can enable the prompt. An execution stores just the selection.
    prompt_target_group = serializers.BooleanField(required=False)
    target_group = serializers.CharField(required=False, allow_blank=True, max_length=64)
    forks = serializers.IntegerField(
        label=_('Forks'), min_value=1, max_value=MAX_FORKS, required=False, allow_null=True,
        help_text=_('How many hosts run in parallel; empty uses the Ansible default (5)'),
    )
    check = serializers.BooleanField(
        label=_('Dry run'), required=False,
        help_text=_('Run in check mode: report what would change without changing anything'),
    )
    diff = serializers.BooleanField(
        label=_('Show diff'), required=False, help_text=_('Show the changes made to files and templates'),
    )
    tags = serializers.ListField(
        label=_('Tags'), required=False, max_length=MAX_TAGS,
        child=serializers.CharField(max_length=64, validators=[RegexValidator(TAG_PATTERN)]),
        help_text=_('Only run tasks with these tags (playbooks only)'),
    )
    skip_tags = serializers.ListField(
        label=_('Skip tags'), required=False, max_length=MAX_TAGS,
        child=serializers.CharField(max_length=64, validators=[RegexValidator(TAG_PATTERN)]),
        help_text=_('Skip tasks with these tags (playbooks only)'),
    )
    limit = serializers.ListField(
        label=_('Limit hosts'), required=False, max_length=MAX_LIMIT_PATTERNS,
        child=serializers.CharField(max_length=255, allow_blank=True),
        help_text=_('Only run on the job hosts whose name or address matches, or on target groups (@web); '
                    '* and ? are wildcards'),
    )
    verbosity = serializers.IntegerField(
        label=_('Verbosity'), min_value=0, max_value=MAX_VERBOSITY, required=False,
        help_text=_('Ansible log detail, 0 to 4 (-v to -vvvv)'),
    )


def clean_run_options(options: dict | None, job_type: str) -> dict[str, Any]:
    """Validated options reduced to the ones that apply to the job type and differ
    from the defaults, so stored options stay small and comparable."""
    if job_type not in RUN_OPTION_JOB_TYPES or not options:
        return {}
    serializer = RunOptionsSerializer(data=options)
    serializer.is_valid(raise_exception=True)
    data = dict(serializer.validated_data)
    cleaned: dict[str, Any] = {}
    if data.get('prompt_target_group'):
        cleaned['prompt_target_group'] = True
    if data.get('target_group'):
        cleaned['target_group'] = data['target_group']
    if data.get('forks'):
        cleaned['forks'] = data['forks']
    for key in ('check', 'diff'):
        if data.get(key):
            cleaned[key] = True
    if job_type == Types.playbook:
        for key in PLAYBOOK_ONLY_OPTIONS:
            values = _unique(data.get(key) or [])
            if values:
                cleaned[key] = values
    limit = _unique(item.strip() for item in data.get('limit') or [] if item.strip())
    if limit:
        cleaned['limit'] = limit
    if data.get('verbosity'):
        cleaned['verbosity'] = data['verbosity']
    return cleaned


def merge_run_options(defaults: dict | None, overrides: dict | None, job_type: str) -> dict[str, Any]:
    """Options of a run: the job defaults with the keys given at run time replaced.
    An empty list or false given at run time clears the default."""
    merged = dict(defaults or {})
    merged.pop('prompt_target_group', None)
    for key, value in (overrides or {}).items():
        if key in RUN_OPTION_KEYS:
            merged[key] = value
    return clean_run_options(merged, job_type)


def runner_kwargs(options: dict | None, job_type: str) -> dict[str, Any]:
    """ansible-runner arguments for validated options (limit and verbosity are applied
    separately). The command line only ever gets the fixed --check / --diff flags."""
    options = clean_run_options(options, job_type)
    kwargs: dict[str, Any] = {}
    if options.get('forks'):
        kwargs['forks'] = int(options['forks'])
    if job_type == Types.playbook:
        for key in PLAYBOOK_ONLY_OPTIONS:
            if options.get(key):
                kwargs[key] = ','.join(options[key])
    flags = [flag for key, flag in (('check', '--check'), ('diff', '--diff')) if options.get(key)]
    if flags:
        kwargs['cmdline'] = ' '.join(flags)
    return kwargs


def host_matches_limit(name: str, host: dict, patterns: list[str], groups: list[str] | None = None) -> bool:
    """Patterns match the host name, asset name or address; `@<pattern>` matches the
    target groups of the host (see ops.targets)."""
    jms_asset = host.get('jms_asset')
    asset = jms_asset if isinstance(jms_asset, dict) else {}
    candidates = [name, asset.get('name'), asset.get('address'), host.get('ansible_host')]
    values = [str(value).lower() for value in candidates if value]
    group_values = [str(group).lower() for group in groups or []]
    for pattern in patterns:
        if pattern.startswith(GROUP_PATTERN_PREFIX):
            pattern = pattern[len(GROUP_PATTERN_PREFIX):].lower()
            if any(fnmatch.fnmatchcase(value, pattern) for value in group_values):
                return True
        elif any(fnmatch.fnmatchcase(value, pattern.lower()) for value in values):
            return True
    return False


def limit_inventory_data(
        data: dict, patterns: list[str], *, retry_targets: dict[str, str | None] | None = None,
        target_group: str = '', confirmed: dict | None = None,
) -> tuple[dict, list[str]]:
    """The inventory without the hosts no pattern matches (also left out of the groups),
    and the names it dropped."""
    from ops.targets import group_names_of_hosts
    root = data.get('all', {})
    hosts = root.get('hosts', {}) or {}
    groups = group_names_of_hosts(data)
    kept, dropped = {}, []
    # Retry identity is independent of user-entered wildcard, address and group filters.
    asset_ids = {pk for pk in (retry_targets or {}).values() if pk}
    legacy_names = {name for name, pk in (retry_targets or {}).items() if not pk}
    for name, host in hosts.items():
        asset = (host or {}).get('jms_asset') or {}
        if confirmed is not None:
            expected = confirmed.get(str(asset.get('id')))
            if expected is None:
                dropped.append(name)
                continue
            account = host.get('jms_account') or {}
            if (expected['address'] != asset.get('address') or expected['account_id'] != account.get('id')
                    or expected['name'] != name or sorted(expected['groups']) != sorted(groups.get(name, []))):
                raise ValueError(_('The job or targets changed. Review the run again.'))
        if retry_targets is not None:
            if str(asset.get('id')) not in asset_ids and name not in legacy_names:
                dropped.append(name)
                continue
        # A selected group is an exact name, unlike a case-insensitive @pattern in a host limit.
        if target_group and target_group not in groups.get(name, []):
            dropped.append(name)
            continue
        if (patterns or (confirmed is None and retry_targets is None and not target_group)) and not host_matches_limit(
                name, host or {}, patterns, groups.get(name)):
            dropped.append(name)
        else:
            kept[name] = host
    limited = dict(data)
    limited['all'] = {**root, 'hosts': kept}
    children = root.get('children')
    if isinstance(children, dict):
        limited['all']['children'] = {
            group: {**child, 'hosts': {h: v for h, v in (child.get('hosts') or {}).items() if h in kept}}
            for group, child in children.items()
        }
    return limited, dropped


def apply_inventory_limit(
        path: str, patterns: list[str], *, retry_targets: dict[str, str | None] | None = None,
        target_group: str = '', confirmed: dict | None = None,
) -> list[str]:
    """Narrow the JSON inventory file at ``path`` to the hosts matching ``patterns``.
    Returns the dropped host names; raises when no host is left."""
    with open(path) as stream:
        data = json.load(stream)
    limited, dropped = limit_inventory_data(
        data, patterns, retry_targets=retry_targets, target_group=target_group, confirmed=confirmed,
    )
    if not limited['all']['hosts']:
        raise ValueError(_('No job host matches the host limit'))
    with open(path, 'w') as stream:
        json.dump(limited, stream, indent=4)
    os.chmod(path, 0o600)
    return dropped


def _unique(values) -> list[str]:
    seen: list[str] = []
    for value in values:
        if value not in seen:
            seen.append(value)
    return seen


class RunOptionsField(serializers.Field):
    """Run options as one JSON field, validated by ``RunOptionsSerializer``. Type-specific
    cleaning happens in the parent serializer, which knows the job type."""

    default_error_messages = {'invalid': _('Run options must be an object')}

    def __init__(self, **kwargs):
        kwargs.setdefault('required', False)
        kwargs.setdefault('allow_null', True)
        kwargs.setdefault('label', _('Run options'))
        super().__init__(**kwargs)

    def run_validation(self, data=serializers.empty):
        if data is None:
            return {}
        return super().run_validation(data)

    def to_internal_value(self, data):
        if data in (None, ''):
            return {}
        if not isinstance(data, dict):
            self.fail('invalid')
        serializer = RunOptionsSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        # Only the keys given: run-time overrides replace just those defaults.
        return dict(serializer.validated_data)

    def to_representation(self, value):
        return value or {}
