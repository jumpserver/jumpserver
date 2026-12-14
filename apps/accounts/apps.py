from django.apps import AppConfig


class AccountsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'accounts'
    verbose_name = 'App Accounts'

    def ready(self) -> None:
        from . import signal_handlers  # noqa
        from .tasks import vault  # noqa: F401 - register after account models are loaded
        from .credential_client import audit_signals  # noqa
