from __future__ import unicode_literals

import os
import sys

from django.apps import AppConfig
from django.db import close_old_connections


class CommonConfig(AppConfig):
    name = 'common'

    def ready(self) -> None:
        from . import signal_handlers  # noqa
        from . import tasks  # noqa
        from .signals import django_ready

        # A one-shot cloud worker needs the model signals, while its parent
        # already owns periodic-task registration and long-lived subscribers.
        if sys.argv[:2] == ['-c', 'cloud_sync_child']:
            return
        if os.environ.get('JMS_BOOTSTRAP_SKIP_READY') == '1':
            return
        excludes = [
            'migrate', 'compilemessages', 'makemigrations',
            'check', 'makemessages', 'upgrade_db', 'collect_static', 'prepare',
        ]
        for i in excludes:
            if i in sys.argv:
                return

        django_ready.send(CommonConfig)
        close_old_connections()
