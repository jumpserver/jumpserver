from typing import Any

from django.conf import settings

from .celery_base import CeleryBaseService

__all__ = ['CeleryDefaultService']


class CeleryDefaultService(CeleryBaseService):

    def __init__(self, **kwargs: Any) -> None:
        queue = kwargs.pop('queue', 'celery')
        if not settings.NOTIFICATION_WORKER_ISOLATED:
            queue += ',notifications'
        super().__init__(queue=queue, **kwargs)
