from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml
from django.test import SimpleTestCase
from jinja2.nativetypes import NativeEnvironment

from accounts.automations.base.manager import BaseChangeSecretPushManager
from accounts.automations.methods import BASE_DIR
from accounts.tasks.automation import execute_automation_record_task
from assets.api.platform import PlatformAutomationMethodsApi
from assets.automations.base.manager import PlaybookPrepareMixin
from assets.automations.methods import get_platform_automation_methods
from assets.models import PlatformAutomation
from common.drf.metadata import SimpleMetadataWithFilters


class WindowsPasswordExpirationTests(SimpleTestCase):
    def setUp(self) -> None:
        self.methods = []
        for action in ('change_secret', 'push_account'):
            for target in ('windows', 'windows_ad'):
                directory = Path(BASE_DIR) / action / 'host' / target
                method, = get_platform_automation_methods(directory, lang='zh')
                self.methods.append(method)

    def test_options_expose_localized_choices_for_both_account_types(self) -> None:
        view = PlatformAutomationMethodsApi()
        with patch.object(view, 'automation_methods', return_value=self.methods):
            metadata = SimpleMetadataWithFilters().get_serializer_info(view.get_serializer_class()())
        for method in self.methods:
            with self.subTest(method=method['id']):
                self.assertTrue(metadata[method['id']]['style']['merge_platform_params'])
                field = metadata[method['id']]['children']['password_expiration']
                self.assertEqual((field['type'], field['default']), ('choice', 'keep'))
                policy = '遵循 AD 域策略' if 'windows_ad' in method['type'] else '遵循本地密码策略'
                self.assertEqual(field['choices'], [
                    {'value': 'keep', 'label': '保持原设置'},
                    {'value': 'policy', 'label': policy},
                    {'value': 'never', 'label': '永不过期'},
                ])

    def test_task_overrides_only_supplied_platform_options(self) -> None:
        manager = object.__new__(PlaybookPrepareMixin)
        for method in self.methods:
            key, action = method['id'], method['method']
            with self.subTest(method=key):
                manager.method_id_meta_mapper = {key: method}
                defaults = {'groups': 'Operators', 'password_expiration': 'never'}
                platform = PlatformAutomation(**{
                    f'{action}_method': key, f'{action}_params': {key: defaults},
                })
                manager.params = {}
                self.assertEqual(manager.get_params(platform, action), defaults)
                manager.params = {key: {'groups': 'Admins'}}
                self.assertEqual(manager.get_params(platform, action), {
                    'groups': 'Admins', 'password_expiration': 'never',
                })
                for policy in ('policy', 'keep'):
                    manager.params = {key: {'password_expiration': policy}}
                    self.assertEqual(manager.get_params(platform, action), {
                        'groups': 'Operators', 'password_expiration': policy,
                    })
                setattr(platform, f'{action}_params', {})
                manager.params = {key: {'groups': 'Users'}}
                self.assertEqual(manager.get_params(platform, action)['password_expiration'], 'keep')

    def test_playbooks_omit_the_flag_unless_explicitly_requested(self) -> None:
        env = NativeEnvironment()
        omit = object()
        for method in self.methods:
            playbook = Path(method['dir']) / 'main.yml'
            tasks = yaml.safe_load(playbook.read_text(encoding='utf-8'))[0]['tasks']
            module = 'microsoft.ad.user' if 'windows_ad' in method['type'] else 'ansible.windows.win_user'
            update = next(task[module] for task in tasks if module in task)
            template = env.from_string(update['password_never_expires'])
            for policy, expected in ((None, omit), ('keep', omit), ('policy', False), ('never', True)):
                with self.subTest(method=method['id'], policy=policy):
                    params = {'password_expiration': policy} if policy else {}
                    self.assertIs(template.render(params=params, omit=omit), expected)

    def test_invalid_policy_fails_before_the_password_update_or_fallback_login(self) -> None:
        env = NativeEnvironment()
        for method in self.methods:
            playbook = Path(method['dir']) / 'main.yml'
            guard = yaml.safe_load(playbook.read_text(encoding='utf-8'))[0]['tasks'][0]
            self.assertIn('ansible.builtin.fail', guard)
            self.assertFalse(guard.get('ignore_errors'))
            conditions = [env.compile_expression(expr) for expr in guard['when']]
            for value in ('keep', 'policy', 'never', 'invalid', True, None):
                with self.subTest(method=method['id'], value=value):
                    rejected = all(condition(
                        account={'secret_type': 'password'}, params={'password_expiration': value},
                    ) for condition in conditions)
                    self.assertEqual(rejected, value not in ('keep', 'policy', 'never'))

    def test_fallback_login_cannot_confirm_an_explicit_expiration_change(self) -> None:
        env = NativeEnvironment()
        for method in self.methods:
            playbook = Path(method['dir']) / 'main.yml'
            tasks = yaml.safe_load(playbook.read_text(encoding='utf-8'))[0]['tasks']
            probe = next(task for task in tasks if task.get('ansible.builtin.set_fact', {}).get(
                'jms_credential_probe', {}
            ).get('reason_code') == 'WINDOWS_PASSWORD_EXPIRATION_UNCONFIRMED')
            conditions = [env.compile_expression(expr) for expr in probe['when']]
            for policy in ('keep', 'policy', 'never'):
                for failed in (True, False):
                    with self.subTest(method=method['id'], policy=policy, failed=failed):
                        applies = all(condition(
                            params={'password_expiration': policy}, change_secret_result={'failed': failed},
                        ) for condition in conditions)
                        self.assertEqual(applies, failed and policy != 'keep')
            result = {'fallback': {'res': {'ansible_facts': probe['ansible.builtin.set_fact']}}}
            fact = BaseChangeSecretPushManager.get_inconclusive_probe(result)
            self.assertIsNotNone(fact)
            self.assertTrue(BaseChangeSecretPushManager.should_sync_candidate(fact))

    def test_record_retry_keeps_explicit_windows_settings(self) -> None:
        params = {
            'change_secret_local_windows': {'password_expiration': 'keep'},
            'change_secret_ad_windows': {'password_expiration': 'policy', 'groups': 'Ops'},
        }
        record = SimpleNamespace(
            id='record', account_id='account', asset_id='asset', execution_id='execution',
            execution=SimpleNamespace(org_id='org', snapshot={'params': params, 'secret_type': 'password'}),
            new_secret='candidate',
        )
        with (
            patch('accounts.models.ChangeSecretRecord.objects.filter') as query,
            patch('accounts.tasks.automation.tmp_to_root_org'),
            patch('accounts.tasks.automation.tmp_to_org'),
            patch('accounts.tasks.automation.quickstart_automation_by_snapshot') as start,
        ):
            query.return_value.order_by.return_value = [record]
            execute_automation_record_task.run(['record'], 'change_secret')
        self.assertEqual(start.call_args.args[2]['params'], params)
