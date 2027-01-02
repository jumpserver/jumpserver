from typing import Any

from .celery_base import CeleryBaseService

__all__ = ['CeleryDefaultService']


class CeleryDefaultService(CeleryBaseService):

    def __init__(self, **kwargs: Any) -> None:
        # Redis prioritizes queued login codes over ordinary tasks in this pool.
        queue = kwargs.pop('queue', 'celery') + ',notifications'
        super().__init__(queue=queue, **kwargs)
