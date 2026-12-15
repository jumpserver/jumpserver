import os

from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class TicketsConfig(AppConfig):
    name = 'tickets'
    verbose_name = _('App Tickets')

    def ready(self) -> None:
        from .plugins import ticket_plugins
        ticket_plugins.discover()
        # The supervisor's launcher has already validated the plugins. Keep
        # discovery in every worker without importing all API serializers.
        if os.environ.get('CELERY_SKIP_CHECKS') != '1':
            ticket_plugins.validate()
        from . import signal_handlers  # noqa
        from . import notifications  # noqa
        from . import tasks  # noqa
        return super().ready()
