import os
import sys

from django.conf import settings

from .base import BaseService
from ..hands import APPS_DIR, CELERY_WORKER_COUNT


def embedded_beat_enabled() -> bool:
    """Run Beat inside the worker that consumes the default queue instead of its own process.

    Beat consumes no queue, so this holds for any server size. Set CELERY_EMBED_BEAT=0 to
    fall back to the standalone Beat process.
    """
    return os.environ.get('CELERY_EMBED_BEAT', '1') != '0'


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

        cmd = [
            sys.executable, '-m', 'celery_worker',
            '-P', 'threads',
            '-l', 'INFO',
            '-c', str(self.num),
            '-Q', self.queue,
            '--heartbeat-interval', '10',
            '-n', f'{self.queue}@{server_hostname}',
            '--without-mingle',
        ]
        if embedded_beat_enabled() and 'celery' in self.queue.split(','):
            cmd.append('--jms-embed-beat')
        return cmd

    @property
    def cwd(self):
        return APPS_DIR
