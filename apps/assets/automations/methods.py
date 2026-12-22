import json
import os
from functools import partial
from threading import Lock
from typing import TYPE_CHECKING

from django.core.exceptions import ValidationError
from django.utils.translation import gettext as _

from common.utils.yml import yaml_load_with_i18n

if TYPE_CHECKING:
    from rest_framework.serializers import Serializer

_serializer_lock = Lock()


def is_ignored_pkg_path(path):
    parts = os.path.normpath(path).split(os.sep)
    for part in parts:
        if not part:
            continue
        if part == '__MACOSX' or part.startswith('._'):
            return True
    return False


def check_platform_method(manifest, manifest_path):
    required_keys = ['category', 'method', 'name', 'id', 'type']
    less_key = set(required_keys) - set(manifest.keys())
    if less_key:
        raise ValueError("Manifest missing keys: {}, {}".format(less_key, manifest_path))
    if not isinstance(manifest['type'], list):
        raise ValueError("Manifest type must be a list: {}".format(manifest_path))
    return True


def check_platform_methods(methods):
    ids = [m['id'] for m in methods]
    for i, _id in enumerate(ids):
        if _id in ids[i + 1:]:
            raise ValueError("Duplicate id: {}".format(_id))


def automation_params_serializer(method: dict) -> 'type[Serializer] | None':
    """Build once per localized manifest. A package reload replaces the manifest."""
    if 'params_serializer' in method:
        return method['params_serializer']
    params = method.get('params')
    if not params:
        return None

    from common.serializers.dynamic import create_serializer_class

    with _serializer_lock:
        if 'params_serializer' not in method:
            name = method['id'].title().replace('_', '') + 'Serializer'
            method['params_serializer'] = create_serializer_class(name, params)
        return method['params_serializer']


def validate_automation_choices(serializer: 'Serializer', data: object) -> None:
    """Check explicit choices without normalizing legacy parameters or applying defaults."""
    from rest_framework import serializers

    for name, field in serializer.fields.items():
        if not isinstance(field, serializers.ChoiceField):
            continue
        if not isinstance(data, dict):
            raise ValidationError(_('Invalid value.'))
        if name not in data:
            continue
        try:
            field.run_validation(data[name])
        except serializers.ValidationError:
            # Inventory errors are logged. Do not echo the supplied value.
            raise ValidationError(_('Invalid choice: {}').format(name)) from None


def validate_automation_params(value: object) -> None:
    """Validate per-method overrides submitted through automation JSON fields."""
    from rest_framework import serializers

    from assets.const import AllTypes

    if not isinstance(value, dict) or not value:
        return
    for method in AllTypes.get_automation_methods():
        method_id = method['id']
        if method_id not in value:
            continue
        serializer = automation_params_serializer(method)
        if serializer is not None:
            try:
                validate_automation_choices(serializer(), value[method_id])
            except ValidationError as exc:
                raise serializers.ValidationError({method_id: exc.messages}) from exc


def get_platform_automation_methods(path: str | os.PathLike[str], lang: str | None = None) -> list[dict]:
    methods = []
    if not os.path.isdir(path):
        return methods
    for root, dirs, files in os.walk(path, topdown=False):
        dirs[:] = [d for d in dirs if not is_ignored_pkg_path(d)]
        for name in files:
            path = os.path.join(root, name)
            if is_ignored_pkg_path(path):
                continue
            if not path.endswith('manifest.yml'):
                continue

            with open(path, 'r', encoding='utf8') as f:
                manifest = yaml_load_with_i18n(f, lang=lang)
                check_platform_method(manifest, path)
                manifest['dir'] = os.path.dirname(path)
                manifest.pop('params_serializer', None)
            methods.append(manifest)

    check_platform_methods(methods)
    return methods


def filter_key(manifest, attr, value):
    manifest_value = manifest.get(attr, '')
    if isinstance(manifest_value, str):
        manifest_value = [manifest_value]
    return value in manifest_value or 'all' in manifest_value


def filter_platform_methods(category, tp_name, method=None, methods=None):
    methods = platform_automation_methods if methods is None else methods
    if category:
        methods = filter(partial(filter_key, attr='category', value=category), methods)
    if tp_name:
        methods = filter(partial(filter_key, attr='type', value=tp_name), methods)
    if method:
        methods = filter(lambda x: x['method'] == method, methods)
    return methods


def sorted_methods(methods):
    return sorted(methods, key=lambda x: x.get('priority', 10))


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
platform_automation_methods = get_platform_automation_methods(BASE_DIR)

if __name__ == '__main__':
    print(json.dumps(platform_automation_methods, indent=4))
