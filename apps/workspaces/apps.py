from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class WorkspacesConfig(AppConfig):
    name = 'workspaces'
    verbose_name = _('Workspaces')

    def ready(self) -> None:
        from . import signal_handlers  # noqa
        super().ready()
