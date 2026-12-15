from django.conf import settings


OIDC_TLS_FIELDS = (
    'AUTH_OPENID_CERT_VERIFY_MODE', 'AUTH_OPENID_IGNORE_SSL_VERIFICATION',
    'AUTH_OPENID_CACERT_CONTENT',
)


def get_oidc_tls_settings(instance=None, *, from_db=False):
    source = instance or {}
    values = {name: source.get(name, getattr(settings, name)) for name in OIDC_TLS_FIELDS}
    if from_db:
        # Form reads and writes must see a concurrent clear before cache refresh.
        from .models import Setting
        for item in Setting.objects.filter(name__in=OIDC_TLS_FIELDS):
            values[item.name] = item.cleaned_value

    mode = values['AUTH_OPENID_CERT_VERIFY_MODE']
    if not mode:
        # Older installations only stored the skip-verification flag and optional CA.
        if values['AUTH_OPENID_IGNORE_SSL_VERIFICATION']:
            mode = 'none'
        else:
            mode = 'custom_ca' if values['AUTH_OPENID_CACERT_CONTENT'] else 'system'
    values['AUTH_OPENID_CERT_VERIFY_MODE'] = mode
    values['AUTH_OPENID_IGNORE_SSL_VERIFICATION'] = mode == 'none'
    return values
