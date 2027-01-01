"""Map a job's parameter declarations to resources in the same workspace.

Only references and non-secret constants belong to a job revision. Resolve linked
values again in the worker, never in the execution's recorded parameters.
"""
from copy import copy
from typing import TYPE_CHECKING, Any, Iterable

from django.utils.translation import gettext as _

from ops.const import FieldType
from ops.parameters import (
    ParameterError, check_var_name, coerce_value, is_empty, prefixed, typed_default, unprefixed,
)


if TYPE_CHECKING:
    from ops.credentials import RunBindings
    from ops.models import Credential, JobTemplate, VariableSet


SOURCE_FIELDS = {
    'auto': (), 'runtime': (), 'default': (), 'variable': ('name',),
    'value': ('value',), 'credential': ('id',),
}


def input_values(groups: Iterable['VariableSet'], globals_: dict) -> dict:
    values = {prefixed(k): value for group in groups for k, value in group.resolved()[0].items()}
    values.update({prefixed(k): v for k, v in globals_.items()})
    return values


def input_rules(kind: str, rules: dict) -> dict:
    from ops.models.credential import CredentialKind
    usage = rules.get('usage', 'parameter')
    if usage == 'parameter':
        return {}
    if kind != FieldType.text:
        raise ParameterError(_('Invalid input type'))
    if usage == 'credential' and rules.get('credential_kind') in CredentialKind.values:
        return {'usage': usage, 'credential_kind': rules['credential_kind']}
    if usage == 'environment':
        return {'usage': usage}
    raise ParameterError(_('Invalid input type'))


def check_remote_name(name: str) -> str:
    from ops.credentials import check_env_name
    name = check_var_name(unprefixed(name))
    if name.upper() not in ('HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY', 'ALL_PROXY', 'FTP_PROXY'):
        check_env_name(name)
    return name


def validate_mapping(mapping: dict, definitions: list, credentials: Iterable['Credential'], values: dict,
                     periodic: bool = False) -> dict:
    """Validate the sources and return typed values for use in memory only."""
    resolved = {}
    if not isinstance(mapping, dict):
        raise ParameterError(_('Invalid input mapping'))
    available = {str(item.id): item for item in credentials}
    remaining = set(mapping)
    for var in definitions:
        name = unprefixed(var.var_name or '')
        remaining.discard(name)
        rule = mapping.get(name, {})
        if not isinstance(rule, dict):
            raise ParameterError(_('Invalid input mapping'))
        source = rule.get('source', 'auto')
        if (not isinstance(source, str) or source not in SOURCE_FIELDS
                or set(rule) - {'source', *SOURCE_FIELDS[source]}):
            raise ParameterError(_('{name}: invalid input mapping').format(name=name))
        settings = var.extra_args or {}
        usage = settings.get('usage')
        if usage == 'environment':
            check_remote_name(name)
        if usage == 'credential':
            if source == 'auto' and not var.required:
                continue
            credential = available.get(str(rule.get('id')))
            if source != 'credential' or not credential or credential.kind != settings.get('credential_kind'):
                raise ParameterError(_('{name}: select a bound credential of the requested type').format(name=name))
            continue
        if source == 'credential':
            raise ParameterError(_('{name}: invalid input mapping').format(name=name))
        if source == 'runtime':
            if periodic:
                raise ParameterError(_('{name}: scheduled jobs cannot prompt at run time').format(name=name))
            continue
        default = var.secret_default if var.type == FieldType.secret else typed_default(var)
        if source == 'variable':
            key = rule.get('name')
            if not isinstance(key, str) or key != check_var_name(key) or prefixed(key) not in values:
                raise ParameterError(_('{name}: select an available variable').format(name=name))
            value = values[prefixed(key)]
        elif source == 'value':
            if var.type == FieldType.secret or is_empty(rule.get('value')):
                raise ParameterError(_('{name}: enter a non-secret value').format(name=name))
            value = rule['value']
        elif source == 'default':
            value = default
        elif not is_empty(default):
            # Let the normal run form supply the default, including secret masking.
            continue
        else:
            value = values.get(prefixed(name))
        if is_empty(value):
            if source != 'auto' or (periodic and var.required):
                raise ParameterError(_('{name} is required').format(name=name))
            continue
        try:
            resolved[name] = coerce_value(var, value)
        except ParameterError as exc:
            raise ParameterError(f'{name}: {exc}') from exc
    if remaining:
        raise ParameterError(_('Unknown parameters: {names}').format(names=', '.join(sorted(remaining))))
    return resolved


def input_resources(job: 'JobTemplate', revisions: dict) -> tuple[dict, list[str], list[str], dict]:
    from ops.credentials import binding_ids, merge_environment_ids
    from ops.revisions import run_content
    content = run_content(revisions, 'template')
    if content is None:
        mapping = job.input_bindings
        groups, credentials = binding_ids(job)
        selected = job.inventory_credentials
        source = run_content(revisions, 'inventory')
        if source is None and job.inventory_id:
            if job.account_mode == 'inventory':
                from ops.revisions import get_revision
                revision = get_revision(job.inventory, job.inventory_revision)
                source = revision.content if revision else {}
            else:
                sets, offered = binding_ids(job.inventory)
                source = {**job.get_target_definition(), 'variable_sets': sets, 'credentials': offered}
    else:
        mapping = content.get('input_bindings') or {}
        groups, credentials = content.get('variable_sets') or [], content.get('credentials') or []
        selected = content.get('inventory_credentials') or []
        source = run_content(revisions, 'inventory')
    source = source or {}
    sets, bound = merge_environment_ids(
        (source.get('variable_sets') or [], source.get('credentials') or []), selected, groups, credentials,
    )
    inline = (content.get('targets') or {}).get('vars') if content is not None else job.target_vars
    return mapping, sets, bound, source.get('vars') or inline or {}


def prepare_inputs(job: 'JobTemplate', revisions: dict, definitions: list, bindings: 'RunBindings | None' = None) -> list:
    """Share source selection across the run form, API, scheduler, retries and worker."""
    from ops.credentials import _fetch_in_order
    from ops.models import Credential, VariableSet
    from ops.revisions import run_content
    content = run_content(revisions, 'template')
    if not definitions and not (content.get('input_bindings') if content is not None else job.input_bindings):
        return []
    mapping, sets, bound, globals_ = input_resources(job, revisions)
    if bindings is None:
        resources = _fetch_in_order(VariableSet, sets, _('Variable set'))
        credentials = _fetch_in_order(Credential, bound, _('Credential')) if any(
            (v.extra_args or {}).get('usage') == 'credential' for v in definitions
        ) else []
        if any(item.workspace_id != job.workspace_id for item in resources + credentials):
            raise ParameterError(_('Invalid input mapping'))
        values = input_values(resources, globals_)
    else:
        values = dict(bindings.variables)
        credentials = bindings.credentials
        values.update({prefixed(k): v for k, v in globals_.items()})
    resolved = validate_mapping(mapping, definitions, credentials, values)
    result = []
    for definition in definitions:
        var = copy(definition)
        name = unprefixed(var.var_name or '')
        key = prefixed(name)
        rule = mapping.get(name, {})
        source = rule.get('source', 'auto')
        usage = (var.extra_args or {}).get('usage')
        var.input_source = 'credential' if usage == 'credential' else source
        var.input_provided = name in resolved
        if source == 'runtime':
            var.default_value = var.secret_default = None
            var.required = True
        result.append(var)
        if bindings is None or usage == 'credential':
            continue
        bindings.parameter_names.add(key)
        if usage == 'environment':
            bindings.remote_names.add(check_remote_name(name))
        if key in bindings.extra_vars:
            raise ParameterError(_('{name}: invalid input mapping').format(name=name))
        if name not in resolved:
            if content is not None and var.required and not var.secret_default and is_empty(typed_default(var)):
                bindings.required.add(key)
            continue
        value = resolved[name]
        if source == 'auto':
            # Plain inventory text stays per-host. Typed values and environment
            # references need a resolved fallback when no run input was supplied.
            if usage == 'environment' or var.type not in (FieldType.text, FieldType.textarea, FieldType.secret):
                bindings.defaults[key] = value
        else:
            bindings.extra_vars[key] = value
        if var.type == FieldType.secret:
            bindings.secrets.append(value)
    return result
