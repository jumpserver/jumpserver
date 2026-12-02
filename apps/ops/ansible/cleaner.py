import os
import shutil
from collections.abc import Callable
from functools import wraps
from typing import cast

from django.conf import settings

__all__ = ["WorkPostRunCleaner", "cleanup_post_run"]


class WorkPostRunCleaner:
    @property
    def clean_dir(self) -> str | os.PathLike[str] | None:
        raise NotImplementedError

    def clean_post_run(self) -> None:
        if settings.DEBUG_DEV:
            return
        if self.clean_dir and os.path.exists(self.clean_dir):
            shutil.rmtree(self.clean_dir)


def cleanup_post_run[**P, R](func: Callable[P, R]) -> Callable[P, R]:
    def get_instance(*args: object) -> object:
        if not len(args) > 0:
            return
        return args[0]

    @wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        instance = get_instance(*args)
        if not instance or not issubclass(type(instance), WorkPostRunCleaner):
            raise NotImplementedError("you should extend 'WorkPostRunCleaner'")
        try:
            return func(*args, **kwargs)
        finally:
            cast(WorkPostRunCleaner, instance).clean_post_run()

    return wrapper
