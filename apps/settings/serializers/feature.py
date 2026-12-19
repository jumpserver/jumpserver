import re
import ssl
import uuid
from ipaddress import ip_network
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.utils import timezone
from django.utils.functional import lazy
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from common.serializers.fields import EncryptedField
from common.utils import date_expired_default
from ops.ansible.docker import ANSIBLE_EE_IMAGE
from settings.certificates import certificate_summary
from settings.ssh_ca_settings import ssh_ca_trust
from tickets.const import TicketApplyAssetScope

from .tls import CertificateVerifyMode

__all__ = [
    'AnnouncementSettingSerializer', 'OpsSettingSerializer', 'VaultSettingSerializer',
    'OpenBaoSerializer', 'HashicorpKVSerializer', 'AzureKVSerializer', 'TicketSettingSerializer',
    'ChatAISettingSerializer', 'VirtualAppSerializer', 'AmazonSMSerializer',
    'SSHCAOpenBaoSerializer', 'active_vault_form_serializer',
]

ANSIBLE_DOCKER_HELP_TEXT = lazy(
    lambda: _(
        'Run Ansible jobs in the persistent container (%(image)s) over SSH. '
        'To run jobs locally instead, disable "Docker isolation for Ansible" under '
        'System Settings > Feature Settings > Job Center. '
        'Configure the executor address and SSH credentials before enabling isolation.'
    ) % {'image': ANSIBLE_EE_IMAGE},
    str,
)()


def validate_chat_ai_url(value: str, *, proxy: bool = False) -> None:
    message = (
        _('Enter an HTTP or HTTPS proxy URL without credentials, a path, a query or a fragment.')
        if proxy else _('Enter a valid HTTP or HTTPS URL.')
    )
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        raise ValidationError(message) from None
    if (
        url.scheme not in ('http', 'https') or not url.hostname or
        url.username is not None or (proxy and url.path not in ('', '/')) or
        port == 0 or url.netloc.endswith(':') or '?' in value or '#' in value or
        '\\' in value or not re.fullmatch(r'[!-~]+', value)
    ):
        raise ValidationError(message)
    # Docker service names are valid hosts even without a domain suffix.
    if not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', url.hostname):
        URLValidator(schemes=['http', 'https'], message=message)(value)


def validate_chat_ai_proxy(value: str) -> None:
    validate_chat_ai_url(value, proxy=True)


def validate_secret_destination(attrs, secret_field, destination_fields):
    if attrs.get(secret_field) or not getattr(settings, secret_field, ''):
        return
    if any(
        name in attrs and (attrs[name] or '') != (getattr(settings, name, '') or '')
        for name in destination_fields
    ):
        raise serializers.ValidationError({
            secret_field: _('Enter a new credential when changing its destination.')
        })


def validate_openbao_ca_certificate(value):
    if not value:
        return value
    if 'PRIVATE KEY-----' in value:
        raise serializers.ValidationError(
            _('A CA certificate must not contain a private key')
        )
    try:
        ssl.create_default_context(cadata=value)
    except (ValueError, ssl.SSLError):
        raise serializers.ValidationError(_('Invalid PEM CA certificate'))
    return value


def openbao_ca_summary(serializer, instance, content_field):
    # Settings responses are rendered before persistence. Blank uploads keep the saved CA.
    content = getattr(serializer, '_validated_data', {}).get(content_field) or instance.get(content_field)
    if not content:
        return None
    try:
        return certificate_summary(content)
    except serializers.ValidationError:
        return {'invalid': True, 'certificates': []}


def validate_ssh_ca_openbao_address(value):
    try:
        parsed = urlsplit(value)
        parsed.port
    except ValueError:
        parsed = None

    hostname = parsed.hostname if parsed else ''
    valid = (
        value.isascii() and all(0x21 <= ord(char) <= 0x7e for char in value) and
        parsed and parsed.scheme in ('http', 'https') and hostname and
        not parsed.query and not parsed.fragment
    )
    if valid:
        try:
            URLValidator(schemes=('http', 'https'))(value)
            return
        except ValidationError:
            # Django rejects single-label service names such as the Docker
            # hostname in http://openbao:8200. They are valid internal targets.
            valid = (
                '.' not in hostname and ':' not in hostname and
                re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', hostname)
            )
            if valid:
                return

    raise serializers.ValidationError(_('address invalid: `{}`').format(value))


def validate_ssh_ca_source_addresses(value):
    for cidr in value.split(','):
        cidr = cidr.strip()
        try:
            if '/' not in cidr:
                raise ValueError
            ip_network(cidr, strict=False)
        except ValueError:
            raise serializers.ValidationError(
                _('IP address invalid: `{}`').format(cidr or value)
            )


class AnnouncementSerializer(serializers.Serializer):
    ID = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    SUBJECT = serializers.CharField(required=False, allow_blank=True, max_length=1024, label=_("Subject"))
    CONTENT = serializers.CharField(required=False, allow_blank=True, label=_("Content"), trim_whitespace=False)
    LINK = serializers.URLField(
        required=False, allow_null=True, allow_blank=True,
        label=_("More Link"), default='',
    )
    DATE_START = serializers.DateTimeField(default=timezone.now, label=_("Date start"))
    DATE_END = serializers.DateTimeField(default=date_expired_default, label=_("Date end"))

    def to_representation(self, instance):
        defaults = {'ID': '', 'SUBJECT': '', 'CONTENT': '', 'LINK': '', 'ENABLED': False}
        data = {**defaults, **instance}
        return super().to_representation(data)

    def to_internal_value(self, data):
        result = super().to_internal_value(data)
        result['ID'] = str(uuid.uuid4())
        return result


class AnnouncementSettingSerializer(serializers.Serializer):
    PREFIX_TITLE = _('Announcement')

    ANNOUNCEMENT_ENABLED = serializers.BooleanField(label=_('Announcement'), default=True)
    ANNOUNCEMENT = AnnouncementSerializer(required=False, label=_("Announcement"))

    def validate(self, attrs):
        current = self.instance or {}
        if not attrs.get('ANNOUNCEMENT_ENABLED', current.get('ANNOUNCEMENT_ENABLED', True)):
            return attrs
        # A toggle-only PATCH publishes the saved draft. A supplied document replaces it.
        announcement = attrs.get('ANNOUNCEMENT', current.get('ANNOUNCEMENT')) or {}
        fields = self.fields['ANNOUNCEMENT'].fields
        errors = {
            name: [fields[name].error_messages['blank' if name in announcement else 'required']]
            for name in ('SUBJECT', 'CONTENT') if not (announcement.get(name) or '').strip()
        }
        if errors:
            raise serializers.ValidationError({'ANNOUNCEMENT': errors})
        return attrs


class BaseVaultSettingSerializer(serializers.Serializer):

    def post_save(self):
        from accounts.signal_handlers import vault_pub_sub
        vault_pub_sub.publish('vault')


class VaultSettingSerializer(BaseVaultSettingSerializer, serializers.Serializer):
    PREFIX_TITLE = _('Vault')

    VAULT_ENABLED = serializers.BooleanField(
        required=False, label=_('Vault'), read_only=True
    )
    VAULT_BACKEND = serializers.CharField(
        max_length=16, required=False, label=_('Vault provider'), read_only=True
    )
    HISTORY_ACCOUNT_CLEAN_LIMIT = serializers.IntegerField(
        default=999, max_value=999, min_value=1,
        required=False, label=_('Record limit'),
        help_text=_(
            'If the specific value is less than 999 (default), '
            'the system will automatically perform a task every night: '
            'check and delete historical accounts that exceed the predetermined number. '
            'If the value reaches or exceeds 999 (default), '
            'no historical account deletion will be performed'
        )
    )


class OpenBaoSerializer(BaseVaultSettingSerializer, serializers.Serializer):
    PREFIX_TITLE = _('OpenBao')
    VAULT_OPENBAO_ADDR = serializers.CharField(
        max_length=256, allow_blank=True, required=False, label=_('OpenBao address')
    )
    VAULT_OPENBAO_TOKEN = EncryptedField(
        max_length=4096, allow_blank=True, required=False, label=_('Token'), default=''
    )
    VAULT_OPENBAO_MOUNT_POINT = serializers.CharField(
        max_length=256, allow_blank=True, required=False, label=_('Mount Point')
    )
    VAULT_OPENBAO_TIMEOUT = serializers.IntegerField(
        max_value=120, min_value=1, required=False, label=_('Timeout')
    )
    VAULT_OPENBAO_VERIFY_TLS = serializers.BooleanField(
        required=False, label=_('Verify TLS certificate')
    )
    VAULT_OPENBAO_CACERT_CONTENT = EncryptedField(
        allow_blank=True, required=False, write_only=True,
        max_length=1024 * 1024,
        label=_('CA certificate'),
        help_text=_('PEM CA certificate used to verify the OpenBao server'),
        validators=[validate_openbao_ca_certificate],
    )

    VAULT_OPENBAO_CACERT_SUMMARY = serializers.SerializerMethodField()

    def get_VAULT_OPENBAO_CACERT_SUMMARY(self, instance):
        return openbao_ca_summary(self, instance, 'VAULT_OPENBAO_CACERT_CONTENT')

    def validate(self, attrs):
        validate_secret_destination(attrs, 'VAULT_OPENBAO_TOKEN', ('VAULT_OPENBAO_ADDR',))
        return attrs


class SSHCAOpenBaoSerializer(serializers.Serializer):
    PREFIX_TITLE = _('OpenBao SSH CA')

    SSH_CA_ENABLED = serializers.BooleanField(required=False, label=_('Enabled'))
    SSH_CA_OPENBAO_ADDR = serializers.CharField(
        max_length=256, allow_blank=True, required=False, label=_('OpenBao address'),
        validators=[validate_ssh_ca_openbao_address]
    )
    SSH_CA_OPENBAO_TOKEN = EncryptedField(
        max_length=4096, allow_blank=True, required=False, label=_('Token'), default=''
    )
    SSH_CA_OPENBAO_MOUNT_POINT = serializers.CharField(
        max_length=256, allow_blank=True, required=False, label=_('Mount Point')
    )
    SSH_CA_OPENBAO_ROLE = serializers.CharField(
        max_length=256, allow_blank=True, required=False, label=_('Role')
    )
    SSH_CA_OPENBAO_TTL = serializers.IntegerField(
        max_value=3600, min_value=30, required=False,
        label=_('Certificate validity (seconds)')
    )
    SSH_CA_OPENBAO_TIMEOUT = serializers.IntegerField(
        max_value=120, min_value=1, required=False, label=_('Timeout')
    )
    SSH_CA_OPENBAO_VERIFY_TLS = serializers.BooleanField(
        required=False, label=_('Verify TLS certificate')
    )
    SSH_CA_OPENBAO_CERT_VERIFY_MODE = serializers.ChoiceField(
        required=False, choices=CertificateVerifyMode.choices, label=_('Certificate verification')
    )
    SSH_CA_OPENBAO_CACERT_CONTENT = EncryptedField(
        allow_blank=True, required=False, write_only=True,
        max_length=1024 * 1024,
        label=_('CA certificate'),
        help_text=_('PEM CA certificate used to verify the OpenBao server'),
        validators=[validate_openbao_ca_certificate],
    )
    SSH_CA_OPENBAO_CACERT_SUMMARY = serializers.SerializerMethodField()
    SSH_CA_OPENBAO_SOURCE_ADDRESS = serializers.CharField(
        max_length=1024, allow_blank=True, required=False,
        label=_('Allowed source addresses'),
        help_text=_('Comma-separated CIDRs seen by the target SSH server'),
        validators=[validate_ssh_ca_source_addresses]
    )

    def get_SSH_CA_OPENBAO_CACERT_SUMMARY(self, instance):
        return openbao_ca_summary(self, instance, 'SSH_CA_OPENBAO_CACERT_CONTENT')

    def to_representation(self, instance):
        data = super().to_representation(instance)
        trust = ssh_ca_trust(instance, getattr(self, '_validated_data', None))
        data['SSH_CA_OPENBAO_CERT_VERIFY_MODE'] = trust.mode
        data['SSH_CA_OPENBAO_VERIFY_TLS'] = trust.mode != CertificateVerifyMode.none
        if not trust.content and trust.ca_file:
            path = Path(trust.ca_file)
            try:
                summary = certificate_summary(path.read_text(encoding='ascii'), filename=path.name)
            except (OSError, UnicodeError, serializers.ValidationError):
                summary = {'invalid': True, 'certificates': []}
            if trust.builtin_only:
                summary['builtin_only'] = True
            data['SSH_CA_OPENBAO_CACERT_SUMMARY'] = summary
        return data

    def validate(self, attrs):
        address_field = 'SSH_CA_OPENBAO_ADDR'
        token_field = 'SSH_CA_OPENBAO_TOKEN'
        current = self.instance or {}
        stored_token = current.get(token_field, settings.SSH_CA_OPENBAO_TOKEN)
        current_address = current.get(address_field, settings.SSH_CA_OPENBAO_ADDR) or settings.VAULT_OPENBAO_ADDR
        new_address = attrs.get(address_field, current_address) or settings.VAULT_OPENBAO_ADDR
        # Pinning the inherited Vault address does not change the destination.
        if new_address != current_address and stored_token and not attrs.get(token_field):
            raise serializers.ValidationError({
                token_field: _('Enter a new credential when changing its destination.')
            })
        trust = ssh_ca_trust(current, attrs)
        if trust.mode == CertificateVerifyMode.custom_ca and not (trust.content or trust.ca_file):
            raise serializers.ValidationError({'SSH_CA_OPENBAO_CACERT_CONTENT': _('A CA certificate is required')})
        if 'SSH_CA_OPENBAO_CERT_VERIFY_MODE' in attrs or 'SSH_CA_OPENBAO_VERIFY_TLS' in attrs:
            attrs['SSH_CA_OPENBAO_CERT_VERIFY_MODE'] = trust.mode
            attrs['SSH_CA_OPENBAO_VERIFY_TLS'] = trust.mode != CertificateVerifyMode.none
        return attrs

    def connection_config(self) -> SimpleNamespace:
        current = self.instance or {}
        data = {**current, **self.validated_data}
        for field in ('SSH_CA_OPENBAO_TOKEN', 'SSH_CA_OPENBAO_CACERT_CONTENT'):
            if not data.get(field):
                data[field] = current[field]
        return SimpleNamespace(**data, SSH_CA_OPENBAO_CACERT_FILE=settings.SSH_CA_OPENBAO_CACERT_FILE)


class HashicorpKVSerializer(BaseVaultSettingSerializer, serializers.Serializer):
    PREFIX_TITLE = _('HCP Vault')
    VAULT_HCP_HOST = serializers.CharField(
        max_length=256, allow_blank=True, required=False, label=_('Host')
    )
    VAULT_HCP_TOKEN = EncryptedField(
        max_length=256, allow_blank=True, required=False, label=_('Token'), default=''
    )
    VAULT_HCP_MOUNT_POINT = serializers.CharField(
        max_length=256, allow_blank=True, required=False, label=_('Mount Point')
    )

    def validate(self, attrs):
        validate_secret_destination(attrs, 'VAULT_HCP_TOKEN', ('VAULT_HCP_HOST',))
        return attrs


class AzureKVSerializer(BaseVaultSettingSerializer, serializers.Serializer):
    PREFIX_TITLE = _('Azure Key Vault')
    VAULT_AZURE_HOST = serializers.CharField(
        max_length=256, allow_blank=True, required=False, label=_('Host')
    )
    VAULT_AZURE_CLIENT_ID = serializers.CharField(
        max_length=128, allow_blank=True, required=False, label=_('Client ID')
    )
    VAULT_AZURE_CLIENT_SECRET = EncryptedField(
        max_length=4096, allow_blank=True, required=False, label=_('Client Secret'), default=''
    )
    VAULT_AZURE_TENANT_ID = serializers.CharField(
        max_length=128, allow_blank=True, required=False, label=_('Tenant ID')
    )


class AmazonSMSerializer(serializers.Serializer):
    PREFIX_TITLE = _('Amazon Secrets Manager')
    VAULT_AWS_REGION_NAME = serializers.CharField(
        max_length=256, required=True, label=_('Region')
    )
    VAULT_AWS_ACCESS_KEY_ID = serializers.CharField(
        max_length=1024, required=True, label=_('Access key ID')
    )
    VAULT_AWS_ACCESS_SECRET_KEY = EncryptedField(
        max_length=1024, required=False, allow_blank=True,
        label=_('Access key secret'), default=''
    )


class VaultFormSerializer(VaultSettingSerializer):
    provider_category = None

    def to_internal_value(self, data):
        # Reject stale provider fields if the deployment changed after the page opened.
        if isinstance(data, dict):
            unknown = data.keys() - self.fields.keys()
            if unknown:
                raise serializers.ValidationError({key: _('Unknown field') for key in unknown})
        return super().to_internal_value(data)


class OpenBaoFormSerializer(VaultFormSerializer, OpenBaoSerializer):
    provider_category = 'openbao'


class HashicorpFormSerializer(VaultFormSerializer, HashicorpKVSerializer):
    provider_category = 'hcp'


class AzureFormSerializer(VaultFormSerializer, AzureKVSerializer):
    provider_category = 'azure_kv'


class AmazonFormSerializer(VaultFormSerializer, AmazonSMSerializer):
    provider_category = 'aws_sm'


def active_vault_form_serializer():
    if not settings.VAULT_ENABLED:
        return VaultFormSerializer
    providers = {
        'openbao': OpenBaoFormSerializer, 'hcp': HashicorpFormSerializer,
        'azure': AzureFormSerializer, 'aws': AmazonFormSerializer,
    }
    return providers.get(settings.VAULT_BACKEND, VaultFormSerializer)


class ChatAISettingSerializer(serializers.Serializer):
    PREFIX_TITLE = _('Chat AI')

    CHAT_AI_ENABLED = serializers.BooleanField(
        required=False, label=_('Chat AI')
    )
    CHAT_AI_METHOD = serializers.ChoiceField(
        choices=(('api', _('Built-in API')), ('iframe', _('iframe embed'))),
        required=False, label=_('Method'),
    )
    CHAT_AI_EMBED_URL = serializers.URLField(
        allow_blank=True, required=False, label=_('iframe URL'),
        help_text=_('The page URL loaded in the isolated AI assistant iframe.'),
        validators=[URLValidator(schemes=('http', 'https'))],
    )
    CHAT_AI_BASE_URL = serializers.CharField(
        allow_blank=True, required=False, label=_('Base URL'),
        validators=[validate_chat_ai_url],
        help_text=_('OpenAI-compatible API base URL, usually ending in /v1.')
    )
    CHAT_AI_API_KEY = EncryptedField(
        allow_blank=True, required=False, label=_('API Key'),
    )
    CHAT_AI_API_TYPE = serializers.ChoiceField(
        choices=(('auto', _('Auto')), ('responses', 'Responses API'),
                 ('chat_completions', 'Chat Completions')),
        required=False, label=_('Model API type'),
    )
    CHAT_AI_IGNORE_VERIFY_CERTS = serializers.BooleanField(
        required=False, label=_('Ignore certificate verification (insecure)'),
    )
    CHAT_AI_PROXY = serializers.CharField(
        allow_blank=True, required=False, label=_('Proxy'),
        validators=[validate_chat_ai_proxy],
        help_text=_('HTTP or HTTPS proxy used to reach the model provider.')
    )
    CHAT_AI_MODEL = serializers.CharField(
        max_length=256, allow_blank=True, required=False, label=_('Model'),
        help_text=_('Discover models from the provider or enter a model ID manually.')
    )

    def validate(self, attrs: dict) -> dict:
        if 'CHAT_AI_API_KEY' in attrs:
            attrs['CHAT_AI_API_KEY'] = attrs['CHAT_AI_API_KEY'].strip()
        validate_secret_destination(
            attrs, 'CHAT_AI_API_KEY', ('CHAT_AI_BASE_URL', 'CHAT_AI_PROXY')
        )
        enabled = attrs.get('CHAT_AI_ENABLED', settings.CHAT_AI_ENABLED)
        method = attrs.get('CHAT_AI_METHOD', settings.CHAT_AI_METHOD)
        # Discovery and connection tests always use the built-in provider, even
        # when the saved assistant is disabled or uses an iframe.
        if self.context.get('check_provider'):
            method = 'api'
        elif not enabled:
            return attrs

        field_name = (
            'CHAT_AI_EMBED_URL' if method == 'iframe' else 'CHAT_AI_BASE_URL'
        )
        value = attrs.get(field_name, getattr(settings, field_name))
        if not str(value or '').strip():
            raise serializers.ValidationError({
                field_name: self.fields[field_name].error_messages['blank']
            })
        if field_name not in attrs:
            try:
                self.fields[field_name].run_validation(value)
            except serializers.ValidationError as exc:
                raise serializers.ValidationError({
                    field_name: exc.detail
                }) from exc
        if method == 'api':
            saved_key = (self.instance or {}).get('CHAT_AI_API_KEY', settings.CHAT_AI_API_KEY)
            if not (attrs.get('CHAT_AI_API_KEY') or saved_key or '').strip():
                raise serializers.ValidationError({
                    'CHAT_AI_API_KEY': self.fields['CHAT_AI_API_KEY'].error_messages['required']
                })
        return attrs


class TicketSettingSerializer(serializers.Serializer):
    PREFIX_TITLE = _('Ticket')

    TICKET_ATTACHMENT_RETENTION_DAYS = serializers.IntegerField(
        min_value=1, max_value=3650, required=False, label=_('Attachment retention days'),
        help_text=_('How many days to keep ticket attachments before automatic cleanup'),
    )

    TICKETS_ENABLED = serializers.BooleanField(required=False, default=True, label=_("Ticket"))
    TICKETS_DIRECT_APPROVE = serializers.BooleanField(
        required=False, default=False, label=_("Approval without login"),
        help_text=_('Allow direct approval ticket without login')
    )
    TICKET_APPLY_ASSET_SCOPE = serializers.ChoiceField(
        choices=TicketApplyAssetScope.choices, required=False,
        label=_("Asset application scope"),
        help_text=_(
            "Specifies which assets users can select when requesting access via a ticket.<br>"
            "<b>All assets:</b> All assets in the ticket's organization, even if the user has no existing permission.<br>"
            "<b>Permed assets:</b> Assets included in permission rules assigned to the user or their user groups, "
            "including inactive, expired and not-yet-effective rules.<br>"
            "<b>Permed valid assets:</b> Assets included in valid permission rules assigned to the user or their "
            "user groups. The rule must be enabled, and the current time must be between its start and end times."
        )
    )
    TICKET_AUTHORIZE_DEFAULT_TIME = serializers.IntegerField(
        min_value=1, max_value=999999, required=False,
        label=_("Period"),
        help_text=_('New asset access requests use this duration to prefill the end time')
    )
    TICKET_AUTHORIZE_DEFAULT_TIME_UNIT = serializers.ChoiceField(
        choices=[('day', _("day")), ('hour', _("hour"))],
        label=_("Unit"), required=False, help_text=_("The unit of period")
    )


class OpsSettingSerializer(serializers.Serializer):
    PREFIX_TITLE = _('Feature')

    SECURITY_COMMAND_EXECUTION = serializers.BooleanField(
        required=False, label=_('Job Center'),
        help_text=_('Allow users to use the Job Center to execute jobs')
    )
    ANSIBLE_DOCKER_ENABLED = serializers.BooleanField(
        required=False,
        label=_('Docker isolation for Ansible'),
        help_text=ANSIBLE_DOCKER_HELP_TEXT,
    )
    SECURITY_COMMAND_BLACKLIST = serializers.ListField(
        child=serializers.CharField(max_length=1024),
        label=_('Command blacklist'),
        help_text=_("Command blacklist in Adhoc"),
        default=list,
    )


class VirtualAppSerializer(serializers.Serializer):
    PREFIX_TITLE = _('Virtual app')

    VIRTUAL_APP_ENABLED = serializers.BooleanField(
        required=False, label=_('Virtual App'),
        help_text=_(
            'Virtual applications, you can use the Linux operating system as an application server '
            'in remote applications.'
        )
    )
