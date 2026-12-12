from typing import TYPE_CHECKING

from .methods import platform_automation_methods

if TYPE_CHECKING:
    from .endpoint import ExecutionManager

__all__ = [
    'ExecutionManager', 'platform_automation_methods', 'methods', 'endpoint', 'base',
    'backup_account', 'change_secret', 'check_account', 'gather_account', 'push_account',
    'remove_account', 'verify_account', 'verify_gateway_account',
]


def __getattr__(name: str) -> 'type[ExecutionManager]':
    # Platform metadata is needed on the Web, execution managers only at run time.
    if name == 'ExecutionManager':
        from .endpoint import ExecutionManager
        return ExecutionManager
    raise AttributeError(name)
