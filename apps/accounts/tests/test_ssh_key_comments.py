import re
from unittest.mock import Mock

from django.test import SimpleTestCase, override_settings

from accounts.automations.change_secret.manager import ChangeSecretManager
from accounts.automations.push_account.manager import PushAccountManager
from accounts.const import SSHKeyStrategy, SecretType
from accounts.models import Account
from assets.models import Asset, Platform
from common.utils import ssh_key_gen


class SSHKeyCommentTests(SimpleTestCase):
    private_key: str

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.private_key, _ = ssh_key_gen()

    def inventory(
        self, manager_class: type = PushAccountManager, username: str = 'zhangsan',
        secret_type: str = SecretType.SSH_KEY, strategy: str = SSHKeyStrategy.set_jms,
    ) -> dict:
        manager = object.__new__(manager_class)
        manager.ssh_key_change_strategy = strategy
        asset = Asset(platform=Platform(type='linux'))
        account = Account(username=username, name='test', secret_type=secret_type, asset=asset)
        account.get_ansible_become_auth = Mock(return_value={})
        secret = manager.generate_public_key(self.private_key) if secret_type == SecretType.SSH_KEY else 'password'
        return manager.gen_inventory(
            {'ssh_params': {}}, account, secret, None, asset, '/tmp',
        )

    @override_settings(SITE_URL='https://jumpserver.example.com:8443/path')
    def test_push_and_rotation_include_account_and_deployment(self) -> None:
        for manager_class in (PushAccountManager, ChangeSecretManager):
            with self.subTest(manager=manager_class.__name__):
                inventory = self.inventory(manager_class)
                public_key = inventory['account']['secret']
                original = manager_class.generate_public_key(self.private_key)
                self.assertEqual(public_key.split()[:2], original.split()[:2])
                self.assertEqual(public_key.split()[2], 'zhangsan@jumpserver.example.com')
                pattern = inventory['ssh_params']['regexp']
                self.assertRegex(original, pattern)
                self.assertRegex(public_key, pattern)
                self.assertIsNone(re.search(pattern, public_key.replace('zhangsan@', 'lisi@')))
                self.assertIsNone(re.search(pattern, public_key.replace('example.com', 'exampleXcom')))
                self.assertIsNone(re.search(pattern, public_key.replace('zhangsan@', 'other-zhangsan@')))

    def test_fallback_to_worker_hostname(self) -> None:
        for site_url in ('', 'http://127.0.0.1', 'http://localhost', 'http://[::1]'):
            with self.subTest(site_url=site_url), override_settings(SITE_URL=site_url):
                original = PushAccountManager.generate_public_key(self.private_key)
                hostname = original.split()[2].partition('@')[2]
                self.assertEqual(self.inventory()['account']['secret'].split()[2], f'zhangsan@{hostname}')

    @override_settings(SITE_URL='https://10.0.0.1')
    def test_comment_encodes_whitespace_and_delimiters(self) -> None:
        key = self.inventory(username='domain/user name@example')['account']['secret']
        self.assertEqual(len(key.split()), 3)
        self.assertEqual(key.split()[2], 'domain%2Fuser%20name%40example@10.0.0.1')

    def test_password_inventory_is_unchanged(self) -> None:
        inventory = self.inventory(secret_type=SecretType.PASSWORD)
        self.assertEqual(inventory['account']['secret'], 'password')
        self.assertEqual(inventory['ssh_params'], {})

    def test_other_strategies_do_not_remove_keys_by_comment(self) -> None:
        for strategy in (SSHKeyStrategy.set, 'add'):
            with self.subTest(strategy=strategy):
                params = self.inventory(strategy=strategy)['ssh_params']
                self.assertNotIn('regexp', params)
                self.assertEqual(params['exclusive'], 'yes' if strategy == SSHKeyStrategy.set else 'no')
