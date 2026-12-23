from pathlib import Path
from unittest.mock import patch

import yaml
from django.test import SimpleTestCase
from jinja2.nativetypes import NativeEnvironment
from rest_framework.exceptions import ValidationError

from accounts.automations.base.manager import BaseChangeSecretPushManager
from accounts.automations.change_secret.manager import ChangeSecretManager
from accounts.automations.methods import BASE_DIR
from accounts.automations.push_account.manager import PushAccountManager
from accounts.serializers import (
    AccountSerializer, AccountTaskSerializer, AccountTemplateSerializer,
    ChangeSecretAutomationSerializer, PushAccountAutomationSerializer,
)
from assets.api.platform import PlatformAutomationMethodsApi
from assets.automations.base.manager import PlaybookPrepareMixin
from assets.automations.methods import get_platform_automation_methods
from assets.models import PlatformAutomation
from assets.serializers.platform import PlatformAutomationSerializer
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
                self.assertEqual(field['label'], '密码过期策略')
                self.assertEqual((field['type'], field['default']), ('choice', 'keep'))
                is_ad = 'windows_ad' in method['type']
                is_push = method['method'] == 'push_account'
                self.assertEqual(field['choices'], [
                    {'value': 'keep', 'label': '不指定' if is_push else '保持原设置'},
                    {'value': 'policy', 'label': '遵循 AD 域策略' if is_ad else '遵循本地密码策略'},
                    {'value': 'never', 'label': '密码永不过期'},
                ])
                help_text = field['style']['choice_help_text']
                self.assertEqual(
                    help_text['keep'],
                    '新建账号使用系统默认的密码过期策略，已有账号保留原设置。' if is_push
                    else '改密时保留账号原有的密码过期设置。',
                )
                self.assertIn('AD 域密码策略' if is_ad else 'Windows 本地密码策略', help_text['policy'])
                self.assertIn('不受最长使用期限限制', help_text['never'])

    def test_each_choice_has_localized_help_for_every_supported_language(self) -> None:
        for method in self.methods:
            directory = Path(method['dir'])
            manifest = yaml.safe_load((directory / 'manifest.yml').read_text(encoding='utf-8'))
            for language in ('zh', 'zh-hant', 'en', 'ja', 'es', 'ko', 'pt-br', 'ru', 'vi', 'fr'):
                with self.subTest(method=method['id'], language=language):
                    localized, = get_platform_automation_methods(directory, lang=language)
                    field = next(f for f in localized['params'] if f['name'] == 'password_expiration')
                    help_text = field['choice_help_text']
                    self.assertEqual(set(help_text), {value for value, _ in field['choices']})
                    translations = {entry.get(language) for entry in manifest['i18n'].values()}
                    for value, label in field['choices']:
                        self.assertIn(label, translations)
                        self.assertIn(help_text[value], translations)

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

    def test_api_validates_explicit_choices_without_filling_inherited_values(self) -> None:
        fields = {
            'change_secret': [ChangeSecretAutomationSerializer().fields['params']],
            'push_account': [
                PushAccountAutomationSerializer().fields['params'],
                AccountSerializer().fields['params'],
                AccountTaskSerializer().fields['params'],
                AccountTemplateSerializer().fields['push_params'],
            ],
        }
        platform = PlatformAutomationSerializer()
        with patch('assets.const.AllTypes.get_automation_methods', return_value=self.methods):
            for method in self.methods:
                key, action = method['id'], method['method']
                for field in [*fields[action], platform.fields[f'{action}_params']]:
                    with self.subTest(method=key, serializer=type(field.parent).__name__):
                        partial = {key: {'groups': ''}}
                        self.assertEqual(field.run_validation(partial), {key: {'groups': ''}})
                        for value in ('keep', 'policy', 'never'):
                            data = {key: {'password_expiration': value}}
                            self.assertEqual(field.run_validation(data), data)
                        for value in ('invalid', '', True, None, [], {}):
                            with self.assertRaises(ValidationError) as error:
                                field.run_validation({key: {'password_expiration': value}})
                            self.assertIn('password_expiration', str(error.exception.detail[key]))

    def test_inventory_rejects_invalid_effective_choices_for_saved_tasks(self) -> None:
        for method in self.methods:
            key, action = method['id'], method['method']
            manager = object.__new__(ChangeSecretManager if action == 'change_secret' else PushAccountManager)
            manager.method_id_meta_mapper = {key: method}
            for default, params in (
                ('never', {'password_expiration': 'bad-task-value'}),
                ('bad-platform-value', {'groups': 'Admins'}),
            ):
                with self.subTest(method=key, default=default):
                    platform = PlatformAutomation(**{
                        f'{action}_method': key, f'{action}_params': {key: {'password_expiration': default}},
                    })
                    manager.params = {key: params}
                    host = manager.host_callback({}, automation=platform)
                    if not isinstance(host, dict):
                        self.fail('Invalid parameters must exclude the host before expanding accounts')
                    self.assertIn('password_expiration', host['error'])
                    self.assertNotIn('bad-', host['error'])
                    self.assertNotIn('params', host)
                    manager.params = {key: {'password_expiration': 'policy'}}
                    self.assertEqual(manager.get_params(platform, action)['password_expiration'], 'policy')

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
