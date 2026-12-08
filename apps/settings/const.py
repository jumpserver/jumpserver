from django.db.models import TextChoices


# Only credentials editable as passwords in the authentication forms. Never
# infer clearable settings from arbitrary write-only fields (e.g. PEM files).
AUTH_SECRET_FIELDS = {
    'oidc': ('AUTH_OPENID_CLIENT_SECRET', 'AUTH_OPENID_PROVIDER_SIGNATURE_KEY'),
    'oauth2': ('AUTH_OAUTH2_CLIENT_SECRET',),
    'wecom': ('WECOM_SECRET',),
    'dingtalk': ('DINGTALK_APPSECRET',),
    'feishu': ('FEISHU_APP_SECRET',),
    'lark': ('LARK_APP_SECRET',),
    'slack': ('SLACK_CLIENT_SECRET', 'SLACK_BOT_TOKEN'),
    'radius': ('RADIUS_SECRET',),
    'ukey': ('AUTH_UKEY_DEFAULT_PIN', 'AUTH_UKEY_CA_KEY_PASS'),
}
AUTH_SECRET_NAMES = frozenset(name for names in AUTH_SECRET_FIELDS.values() for name in names)


class ImportStatus(TextChoices):
    ok = 'ok', 'Ok'
    pending = 'pending', 'Pending'
    error = 'error', 'Error'
