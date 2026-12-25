from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from common.serializers.fields import EncryptedField
from settings.ldap_settings import LDAP_TLS_FILES
from users.models import User
from .base import OrgListField
from .mixin import LDAPSerializerMixin

__all__ = [
    'LDAPTestConfigSerializer', 'LDAPUserSerializer', 'LDAPTestLoginSerializer',
    'LDAPSettingSerializer', 'LDAPUserQuerySerializer', 'LDAPCertificateClearSerializer',
]


class LDAPCertificateClearSerializer(serializers.Serializer):
    def get_fields(self):
        category = self.context.get('category', 'ldap')
        return {'field': serializers.ChoiceField(choices=tuple(LDAP_TLS_FILES[category]))}


class LDAPTestConfigSerializer(serializers.Serializer):
    AUTH_LDAP_SERVER_URI = serializers.CharField(max_length=1024)
    AUTH_LDAP_CONNECT_TIMEOUT = serializers.IntegerField(min_value=1, max_value=300, required=False)
    AUTH_LDAP_BIND_DN = serializers.CharField(max_length=1024, required=False, allow_blank=True)
    AUTH_LDAP_BIND_PASSWORD = EncryptedField(required=False, allow_blank=True)
    AUTH_LDAP_SEARCH_OU = serializers.CharField()
    AUTH_LDAP_SEARCH_FILTER = serializers.CharField()
    AUTH_LDAP_USER_ATTR_MAP = serializers.JSONField()
    AUTH_LDAP_START_TLS = serializers.BooleanField(required=False)
    AUTH_LDAP_CACERT_CONTENT = EncryptedField(required=False, allow_blank=True)
    AUTH_LDAP_CERT_CONTENT = EncryptedField(required=False, allow_blank=True)
    AUTH_LDAP_KEY_CONTENT = EncryptedField(required=False, allow_blank=True)
    AUTH_LDAP = serializers.BooleanField(required=False)


class LDAPTestLoginSerializer(serializers.Serializer):
    username = serializers.CharField(max_length=1024, required=True)
    password = EncryptedField(max_length=2014, required=True, label=_("Password"))


class LDAPUserQuerySerializer(serializers.Serializer):
    category = serializers.ChoiceField(
        choices=(User.Source.ldap.value, User.Source.ldap_ha.value),
        default=User.Source.ldap.value,
    )
    existing = serializers.BooleanField(required=False)


class LDAPUserSerializer(serializers.Serializer):
    id = serializers.CharField()
    username = serializers.CharField()
    name = serializers.CharField()
    email = serializers.CharField()
    groups = serializers.ListField(child=serializers.CharField(), default=[])
    existing = serializers.BooleanField(read_only=True)
    status = serializers.JSONField(read_only=True)


class LDAPSettingSerializer(LDAPSerializerMixin, serializers.Serializer):
    # encrypt_fields 现在使用 write_only 来判断了
    PREFIX_TITLE = _('LDAP')

    AUTH_LDAP_SERVER_URI = serializers.CharField(
        required=True, max_length=1024, label=_('Server'),
        help_text=_('LDAP server URI')
    )
    AUTH_LDAP_BIND_DN = serializers.CharField(
        required=False, max_length=1024, label=_('Bind DN'),
        help_text=_('Binding Distinguished Name')
    )
    AUTH_LDAP_BIND_PASSWORD = EncryptedField(
        max_length=1024, required=False, allow_blank=True, label=_('Password'),
        help_text=_('Binding password')
    )
    AUTH_LDAP_SEARCH_OU = serializers.CharField(
        max_length=4096, allow_blank=True, required=False, label=_('Search OU'),
        help_text=_(
            'User Search Base, if there are multiple OUs, you can separate them with the `|` symbol'
        )
    )
    AUTH_LDAP_SEARCH_FILTER = serializers.CharField(
        max_length=1024, required=True, label=_('Search filter'),
        help_text=_('Selection could include (cn|uid|sAMAccountName=%(user)s)')
    )
    AUTH_LDAP_USER_ATTR_MAP = serializers.JSONField(
        required=True, label=_('User attribute'),
        help_text=_(
            'User attribute mapping, where the `key` is this system user attribute name and the '
            '`value` is the LDAP service user attribute name'
        )
    )
    AUTH_LDAP_ALWAYS_UPDATE_USER = serializers.BooleanField(
        required=False, label=_('Always update user'),
    )
    AUTH_LDAP_SYNC_IS_PERIODIC = serializers.BooleanField(
        required=False, label=_('Periodic run')
    )
    AUTH_LDAP_SYNC_CRONTAB = serializers.CharField(
        required=False, max_length=128, allow_null=True, allow_blank=True,
        label=_('Crontab')
    )
    AUTH_LDAP_SYNC_INTERVAL = serializers.IntegerField(
        required=False, default=24, allow_null=True, label=_('Sync interval')
    )
    AUTH_LDAP_CONNECT_TIMEOUT = serializers.IntegerField(
        min_value=1, max_value=300,
        required=False, label=_('Connect timeout (s)'),
    )
    AUTH_LDAP_EXPAND_NESTED_GROUPS = serializers.BooleanField(
        required=False, label=_('Expand nested groups'),
        help_text=_('Include parent groups when mapping groups from memberOf')
    )
    AUTH_LDAP_STRICT_SYNC = serializers.BooleanField(
        required=False, label=_('Strict sync'),
        help_text=_('In strict mode, users not found in LDAP will be disabled during full or automatic sync')
    )
    AUTH_LDAP_CACHE_TIMEOUT = serializers.IntegerField(
        min_value=0, max_value=3600 * 24 * 30 * 12,
        default=0,
        required=False, label=_('User DN cache timeout (s)'),
        help_text=_('Cache the user’s DN to reduce lookups at sign-in. Set to 0 to disable caching')
    )
    AUTH_LDAP_SEARCH_PAGED_SIZE = serializers.IntegerField(
        required=False, label=_('Search paged size (piece)')
    )
    AUTH_LDAP_SYNC_RECEIVERS = serializers.ListField(
        required=False, label=_('Sync report recipients'), max_length=36
    )

    AUTH_LDAP = serializers.BooleanField(required=False, label=_('LDAP'))
    AUTH_LDAP_SYNC_ORG_IDS = OrgListField(
        label=_('Sync to organizations'),
        help_text=_('Scheduled sync adds LDAP users to the selected organizations.')
    )
    AUTH_LDAP_START_TLS = serializers.BooleanField(
        required=False, label=_('StartTLS'),
        help_text=_('Use StartTLS to upgrade ldap:// connections to TLS')
    )
    AUTH_LDAP_CACERT_CONTENT = EncryptedField(
        allow_blank=True, required=False, write_only=True,
        label=_('CA certificate'),
        help_text=_('CA certificate for verifying LDAPS/StartTLS server')
    )
    AUTH_LDAP_CERT_CONTENT = EncryptedField(
        allow_blank=True, required=False, write_only=True,
        label=_('Client certificate'),
        help_text=_('Client certificate for mutual TLS (optional)')
    )
    AUTH_LDAP_KEY_CONTENT = EncryptedField(
        allow_blank=True, required=False, write_only=True,
        label=_('Client private key'),
        help_text=_('Client private key for mutual TLS (optional)')
    )

    AUTH_LDAP_BIND_PASSWORD_CONFIGURED = serializers.SerializerMethodField(
        method_name='get_bind_password_configured'
    )
    AUTH_LDAP_CACERT_SUMMARY = serializers.SerializerMethodField(method_name='get_ca_summary')
    AUTH_LDAP_CERT_SUMMARY = serializers.SerializerMethodField(method_name='get_cert_summary')
    AUTH_LDAP_KEY_SUMMARY = serializers.SerializerMethodField(method_name='get_key_summary')

    category = User.Source.ldap.value
    periodic_key = 'AUTH_LDAP_SYNC_IS_PERIODIC'
    interval_key = 'AUTH_LDAP_SYNC_INTERVAL'
    crontab_key = 'AUTH_LDAP_SYNC_CRONTAB'

    @staticmethod
    def import_task_function(**kwargs):
        from settings.tasks import import_ldap_user_periodic
        import_ldap_user_periodic(**kwargs)
