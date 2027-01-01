from pathlib import Path
import shlex
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

from ansible.plugins.connection import paramiko_ssh
from django.test import SimpleTestCase
from rest_framework import serializers

from accounts.personal_credentials import validate_personal_credential_verification_protocol
from ops.ansible.inventory import JMSInventory


def _protocol(name, port=22, setting=None):
    return SimpleNamespace(name=name, port=port, setting=setting or {})


def _parse_with_ansible_paramiko_plugin(ssh_common_args: str, remote_addr='172.16.0.180', port=22) -> list[str]:
    conn = object.__new__(paramiko_ssh.Connection)
    options = {
        'ssh_extra_args': '',
        'ssh_common_args': ssh_common_args,
        'ssh_args': '',
        'proxy_command': None,
        'remote_addr': remote_addr,
        'remote_user': 'root',
    }
    captured: list[str] = []

    def fake_proxy_command(command_line: str):
        captured.append(command_line)
        return SimpleNamespace(cmd=shlex.split(command_line))

    with patch.object(conn, 'get_option', side_effect=lambda key, default=None: options.get(key, default)), \
            patch.object(paramiko_ssh.paramiko, 'ProxyCommand', side_effect=fake_proxy_command):
        result = conn._parse_proxy_command(port=port)
    return result['sock'].cmd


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

    def test_gateway_proxy_command_for_paramiko_plugins_preserves_percent_in_user_and_password_path(self):
        inventory = object.__new__(JMSInventory)
        inventory.task_type = None
        inventory.protocol = None
        password = "gw-secret-50%-pass"

        for conn_name in ('paramiko', 'paramiko_ssh'):
            for username in ('ops%team', 'ops%h'):
                for use_nc in (False, True):
                    with self.subTest(connection=conn_name, username=username, nc=use_nc), \
                            TemporaryDirectory(prefix="gateway '50%h ") as root:
                        gateway: Any = SimpleNamespace(
                            username=username, address='gw.example', port=2223,
                            private_key=None, password=password,
                        )
                        zone: Any = SimpleNamespace(select_gateway=lambda gw=gateway: gw)
                        asset: Any = SimpleNamespace(
                            id='asset-1', name='legacy-centos6', address='172.16.0.180',
                            type='linux', category='host', spec_info={}, secret_info={},
                            is_gateway=False, zone=zone,
                        )
                        account: Any = SimpleNamespace(
                            id='acc-1', name='root', username='root', full_username='root',
                            privileged=True, secret='ssh-key-body', secret_type='ssh_key',
                            su_from=None, is_ds_account=lambda: False,
                            get_private_key_path=lambda path_dir: f'{path_dir}/key',
                        )
                        automation: Any = SimpleNamespace(ansible_config={'ansible_connection': conn_name})
                        platform: Any = SimpleNamespace(
                            type='linux', su_enabled=False, is_huawei=lambda: False,
                        )
                        protocols: list[Any] = [cast(Any, _protocol('ssh', 2222))]

                        with patch.object(inventory, 'make_protocol_setting_vars'), \
                                patch.object(inventory, 'make_account_ansible_vars', return_value={}), \
                                patch.object(inventory, 'get_gateway_ssh_settings', return_value={'nc': use_nc}):
                            host = inventory.asset_to_host(
                                asset, account, automation, protocols, platform, root,
                            )

                        self.assertEqual(host['ansible_connection'], conn_name)
                        cmd = _parse_with_ansible_paramiko_plugin(
                            host['ansible_ssh_common_args'], remote_addr='172.16.0.180', port=2222,
                        )
                        self.assertEqual(cmd[:2], ['sshpass', '-f'])
                        password_file = Path(cmd[2])
                        self.assertTrue(password_file.is_file())
                        self.assertEqual(password_file.parent, Path(root))
                        self.assertEqual(password_file.read_text(encoding='utf-8'), password)
                        self.assertIn(f'{username}@gw.example', cmd)
                        if use_nc:
                            self.assertEqual(cmd[-3:], ['10', '172.16.0.180', '2222'])
                        else:
                            self.assertIn('172.16.0.180:2222', cmd)

    def test_gateway_proxy_command_keeps_openssh_percent_escaping_for_ssh_and_smart(self):
        inventory = object.__new__(JMSInventory)
        gateway: Any = SimpleNamespace(
            username='ops%team', address='gw.example', port=2223,
            private_key=None, password='pw',
        )
        for conn_name in ('ssh', 'smart'):
            with self.subTest(connection=conn_name), TemporaryDirectory(prefix='gw 50% ') as root, \
                    patch.object(inventory, 'get_gateway_ssh_settings', return_value={'nc': False}):
                args = inventory.make_proxy_command(gateway, root, ansible_connection=conn_name)
                proxy = shlex.split(shlex.split(args['ansible_ssh_common_args'])[1].removeprefix('ProxyCommand='))
                self.assertIn('ops%%team@gw.example', proxy)
                self.assertIn('50%%', proxy[2])

    def test_personal_credential_verification_protocol_priority_on_dual_protocol_asset(self):
        protocols = [_protocol('winrm', 5985), _protocol('ssh', 22)]

        def make_asset(conn_name: str) -> Any:
            return SimpleNamespace(
                protocols=SimpleNamespace(all=lambda: protocols),
                auto_config={'ansible_config': {'ansible_connection': conn_name}},
            )

        with patch(
            'accounts.personal_credentials.get_personal_credential_verification_method',
            return_value={},
        ):
            for conn_name in ('paramiko', 'paramiko_ssh'):
                asset = make_asset(conn_name)
                for allowed in ('ssh', 'sftp'):
                    with self.subTest(connection=conn_name, allowed=allowed):
                        validate_personal_credential_verification_protocol(asset, allowed)
                with self.subTest(connection=conn_name, rejected='winrm'):
                    with self.assertRaises(serializers.ValidationError) as ctx:
                        validate_personal_credential_verification_protocol(asset, 'winrm')
                    codes = ctx.exception.get_codes()
                    self.assertIsInstance(codes, dict)
                    self.assertEqual(
                        cast(dict[str, Any], codes)['protocol'],
                        'credential_verification_protocol_mismatch',
                    )

            smart_asset = make_asset('smart')
            validate_personal_credential_verification_protocol(smart_asset, 'winrm')
            for rejected in ('ssh', 'sftp'):
                with self.subTest(connection='smart', rejected=rejected):
                    with self.assertRaises(serializers.ValidationError) as ctx:
                        validate_personal_credential_verification_protocol(smart_asset, rejected)
                    codes = ctx.exception.get_codes()
                    self.assertIsInstance(codes, dict)
                    self.assertEqual(
                        cast(dict[str, Any], codes)['protocol'],
                        'credential_verification_protocol_mismatch',
                    )
