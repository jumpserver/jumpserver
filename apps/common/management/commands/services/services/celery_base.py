import os
import sys

from django.conf import settings

from .base import BaseService
from ..hands import APPS_DIR, CELERY_WORKER_COUNT, isolate_celery_queues


class CeleryBaseService(BaseService):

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

        concurrency = self.num
        pool = 'threads'
        prefix = []
        if self.queue == 'ansible,celery' and isolate_celery_queues():
            from ops.celery.const import QUEUE_THREAD_POOL

            # Celery reads this alias while importing its CLI, before loading the app.
            prefix = ['env', f'CELERY_CUSTOM_WORKER_POOL={QUEUE_THREAD_POOL}']
            pool = 'custom'
            try:
                per_queue = int(str(self.num))
            except ValueError as exc:
                raise ValueError('CELERY_WORKER_COUNT must be a positive integer') from exc
            if per_queue < 1:
                raise ValueError('CELERY_WORKER_COUNT must be a positive integer')
            concurrency = 2 * per_queue

        cmd = [
            *prefix, sys.executable, '-m', 'celery_worker',
            '-P', pool,
            '-l', 'INFO',
            '-c', str(concurrency),
            '-Q', self.queue,
            '--heartbeat-interval', '10',
            '-n', f'{self.queue}@{server_hostname}',
            '--without-mingle',
        ]
        return cmd

    @property
    def cwd(self):
        return APPS_DIR
