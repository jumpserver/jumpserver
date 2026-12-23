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
# Retrying the failed hosts of a large execution limits the run to each of them by name.
MAX_LIMIT_PATTERNS = 1000
# Ansible tag names; commas separate tags on the command line, so they are refused.
TAG_PATTERN = r'^[\w.\-]{1,64}$'

PLAYBOOK_ONLY_OPTIONS = ('tags', 'skip_tags')
RUN_OPTION_KEYS = ('forks', 'check', 'diff', 'tags', 'skip_tags', 'limit', 'verbosity')
# Job types that run Ansible with these options; file uploads have none.
RUN_OPTION_JOB_TYPES = (Types.adhoc, Types.playbook)


class RunOptionsSerializer(serializers.Serializer):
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
        help_text=_('Only run on the job hosts whose name or address matches; * and ? are wildcards'),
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


def host_matches_limit(name: str, host: dict, patterns: list[str]) -> bool:
    jms_asset = host.get('jms_asset')
    asset = jms_asset if isinstance(jms_asset, dict) else {}
    candidates = [name, asset.get('name'), asset.get('address'), host.get('ansible_host')]
    values = [str(value).lower() for value in candidates if value]
    return any(fnmatch.fnmatchcase(value, pattern.lower()) for pattern in patterns for value in values)


def limit_inventory_data(data: dict, patterns: list[str]) -> tuple[dict, list[str]]:
    """The inventory without the hosts no pattern matches, and the names it dropped."""
    hosts = data.get('all', {}).get('hosts', {}) or {}
    kept, dropped = {}, []
    for name, host in hosts.items():
        if host_matches_limit(name, host or {}, patterns):
            kept[name] = host
        else:
            dropped.append(name)
    limited = dict(data)
    limited['all'] = {**data.get('all', {}), 'hosts': kept}
    return limited, dropped


def apply_inventory_limit(path: str, patterns: list[str]) -> list[str]:
    """Narrow the JSON inventory file at ``path`` to the hosts matching ``patterns``.
    Returns the dropped host names; raises when no host is left."""
    with open(path) as stream:
        data = json.load(stream)
    limited, dropped = limit_inventory_data(data, patterns)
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
