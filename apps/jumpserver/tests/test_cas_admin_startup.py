import subprocess
import sys
from pathlib import Path

from django.apps import apps
from django.test import SimpleTestCase


# A fresh interpreter keeps other tests' XML imports out of the startup check.
STARTUP = """
import sys
import django
from django.conf import settings

settings.configure(
    SECRET_KEY='test',
    INSTALLED_APPS=['django.contrib.contenttypes', 'django.contrib.auth',
                    'django.contrib.sessions', *sys.argv[1:]],
)
django.setup()

import unittest
import cas
import lxml
from django.db.migrations.loader import MigrationLoader

test = unittest.TestCase()
test.assertNotIn('lxml.etree', sys.modules)
test.assertNotIn('etree', vars(lxml))
test.assertNotIn('django.contrib.auth.admin', sys.modules)
loader = MigrationLoader(None)
for label in ('admin', 'django_cas_ng'):
    test.assertIn(label, loader.migrated_apps)
    test.assertTrue(loader.graph.leaf_nodes(label))

xml = (
    '<LogoutRequest xmlns:p="urn:oasis:names:tc:SAML:2.0:protocol">'
    '<p:SessionIndex>ST-1</p:SessionIndex></LogoutRequest>'
)
test.assertTrue(cas.CASClientV3.verify_logout_request(xml, 'ST-1'))
test.assertFalse(cas.CASClientV3.verify_logout_request(xml, 'ST-2'))
test.assertFalse(cas.CASClientV3.verify_logout_request('<invalid', 'ST-1'))
test.assertIs(lxml.etree, sys.modules['lxml.etree'])
"""


class CASAdminStartupTests(SimpleTestCase):
    def test_registered_models_and_lazy_xml(self) -> None:
        from django.contrib.admin.models import LogEntry
        from django_cas_ng.models import ProxyGrantingTicket, SessionTicket

        self.assertIs(apps.get_model('admin', 'LogEntry'), LogEntry)
        self.assertIs(apps.get_model('django_cas_ng', 'SessionTicket'), SessionTicket)
        self.assertIs(apps.get_model('django_cas_ng', 'ProxyGrantingTicket'), ProxyGrantingTicket)
        configs = [type(apps.get_app_config(label)) for label in ('django_cas_ng', 'admin')]
        result = subprocess.run(
            [sys.executable, '-c', STARTUP, *(f'{cls.__module__}.{cls.__name__}' for cls in configs)],
            cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
