from unittest.mock import Mock, patch

from django.test import TestCase
from django.utils import translation

from accounts.automations.base.manager import AccountBasePlaybookManager
from accounts.automations.gather_account.manager import GatherAccountsManager
from accounts.models import AccountRisk, AutomationExecution, GatheredAccount, RiskChoice
from assets.models import Asset, Platform
from common.const import ConfirmOrIgnore
from orgs.models import Organization
from orgs.utils import tmp_to_org


class GatherAccountReportTests(TestCase):
    def setUp(self):
        self.enterContext(tmp_to_org(Organization.default()))
        self.enterContext(translation.override('en'))
        self.enterContext(patch.object(AccountBasePlaybookManager, 'do_run'))
        platform = Platform.objects.create(name='Gather test', category='host', type='linux')
        self.asset, = Asset.objects.bulk_create([
            Asset(platform=platform, name='test-host', address='192.0.2.1'),
        ])

    def gather(self, *names):
        execution = AutomationExecution(snapshot={'type': 'gather_accounts', 'check_risk': True})
        manager = GatherAccountsManager(execution)
        manager.host_asset_mapper['host'] = self.asset
        info = {'users': names, 'user_authorized': ['alice:private-data']}
        with patch.object(manager, 'print_log') as log:
            manager.on_host_success('host', {'task': {'res': {'ansible_facts': {'info': info}}}})
            log.assert_called_once()
            self.assertNotIn('alice', log.call_args.args[0])
        manager.do_run()
        execution.summary, execution.result = dict(manager.summary), dict(manager.result)
        return execution

    def test_snapshot_and_changes_across_runs(self):
        self.gather('root', 'alice')
        for names, new, lost, back in (
            (('root', 'bob', 'root'), ['bob'], ['alice'], []),
            (('root', 'bob'), [], [], []),
            (('root', 'bob', 'alice'), [], [], ['alice']),
            (('root', 'bob', 'alice'), [], [], []),
        ):
            with self.subTest(names=names, new=new, lost=lost, back=back):
                execution = self.gather(*names)
                self.assertEqual(execution.summary['gathered_accounts'], len(set(names)))
                self.assertEqual(execution.result['gathered_accounts'], [
                    {'asset': str(self.asset), 'usernames': sorted(set(names))},
                ])
                for key, users in [('new_accounts', new), ('lost_accounts', lost), ('rediscovered_accounts', back)]:
                    self.assertEqual(execution.summary[key], len(users))
                    self.assertEqual([row['username'] for row in execution.result[key]], users)
                risk = AccountRisk.objects.filter(asset=self.asset, username='alice', risk=RiskChoice.account_deleted)
                self.assertEqual(risk.exists(), 'alice' not in names)
                if back:
                    self.assertNotIn('alice', execution.manager.gen_report())
                    self.assertNotIn('alice', execution.manager.gen_report(user=Mock(has_perm=lambda perm: False)))

    def test_failed_host_does_not_lose_saved_accounts(self):
        self.gather('alice')
        manager = GatherAccountsManager(AutomationExecution(snapshot={'type': 'gather_accounts'}))
        manager.host_asset_mapper['host'] = self.asset
        with patch.object(manager, 'print_log'):
            manager.on_host_success('host', {})
        manager.do_run()
        self.assertEqual(manager.summary['fail_assets'], 1)
        self.assertEqual(manager.result['gathered_accounts'], [])
        self.assertEqual(manager.summary['lost_accounts'], 0)
        self.assertTrue(GatheredAccount.objects.get(asset=self.asset).remote_present)

    def test_ignored_accounts_do_not_generate_changes(self):
        self.gather('removed', 'back')
        GatheredAccount.objects.update(status=ConfirmOrIgnore.ignored)
        GatheredAccount.objects.filter(username='back').update(remote_present=False)
        execution = self.gather('back')
        self.assertEqual(execution.summary['gathered_accounts'], 1)
        self.assertEqual(execution.summary['lost_accounts'], 0)
        self.assertEqual(execution.summary['rediscovered_accounts'], 0)

    def test_snapshot_requires_permission_and_is_absent_from_mail_and_old_reports(self):
        self.gather('alice')
        execution = self.gather('alice', 'bob')
        user = Mock(has_perm=Mock(return_value=False))
        for report in (execution.manager.gen_report(), execution.manager.gen_report(user=user)):
            self.assertNotIn('alice', report)
            self.assertIn('bob', report)
        user.has_perm.assert_called_once_with('accounts.view_gatheredaccount')
        user.has_perm.return_value = True
        self.assertIn('alice, bob', execution.manager.gen_report(user=user))
        del execution.result['gathered_accounts']
        legacy = execution.manager.gen_report(user=user)
        self.assertIn('bob', legacy)
        self.assertIn('Lost accounts', legacy)
        self.assertNotIn('Rediscovered', legacy)
        self.assertNotIn('gathered-content', legacy)
