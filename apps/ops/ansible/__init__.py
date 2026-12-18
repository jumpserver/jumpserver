# ~*~ coding: utf-8 ~*~

from typing import Any as _Any, TYPE_CHECKING as _TYPE_CHECKING

from .callback import *
from .inventory import *
from .exceptions import *
from .interface import *
from .utils import escape_jinja2_syntax, neutralize_jinja2_syntax, quote_ansible_module_arg

if _TYPE_CHECKING:
    from .runner import *
    from .runners import *

# Models, log readers and API serializers use the inventory and utility
# helpers. Only jobs that actually run need the executor implementations.
_RUNNERS = ('AdHocRunner', 'PlaybookRunner', 'SuperPlaybookRunner', 'UploadFileRunner')
_BACKENDS = ('AnsibleNativeRunner', 'BaseRunner', 'WorkPostRunCleaner', 'base', 'native')
# Keep the former wildcard re-exports available to extension modules.
__all__ = [name for name in globals() if not name.startswith('_')] + [
    *_RUNNERS, *_BACKENDS, 'cleaner', 'docker', 'exception', 'runner', 'runners',
]


def __getattr__(name: str) -> _Any:
    if name in _RUNNERS:
        from . import runner
        return getattr(runner, name)
    if name in _BACKENDS:
        from . import runners
        return getattr(runners, name)
    raise AttributeError(name)
