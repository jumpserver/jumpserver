from typing import TYPE_CHECKING

from .methods import platform_automation_methods, filter_platform_methods, sorted_methods

if TYPE_CHECKING:
    from .endpoint import ExecutionManager

__all__ = [
    'ExecutionManager', 'platform_automation_methods', 'filter_platform_methods', 'sorted_methods',
    'methods', 'endpoint', 'base', 'gather_facts', 'ping', 'ping_gateway',
]


def __getattr__(name: str) -> 'type[ExecutionManager]':
    # Querying platform capabilities must not load the Celery worker runtime.
    if name == 'ExecutionManager':
        from .endpoint import ExecutionManager
        return ExecutionManager
    raise AttributeError(name)
