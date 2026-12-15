# -*- coding: utf-8 -*-

from contextlib import ExitStack, nullcontext

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.http import HttpResponse
from django.utils.decorators import method_decorator
from django.utils.translation import gettext_lazy as _
from django.views.static import serve
from drf_spectacular.utils import extend_schema, OpenApiParameter
from rest_framework import generics
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import BaseSerializer, CharField, Serializer
from rest_framework.views import APIView

from common.permissions import IsValidLicense
from common.utils import get_logger
from common.utils.lock import DistributedLock
from jumpserver.conf import Config
from rbac.models import RoleBinding
from rbac.permissions import RBACPermission
from .. import serializers
from ..const import AUTH_PRIVATE_KEY_FIELDS, AUTH_SECRET_FIELDS, SERVICE_SECRET_FIELDS
from ..email_settings import email_password_configured, email_settings_lock, get_email_tls_settings
from ..ldap_settings import LDAP_TLS_FILES, get_ldap_secret_overrides, ldap_settings_lock
from ..models import Setting
from ..oidc_settings import get_oidc_tls_settings
from ..signals import category_setting_updated
from ..ssh_ca_settings import get_ssh_ca_settings
from ..utils import get_interface_setting_or_default

logger = get_logger(__file__)


def settings_lock(category):
    # The legacy Keycloak API writes the same client secret as OIDC.
    category = 'oidc' if category == 'keycloak' else category
    return DistributedLock(f'settings-{category}', reentrant=True)


def secret_overrides(category, fields):
    names = (
        AUTH_SECRET_FIELDS.get(category, ()) + SERVICE_SECRET_FIELDS.get(category, ())
        + AUTH_PRIVATE_KEY_FIELDS.get(category, ())
    )
    names = [name for name in names if name in fields]
    if not names:
        return {}
    return {item.name: item.cleaned_value for item in Setting.objects.filter(name__in=names)}


@method_decorator(transaction.non_atomic_requests, name='dispatch')
class AuthSecretClearAPI(APIView):
    serializer_class = serializers.AuthSecretClearSerializer
    permission_classes = (RBACPermission, IsValidLicense)
    rbac_perms = {'POST': 'settings.change_auth'}

    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        category = serializer.validated_data['category']
        field = serializer.validated_data['field']
        with settings_lock(category), transaction.atomic():
            # An explicit empty override also clears a config-provided default.
            Setting.update_or_create(name=field, value='', encrypted=True, category=category)
        return Response({f'{field}_CONFIGURED': False})


@method_decorator(transaction.non_atomic_requests, name='dispatch')
class OIDCCertificateClearAPI(APIView):
    serializer_class = serializers.OIDCCertificateClearSerializer
    permission_classes = (RBACPermission, IsValidLicense)
    rbac_perms = {'POST': 'settings.change_auth'}

    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        with settings_lock('oidc'), transaction.atomic():
            tls = get_oidc_tls_settings(from_db=True)
            if tls['AUTH_OPENID_CERT_VERIFY_MODE'] == 'custom_ca':
                # Preserve even a legacy mode inferred from the uploaded certificate.
                Setting.update_or_create(name='AUTH_OPENID_CERT_VERIFY_MODE', value='custom_ca', category='oidc')
            Setting.update_or_create(
                name=serializer.validated_data['field'], value='', encrypted=True, category='oidc'
            )
        return Response({'cleared': True})


@method_decorator(transaction.non_atomic_requests, name='dispatch')
class SettingsApi(generics.RetrieveUpdateAPIView):
    permission_classes = (RBACPermission,)

    serializer_class_mapper = {
        'all': serializers.SettingsSerializer,
        'basic': serializers.BasicSettingSerializer,
        'terminal': serializers.TerminalSettingSerializer,
        'luna': serializers.LunaSettingSerializer,
        'mcp': serializers.MCPSettingSerializer,
        'security': serializers.SecuritySettingSerializer,
        'security_auth': serializers.SecurityAuthSerializer,
        'security_basic': serializers.SecurityBasicSerializer,
        'security_session': serializers.SecuritySessionSerializer,
        'security_password': serializers.SecurityPasswordRuleSerializer,
        'security_login_limit': serializers.SecurityLoginLimitSerializer,
        'ldap': serializers.LDAPSettingSerializer,
        'ldap_ha': serializers.LDAPHASettingSerializer,
        'email': serializers.EmailSettingSerializer,
        'email_content': serializers.EmailContentSettingSerializer,
        'wecom': serializers.WeComSettingSerializer,
        'dingtalk': serializers.DingTalkSettingSerializer,
        'feishu': serializers.FeiShuSettingSerializer,
        'lark': serializers.LarkSettingSerializer,
        'slack': serializers.SlackSettingSerializer,
        'auth': serializers.AuthSettingSerializer,
        'oidc': serializers.OIDCSettingSerializer,
        'keycloak': serializers.KeycloakSettingSerializer,
        'radius': serializers.RadiusSettingSerializer,
        'cas': serializers.CASSettingSerializer,
        'saml2': serializers.SAML2SettingSerializer,
        'oauth2': serializers.OAuth2SettingSerializer,
        'passkey': serializers.PasskeySettingSerializer,
        'ukey': serializers.UKeySettingSerializer,
        'clean': serializers.CleaningSerializer,
        'other': serializers.OtherSettingSerializer,
        'sms': serializers.SMSSettingSerializer,
        **serializers.SMS_PROVIDER_SERIALIZERS,
        'vault': serializers.VaultSettingSerializer,
        'openbao': serializers.OpenBaoSerializer,
        'ssh_ca': serializers.SSHCAOpenBaoSerializer,
        'azure_kv': serializers.AzureKVSerializer,
        'aws_sm': serializers.AmazonSMSerializer,
        'hcp': serializers.HashicorpKVSerializer,
        'chat': serializers.ChatAISettingSerializer,
        'announcement': serializers.AnnouncementSettingSerializer,
        'ticket': serializers.TicketSettingSerializer,
        'ops': serializers.OpsSettingSerializer,
        'virtualapp': serializers.VirtualAppSerializer,
        'tool': serializers.ToolSerializer,
        'task_notice': serializers.TaskNoticeSettingSerializer,
    }

    rbac_category_permissions = {
        'basic': 'settings.change_basic',
        'tool': 'settings.change_systemtools',
        'terminal': 'settings.change_terminal',
        'luna': 'settings.change_terminal',
        'mcp': 'settings.change_auth',
        'ops': 'settings.change_ops',
        'ticket': 'settings.change_ticket',
        'virtualapp': 'settings.change_virtualapp',
        'announcement': 'settings.change_announcement',
        'security': 'settings.change_security',
        'security_basic': 'settings.change_security',
        'security_auth': 'settings.change_security',
        'security_session': 'settings.change_security',
        'security_password': 'settings.change_security',
        'security_login_limit': 'settings.change_security',
        'task_notice': 'settings.change_security',
        'ldap': 'settings.change_auth',
        'ldap_ha': 'settings.change_auth',
        'cas': 'settings.change_auth',
        'oidc': 'settings.change_auth',
        'saml2': 'settings.change_auth',
        'oauth2': 'settings.change_auth',
        'wecom': 'settings.change_auth',
        'dingtalk': 'settings.change_auth',
        'feishu': 'settings.change_auth',
        'lark': 'settings.change_auth',
        'slack': 'settings.change_auth',
        'auth': 'settings.change_auth',
        'passkey': 'settings.change_auth',
        'keycloak': 'settings.change_auth',
        'radius': 'settings.change_auth',
        'sso': 'settings.change_auth',
        'ukey': 'settings.change_auth',
        'clean': 'settings.change_clean',
        'other': 'settings.change_other',
        'chat': 'settings.change_chatai',
        'email': 'settings.change_email',
        'email_content': 'settings.change_email',
        'sms': 'settings.change_sms',
        'alibaba': 'settings.change_sms',
        'tencent': 'settings.change_sms',
        'huawei': 'settings.change_sms',
        'cmpp2': 'settings.change_sms',
        'custom': 'settings.change_sms',
        'custom_file': 'settings.change_sms',
        'vault': 'settings.change_vault',
        'openbao': 'settings.change_vault',
        'ssh_ca': 'settings.change_vault',
        'azure_kv': 'settings.change_vault',
        'aws_sm': 'settings.change_vault',
        'hcp': 'settings.change_vault',
    }

    def get_queryset(self):
        return Setting.objects.all()

    def get_category(self):
        category = self.request.query_params.get('category', 'basic')
        if category not in self.serializer_class_mapper:
            raise ValidationError({
                'category': [_('Invalid settings category.')],
                'valid_categories': list(self.serializer_class_mapper),
            })
        return category

    def check_permissions(self, request):
        category = self.get_category()
        # User-created content now shares the message-template permission
        # boundary. Keep the old URL for existing clients, not as a lower-
        # privilege bypass. Ordinary prefix editing uses category=email.
        if category == 'email_content' and not request.user.is_superuser:
            self.permission_denied(request)
        perm_required = self.rbac_category_permissions.get(category)

        if perm_required == 'settings.view_setting' and \
                RoleBinding.is_org_admin(request.user):
            return True

        has = request.user.has_perm(perm_required)
        if not has:
            self.permission_denied(request)

    def get_serializer_class(self):
        category = self.get_category()
        if category == 'vault' and self.request.query_params.get('provider') == 'active':
            return serializers.active_vault_form_serializer()
        if category == 'sms':
            if self.request.query_params.get('providers') == 'all':
                return serializers.SMSServicesReadSerializer
            if self.request.method == 'PATCH' and isinstance(self.request.data, dict) and self.request.data:
                backend = self.request.data.get('SMS_BACKEND', settings.SMS_BACKEND)
                return serializers.sms_service_serializer(
                    backend if isinstance(backend, str) else '', self.request.data
                )
        return self.serializer_class_mapper[category]

    def get_serializer_context(self):
        context = super().get_serializer_context()
        if self.get_category() == 'email':
            context['email_settings'] = get_email_tls_settings()
        return context

    def get_serializer(self, *args: object, **kwargs: object) -> BaseSerializer:
        serializer = super().get_serializer(*args, **kwargs)
        if not isinstance(serializer, Serializer):
            return serializer
        # Limit status metadata to each dedicated settings endpoint. Neither
        # the aggregate serializer nor connection tests should expose it.
        category = self.get_category()
        for name in AUTH_SECRET_FIELDS.get(category, ()) + SERVICE_SECRET_FIELDS.get(category, ()):
            # Only report credentials exposed by the current provider's form.
            field = serializer.fields.get(name)
            if field is None:
                continue
            if category == 'sms' and isinstance(field, CharField):
                field.allow_blank = True
            serializer.fields[f'{name}_CONFIGURED'] = serializers.AuthSecretConfiguredField()
        return serializer

    category_parameters = [
        OpenApiParameter(
            'category', str, OpenApiParameter.QUERY,
            enum=list(serializer_class_mapper), default='basic',
            description='Settings group. Omitted values default to basic; unknown values return 400.',
        ),
        OpenApiParameter(
            'X-Settings-Category', str, OpenApiParameter.HEADER,
            enum=list(serializer_class_mapper), response=True,
            description='The settings group used for this request.',
        ),
    ]

    @extend_schema(parameters=category_parameters)
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    @extend_schema(parameters=category_parameters)
    def put(self, request, *args, **kwargs):
        return super().put(request, *args, **kwargs)

    @extend_schema(parameters=category_parameters)
    def patch(self, request, *args, **kwargs):
        return super().patch(request, *args, **kwargs)

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        if 200 <= response.status_code < 300:
            response['X-Settings-Category'] = self.get_category()
        return response

    def get_fields(self):
        serializer = self.get_serializer_class()()
        fields = serializer.get_fields()
        return fields

    def get_object(self):
        fields = self.get_fields()
        if self.get_category() == 'ssh_ca':
            return get_ssh_ca_settings(fields)
        obj = {}
        for item, field in fields.items():
            if field.source == '*':
                continue
            if hasattr(settings, item):
                obj[item] = getattr(settings, item)
            else:
                obj[item] = Config.defaults[item]
        if 'SESSION_RENEW_ON_REQUEST' in fields:
            from common.sessions import web_login_policy
            policy = web_login_policy()
            obj.update({
                'SESSION_COOKIE_AGE': policy['duration'],
                'SESSION_RENEW_ON_REQUEST': policy['renew'],
                'SESSION_EXPIRE_AT_BROWSER_CLOSE': policy['browser_close'],
            })
        if self.get_category() == 'email':
            obj.update(get_email_tls_settings())
            obj['EMAIL_HOST_PASSWORD_CONFIGURED'] = email_password_configured()
        elif self.get_category() in LDAP_TLS_FILES:
            obj.update(get_ldap_secret_overrides(self.get_category()))
        else:
            obj.update(secret_overrides(self.get_category(), fields))
        if self.get_category() in ('oidc', 'keycloak'):
            obj.update(get_oidc_tls_settings(from_db=True))
        return obj

    def parse_serializer_data(self, serializer):
        data = []
        fields = self.get_fields()
        encrypted_items = [name for name, field in fields.items() if field.write_only]
        category = self.get_category()
        for name, value in serializer.validated_data.items():
            encrypted = name in encrypted_items
            if encrypted and value in ['', None]:
                continue
            field_category = category
            if name == 'EMAIL_SUBJECT_PREFIX':
                field_category = 'email_content'
            elif category == 'sms':
                field_category = serializers.SMS_FIELD_PROVIDERS.get(name, category)
            elif category == 'vault' and name.startswith('VAULT_'):
                field_category = getattr(serializer, 'provider_category', None) or category
            data.append({
                'name': name, 'value': value,
                'encrypted': encrypted,
                'category': field_category,
            })
        return data

    def send_signal(self, serializer):
        category = self.get_category()
        category_setting_updated.send(sender=self.__class__, category=category, serializer=serializer)

    @staticmethod
    def revalidate_settings(serializer: Serializer) -> None:
        data = serializer.validated_data
        refreshed = serializer.validate(dict(data))
        data.clear()
        data.update(refreshed)

    def perform_update(self, serializer: BaseSerializer) -> None:
        # SettingsApi.get_object() supplies a mutable snapshot for every update.
        if not isinstance(serializer, Serializer) or not isinstance(serializer.instance, dict):
            raise TypeError('Settings updates require a serializer bound to a settings dictionary.')
        category = self.get_category()
        if category in AUTH_SECRET_FIELDS or category in AUTH_PRIVATE_KEY_FIELDS or category == 'keycloak':
            with settings_lock(category), transaction.atomic():
                # A clear may have committed while this request was validating.
                serializer.instance.update(secret_overrides(category, serializer.fields))
                if category in ('oidc', 'keycloak'):
                    serializer.instance.update(get_oidc_tls_settings(from_db=True))
                    self.revalidate_settings(serializer)
                self.save_settings(serializer)
            return
        if self.get_category() == 'email_content':
            from notifications.user_created_template import user_created_template_lock
            with user_created_template_lock(), transaction.atomic():
                self.save_settings(serializer)
            return
        if self.get_category() in LDAP_TLS_FILES:
            with ldap_settings_lock(self.get_category()), transaction.atomic():
                # A credential may have been cleared between validation and this lock.
                serializer.instance.update(get_ldap_secret_overrides(self.get_category()))
                self.save_settings(serializer)
            return
        if self.get_category() == 'email':
            with email_settings_lock(), transaction.atomic():
                current = get_email_tls_settings()
                serializer.context['email_settings'] = current
                serializer.instance.update(current)
                serializer.instance['EMAIL_HOST_PASSWORD_CONFIGURED'] = email_password_configured()
                # A clear operation may have committed after initial validation.
                # Recheck omitted dependencies before writing a concurrent PATCH.
                self.revalidate_settings(serializer)
                self.save_settings(serializer)
            return
        if category in SERVICE_SECRET_FIELDS:
            with settings_lock(category):
                if category == 'ssh_ca':
                    serializer.instance = self.get_object()
                    self.revalidate_settings(serializer)
                else:
                    serializer.instance.update(secret_overrides(category, serializer.fields))
                self.save_general_settings(serializer)
            return
        self.save_general_settings(serializer)

    def save_general_settings(self, serializer):
        self.validate_ssh_ca_fallback_destination(serializer)
        self.prepare_openbao_mount_change(serializer)
        self.prepare_ssh_ca_config(serializer)
        from authentication.services.client_login_session import (
            client_login_policy, client_policy_lock, update_client_session_lifetimes,
        )

        policy_fields = {
            'SECURITY_CLIENT_REAUTH_ON_EXIT', 'SECURITY_CLIENT_IDLE_LOCK_TIME',
            'SECURITY_CLIENT_MAX_SESSION_TIME',
        }
        updating_policy = bool(policy_fields.intersection(self.request.data))
        # Serialize policy writes with client authorization and refresh.
        # Read the database here: another worker's settings pub/sub may lag behind.
        with client_policy_lock() if (updating_policy or 'SECURITY_WEB_IDLE_LOCK_TIME' in self.request.data) else nullcontext():
            with transaction.atomic():
                old_policy = client_login_policy(use_cache=False) if updating_policy else None
                self.save_settings(serializer)
                if updating_policy:
                    policy = client_login_policy(use_cache=False)
                    if old_policy['max_session_time'] != policy['max_session_time']:
                        update_client_session_lifetimes(policy)

    def save_settings(self, serializer):
        post_data_names = list(self.request.data.keys())
        if self.get_category() == 'email' and serializer.validated_data.get('EMAIL_CACERT_CONTENT'):
            post_data_names.append('EMAIL_CACERT_FILENAME')
        if self.get_category() in ('oidc', 'keycloak') and 'AUTH_OPENID_CERT_VERIFY_MODE' in serializer.validated_data:
            post_data_names.extend(['AUTH_OPENID_CERT_VERIFY_MODE', 'AUTH_OPENID_IGNORE_SSL_VERIFICATION'])
        if self.get_category() == 'ssh_ca' and 'SSH_CA_OPENBAO_CERT_VERIFY_MODE' in serializer.validated_data:
            post_data_names.extend(['SSH_CA_OPENBAO_CERT_VERIFY_MODE', 'SSH_CA_OPENBAO_VERIFY_TLS'])
        settings_items = self.parse_serializer_data(serializer)
        serializer_data = getattr(serializer, 'data', {})

        for item in settings_items:
            if item['name'] not in post_data_names:
                continue
            changed, setting = Setting.update_or_create(**item)
            if not changed:
                continue
            from authentication.services.idle_lock import clamp_idle_lock_preferences
            if setting.name in ('SECURITY_WEB_IDLE_LOCK_TIME', 'SECURITY_CLIENT_IDLE_LOCK_TIME', 'SECURITY_CLIENT_MAX_SESSION_TIME'):
                clamp_idle_lock_preferences(setting.name, setting.cleaned_value)
            # Preserve the serializer's write-only contract in PATCH responses.
            if not serializer.fields[setting.name].write_only:
                serializer_data[setting.name] = setting.cleaned_value

        setattr(serializer, '_data', serializer_data)
        if hasattr(serializer, 'post_save'):
            serializer.post_save()
        self.send_signal(serializer)
        if self.get_category() in LDAP_TLS_FILES:
            self.clean_ldap_user_dn_cache()

    def validate_ssh_ca_fallback_destination(self, serializer):
        if self.get_category() != 'openbao' and getattr(serializer, 'provider_category', None) != 'openbao':
            return
        if settings.SSH_CA_OPENBAO_ADDR or not settings.SSH_CA_OPENBAO_TOKEN:
            return

        address_field = 'VAULT_OPENBAO_ADDR'
        new_address = serializer.validated_data.get(address_field, settings.VAULT_OPENBAO_ADDR)
        if (new_address or '') == (settings.VAULT_OPENBAO_ADDR or ''):
            return

        # Protect retained SSH CA tokens even while SSH CA is disabled.
        raise ValidationError({
            address_field: _(
                'Set an explicit OpenBao address in the SSH CA settings before changing '
                'the Vault address. The stored SSH CA token still uses this address.'
            )
        })

    def prepare_ssh_ca_config(self, serializer):
        if self.request.query_params.get('category') != 'ssh_ca':
            return

        config = serializer.connection_config()
        if not config.SSH_CA_ENABLED:
            return

        from authentication.services import get_ssh_ca_client

        client = get_ssh_ca_client(config)
        ok, error = client.is_active(ttl=config.SSH_CA_OPENBAO_TTL)
        if not ok:
            raise ValidationError({'SSH_CA_OPENBAO_MOUNT_POINT': error})

    def prepare_openbao_mount_change(self, serializer):
        if self.get_category() != 'openbao' and getattr(serializer, 'provider_category', None) != 'openbao':
            return

        new_mount_point = serializer.validated_data.get('VAULT_OPENBAO_MOUNT_POINT')
        old_mount_point = settings.VAULT_OPENBAO_MOUNT_POINT
        if not new_mount_point or new_mount_point.strip('/') == old_mount_point.strip('/'):
            return

        from accounts.backends.openbao.service import OpenBaoKVClient

        data = serializer.validated_data

        def target_value(name):
            value = data.get(name)
            if value in ('', None):
                return getattr(settings, name, None)
            return value

        source = OpenBaoKVClient(
            addr=settings.VAULT_OPENBAO_ADDR,
            token=settings.VAULT_OPENBAO_TOKEN,
            mount_point=old_mount_point,
            timeout=settings.VAULT_OPENBAO_TIMEOUT,
            verify_tls=settings.VAULT_OPENBAO_VERIFY_TLS,
            ca_cert=settings.VAULT_OPENBAO_CACERT_CONTENT,
            ca_cert_file=settings.VAULT_OPENBAO_CACERT_FILE,
        )
        target = OpenBaoKVClient(
            addr=target_value('VAULT_OPENBAO_ADDR'),
            token=target_value('VAULT_OPENBAO_TOKEN'),
            mount_point=new_mount_point,
            timeout=target_value('VAULT_OPENBAO_TIMEOUT'),
            verify_tls=target_value('VAULT_OPENBAO_VERIFY_TLS'),
            ca_cert=target_value('VAULT_OPENBAO_CACERT_CONTENT'),
            ca_cert_file=settings.VAULT_OPENBAO_CACERT_FILE,
        )

        ok, error = target.is_active()
        if not ok:
            raise ValidationError({'VAULT_OPENBAO_MOUNT_POINT': error})

        if settings.VAULT_ENABLED and settings.VAULT_BACKEND == 'openbao':
            try:
                target.copy_current_secrets_from(source)
            except Exception as e:
                logger.exception('Migrate OpenBao mount point failed: %s', e)
                raise ValidationError({
                    'VAULT_OPENBAO_MOUNT_POINT': f'Migrate OpenBao data failed: {e}'
                }) from e

    def clean_ldap_user_dn_cache(self) -> None:
        # delete_pattern is provided by django-redis through Django's cache proxy.
        delete_pattern = getattr(cache, 'delete_pattern')
        del_count = delete_pattern(f'django_auth_{self.get_category()}.user_dn.*')
        logger.debug(f'clear LDAP user_dn_cache count={del_count}')


@method_decorator(transaction.non_atomic_requests, name='dispatch')
class ServiceSecretClearAPI(APIView):
    serializer_class = serializers.ServiceSecretClearSerializer
    permission_classes = (RBACPermission,)

    def check_permissions(self, request):
        if request.method == 'POST':
            serializer = self.serializer_class(data=request.data)
            serializer.is_valid(raise_exception=True)
            self.secret = serializer.validated_data
            category = self.secret['category']
            self.rbac_perms = {'POST': SettingsApi.rbac_category_permissions[category]}
            if category in AUTH_PRIVATE_KEY_FIELDS:
                self.permission_classes = (RBACPermission, IsValidLicense)
        super().check_permissions(request)

    def post(self, request: Request) -> Response:
        category, field = self.secret['category'], self.secret['field']
        storage_category = category
        with settings_lock(category), ExitStack() as stack:
            if category == 'sms':
                storage_category = serializers.SMS_FIELD_PROVIDERS[field]
            elif category == 'vault':
                from accounts.tasks.vault import VAULT_TRANSFER_LOCK_NAME

                provider = serializers.active_vault_form_serializer()()
                if field not in provider.fields or not provider.provider_category:
                    raise ValidationError({'field': _('Unknown field')})
                storage_category = provider.provider_category
                # Do not invalidate the credentials used by an ongoing transfer.
                transfer_lock = DistributedLock(VAULT_TRANSFER_LOCK_NAME)
                if not transfer_lock.acquire(blocking=False):
                    detail = _('Wait for account sync or restore to finish before clearing this credential.')
                    return Response({'detail': detail}, status=status.HTTP_409_CONFLICT)
                stack.callback(transfer_lock.release)

            with transaction.atomic():
                # An encrypted empty override also masks any config-provided secret.
                Setting.update_or_create(name=field, value='', encrypted=True, category=storage_category)
        return Response({f'{field}_CONFIGURED': False})


class SettingsLogoApi(APIView):
    permission_classes = (AllowAny,)

    def get(self, request, *args, **kwargs):
        size = request.GET.get('size', 'small')
        interface_data = get_interface_setting_or_default()
        if size == 'small':
            logo_path = interface_data['logo_logout']
        else:
            logo_path = interface_data['logo_index']

        if logo_path.startswith('/media/'):
            logo_path = logo_path.replace('/media/', '')
            document_root = settings.MEDIA_ROOT
        elif logo_path.startswith('/static/'):
            logo_path = logo_path.replace('/static/', '/')
            document_root = settings.STATIC_ROOT
        else:
            return HttpResponse(status=status.HTTP_404_NOT_FOUND)
        return serve(request, logo_path, document_root=document_root)


class ClientCompatibilityView(APIView):
    # This endpoint is used before login; stale cookies/tokens must not require authentication.
    authentication_classes = ()
    permission_classes = (AllowAny,)
    throttle_classes = ()

    def get(self, request, *args, **kwargs):
        response = Response({
            'schema_version': 1,
            'core_version': settings.VERSION,
            'min_client_version': settings.MIN_CLIENT_VERSION,
        })
        response['Cache-Control'] = 'no-store'
        return response


class ClientVersionView(APIView):
    permission_classes = (AllowAny,)

    def get(self, request, *args, **kwargs):
        return Response(['4.0.0', '4.1.0', '4.1.1', '4.1.2', '5.0.0', '5.1.0'], status=status.HTTP_200_OK)
