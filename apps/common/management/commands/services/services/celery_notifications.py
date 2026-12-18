from typing import Any

from django.conf import settings

from .celery_base import CeleryBaseService

__all__ = ['CeleryNotificationsService']


class CeleryNotificationsService(CeleryBaseService):
    # Celery can terminate a stuck prefork child and replace it.
    pool = 'prefork'

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(queue='notifications', **kwargs)
        self.num = settings.NOTIFICATION_WORKER_COUNT

    @property
    def cmd(self) -> list[str]:
        return [*super().cmd, '--prefetch-multiplier=1']
