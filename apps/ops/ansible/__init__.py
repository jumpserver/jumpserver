"""Keep inventory models and job execution dependencies out of utility imports."""

from importlib import import_module
from typing import TYPE_CHECKING

from .callback import DefaultCallback, TaskLogCallback
from .exceptions import AnsibleError
from .interface import interface
from .utils import (
    escape_jinja2_syntax, get_ansible_task_log_path, neutralize_jinja2_syntax, quote_ansible_module_arg,
)

if TYPE_CHECKING:
    from .inventory import JMSInventory
    from .runners import AnsibleNativeRunner, BaseRunner
    from .runner import AdHocRunner, PlaybookRunner, SuperPlaybookRunner, UploadFileRunner

_LAZY_CLASSES = {
    'JMSInventory': '.inventory',
    'BaseRunner': '.runners',
    'AnsibleNativeRunner': '.runners',
    'AdHocRunner': '.runner',
    'PlaybookRunner': '.runner',
    'SuperPlaybookRunner': '.runner',
    'UploadFileRunner': '.runner',
}

__all__ = [
    'AnsibleError', 'DefaultCallback', 'TaskLogCallback', 'escape_jinja2_syntax',
    'get_ansible_task_log_path', 'interface', 'neutralize_jinja2_syntax', 'quote_ansible_module_arg',
    *_LAZY_CLASSES,
]


def __getattr__(name: str) -> type:
    module = _LAZY_CLASSES.get(name)
    if module is None:
        raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
    value = getattr(import_module(module, __name__), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
