from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import TestCase, override_settings
from django.utils import translation

from accounts.automations.base.manager import AccountBasePlaybookManager
from accounts.automations.gather_account.manager import GatherAccountsManager
from accounts.models import AccountRisk, GatheredAccount, RiskChoice
from assets.automations.base.manager import PlaybookCallback
from assets.models import Asset, Platform
from common.const import ConfirmOrIgnore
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

    @override_settings(SECURITY_ACCOUNT_USERNAME_FORBIDDEN_CHARS='{}')
    def test_gathered_usernames_survive_a_run_without_changes(self) -> None:
        for expected_new in (2, 0):
            manager = GatherAccountsManager(SimpleNamespace(snapshot={}))
            manager.host_asset_mapper['host'] = self.asset
            info = {'users': ['root', 'alice', 'root', '{{bad}}'], 'user_authorized': ['alice:private-data']}
            manager.on_host_success('host', {'task': {'res': {'ansible_facts': {'info': info}}}})
            manager.do_run()
            self.assertEqual(manager.summary['new_accounts'], expected_new)
            self.assertEqual(manager.summary['gathered_accounts'], 2)
            self.assertEqual(manager.result['gathered_accounts'], [{
                'asset_id': str(self.asset.id), 'asset_name': self.asset.name,
                'asset_address': self.asset.address, 'usernames': ['alice', 'root'],
            }])

    def test_changes_are_reported_only_on_transitions(self) -> None:
        self.manager('root', 'alice').do_run()
        deletion_risk = AccountRisk.objects.filter(asset=self.asset, username='alice', risk=RiskChoice.account_deleted)
        for names, new, lost, rediscovered in (
            (('root', 'bob'), ['bob'], ['alice'], []),
            (('root', 'bob'), [], [], []),
            (('root', 'bob', 'alice'), [], [], ['alice']),
            (('root', 'bob', 'alice'), [], [], []),
        ):
            with self.subTest(names=names, changes=(new, lost, rediscovered)):
                manager = self.manager(*names)
                manager.do_run()
                for key, users in (
                    ('new_accounts', new), ('lost_accounts', lost), ('rediscovered_accounts', rediscovered),
                ):
                    self.assertEqual(manager.summary[key], len(users))
                    self.assertEqual([r['username'] for r in manager.result.get(key, [])], users)
                alice = GatheredAccount.objects.get(asset=self.asset, username='alice')
                self.assertEqual(alice.remote_present, 'alice' in names)
                self.assertEqual(deletion_risk.exists(), 'alice' not in names)
                manager.execution.summary = dict(manager.summary)
                manager.execution.result = dict(manager.result)
                with translation.override('en'):
                    report = manager.gen_report(user=Mock(has_perm=Mock(return_value=True)))
                count = len(new + lost + rediscovered)
                self.assertInHTML(f'<span class="result-count">{count}</span>', report)
                self.assertEqual('No account changes' in report, not count)
                self.assertInHTML(
                    '<span class="status rediscovered">Rediscovered</span>', report, count=len(rediscovered),
                )

    def test_ignored_accounts_do_not_generate_repeated_changes(self) -> None:
        with tmp_to_org(self.org):
            GatheredAccount.objects.bulk_create([
                GatheredAccount(asset=self.asset, username=name, status=ConfirmOrIgnore.ignored, remote_present=present)
                for name, present in (('hidden', True), ('back', False))
            ])
        manager = self.manager('back')
        manager.do_run()
        self.assertEqual(manager.summary['gathered_accounts'], 1)
        self.assertEqual(manager.summary['new_accounts'], 0)
        self.assertEqual(manager.summary['rediscovered_accounts'], 0)
        self.assertEqual(manager.summary['lost_accounts'], 0)
        self.assertEqual(GatheredAccount.objects.filter(status=ConfirmOrIgnore.ignored).count(), 2)

    def test_gather_logs_use_validated_counts_and_asset_labels(self) -> None:
        manager = GatherAccountsManager(SimpleNamespace(snapshot={'assets': ['a', 'a', 'b']}))
        manager.host_asset_mapper['host'] = self.asset
        manager._active_host_labels['host'] = 'web'
        with translation.override('en'), patch.object(manager, 'print_log') as log:
            self.assertEqual(manager.get_target_summary(), 'Targets: 2 asset(s)')
            info = {'users': ['alice', 'root', 'alice']}
            manager.on_host_success('host', {'task': {'res': {'ansible_facts': {'info': info}}}})
            manager.do_run()
            manager.summary['error_assets'] = 1
            manager.print_summary()
        messages = [call.args[0] for call in log.call_args_list]
        self.assertEqual(messages.count("✓ web: collected 2 account(s): 'alice', 'root'"), 1)
        self.assertIn('Assets: 1 successful  |  0 failed  |  1 unsupported', messages)
        self.assertIn('Accounts: 2 gathered  |  2 new  |  0 rediscovered  |  0 lost this run', messages)
        self.assertNotIn('alice', str(messages[1:]))

    def test_target_summary_includes_assets_selected_through_nodes(self) -> None:
        execution = SimpleNamespace(
            snapshot={'nodes': ['node']}, get_all_asset_ids=lambda: [self.asset.pk, str(self.asset.pk)],
        )
        with translation.override('en'):
            self.assertEqual(GatherAccountsManager(execution).get_target_summary(), 'Targets: 1 asset(s)')

    def test_empty_success_does_not_look_like_a_failure_or_an_unsupported_asset(self) -> None:
        manager = GatherAccountsManager(SimpleNamespace(snapshot={}))
        manager.host_asset_mapper['host'] = self.asset
        manager.host_asset_mapper['missing-result'] = Asset(name='missing-result')
        manager.on_host_success('host', {'task': {'res': {'ansible_facts': {'info': {'users': []}}}}})
        manager.on_host_success('missing-result', {})
        manager.result['error_assets'] = ['unsupported-host']
        manager.do_run()
        self.assertEqual(manager.summary['gathered_accounts'], 0)
        self.assertEqual(manager.summary['ok_assets'], 1)
        self.assertEqual(manager.summary['fail_assets'], 1)
        manager.execution.summary = manager.summary
        manager.execution.result = manager.result
        with translation.override('en'):
            report = manager.gen_report(user=Mock(has_perm=Mock(return_value=True)))
        self.assertIn('No accounts gathered', report)
        self.assertIn('missing-result', report)
        self.assertIn('unsupported-host', report)
        self.assertEqual(report.count('<td>—</td>'), 2)
        self.assertNotIn('No account data was returned', report)

    def test_snapshot_requires_permission_and_is_omitted_from_mail_and_legacy_reports(self) -> None:
        manager = self.manager()
        manager.execution.summary = {'new_accounts': 1, 'gathered_accounts': 2}
        manager.execution.result = {
            'new_accounts': [{'username': 'new-user'}],
            'gathered_accounts': [{'asset_name': 'saved-name', 'usernames': ['old-user', 'new-user']}],
        }
        user = Mock(has_perm=Mock(return_value=False))
        for report in (manager.gen_report(), manager.gen_report(user=user)):
            self.assertNotIn('old-user', report)
            self.assertIn('new-user', report)
        user.has_perm.assert_called_once_with('accounts.view_gatheredaccount')
        user.has_perm.return_value = True
        self.assertIn('old-user', manager.gen_report(user=user))
        del manager.execution.result['gathered_accounts']
        with translation.override('en'):
            legacy = manager.gen_report(user=user)
        self.assertNotIn('id="gathered-accounts"', legacy)
        self.assertIn('Lost accounts', legacy)
        self.assertNotIn('Rediscovered', legacy)
        self.assertIn('new-user', legacy)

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
