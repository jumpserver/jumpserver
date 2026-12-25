from typing import Any

from .celery_base import CeleryBaseService

__all__ = ['CeleryDefaultService']


class CeleryDefaultService(CeleryBaseService):

    def __init__(self, **kwargs: Any) -> None:
        # Notifications share this pool. Task priorities let login codes take
        # the next free thread ahead of ordinary tasks.
        queue = kwargs.pop('queue', 'celery') + ',notifications'
        super().__init__(queue=queue, **kwargs)
