from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings
from django.utils.translation import override

from accounts.automations.gather_account.manager import GatherAccountsManager
from accounts.automations.methods import platform_automation_methods
from assets.models import Asset, Platform, PlatformAutomation
from ops.ansible import SuperPlaybookRunner


@override_settings(SECURITY_ACCOUNT_USERNAME_FORBIDDEN_CHARS='{}')
class GatherAccountLogTests(SimpleTestCase):
    def setUp(self) -> None:
        self.enterContext(override('en'))
        with patch('assets.const.AllTypes.get_automation_methods', return_value=platform_automation_methods):
            self.manager = GatherAccountsManager(SimpleNamespace(snapshot={'assets': ['fast', 'slow']}, id=None))
        self.log = self.enterContext(patch.object(self.manager, 'print_log'))
        self.callback = self.manager.get_playbook_callback()
        self.asset = self.add_asset('fast', 'linux', 'posix')

    def add_asset(self, host: str, asset_type: str, method: str) -> Asset:
        platform = Platform(type=asset_type)
        PlatformAutomation(platform=platform, gather_accounts_method=f'gather_accounts_{method}')
        asset = Asset(name=host, platform=platform, address='192.0.2.1')
        self.manager.host_asset_mapper[host] = asset
        self.manager._active_host_labels[host] = f'{host}[192.0.2.1]'
        return asset

    def publish(self, host: str, info: dict | list, **extra: object) -> None:
        self.callback.event_handler({
            'event': 'runner_on_ok',
            'event_data': {
                'host': host, 'task': 'Publish accounts',
                'res': {'ansible_facts': {'info': info}, **extra},
            },
        })

    def finish_batch(self) -> None:
        self.callback.playbook_on_stats({})
        self.manager.on_runner_success(Mock(spec=SuperPlaybookRunner), self.callback)

    def test_logs_only_valid_unique_names_before_batch_finishes(self) -> None:
        self.assertNotIn('account', self.manager.get_target_summary())
        self.callback.runner_on_start({}, host='slow', task='Get users')
        info = {
            'users': ['zoe', 'alice', 'alice', '{{invalid}}', 'a\n\x1b[31mb'],
            'user_authorized': ['alice:PRIVATE KEY DATA'],
            'user_sudo': ['alice:ALL=(ALL) ALL'],
        }
        self.publish('fast', info, invocation={'password': 'secret'})
        self.assertFalse(self.callback.finished)
        self.assertFalse(self.manager.asset_account_info)
        self.assertFalse(self.manager.summary)
        self.log.assert_called_once_with(
            r"✓ fast[192.0.2.1]: collected 3 account(s): 'a\n\x1b[31mb', 'alice', 'zoe'", 'success',
        )
        self.finish_batch()
        self.log.assert_called_once()
        self.assertEqual(self.manager.summary['ok_assets'], 1)
        self.assertEqual(self.manager.asset_usernames_mapper[str(self.asset.id)], {'alice', 'zoe', 'a\n\x1b[31mb'})
        self.assertEqual(info['user_authorized'], ['alice:PRIVATE KEY DATA'])
        self.assertEqual(self.manager.asset_account_info[self.asset][1]['detail']['authorized_keys'], 'PRIVATE KEY DATA')

    def test_uses_platform_filter_and_skips_intermediate_module_output(self) -> None:
        self.add_asset('db', 'mysql', 'mysql')
        self.add_asset('ad', 'windows_ad', 'by_ldap')
        self.add_asset('sql', 'sqlserver', 'sqlserver')
        self.callback.runner_on_ok({}, 'db', 'Get info', {'info': {'internal': 'secret'}})
        self.log.assert_not_called()
        self.publish('db', {'%': {'alice': {'plugin': 'hidden'}}, 'localhost': {'alice': {}, 'bob': {}}})
        self.publish('ad', {'user_details': [{'SamAccountName': '小王', 'GlobalGroupMemberships': ['hidden']}]})
        self.publish('sql', [[[{'name': 'sql-user', 'default_database_name': 'hidden'}]]])
        self.finish_batch()
        self.assertEqual([call.args[0] for call in self.log.call_args_list], [
            "✓ db[192.0.2.1]: collected 2 account(s): 'alice', 'bob'",
            "✓ ad[192.0.2.1]: collected 1 account(s): '小王'",
            "✓ sql[192.0.2.1]: collected 1 account(s): 'sql-user'",
        ])

    def test_large_result_lists_all_names_in_groups(self) -> None:
        names = [f'user-{i:03}' for i in range(103)]
        self.publish('fast', {'users': names})
        lines = [call.args[0] for call in self.log.call_args_list]
        self.assertEqual(len(lines), 3)
        self.assertIn('103 account(s)', lines[0])
        for name in names:
            self.assertEqual(''.join(lines).count(repr(name)), 1)

    def test_valid_empty_list_is_distinct_from_missing_or_malformed_results(self) -> None:
        self.add_asset('missing', 'linux', 'posix')
        self.add_asset('invalid', 'windows', 'windows')
        self.publish('fast', {'users': []})
        self.callback.runner_on_ok({}, 'missing', 'Get info', {})
        self.publish('invalid', {'user_details': ['malformed secret']})
        self.finish_batch()
        lines = [call.args[0] for call in self.log.call_args_list]
        self.assertEqual(len(lines), 3)
        self.assertIn('collected 0 account(s)', lines[0])
        self.assertIn('Unable to parse account data', lines[1])
        self.assertIn('No account data was returned', lines[2])
        self.assertEqual(self.manager.summary['fail_assets'], 2)
        self.assertEqual(self.manager.result['ok_assets'], ['fast'])
        # Prefetching a historical snapshot for an empty list would flag every
        # previous username on the asset as lost.
        self.assertNotIn(str(self.asset.id), self.manager.asset_usernames_mapper)

    def test_failure_is_immediate_safe_and_counted_once(self) -> None:
        self.callback.runner_on_failed({'ignore_errors': True}, 'fast', 'optional', {'msg': 'ignore me'})
        self.callback.runner_on_unreachable({'ignore_unreachable': True}, 'fast', 'probe', {'msg': 'ignore me'})
        self.log.assert_not_called()
        self.callback.runner_on_failed({}, 'fast', 'Get users', {
            'msg': 'Permission denied: password=hidden', 'rc': 1, 'invocation': {'secret': 'hidden'},
        })
        self.callback.runner_on_unreachable({}, 'slow', 'Connect', {'msg': 'Connection timed out'})
        self.callback.runner_on_failed({}, 'db', 'Get info', {
            'msg': 'Access denied for user alice', 'reason_code': 'DATABASE_AUTOMATION_FAILED',
        })
        self.assertEqual(self.log.call_count, 3)
        self.finish_batch()
        self.assertEqual(self.log.call_count, 3)
        first, second, third = [call.args[0] for call in self.log.call_args_list]
        self.assertIn('fast[192.0.2.1]: [Get users, rc=1]', first)
        self.assertIn('permission to collect accounts', first)
        self.assertNotIn('hidden', first)
        self.assertIn('Connection timed out', second)
        self.assertIn('Authentication failed', third)
        self.assertIn('DATABASE_AUTOMATION_FAILED', third)
        self.assertEqual(self.manager.summary['fail_assets'], 3)

    def test_hidden_output_and_unknown_errors_do_not_echo_secrets(self) -> None:
        self.publish('fast', {'users': ['hidden-user']}, _ansible_no_log=True)
        self.callback.runner_on_failed({}, 'db', 'hidden-step', {'censored': 'hidden-data'})
        self.callback.runner_on_failed({}, 'ad', 'LDAP', {'msg': 'hidden-password', 'stderr': 'hidden-key'})
        self.finish_batch()
        self.assertNotIn('hidden-', str(self.log.call_args_list))
        self.assertIn('Ansible log', str(self.log.call_args_list))

    def test_legacy_debug_fallback_and_later_failure(self) -> None:
        self.add_asset('legacy', 'linux', 'posix')
        self.callback.runner_on_ok({}, 'legacy', 'debug', {'info': {'users': ['old-user']}})
        self.assertIn('old-user', self.log.call_args.args[0])
        self.publish('fast', {'users': ['alice']})
        self.callback.runner_on_ok({}, 'fast', 'debug', {'info': {'users': ['alice']}})
        self.assertEqual(self.log.call_count, 2)
        self.callback.runner_on_failed({}, 'fast', 'Later step', {'msg': 'failed'})
        self.finish_batch()
        self.assertEqual(self.log.call_count, 3)
        self.assertNotIn(self.asset, self.manager.asset_account_info)
        self.assertNotIn(str(self.asset.id), self.manager.asset_usernames_mapper)
        self.assertEqual(self.manager.result['ok_assets'], ['legacy'])
