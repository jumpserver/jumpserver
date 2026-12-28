import errno
import os
import shutil
import time
from functools import wraps

from django.conf import settings

__all__ = ["WorkPostRunCleaner", "cleanup_post_run"]


class WorkPostRunCleaner:
    @property
    def clean_dir(self):
        raise NotImplementedError

    def clean_post_run(self) -> None:
        if settings.DEBUG_DEV:
            return
        path = self.clean_dir
        if not path:
            return

        # A late write can leave the directory nonempty between the scan and rmdir.
        for delay in (0.1, 0.3, None):
            if not os.path.exists(path):
                return
            try:
                shutil.rmtree(path)
                return
            except OSError as exc:
                if delay is None or exc.errno not in (errno.ENOTEMPTY, errno.EBUSY):
                    raise
                time.sleep(delay)


def cleanup_post_run(func):
    def get_instance(*args):
        if not len(args) > 0:
            return
        return args[0]

    @wraps(func)
    def wrapper(*args, **kwargs):
        instance = get_instance(*args)
        if not instance or not issubclass(type(instance), WorkPostRunCleaner):
            raise NotImplementedError("you should extend 'WorkPostRunCleaner'")
        try:
            return func(*args, **kwargs)
        finally:
            instance.clean_post_run()

    return wrapper
