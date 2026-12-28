"""Declarative entry and input definitions shared by Git sync and ZIP import."""
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from django.utils.translation import gettext as _

from ops.const import FieldType
from ops.job_inputs import check_remote_name
from ops.models import Variable
from ops.parameters import ParameterError, check_definition, check_var_name, stored_default, unprefixed
from ops.playbook_entry import PlaybookEntryError, check_entry_name, check_script_name, project_entries

MANIFEST_PATH = '.jumpserver/manifest.json'
MAX_BYTES = 256 * 1024


class ManifestError(ValueError):
    pass


@dataclass(frozen=True)
class ProjectManifest:
    kind: str
    entry: str
    name: str
    description: str
    parameters: list[dict]

    @property
    def metadata(self) -> dict:
        return {'version': 1, 'name': self.name, 'description': self.description}


def _unique_object(pairs: list[tuple[str, Any]]) -> dict:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ManifestError(_('Duplicate JSON field'))
    return data


def _text(data: dict, key: str, limit: int, default: str = '') -> str:
    value = data.get(key, default)
    if not isinstance(value, str) or len(value) > limit or '\x00' in value:
        raise ManifestError(_('Invalid field: {}').format(key))
    return value.strip()


def _parameter(item: Any) -> dict:
    keys = {'name', 'label', 'type', 'required', 'default', 'options', 'usage', 'credential_kind',
            'description', 'group'}
    if not isinstance(item, dict) or set(item) - keys:
        raise ManifestError(_('Invalid parameter definition'))
    name = check_var_name(unprefixed(_text(item, 'name', 64)))
    if name != unprefixed(name):
        raise ManifestError(_('Invalid parameter name'))
    kind = _text(item, 'type', 32, 'text')
    usage = _text(item, 'usage', 32, 'parameter')
    required = item.get('required', False)
    if kind not in FieldType.values or not isinstance(required, bool):
        raise ManifestError(_('Invalid parameter type or required flag'))
    rules: dict[str, Any] = {'usage': usage}
    if usage == 'environment':
        check_remote_name(name)
    if usage == 'credential':
        rules['credential_kind'] = _text(item, 'credential_kind', 64)
    elif 'credential_kind' in item:
        raise ManifestError(_('Only credential parameters accept credential_kind'))
    if (kind == FieldType.secret or usage == 'credential') and 'default' in item:
        raise ManifestError(_('Secret and credential defaults cannot be stored in a manifest'))
    if 'options' in item:
        options = item['options']
        if kind not in (FieldType.select, FieldType.multi_select) or not isinstance(options, list):
            raise ManifestError(_('Invalid options'))
        for option in options:
            if not isinstance(option, str) or not option.strip() or any(c in option for c in ('\n', '\r', '\x00')):
                raise ManifestError(_('Invalid options'))
        rules['options'] = options
    extra = check_definition(kind, rules)
    default = stored_default(Variable(type=kind, extra_args=extra), item.get('default'))
    if len(default) > 2048 or '\x00' in default:
        raise ManifestError(_('Invalid default value'))
    return {
        'var_name': name, 'name': _text(item, 'label', 1024) or name, 'type': kind,
        'required': required, 'default_value': default, 'extra_args': extra,
        'tips': _text(item, 'description', 1024), 'group': _text(item, 'group', 128),
    }


def _parse(data: Any, root: str) -> ProjectManifest:
    if not isinstance(data, dict) or set(data) - {'version', 'kind', 'entry', 'parameters', 'name', 'description'}:
        raise ManifestError(_('Invalid project manifest'))
    if type(data.get('version')) is not int or data['version'] != 1:
        raise ManifestError(_('Unsupported manifest version'))
    kind = data.get('kind')
    if kind not in ('script', 'playbook'):
        raise ManifestError(_('Invalid project type'))
    entry = _text(data, 'entry', 128)
    if entry:
        (check_script_name if kind == 'script' else check_entry_name)(entry)
    default, entries = project_entries(root, kind, entry)
    if not default or not any(e['name'] == default for e in entries):
        raise ManifestError(_('Choose an existing entry file'))
    items = data.get('parameters', [])
    if not isinstance(items, list):
        raise ManifestError(_('Expected an array of parameters'))
    parameters = []
    names = set()
    for index, item in enumerate(items):
        try:
            param = _parameter(item)
            if param['var_name'] in names:
                raise ManifestError(_('Duplicate parameter name'))
            names.add(param['var_name'])
            parameters.append(param)
        except (ParameterError, ManifestError) as exc:
            raise ManifestError(f'parameters[{index}]: {exc}') from exc
    return ProjectManifest(kind, default, _text(data, 'name', 128), _text(data, 'description', 1024), parameters)


def read_manifest(root: str) -> ProjectManifest | None:
    path = Path(root, MANIFEST_PATH)
    try:
        if path.parent.is_symlink() or path.is_symlink():
            raise ManifestError(_('Invalid manifest path'))
        if not path.exists():
            return None
        if not path.is_file() or path.stat().st_size > MAX_BYTES:
            raise ManifestError(_('Invalid manifest file or size'))
        data = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=_unique_object)
        return _parse(data, root)
    except (ManifestError, PlaybookEntryError) as exc:
        raise ManifestError(f'{MANIFEST_PATH}: {exc}') from exc
    except (OSError, ValueError, RecursionError, OverflowError) as exc:
        raise ManifestError(f'{MANIFEST_PATH}: ' + _('Invalid JSON file')) from exc
