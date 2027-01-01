from django.db.models import TextChoices


# Only credentials editable as passwords in the authentication forms. Never
# infer clearable settings from arbitrary write-only fields (e.g. PEM files).
AUTH_SECRET_FIELDS = {
    'oidc': ('AUTH_OPENID_CLIENT_SECRET', 'AUTH_OPENID_PROVIDER_SIGNATURE_KEY'),
    'oauth2': ('AUTH_OAUTH2_CLIENT_SECRET',),
    'wecom': ('WECOM_SECRET', 'WECOM_BOT_SECRET'),
    'dingtalk': ('DINGTALK_APPSECRET',),
    'feishu': ('FEISHU_APP_SECRET',),
    'lark': ('LARK_APP_SECRET',),
    'slack': ('SLACK_CLIENT_SECRET', 'SLACK_BOT_TOKEN', 'SLACK_APP_TOKEN'),
    'radius': ('RADIUS_SECRET',),
    'ukey': ('AUTH_UKEY_DEFAULT_PIN', 'AUTH_UKEY_CA_KEY_PASS'),
}
AUTH_SECRET_NAMES = frozenset(name for names in AUTH_SECRET_FIELDS.values() for name in names)

# Keep these separate from authentication secrets. Each form has its own
# permission and some persist their credentials under a provider category.
SERVICE_SECRET_FIELDS = {
    'chat': ('CHAT_AI_API_KEY',),
    'ssh_ca': ('SSH_CA_OPENBAO_TOKEN',),
    'sms': ('ALIBABA_ACCESS_KEY_SECRET', 'TENCENT_SECRET_KEY', 'HUAWEI_APP_SECRET', 'CMPP2_SP_SECRET'),
    'vault': ('VAULT_OPENBAO_TOKEN', 'VAULT_HCP_TOKEN', 'VAULT_AZURE_CLIENT_SECRET', 'VAULT_AWS_ACCESS_SECRET_KEY'),
}

# Private keys already have public summaries, so they need no extra status field.
AUTH_PRIVATE_KEY_FIELDS = {
    'ukey': ('AUTH_UKEY_CA_KEY_CONTENT',),
    'saml2': ('SAML2_SP_KEY_CONTENT',),
}
REPLAY_AUTHORITY_NAME = 'REPLAY_SIGNING_AUTHORITY'
AUDIT_SECRET_NAMES = AUTH_SECRET_NAMES.union(
    *SERVICE_SECRET_FIELDS.values(), *AUTH_PRIVATE_KEY_FIELDS.values(), {REPLAY_AUTHORITY_NAME}
)


class ImportStatus(TextChoices):
    ok = 'ok', 'Ok'
    pending = 'pending', 'Pending'
    error = 'error', 'Error'
