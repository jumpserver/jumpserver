from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class NotificationsConfig(AppConfig):
    name = 'notifications'
    verbose_name = _('App Notifications')

    def ready(self):
        from . import signal_handlers  # noqa
        from . import notifications  # noqa
        from . import tasks  # noqa
        from .webhooks import catalog  # noqa
        super().ready()
