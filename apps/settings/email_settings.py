from django.conf import settings

from common.utils.lock import DistributedLock
from .models import Setting


EMAIL_TLS_FIELDS = (
    'EMAIL_PROTOCOL', 'EMAIL_USE_SSL', 'EMAIL_USE_TLS',
    'EMAIL_CERT_VERIFY_MODE', 'EMAIL_CACERT_CONTENT', 'EMAIL_CACERT_FILENAME',
)
EMAIL_CONNECTION_FIELDS = EMAIL_TLS_FIELDS + (
    'EMAIL_HOST', 'EMAIL_PORT', 'EMAIL_HOST_USER', 'EMAIL_HOST_PASSWORD',
    'EMAIL_FROM', 'EMAIL_RECIPIENT',
)


def email_settings_lock():
    # Ordinary email PATCH and explicit certificate/password removal share this
    # lock before their transaction, including when a row does not exist yet.
    return DistributedLock('settings-email-certificate', reentrant=True)


def get_email_settings(names):
    # Settings pub/sub is asynchronous; validation must use committed DB values.
    values = {name: getattr(settings, name) for name in names}
    for item in Setting.objects.filter(name__in=names):
        values[item.name] = item.cleaned_value
    return values


def get_email_tls_settings():
    return get_email_settings(EMAIL_TLS_FIELDS)


def get_email_connection_settings():
    return get_email_settings(EMAIL_CONNECTION_FIELDS)


def email_password_configured():
    # An explicit empty DB override takes precedence over config/environment.
    item = Setting.objects.filter(name='EMAIL_HOST_PASSWORD').first()
    value = item.cleaned_value if item is not None else settings.EMAIL_HOST_PASSWORD
    return bool(value)
