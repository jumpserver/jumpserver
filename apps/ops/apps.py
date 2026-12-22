from __future__ import unicode_literals

from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class OpsConfig(AppConfig):
    name = 'ops'
    verbose_name = _('App Ops')

    def ready(self) -> None:
        from orgs.models import Organization
        from orgs.utils import set_current_org
        set_current_org(Organization.root())
        from . import signal_handlers  # noqa
        from . import notifications  # noqa
        from . import tasks  # noqa
        from .workspace_feature import register as register_workspace_feature
        register_workspace_feature()
        super().ready()
