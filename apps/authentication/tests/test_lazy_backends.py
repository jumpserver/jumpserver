import subprocess
import sys

from django.conf import settings
from django.test import SimpleTestCase
from django.utils.module_loading import import_string


class LazyAuthenticationBackendTests(SimpleTestCase):
    def test_signal_imports_do_not_load_backends(self) -> None:
        # The Django test runner may have already loaded every configured backend.
        probe = """
import sys
import authentication.backends.oauth2.signals
import authentication.backends.oidc.signals
import authentication.backends.passkey
import authentication.backends.radius.signals
import authentication.backends.saml2.signals

for package in ('oauth2', 'oidc', 'passkey', 'radius', 'saml2'):
    name = f'authentication.backends.{package}.backends'
    if name in sys.modules:
        raise AssertionError(name)
"""
        result = subprocess.run(
            [sys.executable, '-c', probe], cwd=settings.APPS_DIR, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_public_import_paths_resolve_to_backend_classes(self) -> None:
        exports = {
            'oauth2': ('OAuth2Backend',),
            'oidc': ('OIDCAuthCodeBackend', 'OIDCAuthPasswordBackend'),
            'passkey': ('PasskeyAuthBackend',),
            'radius': ('RadiusBackend', 'RadiusRealmBackend', 'RadiusBaseBackend', 'CreateUserMixin'),
            'saml2': ('SAML2Backend',),
        }
        for package, names in exports.items():
            path = f'authentication.backends.{package}'
            for name in names:
                with self.subTest(package=package, name=name):
                    self.assertIs(import_string(f'{path}.{name}'), import_string(f'{path}.backends.{name}'))
