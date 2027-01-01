from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from settings.certificates import certificate_summary
from settings.ldap_key import ldap_key_summary
from settings.ldap_tls import LDAPTLSUtil


class LDAPSerializerMixin:
    category: str
    cert_content_suffixes = ('_CACERT_CONTENT', '_CERT_CONTENT', '_KEY_CONTENT')

    def _secret(self, instance, suffix):
        # SettingsApi renders the response before writing changed fields.
        field = f'AUTH_{self.category.upper()}_{suffix}'
        return getattr(self, '_validated_data', {}).get(field) or instance.get(field)

    def get_bind_password_configured(self, instance) -> bool:
        return bool(self._secret(instance, 'BIND_PASSWORD'))

    def _certificate_summary(self, instance, suffix):
        content = self._secret(instance, suffix)
        if not content:
            return None
        try:
            # LDAP stores only the PEM, so the original input method is unknown.
            return certificate_summary(content, filename=None)
        except serializers.ValidationError:
            # Legacy certificates must remain replaceable even if parsing fails.
            return {'invalid': True, 'certificates': []}

    def get_ca_summary(self, instance):
        return self._certificate_summary(instance, 'CACERT_CONTENT')

    def get_cert_summary(self, instance):
        return self._certificate_summary(instance, 'CERT_CONTENT')

    def get_key_summary(self, instance):
        return ldap_key_summary(self._secret(instance, 'KEY_CONTENT'))

    def validate(self, attrs):
        is_periodic = attrs.get(self.periodic_key)
        crontab = attrs.get(self.crontab_key)
        interval = attrs.get(self.interval_key)
        if is_periodic and not any([crontab, interval]):
            msg = _("Require interval or crontab setting")
            raise serializers.ValidationError(msg)
        return super().validate(attrs)

    def _sync_tls_certs_if_needed(self):
        category = getattr(self, 'category', None)
        if not category:
            return
        prefix = f'AUTH_{category.upper()}'
        cert_attrs = [f'{prefix}{suffix}' for suffix in self.cert_content_suffixes]
        if not any(k in self.validated_data for k in cert_attrs):
            return
        content_map = {
            attr: self.validated_data[attr]
            for attr in cert_attrs if attr in self.validated_data
        }
        tls_util = LDAPTLSUtil(category)
        tls_util.sync_files(content_map=content_map)
        tls_util.refresh_global_options()

    def _invalidate_ldap_users_cache_if_needed(self) -> None:
        category = getattr(self, 'category', None)
        if not category:
            return
        prefix = f'AUTH_{category.upper()}'
        keys = {f'{prefix}_USER_ATTR_MAP', f'{prefix}_EXPAND_NESTED_GROUPS'}
        if keys.isdisjoint(getattr(self, 'validated_data', {})):
            return
        from settings.utils.ldap import LDAPCacheUtil
        LDAPCacheUtil(category=category).delete_users()

    def post_save(self):
        self._sync_tls_certs_if_needed()
        self._invalidate_ldap_users_cache_if_needed()
        keys = [self.periodic_key, self.interval_key, self.crontab_key]
        kwargs = {k: self.validated_data[k] for k in keys if k in self.validated_data}
        if not kwargs:
            return
        self.import_task_function(**kwargs)
