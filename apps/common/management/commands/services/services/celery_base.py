import os
import sys

from django.conf import settings

from .base import BaseService
from ..hands import APPS_DIR, CELERY_WORKER_COUNT, embedded_beat_enabled


class CeleryBaseService(BaseService):
    pool = 'threads'

    def __init__(self, queue, **kwargs):
        super().__init__(**kwargs)
        self.queue = queue
        self.num = CELERY_WORKER_COUNT

    @property
    def cmd(self) -> list[str]:
        print('\n- Start Celery as Distributed Task Queue: {}'.format(self.queue.capitalize()))
        os.environ.setdefault('PYTHONPATH', settings.APPS_DIR)
        os.environ.setdefault('LC_ALL', 'C.UTF-8')
        os.environ.setdefault('LANG', 'C.UTF-8')
        os.environ.setdefault('PYTHONOPTIMIZE', '1')
        os.environ.setdefault('ANSIBLE_DEPRECATION_WARNINGS', 'False')

        if os.getuid() == 0:
            os.environ.setdefault('C_FORCE_ROOT', '1')
        server_hostname = os.environ.get("SERVER_HOSTNAME")
        if not server_hostname:
            server_hostname = '%h'

        try:
            concurrency = int(str(self.num))
        except ValueError as exc:
            raise ValueError('CELERY_WORKER_COUNT must be a positive integer') from exc
        if concurrency < 1:
            raise ValueError('CELERY_WORKER_COUNT must be a positive integer')

        queues = self.queue.split(',')
        if 'celery' in queues and 'notifications' in queues:
            # One native thread pool, with no per-queue reservations.
            concurrency += settings.NOTIFICATION_WORKER_COUNT

        cmd = [
            sys.executable, '-m', 'celery_worker',
            '-P', self.pool,
            '-l', 'INFO',
            '-c', str(concurrency),
            '-Q', self.queue,
            '--heartbeat-interval', '10',
            '-n', f'{self.queue}@{server_hostname}',
            '--without-mingle',
        ]
        if embedded_beat_enabled() and 'celery' in queues:
            cmd.append('--jms-embed-beat')
        return cmd

    @property
    def cwd(self):
        return APPS_DIR
