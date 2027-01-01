"""Targets of job templates and inventories: the definition, its evaluation, and the
structure it gives the generated Ansible inventory.

A target definition, shared by inventories and the inline targets of job templates::

    {'assets': [id], 'nodes': [id], 'default_account': 'ops',
     'ranges': [{'kind': 'labels', 'ids': [id], 'account': 'ops', 'group': 'web'}],
     'groups': [{'name': 'web', 'assets': [id], 'nodes': [id],
                 'selector': {'nodes': [id], 'labels': [id], 'platforms': [id]},
                 'vars': {'http_port': '8080'}}],
     'vars': {'ntp_server': '10.0.0.1'}}

A named range contributes its members to that group. Legacy group assets, nodes and
selector matches are combined with those members. A selector matches active assets
under one of its nodes, with all its labels and one of its platforms. Empty criteria do not filter, and
a selector without criteria matches nothing. Selectors only look at the assets the job
may use: the asset pool of a team workspace (grants for the requested action), the
user's permitted assets otherwise. Static assets and nodes are taken as given; hosts the
job may not use are excluded when the inventory is built, with the reason, as before.

Variables follow the parameter rules (no ansible_ names, the jms_ prefix is added) and
hold literal text, numbers or booleans. They are not secret: they are part of
revisions; secrets belong in variable sets or credentials. In the generated inventory
the bound variable sets and then the global target vars go to `all.vars`, group vars
to `all.children.<group>.vars`; parameters and credential extra vars stay extra vars.
So the precedence, lowest first, is: variable sets < global target vars < group vars <
parameters (defaults < schedule presets < run input). Parameters left empty do not hide
an inventory value. Being inventory variables, variable sets and target vars rank below
play vars and the project's group_vars/ files (Ansible's order). A host in several
groups that set one variable gets the value of the group whose name sorts last.

Ad hoc commands substitute `{{ jms_x }}` before Ansible runs (never Jinja), so a
variable an ad hoc command uses must have one value on every target host.
"""
import re
import tempfile
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Iterable

from django.contrib.contenttypes.models import ContentType
from django.utils.translation import gettext as _
from rest_framework.exceptions import ValidationError

from ops.ansible.utils import escape_jinja2_syntax
from ops.parameters import prefixed

if TYPE_CHECKING:
    from assets.models import Asset
    from ops.models.job import JMSPermedInventory
    from users.models import User
    from workspaces.models import Workspace

__all__ = [
    'TargetError', 'GROUP_NAME_RE', 'RESERVED_GROUP_NAMES', 'empty_definition', 'clean_definition',
    'normalize_definition', 'canonical_definition', 'canonical', 'is_empty_definition', 'definition_refs', 'TargetGroup', 'TargetPlan',
    'clean_ranges', 'evaluate_targets', 'inventory_account_options', 'match_inventory_accounts', 'unavailable_inventory_accounts',
    'quick_account_options', 'match_account_order', 'snapshot_inventory', 'structure_inventory',
    'group_names_of_hosts', 'preview_targets', 'definition_var_names',
]

GROUP_NAME_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,63}$')
RESERVED_GROUP_NAMES = frozenset({'all', 'ungrouped'})
MAX_GROUPS = 50
MAX_REFERENCES = 10000
MAX_VARS = 200
VALUE_MAX_LENGTH = 65536
PREVIEW_MAX_HOSTS = 2000
SELECTOR_KEYS = ('nodes', 'labels', 'platforms')


class TargetError(ValidationError):
    pass


def empty_definition() -> dict:
    return {'assets': [], 'nodes': [], 'groups': [], 'vars': {}}


# ---------------------------------------------------------------- definition


def canonical(value: Any) -> Any:
    """`value` with the keys of every dict sorted, so its JSON has one spelling."""
    if isinstance(value, dict):
        return {key: canonical(value[key]) for key in sorted(value, key=str)}
    if isinstance(value, (list, tuple)):
        return [canonical(item) for item in value]
    return value


def canonical_definition(definition: dict) -> dict:
    """The one spelling of a (cleaned) definition: keys in a fixed order, ids sorted and
    once, groups by name and vars by name. Group order carries no meaning: Ansible merges
    the vars of sibling groups by group name. Equal definitions get equal JSON, so revision
    hashes and diffs do not depend on how a client or the database ordered them."""
    def ids(values: Any) -> list:
        values = set(values or [])
        try:
            return sorted(values)
        except TypeError:
            return sorted(values, key=str)

    def sorted_vars(values: Any) -> dict:
        return {key: (values or {})[key] for key in sorted(values or {}, key=str)}

    groups = []
    for group in sorted(definition.get('groups') or [], key=lambda g: str(g.get('name') or '')):
        selector = group.get('selector') or {}
        groups.append({
            'name': group.get('name') or '',
            'assets': ids(group.get('assets')),
            'nodes': ids(group.get('nodes')),
            'selector': {key: ids(selector[key]) for key in SELECTOR_KEYS if selector.get(key)},
            'vars': sorted_vars(group.get('vars')),
        })
    return {
        **({'default_account': definition['default_account']} if 'default_account' in definition else {}),
        **({'ranges': definition['ranges']} if definition.get('ranges') else {}),
        'assets': ids(definition.get('assets')),
        'nodes': ids(definition.get('nodes')),
        'groups': groups,
        'vars': sorted_vars(definition.get('vars')),
    }


def _uuid_list(value: Any, errors: dict, key: str) -> list[str]:
    if value in (None, ''):
        return []
    if not isinstance(value, (list, tuple)):
        errors[key] = _('Enter a list')
        return []
    result = set()
    for item in value:
        if isinstance(item, dict):
            item = item.get('id') or item.get('pk')
        try:
            result.add(str(uuid.UUID(str(item))))
        except (TypeError, ValueError, AttributeError):
            errors[key] = _('Invalid id: {id}').format(id=item)
    return sorted(result)


def _int_list(value: Any, errors: dict, key: str) -> list[int]:
    if value in (None, ''):
        return []
    if not isinstance(value, (list, tuple)):
        errors[key] = _('Enter a list')
        return []
    result = set()
    for item in value:
        if isinstance(item, dict):
            item = item.get('id') or item.get('pk')
        try:
            if item is None:
                raise TypeError
            result.add(int(item))
        except (TypeError, ValueError):
            errors[key] = _('Invalid id: {id}').format(id=item)
    return sorted(result)


def _clean_vars(value: Any, errors: dict, key: str) -> dict:
    """`{name: value}` (or `[{name, value}]`, the variable set format) of literal values."""
    if value in (None, ''):
        return {}
    if isinstance(value, list):
        pairs = []
        for item in value:
            if not isinstance(item, dict):
                errors[key] = _('Invalid variables')
                return {}
            pairs.append((item.get('name'), item.get('value')))
    elif isinstance(value, dict):
        pairs = list(value.items())
    else:
        errors[key] = _('Invalid variables')
        return {}
    if len(pairs) > MAX_VARS:
        errors[key] = _('Add at most {count} variables').format(count=MAX_VARS)
        return {}
    from ops.credentials import BindingError, check_binding_var_name
    result: dict[str, Any] = {}
    seen: set[str] = set()
    problems: dict[str, str] = {}
    for name, item in pairs:
        name = str(name or '').strip()
        try:
            name = check_binding_var_name(name)
        except BindingError as e:
            problems[name or '-'] = str(e)
            continue
        if prefixed(name) in seen:
            problems[name] = _('{name} is set twice').format(name=name)
            continue
        seen.add(prefixed(name))
        if item is None:
            item = ''
        if isinstance(item, dict) and 'value' in item:
            item = item['value']
        if not isinstance(item, (str, int, float, bool)):
            problems[name] = _('Enter text')
            continue
        if isinstance(item, str) and len(item) > VALUE_MAX_LENGTH:
            problems[name] = _('The value is longer than {count} characters').format(count=VALUE_MAX_LENGTH)
            continue
        result[name] = item
    if problems:
        errors[key] = problems
    return result



def _clean_selector(value: Any, errors: dict, key: str) -> dict:
    if value in (None, ''):
        return {}
    if not isinstance(value, dict):
        errors[key] = _('Invalid selector')
        return {}
    unknown = set(value) - set(SELECTOR_KEYS)
    if unknown:
        errors[key] = _('Unknown selector keys: {keys}').format(keys=', '.join(sorted(str(k) for k in unknown)))
    selector = {
        'nodes': _uuid_list(value.get('nodes'), errors, f'{key}.nodes'),
        'labels': _uuid_list(value.get('labels'), errors, f'{key}.labels'),
        'platforms': _int_list(value.get('platforms'), errors, f'{key}.platforms'),
    }
    return {k: v for k, v in selector.items() if v}


def clean_ranges(value: Any, *, overrides: bool = False) -> list[dict]:
    """Ordered ranges. Overrides select accounts only and never add targets."""
    if not isinstance(value, list):
        raise TargetError({'ranges': _('Enter a list')})
    # A direct asset can have its own username without consuming a dynamic rule slot.
    if len(value) > MAX_GROUPS:
        single_assets = sum(
            1 for row in value if isinstance(row, dict) and row.get('kind') == 'assets'
            and isinstance(row.get('ids'), list) and len(row['ids']) == 1
        )
        if overrides or len(value) - single_assets > MAX_GROUPS or single_assets > MAX_REFERENCES:
            raise TargetError({'ranges': _('Add at most {count} groups').format(count=MAX_GROUPS)})
    result = []
    errors: dict = {}
    for i, item in enumerate(value):
        path = f'ranges.{i}'
        if not isinstance(item, dict):
            raise TargetError({path: _('Invalid selector')})
        kind = item.get('kind')
        allowed = {'kind', 'account'}
        if not overrides:
            allowed.add('group')
        row: dict[str, Any] = {'kind': kind}
        if kind == 'assets' and 'required' in item:
            allowed.add('required')
            if not isinstance(item['required'], bool):
                errors[path] = _('Invalid targets')
            elif item['required']:
                row['required'] = True
        if kind == 'selector' and not overrides:
            allowed.add('selector')
            row['selector'] = _clean_selector(item.get('selector'), errors, path)
            if not row['selector']:
                errors[path] = _('Invalid selector')
        elif kind in ('assets', 'nodes', 'labels'):
            allowed.add('ids')
            row['ids'] = _uuid_list(item.get('ids'), errors, path)
            if not row['ids']:
                errors[path] = _('Invalid targets')
        else:
            raise TargetError({path: _('Invalid selector')})
        if set(item) - allowed:
            raise TargetError({path: _('Invalid selector')})
        account = item.get('account', '')
        if not isinstance(account, str) or len(account) > 128 or any(
                char in account for char in (',', '\n', '\r', '\x00')) or (overrides and not account.strip()):
            errors[path] = _('Invalid targets')
            continue
        row['account'] = account.strip()
        group = item.get('group', '')
        if not isinstance(group, str):
            errors[path] = _('Invalid group')
        elif group.strip():
            row['group'] = group.strip()
        result.append(row)
    if errors:
        raise TargetError(errors)
    if overrides:
        _check_references({'ranges': result}, True)
    return result


def clean_definition(data: Any, *, check_references: bool = True) -> dict:
    """The normalized definition, or TargetError with errors by path (`groups.0.name`).
    With `check_references`, referenced assets, nodes, labels and platforms must exist
    (in the current organization)."""
    if data in (None, ''):
        data = {}
    if not isinstance(data, dict):
        raise TargetError({'targets': _('Invalid targets')})
    errors: dict[str, Any] = {}
    unknown = set(data) - {'assets', 'nodes', 'groups', 'vars', 'ranges', 'default_account'}
    if unknown:
        errors['targets'] = _('Unknown keys: {keys}').format(keys=', '.join(sorted(str(k) for k in unknown)))
    definition = {
        'assets': _uuid_list(data.get('assets'), errors, 'assets'),
        'nodes': _uuid_list(data.get('nodes'), errors, 'nodes'),
        'groups': [],
        'vars': _clean_vars(data.get('vars'), errors, 'vars'),
    }
    if 'default_account' in data:
        defaults = data['default_account']
        values = defaults if isinstance(defaults, list) else [defaults]
        if any(not isinstance(name, str) or len(name) > 128 or any(c in name for c in ',\n\r\x00')
               or (isinstance(defaults, list) and not name.strip()) for name in values):
            errors['default_account'] = _('Invalid targets')
        else:
            names_in_order = list(dict.fromkeys(name.strip() for name in values if name.strip()))
            if names_in_order:
                # Keep the existing spelling (and revision hash) for a single username.
                definition['default_account'] = names_in_order[0] if len(names_in_order) == 1 else names_in_order
    if 'ranges' in data:
        definition['ranges'] = clean_ranges(data['ranges'])
    groups = data.get('groups') or []
    if not isinstance(groups, list):
        errors['groups'] = _('Enter a list')
        groups = []
    # Named ranges share a group, even when there are no group variables.
    declared = {str(g.get('name') or '').strip() for g in groups if isinstance(g, dict)}
    referenced = dict.fromkeys(r['group'] for r in definition.get('ranges', []) if r.get('group'))
    groups = groups + [{'name': name} for name in referenced if name not in declared]
    if len(groups) > MAX_GROUPS:
        errors['groups'] = _('Add at most {count} groups').format(count=MAX_GROUPS)
        groups = []
    names: set[str] = set()
    for i, group in enumerate(groups):
        path = f'groups.{i}'
        if not isinstance(group, dict):
            errors[path] = _('Invalid group')
            continue
        unknown = set(group) - {'name', 'assets', 'nodes', 'selector', 'vars'}
        if unknown:
            errors[path] = _('Unknown keys: {keys}').format(keys=', '.join(sorted(str(k) for k in unknown)))
        name = str(group.get('name') or '').strip()
        if not GROUP_NAME_RE.match(name):
            errors[f'{path}.name'] = _(
                'Use letters, digits and underscores, starting with a letter or underscore (at most 64)')
        elif name.lower() in RESERVED_GROUP_NAMES:
            errors[f'{path}.name'] = _('{name} is a group of Ansible').format(name=name)
        elif name in names:
            errors[f'{path}.name'] = _('{name} is used twice').format(name=name)
        names.add(name)
        definition['groups'].append({
            'name': name,
            'assets': _uuid_list(group.get('assets'), errors, f'{path}.assets'),
            'nodes': _uuid_list(group.get('nodes'), errors, f'{path}.nodes'),
            'selector': _clean_selector(group.get('selector'), errors, f'{path}.selector'),
            'vars': _clean_vars(group.get('vars'), errors, f'{path}.vars'),
        })
    if errors:
        raise TargetError(errors)
    _check_references(definition, check_references)
    return canonical_definition(definition)


def _check_references(definition: dict, check_references: bool) -> None:
    refs = _collect_ids(definition)
    if sum(len(v) for v in refs.values()) > MAX_REFERENCES:
        raise TargetError({'targets': _('Reference at most {count} assets, nodes, labels and platforms').format(
            count=MAX_REFERENCES)})
    if check_references:
        missing = _missing_references(refs)
        if missing:
            labels = {
                'assets': _('Assets'), 'nodes': _('Nodes'), 'labels': _('Tags'), 'platforms': _('Platforms'),
            }
            raise TargetError({'targets': '; '.join(
                _('{kind} not found: {ids}').format(kind=labels[kind], ids=', '.join(str(i) for i in ids[:10]))
                for kind, ids in missing.items()
            )})


def normalize_definition(data: Any) -> dict:
    """A stored definition in the normalized form, dropping what is invalid (stored data
    was validated when saved; this only guards against hand edits)."""
    try:
        return clean_definition(data, check_references=False)
    except ValidationError:
        if not isinstance(data, dict):
            return empty_definition()
        result = empty_definition()
        if data.get('ranges'):
            result['ranges'] = clean_ranges(data['ranges'])
        for key in ('assets', 'nodes'):
            result[key] = _uuid_list(data.get(key), {}, key)
        result['vars'] = _clean_vars(data.get('vars'), {}, 'vars')
        for group in data.get('groups') or []:
            if not isinstance(group, dict) or not GROUP_NAME_RE.match(str(group.get('name') or '')):
                continue
            if str(group['name']).lower() in RESERVED_GROUP_NAMES:
                continue
            if any(g['name'] == group['name'] for g in result['groups']):
                continue
            result['groups'].append({
                'name': str(group['name']),
                'assets': _uuid_list(group.get('assets'), {}, 'assets'),
                'nodes': _uuid_list(group.get('nodes'), {}, 'nodes'),
                'selector': _clean_selector(group.get('selector'), {}, 'selector'),
                'vars': _clean_vars(group.get('vars'), {}, 'vars'),
            })
        return canonical_definition(result)


def is_empty_definition(definition: dict | None) -> bool:
    definition = definition or {}
    return not any(definition.get(key) for key in ('assets', 'nodes', 'ranges', 'groups', 'vars'))


def definition_var_names(definition: dict | None) -> set[str]:
    """Prefixed names of every variable a definition sets (global and group vars)."""
    definition = definition or {}
    names = {prefixed(name) for name in (definition.get('vars') or {})}
    for group in definition.get('groups') or []:
        names.update(prefixed(name) for name in (group.get('vars') or {}))
    return names


def _collect_ids(definition: dict) -> dict[str, list]:
    assets = set(definition.get('assets') or [])
    nodes = set(definition.get('nodes') or [])
    labels: set[str] = set()
    platforms: set[int] = set()

    def collect_selector(selector: dict) -> None:
        nodes.update(selector.get('nodes') or [])
        labels.update(selector.get('labels') or [])
        platforms.update(selector.get('platforms') or [])

    for item in definition.get('ranges', []):
        if item['kind'] == 'selector':
            collect_selector(item['selector'])
        else:
            {'assets': assets, 'nodes': nodes, 'labels': labels}[item['kind']].update(item['ids'])
    for group in definition.get('groups') or []:
        assets.update(group.get('assets') or [])
        nodes.update(group.get('nodes') or [])
        collect_selector(group.get('selector') or {})
    return {
        'assets': sorted(assets), 'nodes': sorted(nodes), 'labels': sorted(labels), 'platforms': sorted(platforms),
    }


def _found_ids(refs: dict[str, list]) -> dict[str, dict]:
    from assets.models import Asset, Node, Platform
    from labels.models import Label
    found: dict[str, dict] = {'assets': {}, 'nodes': {}, 'labels': {}, 'platforms': {}}
    if refs['assets']:
        for pk, name, address in Asset.objects.filter(id__in=refs['assets']).values_list('id', 'name', 'address'):
            found['assets'][str(pk)] = {'id': str(pk), 'name': name, 'address': address}
    if refs['nodes']:
        for node in Node.objects.filter(id__in=refs['nodes']):
            found['nodes'][str(node.id)] = {'id': str(node.id), 'name': node.full_value}
    if refs['labels']:
        for pk, name, value in Label.objects.filter(id__in=refs['labels']).values_list('id', 'name', 'value'):
            found['labels'][str(pk)] = {'id': str(pk), 'name': f'{name}:{value}'}
    if refs['platforms']:
        for pk, name in Platform.objects.filter(id__in=refs['platforms']).values_list('id', 'name'):
            found['platforms'][str(pk)] = {'id': pk, 'name': name}
    return found


def _missing_references(refs: dict[str, list]) -> dict[str, list]:
    found = _found_ids(refs)
    missing = {}
    for kind, ids in refs.items():
        absent = [i for i in ids if str(i) not in found[kind]]
        if absent:
            missing[kind] = absent
    return missing


def definition_refs(definition: dict | None) -> dict[str, dict]:
    """Names of what a definition references, by kind and id (for display); ids that no
    longer exist are left out."""
    return _found_ids(_collect_ids(normalize_definition(definition)))


# ---------------------------------------------------------------- evaluation


@dataclass
class TargetGroup:
    name: str
    asset_ids: list[uuid.UUID] = field(default_factory=list)
    vars: dict[str, Any] = field(default_factory=dict)


@dataclass
class TargetPlan:
    """What a definition selects: the assets to build hosts for (ungrouped and grouped,
    each once), the groups with their assets, and the prefixed variables."""
    asset_ids: list[uuid.UUID] = field(default_factory=list)
    groups: list[TargetGroup] = field(default_factory=list)
    vars: dict[str, Any] = field(default_factory=dict)
    missing: dict[str, list] = field(default_factory=dict)
    accounts: dict[str, str] = field(default_factory=dict)
    default_accounts: list[str] = field(default_factory=list)
    required_ids: set[str] = field(default_factory=set)
    sources: dict[str, list[str]] = field(default_factory=dict)

    def host_info(self, asset_id: Any) -> dict:
        key = str(asset_id)
        return {'required': key in self.required_ids, 'sources': self.sources.get(key, [])}

    def required_error(self, runnable: Iterable[Any], excluded: Iterable[dict]) -> str:
        if not self.required_ids:
            return ''
        unavailable = self.required_ids.difference(str(pk) for pk in runnable)
        if not unavailable:
            return ''
        reasons = {str(item.get('asset_id')): item for item in excluded}
        # Inactive assets never enter the generated inventory.
        from assets.models import Asset
        display_ids = sorted(unavailable)[:5]
        unresolved = (set(display_ids) - reasons.keys()).intersection(map(str, self.asset_ids))
        for asset in Asset.objects.filter(pk__in=unresolved, is_active=False):
            reasons[str(asset.pk)] = {'name': asset.name, 'error': _('The asset is inactive')}
        details = []
        for pk in display_ids:
            item = reasons.get(pk) or {}
            name = item.get('name') or pk
            reason = _('Asset not found') if pk in self.missing.get('assets', []) else item.get('error')
            details.append(f'{name} ({reason})' if reason else name)
        if len(unavailable) > len(details):
            details.append('…')
        return _('Required assets unavailable. Execution blocked. {assets}').format(assets=', '.join(details))

    @property
    def assets(self) -> list['Asset']:
        from assets.models import Asset
        by_id: dict[Any, Asset] = {asset.id: asset for asset in Asset.objects.filter(id__in=self.asset_ids)}
        return [by_id[pk] for pk in self.asset_ids if pk in by_id]

    @property
    def var_names(self) -> set[str]:
        names = set(self.vars)
        for group in self.groups:
            names.update(group.vars)
        return names

    @property
    def group_var_names(self) -> set[str]:
        return {name for group in self.groups for name in group.vars}

    def groups_of(self, asset_id: Any) -> list[str]:
        return [group.name for group in self.groups if asset_id in group.asset_ids]

    def host_vars(self, asset_id: Any, base: dict | None = None) -> dict[str, Any]:
        """The inventory variables a host gets: `base` (variable sets), the global target
        vars, then its groups' vars by group name (Ansible merges sibling groups so)."""
        values = dict(base or {})
        values.update(self.vars)
        for group in sorted(self.groups, key=lambda g: g.name):
            if asset_id in group.asset_ids:
                values.update(group.vars)
        return values

    def conflicts(self) -> list[dict]:
        """Variables that several groups of one host set to different values."""
        result: dict[tuple[str, tuple[str, ...]], set] = {}
        for asset_id in self.asset_ids:
            groups = [g for g in self.groups if asset_id in g.asset_ids]
            if len(groups) < 2:
                continue
            for name in {n for g in groups for n in g.vars}:
                setters = [g for g in groups if name in g.vars]
                if len({repr(g.vars[name]) for g in setters}) > 1:
                    key = (name, tuple(sorted(g.name for g in setters)))
                    result.setdefault(key, set()).add(asset_id)
        return [
            {'var': name, 'groups': list(groups), 'winner': max(groups), 'hosts': len(assets)}
            for (name, groups), assets in sorted(result.items())
        ]


def _prefixed_vars(values: dict | None) -> dict[str, Any]:
    return {prefixed(name): value for name, value in (values or {}).items()}


class _Scope:
    """The assets a job may use, for selectors, and node expansion."""

    def __init__(self, workspace: 'Workspace | None', user: 'User | None', upload: bool) -> None:
        self.upload = upload
        self.workspace = workspace
        self.user = user
        self._pool: set | None = None

    def pool_ids(self) -> set:
        if self._pool is None:
            from workspaces.asset_pool import get_workspace_asset_accounts
            from workspaces.const import WorkspaceAssetAction
            assert self.workspace is not None
            action = WorkspaceAssetAction.upload if self.upload else WorkspaceAssetAction.execute
            self._pool = set(get_workspace_asset_accounts(self.workspace, action))
        return self._pool

    def candidates(self):
        from assets.models import Asset
        if self.workspace is not None:
            return Asset.objects.filter(id__in=list(self.pool_ids()))
        if self.user is None:
            return Asset.objects.none()
        from perms.utils import UserPermAssetUtil
        return UserPermAssetUtil(self.user).get_all_assets()

    def node_assets(self, nodes: list) -> list[uuid.UUID]:
        """Assets under the nodes: all of them in team workspaces (those outside the pool
        are excluded with the reason), the permitted ones otherwise."""
        if not nodes:
            return []
        if self.workspace is not None:
            from assets.models import Node
            return list(Node.get_nodes_all_assets(*nodes).values_list('id', flat=True))
        from ops.utils import merge_nodes_and_assets
        return [asset.id for asset in merge_nodes_and_assets(list(nodes), [], self.user)]


def _label_asset_ids(label_ids: list[str]) -> set[uuid.UUID] | None:
    from assets.models import Asset
    from labels.models import LabeledResource
    content_type = ContentType.objects.get_for_model(Asset)
    result: set[uuid.UUID] | None = None
    for label_id in label_ids:
        ids = set()
        for res_id in LabeledResource.objects.filter(label_id=label_id, res_type=content_type) \
                .values_list('res_id', flat=True):
            try:
                ids.add(uuid.UUID(str(res_id)))
            except ValueError:
                continue
        result = ids if result is None else result & ids
    return result


def evaluate_targets(
        definition: dict | None, *, workspace: 'Workspace | None', user: 'User | None',
        account_mode: str = 'inherit', account_overrides: list[dict] | None = None,
        upload: bool = False,
) -> TargetPlan:
    """Evaluate a definition: `workspace` is the team workspace whose asset pool the job
    uses, if any; otherwise selectors and nodes use the permissions of `user`."""
    from assets.models import Asset, Node
    definition = normalize_definition(definition)
    overrides = account_overrides if account_mode == 'custom' and account_overrides else []
    ranges = definition.get('ranges', [])
    refs = _collect_ids({**definition, 'ranges': ranges + overrides})
    scope = _Scope(workspace, user, upload)
    nodes = {str(n.id): n for n in Node.objects.filter(id__in=refs['nodes'])} if refs['nodes'] else {}
    known_assets = set(
        str(pk) for pk in Asset.objects.filter(id__in=refs['assets']).values_list('id', flat=True)
    ) if refs['assets'] else set()
    plan = TargetPlan(vars=_prefixed_vars(definition['vars']))
    missing_assets = [pk for pk in refs['assets'] if pk not in known_assets]
    if refs['labels']:
        from labels.models import Label
        labels = {str(pk) for pk in Label.objects.filter(id__in=refs['labels']).values_list('id', flat=True)}
        absent = [pk for pk in refs['labels'] if pk not in labels]
        if absent:
            plan.missing['labels'] = absent
    missing_nodes = [pk for pk in refs['nodes'] if pk not in nodes]
    if missing_assets:
        plan.missing['assets'] = missing_assets
    if missing_nodes:
        plan.missing['nodes'] = missing_nodes
    seen: set[uuid.UUID] = set()

    def add(ids: Iterable[uuid.UUID], source: str) -> list[uuid.UUID]:
        members = list(dict.fromkeys(ids))
        for pk in members:
            sources = plan.sources.setdefault(str(pk), [])
            if source not in sources:
                sources.append(source)
            if pk not in seen:
                seen.add(pk)
                plan.asset_ids.append(pk)
        return members

    def static(asset_ids: list[str], node_ids: list[str]) -> list[uuid.UUID]:
        ids = [uuid.UUID(pk) for pk in asset_ids if pk in known_assets]
        ids += scope.node_assets([nodes[pk] for pk in node_ids if pk in nodes])
        return ids

    def select(selector: dict) -> list[uuid.UUID]:
        if not selector:
            return []
        queryset = scope.candidates().filter(is_active=True)
        selected_nodes = [nodes[pk] for pk in selector.get('nodes') or [] if pk in nodes]
        if selector.get('nodes'):
            if not selected_nodes:
                queryset = queryset.none()
            else:
                queryset = queryset.filter(
                    id__in=Node.get_nodes_all_assets(*selected_nodes).values_list('id', flat=True))
        if selector.get('platforms'):
            queryset = queryset.filter(platform_id__in=selector['platforms'])
        matched = list(queryset.order_by('name').values_list('id', flat=True).distinct())
        if selector.get('labels'):
            labelled = _label_asset_ids(selector['labels']) or set()
            matched = [pk for pk in matched if pk in labelled]
        return matched

    def members_of(item: dict) -> list[uuid.UUID]:
        if item['kind'] == 'selector':
            return select(item['selector'])
        ids = item['ids']
        if item['kind'] == 'assets':
            return static(ids, [])
        if item['kind'] == 'nodes':
            return static([], ids)
        matched = _label_asset_ids(ids) or set()
        return list(scope.candidates().filter(id__in=matched).order_by('name').values_list('id', flat=True))

    def add_static(data: dict) -> list[uuid.UUID]:
        return add(static(data['assets'], []), 'assets') + add(static([], data['nodes']), 'nodes')

    add_static(definition)
    grouped: dict[str, list[uuid.UUID]] = {}
    asset_accounts: dict[str, str] = {}
    for item in ranges:
        members = add(members_of(item), item['kind'])
        # Keep even deleted IDs. They cannot appear among resolved members.
        if item.get('required'):
            plan.required_ids.update(item['ids'])
        if item.get('group'):
            grouped.setdefault(item['group'], []).extend(members)
        if account_mode != 'uniform' and item['account']:
            # Inventory accounts prefer explicit assets. Inline jobs retain ordered matching.
            direct = account_mode == 'inventory' and item['kind'] == 'assets'
            accounts = asset_accounts if direct else plan.accounts
            for pk in members:
                accounts.setdefault(str(pk), item['account'])
    for group in definition['groups']:
        ids = grouped.get(group['name'], [])
        ids.extend(add_static(group))
        ids.extend(add(select(group.get('selector') or {}), 'selector'))
        plan.groups.append(TargetGroup(
            name=group['name'], asset_ids=list(dict.fromkeys(ids)), vars=_prefixed_vars(group['vars']),
        ))
    # Inventory jobs use exact usernames, including for hosts added only by a group.
    # An empty username explicitly skips the host instead of falling back to job.runas.
    if account_mode == 'inventory':
        plan.accounts.update(asset_accounts)
        default = definition.get('default_account', '')
        if isinstance(default, list):
            # Resolve against the same batch of granted accounts used to build the hosts.
            plan.default_accounts = default
        else:
            for pk in plan.asset_ids:
                plan.accounts.setdefault(str(pk), default)
    # Explicit job overrides win over inventory defaults. First match wins within each list.
    for item in reversed(overrides):
        if item.get('required'):
            plan.required_ids.update(item['ids'])
        for pk in members_of(item):
            if pk in seen:
                plan.accounts[str(pk)] = item['account']
    return plan


def _account_inventory(
        plan: TargetPlan, workspace: 'Workspace | None', user: 'User',
) -> 'JMSPermedInventory':
    from ops.models.job import JMSPermedInventory
    from ops.workspace_inventory import WorkspaceInventory

    if workspace is not None:
        return WorkspaceInventory(workspace, plan.assets, [])
    return JMSPermedInventory(plan.assets, [], user=user)


def _selectable_usernames(
        inventory: 'JMSPermedInventory', plan: TargetPlan, *, workspace: 'Workspace | None',
        user: 'User', upload: bool = False,
) -> dict[uuid.UUID, list[str]]:
    """Use the same per-asset permissions and username ordering for the picker and automatic choices."""
    from ops.workspace_inventory import UPLOAD_PROTOCOLS
    from perms.const import ActionChoices
    from perms.utils.asset_perm import PermAssetAccountsBatchUtil

    available = inventory.assets_accounts_mapper
    permitted = None
    if workspace is None and available:
        permitted = PermAssetAccountsBatchUtil(user).get_permitted_account_usernames_map(
            plan.assets, ActionChoices.upload.value if upload else ActionChoices.connect.value,
            protocols_required=UPLOAD_PROTOCOLS if upload else None,
        )
    result: dict[uuid.UUID, list[str]] = {}
    for pk, accounts in available.items():
        names = {account.username for account in accounts}
        if permitted is not None:
            names.intersection_update(permitted.get(pk, []))
        result[pk] = sorted(
            name for name in names if name and name == name.strip() and len(name) <= 128
            and not any(char in name for char in (',', '\n', '\r', '\x00'))
        )
    return result


def inventory_account_options(
        asset_id: uuid.UUID, *, workspace: 'Workspace | None', user: 'User',
) -> list[str]:
    """List the selectable usernames of one asset, without the quick-run hint limit."""
    plan = TargetPlan(asset_ids=[asset_id])
    inventory = _account_inventory(plan, workspace, user)
    return _selectable_usernames(inventory, plan, workspace=workspace, user=user).get(asset_id, [])


def unavailable_inventory_accounts(
        assignments: dict[uuid.UUID, str], *, workspace: 'Workspace | None', user: 'User',
) -> list[str]:
    """Check exact assignments in one batch without building a host preview or selecting alternatives."""
    plan = TargetPlan(asset_ids=list(assignments))
    available = _account_inventory(plan, workspace, user).assets_accounts_mapper
    return [
        str(pk) for pk, name in assignments.items()
        if not any(account.username == name for account in available.get(pk, ()))
    ]


def match_inventory_accounts(
        asset_ids: list[str], usernames: list[str], *, workspace: 'Workspace | None', user: 'User',
        fallback: str = 'manual',
) -> dict[str, str]:
    """Resolve preferences only when adding assets. Saved targets contain explicit usernames."""
    plan = TargetPlan(asset_ids=[uuid.UUID(pk) for pk in asset_ids], default_accounts=usernames)
    inventory = _account_inventory(plan, workspace, user)
    choices = _selectable_usernames(inventory, plan, workspace=workspace, user=user) if fallback != 'manual' else {}
    return match_account_order(inventory, plan, fallback, choices)


def match_account_order(
        inventory: 'JMSPermedInventory', plan: TargetPlan, fallback: str, choices: dict[uuid.UUID, list[str]],
) -> dict[str, str]:
    inventory.bind_target_plan(plan)
    if fallback in ('first_privileged', 'first_available'):
        for pk in plan.asset_ids:
            if plan.accounts.get(str(pk)):
                continue
            options = choices.get(pk, [])
            if fallback == 'first_privileged':
                privileged = {a.username for a in inventory.assets_accounts_mapper.get(pk, ()) if a.privileged}
                options = [name for name in options if name in privileged]
            plan.accounts[str(pk)] = options[0] if options else ''
    return plan.accounts


def quick_account_options(
        inventory: 'JMSPermedInventory', plan: TargetPlan, *, workspace: 'Workspace | None', user: 'User', upload: bool,
) -> dict[uuid.UUID, list[str]]:
    """Restrict both preferred and fallback usernames to grants for the requested action."""
    choices = _selectable_usernames(inventory, plan, workspace=workspace, user=user, upload=upload)
    for pk, accounts in inventory.assets_accounts_mapper.items():
        allowed = set(choices.get(pk, ()))
        inventory.assets_accounts_mapper[pk] = {a for a in accounts if a.username in allowed}
    return choices


def snapshot_inventory(
        definition: dict, *, workspace: 'Workspace | None', user: 'User', previous: dict | None = None,
) -> dict:
    """Freeze legacy selections for editing or saving. Published revisions keep their original semantics."""
    from assets.models import Asset
    refs = _collect_ids(definition)
    if previous is not None:
        added = set(refs['assets']).difference(_collect_ids(previous)['assets'])
        if added and Asset.objects.filter(pk__in=added, is_active=False).exists():
            raise TargetError({'targets': _('The asset is inactive')})
    if refs['nodes'] or refs['labels'] or refs['platforms']:
        definition = _expand_inventory(definition, refs, workspace=workspace, user=user)
        refs = _collect_ids(definition)

    assigned = {}
    for row in definition.get('ranges', []):
        if not row['account']:
            continue
        for pk in row['ids']:
            if assigned.setdefault(pk, row['account']) != row['account'] and previous is not None:
                raise TargetError({'ranges': _('Invalid targets')})
    missing = [pk for pk in refs['assets'] if pk not in assigned]
    if not missing:
        return definition

    # Old clients supplied only defaults. A single legacy username was an exact assignment.
    default = definition.get('default_account', '')
    if isinstance(default, list):
        matched = match_inventory_accounts(missing, default, workspace=workspace, user=user)
    else:
        matched = {pk: default for pk in missing}
    if previous is not None and any(not matched.get(pk) for pk in missing):
        raise TargetError({'targets': _('No account available')})
    additions = [{'kind': 'assets', 'ids': [pk], 'account': matched[pk]} for pk in missing if matched.get(pk)]
    if not additions:
        return definition
    return clean_definition({
        **definition, 'assets': [pk for pk in definition['assets'] if not matched.get(pk)],
        'ranges': [*definition.get('ranges', []), *additions],
    }, check_references=False)


def _expand_inventory(
        definition: dict, refs: dict, *, workspace: 'Workspace | None', user: 'User',
) -> dict:
    # Keep inherited accounts separate from explicit assignments.
    source = {**definition, 'default_account': ''}
    plan = evaluate_targets(source, workspace=workspace, user=user, account_mode='inventory')
    candidates = _Scope(workspace, user, False).candidates().filter(is_active=True, pk__in=plan.asset_ids)
    selected = {str(pk) for pk in candidates.values_list('pk', flat=True)}
    # Never silently remove an explicitly listed (possibly required) host that lost access.
    selected.update(refs['assets'])
    groups = []
    assigned: set[str] = set()
    for group, resolved in zip(definition['groups'], plan.groups, strict=True):
        members = selected.intersection(map(str, resolved.asset_ids))
        assigned.update(members)
        groups.append({'name': group['name'], 'vars': group['vars'], 'assets': sorted(members)})
    ranges = []
    for pk in sorted(selected):
        username = plan.accounts.get(pk, '')
        if username or pk in plan.required_ids:
            ranges.append({'kind': 'assets', 'ids': [pk], 'account': username, 'required': pk in plan.required_ids})
            assigned.add(pk)
    return clean_definition({
        **definition, 'nodes': [], 'assets': sorted(selected - assigned), 'groups': groups, 'ranges': ranges,
    }, check_references=False)


# ---------------------------------------------------------------- inventory structure


def structure_inventory(data: dict, plan: TargetPlan | None, base_vars: dict | None = None) -> dict:
    """Add the groups (`all.children`) and variables (`all.vars`: `base_vars`, i.e. the
    variable sets, then the global target vars) to a generated JSON inventory. Values
    are escaped so Ansible keeps them literal."""
    root = data.setdefault('all', {})
    hosts = root.get('hosts') or {}
    all_vars = dict(base_vars or {})
    if plan is not None:
        all_vars.update(plan.vars)
    if all_vars:
        root['vars'] = escape_jinja2_syntax(all_vars)
    if plan is None or not plan.groups:
        return data
    names_by_asset: dict[str, list[str]] = {}
    for name, host in hosts.items():
        jms_asset = host.get('jms_asset') if isinstance(host, dict) else None
        if isinstance(jms_asset, dict) and jms_asset.get('id'):
            names_by_asset.setdefault(str(jms_asset['id']), []).append(name)
    children = {}
    for group in plan.groups:
        members: dict[str, dict] = {}
        for asset_id in group.asset_ids:
            for name in names_by_asset.get(str(asset_id), []):
                members[name] = {}
        child: dict[str, Any] = {'hosts': members}
        if group.vars:
            child['vars'] = escape_jinja2_syntax(group.vars)
        children[group.name] = child
    root['children'] = children
    return data


def group_names_of_hosts(data: dict) -> dict[str, list[str]]:
    """{host name: [group names]} of a JSON inventory with `all.children`."""
    result: dict[str, list[str]] = {}
    children = (data.get('all') or {}).get('children') or {}
    for group, child in children.items():
        for host in (child or {}).get('hosts') or {}:
            result.setdefault(host, []).append(group)
    return result


# ---------------------------------------------------------------- preview


def preview_targets(
        definition: dict | None, *, workspace: 'Workspace | None', user: 'User | None',
        account_policy: str = 'privileged_first', account_prefer: str = 'root,Administrator',
        module: str | None = None, account_mode: str = 'inherit', account_overrides: list[dict] | None = None,
        target_group: str = '', limit: list[str] | None = None, full: bool = False,
        retry_targets: dict[str, str | None] | None = None,
) -> dict:
    """What a run would target: hosts with their groups, and the excluded ones with the
    reason (outside the asset pool or permissions, no account, Ansible disabled...)."""
    from ops.models.job import JMSPermedInventory
    plan = evaluate_targets(definition, workspace=workspace, user=user, account_mode=account_mode,
                            account_overrides=account_overrides)
    assets = plan.assets
    if workspace is not None:
        from ops.workspace_inventory import WorkspaceInventory
        inventory: Any = WorkspaceInventory(
            workspace, assets, [], account_policy, account_prefer, module=module,
        )
    else:
        inventory = JMSPermedInventory(assets, [], account_policy, account_prefer, module=module, user=user)
    inventory.bind_target_plan(plan)
    if module:
        with tempfile.TemporaryDirectory(prefix='jms-targets-') as tmp:
            classified = inventory.get_classified_hosts(tmp)
    else:
        # Inventory membership does not depend on a runner, protocol or Ansible.
        # In particular, do not materialize secrets or private keys for this preview.
        classified = {'runnable': [], 'error': []}
        for asset in inventory.assets:
            item: dict = {'name': asset.name, 'id': asset.id, 'ip': asset.address}
            if not inventory.select_account(asset):
                item['error'] = _('No account available')
            if workspace is not None:
                inventory.pool_host_callback(item, asset=asset)
            classified['error' if item.get('error') else 'runnable'].append(item)
    active = {str(asset.id): asset for asset in inventory.assets}
    hosts, excluded = [], []
    for item in classified.get('runnable', []):
        asset_id = item.get('id')
        username = plan.accounts.get(str(asset_id), '')
        account = inventory.select_account(active[str(asset_id)]) if module and str(asset_id) in active else None
        if account:
            username = account.username
        hosts.append({
            'name': item.get('name'), 'asset_id': str(asset_id) if asset_id else None,
            'address': active[str(asset_id)].address if account else item.get('ip', ''),
            **({'account_id': str(account.pk)} if full and account else {}),
            'groups': plan.groups_of(_as_uuid(asset_id)),
            'account': username,
        })
    for item in classified.get('error', []):
        asset_id = item.get('id')
        excluded.append({
            'name': item.get('name'), 'asset_id': str(asset_id) if asset_id else None,
            'account': plan.accounts.get(str(asset_id), ''),
            'error': str(item.get('error') or ''), 'groups': plan.groups_of(_as_uuid(asset_id)),
        })
    by_id: dict[Any, Any] = {asset.id: asset for asset in assets}
    for pk in plan.asset_ids:
        if str(pk) not in active and pk in by_id:
            asset = by_id[pk]
            excluded.append({
                'name': asset.name, 'asset_id': str(pk), 'error': _('The asset is inactive'),
                'groups': plan.groups_of(pk),
            })
    for host in hosts + excluded:
        host.update(plan.host_info(host['asset_id']))
    required_error = plan.required_error((host['asset_id'] for host in hosts), excluded)
    # As in the runner, check required assets before narrowing the inventory.
    if target_group:
        hosts = [host for host in hosts if target_group in host['groups']]
        excluded = [host for host in excluded if target_group in host['groups']]
        plan.asset_ids = next((g.asset_ids for g in plan.groups if g.name == target_group), [])
    if retry_targets is not None:
        asset_ids = {pk for pk in retry_targets.values() if pk}
        names = {name for name, pk in retry_targets.items() if not pk}
        hosts = [h for h in hosts if h['asset_id'] in asset_ids or h['name'] in names]
    if limit:
        from ops.run_options import host_matches_limit
        hosts = [host for host in hosts if host_matches_limit(
            host['name'], {'jms_asset': host}, limit, host['groups'],
        )]
    groups = [{
        'name': group.name,
        'hosts': sum(1 for h in hosts if group.name in h['groups']),
        'excluded': sum(1 for h in excluded if group.name in h['groups']),
        'vars': sorted(group.vars),
    } for group in plan.groups if not target_group or group.name == target_group]
    ungrouped = sum(1 for h in hosts if not h['groups'])
    return {
        'preflight': bool(module),
        'target_group': target_group,
        'required_error': required_error,
        'total': len(hosts) + len(excluded),
        'runnable': len(hosts),
        'excluded_count': len(excluded),
        'ungrouped': ungrouped,
        'hosts': hosts if full else hosts[:PREVIEW_MAX_HOSTS],
        'excluded': excluded[:PREVIEW_MAX_HOSTS],
        'truncated': len(hosts) > PREVIEW_MAX_HOSTS or len(excluded) > PREVIEW_MAX_HOSTS,
        'groups': groups,
        'vars': sorted(plan.vars),
        'conflicts': plan.conflicts(),
        'missing': plan.missing,
    }


def _as_uuid(value: Any) -> Any:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return value
