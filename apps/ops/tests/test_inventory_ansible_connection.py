from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

from django.test import SimpleTestCase

from ops.ansible.inventory import JMSInventory


def _protocol(name, port=22, setting=None):
    return SimpleNamespace(name=name, port=port, setting=setting or {})


class InventoryAnsibleConnectionTests(SimpleTestCase):
    def test_fill_ansible_config_preserves_ssh_compatible_connections(self):
        ssh = _protocol('ssh', 22)
        for conn in ('ssh', 'paramiko', 'paramiko_ssh', 'smart'):
            with self.subTest(ansible_connection=conn):
                config = JMSInventory.fill_ansible_config({'ansible_connection': conn}, ssh)
                self.assertEqual(config['ansible_connection'], conn)

    def test_fill_ansible_config_defaults_missing_or_non_ssh_connections_to_ssh(self):
        ssh = _protocol('ssh', 22)
        for raw in ({}, {'ansible_connection': ''}, {'ansible_connection': None},
                    {'ansible_connection': 'local'}, {'ansible_connection': 'winrm'},
                    {'ansible_connection': 'rdp'}):
            with self.subTest(raw=raw):
                config = JMSInventory.fill_ansible_config(dict(raw), ssh)
                self.assertEqual(config['ansible_connection'], 'ssh')

    def test_fill_ansible_config_still_overrides_non_ssh_protocols(self):
        winrm_ssl = JMSInventory.fill_ansible_config(
            {'ansible_connection': 'smart'}, _protocol('winrm', 5986, {'use_ssl': True}),
        )
        self.assertEqual(winrm_ssl['ansible_connection'], 'winrm')
        self.assertEqual(winrm_ssl['ansible_winrm_scheme'], 'https')

        rdp = JMSInventory.fill_ansible_config(
            {'ansible_connection': 'paramiko'}, _protocol('rdp', 3389),
        )
        self.assertEqual(rdp['ansible_connection'], 'rdp')

        ldap = JMSInventory.fill_ansible_config(
            {'ansible_connection': 'paramiko'}, _protocol('ldap', 389),
        )
        self.assertEqual(ldap['ansible_connection'], 'local')

    def test_get_primary_protocol_prioritizes_ssh_for_paramiko_connections(self):
        inventory = object.__new__(JMSInventory)
        inventory.protocol = None
        ssh = _protocol('ssh', 22)
        winrm = _protocol('winrm', 5985)

        for conn in ('paramiko', 'paramiko_ssh'):
            with self.subTest(ansible_connection=conn):
                chosen = inventory.get_primary_protocol({'ansible_connection': conn}, [winrm, ssh])
                self.assertIs(chosen, ssh)

        # Default 'smart' keeps existing winrm > ssh preference for Windows hosts.
        chosen_smart = inventory.get_primary_protocol({'ansible_connection': 'smart'}, [winrm, ssh])
        self.assertIs(chosen_smart, winrm)

        # Explicit task protocol still overrides ansible_connection priority.
        inventory.protocol = 'winrm'
        chosen_explicit = inventory.get_primary_protocol({'ansible_connection': 'paramiko'}, [winrm, ssh])
        self.assertIs(chosen_explicit, winrm)

    def test_asset_to_host_preserves_platform_paramiko_connection(self):
        inventory = object.__new__(JMSInventory)
        inventory.task_type = None
        inventory.protocol = None

        asset: Any = SimpleNamespace(
            id='asset-1', name='legacy-centos6', address='172.16.0.180',
            type='linux', category='host', spec_info={}, secret_info={},
            is_gateway=False, zone=None,
        )
        account: Any = SimpleNamespace(
            id='acc-1', name='root', username='root', full_username='root',
            privileged=True, secret='ssh-key-body', secret_type='ssh_key',
            su_from=None, is_ds_account=lambda: False,
            get_private_key_path=lambda path_dir: f'{path_dir}/key',
        )
        automation: Any = SimpleNamespace(ansible_config={'ansible_connection': 'paramiko'})
        platform: Any = SimpleNamespace(
            type='linux', su_enabled=False, is_huawei=lambda: False,
        )
        protocols: list[Any] = [cast(Any, _protocol('ssh', 22))]

        with patch.object(inventory, 'make_protocol_setting_vars'), \
                patch.object(inventory, 'make_account_ansible_vars', return_value={}):
            host = inventory.asset_to_host(asset, account, automation, protocols, platform, '/tmp')

        self.assertEqual(host['ansible_connection'], 'paramiko')
        self.assertEqual(host['ansible_host'], '172.16.0.180')
        self.assertEqual(host['ansible_port'], 22)
        self.assertEqual(automation.ansible_config, {'ansible_connection': 'paramiko'})
