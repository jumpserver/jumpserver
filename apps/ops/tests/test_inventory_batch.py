from collections import defaultdict
from unittest.mock import patch

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import Account
from assets.models import Asset, DirectoryService, Host, Platform, PlatformAutomation, PlatformProtocol, Protocol
from ops.ansible.inventory import JMSInventory
from ops.models.job import JMSPermedInventory
from orgs.models import Organization
from orgs.utils import tmp_to_org


class InventoryBatchTests(TestCase):
    def setUp(self) -> None:
        self.org = Organization.default()
        self.enterContext(tmp_to_org(self.org))
        platform = Platform.objects.create(name='Inventory Linux', category='host', type='linux')
        PlatformAutomation.objects.update_or_create(platform=platform, defaults={'ansible_enabled': True})
        PlatformProtocol.objects.create(platform=platform, name='ssh', port=22, setting={'old_ssh_version': True})
        ad = Platform.objects.create(name='Inventory AD', category='ds', type='windows_ad')
        self.directory = DirectoryService.objects.create(
            name='directory', address='directory.example.test', platform=ad, domain_name='corp.test',
        )
        self.directory_account = Account(
            asset=self.directory, org_id=self.org.id, username='shared', name='shared', privileged=True,
        )
        self.assets = []
        accounts = [self.directory_account]
        for index in range(4):
            asset = Host.objects.create(name=f'host-{index}', address='localhost', platform=platform)
            Protocol.objects.create(asset=asset, name='ssh', port=2022)
            asset.directory_services.add(self.directory)
            self.assets.append(asset)
            accounts.extend((
                Account(asset=asset, org_id=self.org.id, username='local', name='local'),
                Account(asset=asset, org_id=self.org.id, username='blocked', name='blocked', is_active=False),
            ))
        Account.objects.bulk_create(accounts)

    def test_preparation_query_count_does_not_grow_with_hosts(self) -> None:
        def render(assets: list[Host]) -> tuple[int, dict]:
            with CaptureQueriesContext(connection) as queries:
                hosts = JMSInventory(
                    assets, account_prefer='blocked', exclude_localhost=True,
                ).generate('/tmp')['all']['hosts']
            return len(queries), hosts

        one_count, _ = render(self.assets[:1])
        all_count, hosts = render(self.assets)
        self.assertEqual(all_count, one_count)
        self.assertEqual(len(hosts), len(self.assets))
        for host in hosts.values():
            self.assertEqual(host['ansible_user'], 'shared@corp.test')
            self.assertEqual(host['ansible_port'], 2022)
            self.assertTrue(host['jms_asset']['old_ssh_version'])

    def test_classification_does_not_cache_credentials_or_protocols_for_next_build(self) -> None:
        inv = JMSInventory(self.assets, exclude_localhost=True)
        self.assertEqual(len(inv.get_classified_hosts('/tmp')['runnable']), 4)
        Account.objects.filter(pk=self.directory_account.pk).update(is_active=False)
        Protocol.objects.filter(asset__in=self.assets).update(port=2222)
        PlatformProtocol.objects.filter(platform=self.assets[0].platform).update(setting={'old_ssh_version': False})
        hosts = inv.generate('/tmp')['all']['hosts']
        for host in hosts.values():
            self.assertEqual(host['ansible_user'], 'local')
            self.assertEqual(host['ansible_port'], 2222)
            self.assertFalse(host['jms_asset']['old_ssh_version'])

    def test_custom_and_permission_selectors_do_not_load_general_accounts(self) -> None:
        asset = self.assets[0]
        asset.directory_services.clear()

        def select_local(target: Asset) -> Account:
            # The regular related manager must still include disabled accounts.
            self.assertIn('blocked', [a.username for a in target.all_accounts])
            return target.all_accounts.get(username='local')

        with patch.object(JMSInventory, '_load_account_sources', side_effect=AssertionError):
            custom = JMSInventory([asset], account_selector=select_local, exclude_localhost=True)
            self.assertEqual(custom.generate('/tmp')['all']['hosts'][asset.name]['ansible_user'], 'local')
            permed = JMSPermedInventory.__new__(JMSPermedInventory)
            JMSInventory.__init__(permed, [asset], exclude_localhost=True)
            permed.module = 'shell'
            permed.assets_accounts_mapper = defaultdict(set)
            self.assertEqual(permed.generate('/tmp')['all']['hosts'], {})

    def test_directory_and_accounts_outside_current_org_remain_invisible(self) -> None:
        first, second = self.assets[:2]
        Asset.objects.filter(pk=self.directory.pk).update(org_id=Organization.SYSTEM_ID)
        Account.objects.filter(asset=first, username='local').update(org_id=Organization.SYSTEM_ID)
        inv = JMSInventory([first, second], exclude_localhost=True)
        hosts = inv.generate('/tmp')['all']['hosts']
        self.assertEqual(list(hosts), [second.name])
        self.assertEqual(hosts[second.name]['ansible_user'], 'local')

    def test_equal_rank_preserves_original_account_selection(self) -> None:
        asset = self.assets[0]
        Account.objects.filter(pk=self.directory_account.pk).update(privileged=False)
        Account.objects.filter(is_active=True).update(date_updated=timezone.now())
        expected = JMSInventory.sorted_accounts(asset.all_accounts.filter(is_active=True))[0]
        result = JMSInventory([asset], account_prefer='', exclude_localhost=True).generate('/tmp')
        self.assertEqual(result['all']['hosts'][asset.name]['jms_account']['id'], str(expected.pk))
