from .methods import platform_automation_methods, filter_platform_methods, sorted_methods


def __getattr__(name: str) -> type:
    if name == 'ExecutionManager':
        from .endpoint import ExecutionManager
        return ExecutionManager
    raise AttributeError(name)
