from importlib import import_module
from types import SimpleNamespace

from django.apps import apps
from django.db import connection
from django.test import TestCase

from assets.const import Protocol
from assets.models import Platform


class WindowsADLdapProtocolTests(TestCase):
    def test_builtin_platform_offers_ldap_for_automation(self):
        platform = Platform.objects.get(internal=True, category='ds', type='windows_ad')
        protocol = platform.protocols.get(name='ldap')
        self.assertEqual(protocol.port, 636)
        self.assertFalse(protocol.public)
        self.assertFalse(protocol.primary or protocol.required or protocol.default)
        defaults = {
            k: v['default'] for k, v in Protocol.settings()[Protocol.ldap]['setting'].items()
        }
        self.assertEqual(protocol.setting, defaults)
        self.assertEqual(platform.protocols.get(primary=True).name, 'rdp')

    def test_migration_is_idempotent_and_skips_custom_platforms(self):
        migrate = import_module('assets.migrations.0039_windows_ad_ldap_protocol').add_ldap_protocol
        custom = Platform.objects.create(name='Custom AD', category='ds', type='windows_ad')
        custom.protocols.create(name='rdp', port=3389, primary=True)
        builtin = Platform.objects.get(internal=True, category='ds', type='windows_ad')
        builtin.protocols.filter(name='ldap').update(port=3269)

        editor = SimpleNamespace(connection=connection)
        migrate(apps, editor)
        migrate(apps, editor)

        self.assertEqual(list(builtin.protocols.filter(name='ldap').values_list('port', flat=True)), [3269])
        self.assertEqual(list(custom.protocols.values_list('name', flat=True)), ['rdp'])
