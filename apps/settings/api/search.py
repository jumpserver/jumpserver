from django.conf import settings
from django.utils.html import strip_tags
from drf_spectacular.utils import inline_serializer
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from common.permissions import IsValidUser
from notifications.notifications import CustomMsgTemplateBase
from rbac.permissions import RBACPermission
from users.models import User
from ..serializers import SMSServicesReadSerializer, active_vault_form_serializer
from .settings import SettingsApi

__all__ = ['SettingsSearchAPI']

# Only include forms with a destination in System Settings. In particular the
# aggregate, legacy and template-content serializers are never search sources.
FORM_CATEGORIES = (
    'basic', 'terminal', 'luna', 'mcp', 'security_auth', 'security_session',
    'security_password', 'security_login_limit', 'email', 'auth',
    'ssh_ca', 'chat', 'announcement', 'ops', 'tool',
)
LICENSED_CATEGORIES = ('sms', 'vault', 'ticket', 'virtualapp')
AUTH_METHODS = {'ldap': 'AUTH_LDAP', 'cas': 'AUTH_CAS', 'passkey': 'AUTH_PASSKEY'}
LICENSED_AUTH_METHODS = {
    'ldap_ha': 'AUTH_LDAP_HA', 'oidc': 'AUTH_OPENID', 'saml2': 'AUTH_SAML2',
    'oauth2': 'AUTH_OAUTH2', 'wecom': 'AUTH_WECOM', 'dingtalk': 'AUTH_DINGTALK',
    'feishu': 'AUTH_FEISHU', 'lark': 'AUTH_LARK', 'slack': 'AUTH_SLACK',
    'radius': 'AUTH_RADIUS', 'ukey': 'AUTH_UKEY',
}
LICENSED_FIELDS = {
    'TERMINAL_RAZOR_ENABLED', 'TERMINAL_MAGNUS_ENABLED', 'SECURITY_MFA_IN_LOGIN_PAGE',
    'EMAIL_SUBJECT_PREFIX', *LICENSED_AUTH_METHODS.values(),
}
EXCLUDED_FIELDS = {
    'AUTH_SSO', 'USER_GUIDE_URL', 'GLOBAL_ORG_DISPLAY_NAME', 'SECURITY_LUNA_REMEMBER_AUTH',
    'EMAIL_CACERT_FILENAME', 'CAS_USERNAME_ATTRIBUTE', 'CAS_APPLY_ATTRIBUTES_TO_USER',
    'LUNA_DEFAULT_IS_ASYNC_ASSET_TREE', 'LUNA_DEFAULT_CONNECT_DEFAULT_OPEN_METHOD',
    'LUNA_DEFAULT_THEMES', 'VERIFY_CODE_TTL', 'AUDIT_REPORT_SEND_RECORD_KEEP_DAYS',
}


class SettingsSearchSerializer(serializers.Serializer):
    categories = serializers.DictField(
        child=serializers.DictField(child=inline_serializer(
            name='SettingsSearchField',
            fields={'label': serializers.CharField(), 'help_text': serializers.CharField(allow_blank=True)},
        ))
    )
    templates = inline_serializer(
        name='SettingsSearchTemplate',
        fields={'template_name': serializers.CharField(), 'label': serializers.CharField()},
        many=True,
    )


def requires_license(name: str) -> bool:
    if name.startswith('SECURITY_WATERMARK_'):
        return name != 'SECURITY_WATERMARK_ENABLED'
    return name in LICENSED_FIELDS or name.endswith('_ORG_IDS')


def search_fields(category: str, licensed: bool) -> dict[str, dict[str, str]]:
    if category == 'sms':
        serializer_class = SMSServicesReadSerializer
    elif category == 'vault':
        serializer_class = active_vault_form_serializer()
    else:
        serializer_class = SettingsApi.serializer_class_mapper[category]

    # Inspect only explicit field declarations. Binding a settings instance or
    # returning OPTIONS metadata would also expose values, defaults and choices.
    fields = serializer_class().get_fields()
    if category == 'announcement':
        announcement = fields.pop('ANNOUNCEMENT')
        if isinstance(announcement, serializers.Serializer):
            fields.update(announcement.get_fields())
    return {
        name: {'label': str(field.label), 'help_text': strip_tags(str(field.help_text or ''))}
        for name, field in fields.items()
        if field.label and name not in EXCLUDED_FIELDS and (licensed or not requires_license(name))
    }


class SettingsSearchAPI(APIView):
    """Localized setting definitions for client-side search."""

    permission_classes = (IsValidUser, RBACPermission)
    rbac_perms = {'GET': 'settings.view_setting', 'HEAD': 'settings.view_setting'}
    serializer_class = SettingsSearchSerializer

    def get(self, request: Request) -> Response:
        if not isinstance(request.user, User):
            raise PermissionDenied
        licensed = settings.XPACK_LICENSE_IS_VALID
        has_perm = request.user.has_perm
        forms = FORM_CATEGORIES + LICENSED_CATEGORIES if licensed else FORM_CATEGORIES
        # Cleanup is a tab inside the task list, with its own permission.
        if has_perm('settings.change_ops') and has_perm('ops.view_celerytask'):
            forms += ('clean',)
        categories = {
            category: search_fields(category, licensed)
            for category in forms
            if has_perm(SettingsApi.rbac_category_permissions[category])
        }
        # Disabled integrations still have a card under "auth", but no tab.
        if 'auth' in categories:
            for category, switch in (AUTH_METHODS | LICENSED_AUTH_METHODS).items():
                if switch in categories['auth'] and getattr(settings, switch, False):
                    categories[category] = search_fields(category, licensed)

        # Frontend-defined pages need a permission gate even without a form.
        if licensed and has_perm('settings.change_interface'):
            categories['interface'] = {}
        if has_perm('settings.change_systemmsgsubscription'):
            categories['subscribe'] = {}

        templates = []
        if licensed and 'email' in categories:
            categories['msg_template'] = {}
            if request.user.is_superuser:
                # The registry supplies fixed labels, including for the editable
                # user-created subject. Don't load template files or overrides.
                for template in CustomMsgTemplateBase._registry:
                    meta = template.as_dict()
                    templates.append({
                        'template_name': meta['template_name'], 'label': str(meta['label']),
                    })
        return Response(
            {'categories': categories, 'templates': templates},
            headers={'Cache-Control': 'private, no-store'},
        )
