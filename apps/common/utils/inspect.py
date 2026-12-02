import inspect
from collections.abc import Callable, Mapping


def copy_function_args[T](func: Callable[..., object], locals_dict: Mapping[str, T]) -> dict[str, T | None]:
    signature = inspect.signature(func)
    keys = signature.parameters.keys()
    kwargs = {}
    for k in keys:
        kwargs[k] = locals_dict.get(k)
    return kwargs
