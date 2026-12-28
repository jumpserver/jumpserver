from typing import Any

from django.conf import settings
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers
from cryptography.exceptions import UnsupportedAlgorithm

from authentication.const import LoginRedirectBackend
from settings.certificates import certificate_summary
from settings.const import AUTH_SECRET_FIELDS, AUTH_SECRET_NAMES
from settings.ldap_key import ldap_key_summary

__all__ = [
    'AuthSettingSerializer',
    'AuthSecretClearSerializer',
    'AuthSecretConfiguredField',
    'OrgListField'
]


class AuthSecretClearSerializer(serializers.Serializer):
    category = serializers.ChoiceField(choices=tuple(AUTH_SECRET_FIELDS))
    field = serializers.ChoiceField(choices=sorted(AUTH_SECRET_NAMES))

    def validate(self, attrs):
        if attrs['field'] not in AUTH_SECRET_FIELDS[attrs['category']]:
            raise serializers.ValidationError({'category': _('Invalid settings category.')})
        return attrs


class AuthSecretConfiguredField(serializers.BooleanField):
    def __init__(self):
        super().__init__(read_only=True, source='*')

    def to_representation(self, instance: dict[str, Any]) -> bool:
        # Ordinary updates preserve omitted and empty secrets. SettingsApi
        # builds its PATCH response before it writes the new credentials.
        assert self.field_name is not None
        name = self.field_name.removesuffix('_CONFIGURED')
        submitted = getattr(self.parent, '_validated_data', {})
        return bool(submitted.get(name) or instance.get(name))


class LoginRedirectBackendField(serializers.ChoiceField):
    def bind(self, field_name: str, parent: serializers.BaseSerializer) -> None:
        super().bind(field_name, parent)
        request = self.context.get('request')
        # Metadata clones the request for each verb. Only filter OPTIONS so
        # GET preserves the saved target and PATCH can enable and select it together.
        if request is not None and request.META.get('REQUEST_METHOD') == 'OPTIONS':
            self.choices = [
                (value, label) for value, label in LoginRedirectBackend.choices
                if value in (LoginRedirectBackend.AUTO, LoginRedirectBackend.DIRECT)
                or getattr(settings, f'AUTH_{value}', False)
            ]

    def to_representation(self, value: str) -> str:
        return LoginRedirectBackend.from_setting(value)


class AuthSettingSerializer(serializers.Serializer):
    PREFIX_TITLE = _('Authentication')

    SITE_URL = serializers.URLField(read_only=True)
    AUTH_LDAP = serializers.BooleanField(required=False, label=_('LDAP Auth'))
    AUTH_LDAP_HA = serializers.BooleanField(required=False, label=_('LDAP Auth HA'))
    AUTH_CAS = serializers.BooleanField(required=False, label=_('CAS Auth'))
    AUTH_OPENID = serializers.BooleanField(required=False, label=_('OPENID Auth'))
    AUTH_SAML2 = serializers.BooleanField(default=False, label=_("SAML2 Auth"))
    AUTH_OAUTH2 = serializers.BooleanField(default=False, label=_("OAuth2 Auth"))
    AUTH_RADIUS = serializers.BooleanField(required=False, label=_('RADIUS Auth'))
    AUTH_DINGTALK = serializers.BooleanField(default=False, label=_('DingTalk Auth'))
    AUTH_FEISHU = serializers.BooleanField(default=False, label=_('FeiShu Auth'))
    AUTH_LARK = serializers.BooleanField(default=False, label=_('Lark Auth'))
    AUTH_WECOM = serializers.BooleanField(default=False, label=_('WeCom Auth'))
    AUTH_SLACK = serializers.BooleanField(default=False, label=_('Slack Auth'))
    AUTH_SSO = serializers.BooleanField(default=False, label=_("SSO Auth"))
    AUTH_PASSKEY = serializers.BooleanField(default=False, label=_("Passkey Auth"))
    AUTH_UKEY = serializers.BooleanField(default=False, label=_("UKey Auth"))
    EMAIL_SUFFIX = serializers.CharField(
        required=False, max_length=1024, label=_("Email suffix"),
        help_text=_(
            "After third-party user authentication is successful, "
            "if the third-party authentication service platform does not return the user's email "
            "information, the system will automatically create the user using this email suffix"
        )
    )
    FORGOT_PASSWORD_URL = serializers.CharField(
        required=False, allow_blank=True, max_length=1024,
        label=_("Forgot Password URL"),
        help_text=_("The URL for Forgotten Password on the user login page")
    )
    LOGIN_REDIRECT_TO_BACKEND = LoginRedirectBackendField(
        required=False, allow_blank=True, choices=LoginRedirectBackend.choices,
        label=_('Login redirect target'),
        help_text=_('Use the first enabled provider if no target is selected or the selected provider is unavailable.')
    )
    LOGIN_REDIRECT_MSG_ENABLED = serializers.BooleanField(
        required=False, label=_("Login redirection"),
        help_text=_(
            "Should an flash page be displayed before the user is redirected to third-party "
            "authentication when the administrator enables third-party redirect authentication"
        )
    )


class OrgListField(serializers.ListField):
    def __init__(self, **kwargs: Any) -> None:
        defaults = {
            'required': False,
            'label': _('Organizations to join on first sign-in'),
            'help_text': _(
                'New users automatically join these organizations on first sign-in. Existing users are unaffected.'
            )
        }
        defaults.update(kwargs)
        super().__init__(**defaults)


class AuthMaterialSummaryField(serializers.Field):
    """Read-only public metadata for a write-only authentication setting."""

    def __init__(self, content_field, *, private_key=False):
        super().__init__(read_only=True, source='*')
        self.content_field = content_field
        self.private_key = private_key

    def to_representation(self, instance):
        # SettingsApi serializes the response before persisting the changes.
        submitted = getattr(self.parent, '_validated_data', {})
        content = submitted.get(self.content_field) or instance.get(self.content_field)
        if not content:
            return None
        if self.private_key:
            # UKey can use a passphrase. Never decrypt a protected key to show a preview.
            if 'BEGIN ENCRYPTED PRIVATE KEY' in content or 'Proc-Type: 4,ENCRYPTED' in content:
                return {'encrypted': True}
            return ldap_key_summary(content)
        try:
            return certificate_summary(content, filename=None)
        except (serializers.ValidationError, UnsupportedAlgorithm, ValueError):
            # An older unsupported file must not prevent loading the form.
            return {'invalid': True, 'certificates': []}
