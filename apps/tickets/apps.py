from django.apps import AppConfig
from django.core import checks
from django.core.exceptions import ImproperlyConfigured
from django.utils.translation import gettext_lazy as _


class TicketsConfig(AppConfig):
    name = 'tickets'
    verbose_name = _('App Tickets')

    def ready(self) -> None:
        from .plugins import ticket_plugins
        ticket_plugins.discover()
        from . import signal_handlers  # noqa
        from . import notifications  # noqa
        from . import tasks  # noqa
        return super().ready()


@checks.register()
def check_ticket_plugins(**kwargs: object) -> list[checks.CheckMessage]:
    from .plugins import ticket_plugins
    try:
        ticket_plugins.validate()
    except ImproperlyConfigured as exc:
        # Report through the check framework so `check` fails clearly instead of crashing.
        return [checks.Error(str(exc), id='tickets.E001')]
    return []
