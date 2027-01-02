import os
import uuid
from typing import Any

import ldap
from django.conf import settings
from django.utils._os import safe_join

from jumpserver.const import CONFIG, PROJECT_DIR

__all__ = ['LDAPTLSUtil', 'build_connection_options']


def build_connection_options(timeout: int | None) -> dict[int, int | None]:
    return {ldap.OPT_TIMEOUT: timeout, ldap.OPT_NETWORK_TIMEOUT: timeout}


class LDAPTLSUtil:
    @staticmethod
    def tls_supports_cert_files():
        """SecureTransport (macOS) does not support TLS cert file ldap options."""
        try:
            return ldap.get_option(ldap.OPT_X_TLS_PACKAGE) != 'SecureTransport'
        except ldap.LDAPError:
            return True

    FILE_MAP = {
        'ldap': {
            'ca': ('AUTH_LDAP_CACERT_CONTENT', 'ldap_ca.pem', ldap.OPT_X_TLS_CACERTFILE),
            'cert': ('AUTH_LDAP_CERT_CONTENT', 'ldap_cert.pem', ldap.OPT_X_TLS_CERTFILE),
            'key': ('AUTH_LDAP_KEY_CONTENT', 'ldap_cert.key', ldap.OPT_X_TLS_KEYFILE),
        },
        'ldap_ha': {
            'ca': ('AUTH_LDAP_HA_CACERT_CONTENT', 'ldap_ha_ca.pem', ldap.OPT_X_TLS_CACERTFILE),
            'cert': ('AUTH_LDAP_HA_CERT_CONTENT', 'ldap_ha_cert.pem', ldap.OPT_X_TLS_CERTFILE),
            'key': ('AUTH_LDAP_HA_KEY_CONTENT', 'ldap_ha_cert.key', ldap.OPT_X_TLS_KEYFILE),
        },
    }

    def __init__(self, category):
        self.category = category

    @property
    def prefix(self):
        return f'AUTH_{self.category.upper()}'

    def get_cert_dir(self):
        return safe_join(PROJECT_DIR, 'data', 'certs')

    def get_cert_file_path(self, filename):
        return safe_join(self.get_cert_dir(), filename)

    def write_cert_file(self, filename: str, content: str) -> str:
        cert_dir = self.get_cert_dir()
        os.makedirs(cert_dir, mode=0o700, exist_ok=True)
        filepath = self.get_cert_file_path(filename)
        tmp_path = os.path.join(cert_dir, f'.{filename}.{os.getpid()}.{uuid.uuid4().hex}.tmp')
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                os.fchmod(f.fileno(), 0o600)
                f.write(content)
            os.replace(tmp_path, filepath)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        return filepath

    def remove_cert_file(self, filename: str) -> None:
        filepath = self.get_cert_file_path(filename)
        try:
            os.unlink(filepath)
        except FileNotFoundError:
            pass

    def get_cert_paths(self):
        paths = {}
        for kind, (content_attr, filename, _ldap_opt) in self.FILE_MAP[self.category].items():
            filepath = self.get_cert_file_path(filename)
            if os.path.isfile(filepath):
                paths[kind] = filepath
        return paths

    def sync_files(self, content_map=None):
        for kind, (content_attr, filename, _ldap_opt) in self.FILE_MAP[self.category].items():
            # Ordinary LDAP saves and connection tests supply only replacements.
            # Never rewrite a cleared file from a stale worker or erase it on a
            # blank draft. Explicit removal has its own permission-checked API.
            if content_map is not None:
                content = content_map.get(content_attr)
            else:
                content = getattr(settings, content_attr, '')
            if content:
                self.write_cert_file(filename, content)

    def sync_setting_file(self, setting_name: str, content: str | None) -> bool:
        for content_attr, filename, _ldap_opt in self.FILE_MAP[self.category].values():
            if content_attr != setting_name:
                continue
            if content:
                self.write_cert_file(filename, content)
            else:
                self.remove_cert_file(filename)
            self.refresh_global_options()
            return True
        return False

    def build_global_options(self) -> dict[int, Any]:
        verify_ssl = getattr(settings, 'VERIFY_EXTERNAL_SSL', CONFIG.VERIFY_EXTERNAL_SSL)
        tls_require_cert = (
            getattr(ldap, 'OPT_X_TLS_DEMAND') if verify_ssl else getattr(ldap, 'OPT_X_TLS_NEVER')
        )
        referrals_attr = f'{self.prefix}_OPTIONS_OPT_REFERRALS'
        referrals = getattr(settings, referrals_attr, getattr(CONFIG, referrals_attr))
        options: dict[int, Any] = {
            ldap.OPT_X_TLS_REQUIRE_CERT: tls_require_cert,
            getattr(ldap, 'OPT_REFERRALS'): referrals,
        }
        if self.tls_supports_cert_files():
            for kind, (content_attr, filename, ldap_opt) in self.FILE_MAP[self.category].items():
                filepath = self.get_cert_file_path(filename)
                if os.path.isfile(filepath):
                    options[ldap_opt] = filepath
        return options

    def refresh_global_options(self):
        global_options_attr = f'{self.prefix}_GLOBAL_OPTIONS'
        setattr(settings, global_options_attr, self.build_global_options())
