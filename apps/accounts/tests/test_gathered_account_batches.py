from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase

from accounts.automations.base.manager import AccountBasePlaybookManager
from accounts.automations.gather_account.manager import GatherAccountsManager
from accounts.models import AccountRisk, GatheredAccount, RiskChoice
from assets.automations.base.manager import PlaybookCallback
from assets.models import Asset, Platform
from orgs.models import Organization
from orgs.utils import tmp_to_org, tmp_to_root_org


class GatheredAccountBatchTests(TestCase):
    def setUp(self) -> None:
        self.enterContext(tmp_to_root_org())
        self.org = Organization.default()
        with tmp_to_org(self.org):
            platform = Platform.objects.create(name='Gather batch', category='host', type='linux')
            self.asset, = Asset.objects.bulk_create([
                Asset(platform=platform, name='gather-batch', address='192.0.2.1', org_id=self.org.pk),
            ])
        self.enterContext(patch.object(AccountBasePlaybookManager, 'do_run'))

    def manager(self, *names: str) -> GatherAccountsManager:
        manager = GatherAccountsManager(SimpleNamespace(snapshot={'check_risk': True}))
        manager.asset_usernames_mapper[str(self.asset.pk)].update(names)
        manager.asset_account_info[self.asset] = [
            {'asset': self.asset, 'username': name, 'address_last_login': '192.0.2.2'} for name in names
        ]
        return manager

    def test_logged_accounts_reach_storage_only_after_host_success(self) -> None:
        manager = GatherAccountsManager(SimpleNamespace(snapshot={'check_risk': True}, id=None))
        manager.host_asset_mapper['host'] = self.asset
        callback = PlaybookCallback('gather_accounts')
        info = {'users': ['alice', 'alice'], 'user_groups': ['alice:staff']}
        with patch.object(manager, 'print_log') as log:
            callback.runner_on_ok({}, 'host', 'set_fact', {'ansible_facts': {'info': info}})
            log.assert_not_called()
            manager.on_host_success('host', callback.result['ok']['host'])
            log.assert_called_once()
            self.assertIn("'alice'", log.call_args.args[0])
            self.assertNotIn('staff', log.call_args.args[0])
            self.assertFalse(GatheredAccount.objects.filter(asset=self.asset).exists())
        manager.do_run()
        account = GatheredAccount.objects.get(asset=self.asset)
        self.assertEqual(account.username, 'alice')
        self.assertEqual(account.detail['groups'], 'staff')
        self.assertEqual(manager.summary['new_accounts'], 1)

    def test_concurrent_insert_uses_persisted_account_for_risk(self) -> None:
        manager = self.manager('existing', 'racing', 'new')
        with tmp_to_org(self.org):
            existing, = GatheredAccount.objects.bulk_create([GatheredAccount(asset=self.asset, username='existing')])
            manager.prefetch_origin_account_usernames()
            # A competing gather creates this username after the initial lookup.
            racing, = GatheredAccount.objects.bulk_create([GatheredAccount(asset=self.asset, username='racing')])
        with patch.object(manager, 'prefetch_origin_account_usernames'):
            manager.do_run()
        existing.refresh_from_db()
        self.assertEqual(existing.address_last_login, '192.0.2.2')
        risks = AccountRisk.objects.filter(asset=self.asset, risk=RiskChoice.new_found, org_id=self.org.pk)
        self.assertEqual(risks.get(username='racing').gathered_account, racing)
        self.assertEqual(risks.count(), 3)
        self.assertEqual(GatheredAccount.objects.filter(asset=self.asset, org_id=self.org.pk).count(), 3)

    def test_failed_gather_does_not_flush_with_the_next_execution(self) -> None:
        with (
            patch.object(GatheredAccount.objects, 'bulk_create', side_effect=RuntimeError('failed gather')),
            self.assertRaisesRegex(RuntimeError, 'failed gather'),
        ):
            self.manager('stale').do_run()
        self.manager('next').do_run()
        self.assertEqual(list(GatheredAccount.objects.filter(asset=self.asset).values_list('username', flat=True)), ['next'])
        self.assertEqual(list(AccountRisk.objects.filter(asset=self.asset).values_list('username', flat=True)), ['next'])

    def test_risks_reference_the_right_account_across_batches(self) -> None:
        manager = self.manager(*(f'user-{i}' for i in range(51)))
        with patch.object(GatheredAccount.objects, 'bulk_create', wraps=GatheredAccount.objects.bulk_create) as save:
            manager.do_run()
        self.assertEqual([len(call.args[0]) for call in save.call_args_list], [50, 1])
        risks = AccountRisk.objects.filter(asset=self.asset, risk=RiskChoice.new_found)
        accounts = GatheredAccount.objects.filter(asset=self.asset)
        self.assertEqual(risks.count(), 51)
        self.assertCountEqual(
            risks.values_list('username', 'gathered_account_id'), accounts.values_list('username', 'pk'),
        )
