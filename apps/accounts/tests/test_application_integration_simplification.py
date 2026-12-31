import json
from uuid import uuid4

from accounts.api.account.credential import ApplicationCredentialViewSet
from accounts.credential_client.access import materials
from accounts.credential_client.manager import CredentialClientManager
from accounts.models import ApplicationCredential, IntegrationApplication
from accounts.serializers.account.credential import (
    ApplicationCredentialSerializer, CredentialAccessWizardSerializer,
)
from accounts.tests.base import CredentialTestCase
from django.db import connection, transaction
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.exceptions import PermissionDenied


class ApplicationIntegrationSimplificationTests(CredentialTestCase):
    def wizard(self, **overrides):
        serializer = CredentialAccessWizardSerializer(data={
            'type': 'agent', 'app_user': 'orders', 'agent_setup': 'config_update',
            'account_id': str(self.primary.id), 'config_file': '/etc/orders/config.yml',
            'systemd_unit': 'orders.service', **overrides,
        }, context={'application': self.application})
        serializer.is_valid(raise_exception=True)
        return json.loads(materials(self.application, serializer.validated_data, 'https://example.com')['config'])

    def test_application_notifications_follow_authorization_without_a_policy(self):
        self.application.credential_notifications_enabled = True
        self.application.save(update_fields=['credential_notifications_enabled'])
        self.assertEqual(set(CredentialClientManager.credential_keys(self.application)), {
            self.credential.key, f'account:{self.primary.id}', f'account:{self.backup.id}',
        })
        self.application.accounts = {'type': 'ids', 'ids': [str(self.backup.id)]}
        self.application.save(update_fields=['accounts'])
        self.assertEqual(CredentialClientManager.credential_keys(self.application), [f'account:{self.backup.id}'])

    def test_config_wizard_generates_complete_update_and_service_rule(self):
        config = self.wizard()
        rule = config['services'][0]
        self.assertEqual(rule['accounts'], [{'id': str(self.primary.id)}])
        self.assertEqual(rule['update_config'], {
            'file': '/etc/orders/config.yml', 'format': 'auto',
            'fields_map': {'DB_USER': 'username', 'DB_PASSWORD': 'secret'},
        })
        self.assertEqual(rule['reload_service'], {'unit': 'orders.service', 'operation': 'restart'})
        self.assertNotIn('delivery', config)

    def test_wizard_exports_v1_storage_and_multiple_service_accounts(self):
        config = self.wizard(
            store_scope='selected', store_accounts=[str(self.backup.id)],
            service_name='orders', update_on_notification=False, allow_account_switch=True,
            service_accounts=[
                {'account_id': str(self.primary.id), 'alias': 'database',
                 'username_field': 'DB_USER', 'secret_field': 'DB_PASSWORD'},
                {'account_id': str(self.backup.id), 'alias': 'cache',
                 'username_field': 'CACHE_USER', 'secret_field': 'CACHE_PASSWORD'},
            ],
        )
        self.assertEqual(config['version'], 1)
        self.assertEqual(config['store']['accounts'], [str(self.backup.id)])
        service = config['services'][0]
        self.assertTrue(service['allow_account_switch'])
        self.assertFalse(service['update_on_notification'])
        self.assertEqual(service['update_config']['fields_map'], {
            'DB_USER': 'database.username', 'DB_PASSWORD': 'database.secret',
            'CACHE_USER': 'cache.username', 'CACHE_PASSWORD': 'cache.secret',
        })
        self.assertNotIn('rules', config)
        self.assertNotIn('store', self.wizard(store_scope='none'))

    def test_wizard_rejects_duplicate_mappings_and_unauthorized_storage(self):
        for overrides in (
            {'store_scope': 'selected', 'store_accounts': [str(uuid4())]},
            {'store_scope': 'selected', 'store_accounts': []},
            {'service_accounts': [{'account_id': str(self.primary.id), 'alias': 'same'},
                                  {'account_id': str(self.backup.id), 'alias': 'same'}]},
            {'service_accounts': [{'account_id': str(self.primary.id), 'alias': 'database'},
                                  {'account_id': str(self.backup.id), 'alias': 'cache'}]},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(Exception):
                self.wizard(**overrides)

    def test_generated_business_rules_do_not_offer_incompatible_foreground_installation(self):
        serializer = CredentialAccessWizardSerializer(data={
            'type': 'agent', 'app_user': 'orders', 'agent_setup': 'config_update',
            'account_id': str(self.primary.id), 'config_file': '/etc/orders/config.yml',
            'systemd_unit': 'orders.service',
        }, context={'application': self.application})
        serializer.is_valid(raise_exception=True)
        result = materials(self.application, serializer.validated_data, 'https://example.com')
        self.assertEqual(result['foreground_unix_command'], '')
        self.assertEqual(result['foreground_windows_command'], '')

    def test_rotation_wizard_enables_switch_with_optional_business_check(self):
        config = self.wizard(agent_setup='rotation', application_check='/usr/local/libexec/check-orders')
        rule = config['services'][0]
        self.assertTrue(rule['allow_account_switch'])
        self.assertEqual(rule['app_check'], {
            'path': '/usr/local/libexec/check-orders', 'confirm_on_success': True,
        })
        rule_without_check = self.wizard(agent_setup='rotation')['services'][0]
        self.assertTrue(rule_without_check['allow_account_switch'])
        self.assertNotIn('app_check', rule_without_check)

    def test_script_action_does_not_add_global_systemd_restart(self):
        config = self.wizard(service_action_type='script', service_script='/usr/local/libexec/recreate-orders')
        self.assertEqual(config['services'][0]['reload_service'], {'path': '/usr/local/libexec/recreate-orders'})
        self.assertNotIn('delivery', config)

    def test_invalid_wizard_materials_are_rejected(self):
        for overrides in (
            {'account_id': str(uuid4())}, {'config_file': 'config.yml'},
            {'agent_setup': 'rotation', 'application_check': 'relative/check'}, {'secret_field': 'DB_USER'},
            {'service_action_type': 'script', 'service_script': 'relative/script'},
        ):
            with self.subTest(overrides=overrides):
                serializer = CredentialAccessWizardSerializer(data={
                    'type': 'agent', 'app_user': 'orders', 'agent_setup': 'config_update',
                    'account_id': str(self.primary.id), 'config_file': '/etc/orders/config.yml',
                    'systemd_unit': 'orders.service', **overrides,
                }, context={'application': self.application})
                self.assertFalse(serializer.is_valid())

    def test_policy_list_only_exposes_rotations(self) -> None:
        ApplicationCredential.objects.create(
            name='Legacy subscription', mode=ApplicationCredential.Mode.subscription,
        )
        path = '/api/v1/accounts/application-credentials/'
        view = ApplicationCredentialViewSet.as_view({'get': 'list'})
        for extra in ({}, {'fields_size': 'small'}):
            with self.subTest(extra=extra):
                with CaptureQueriesContext(connection) as queries:
                    response = view(self.request('get', path, data={'limit': 10, **extra}))
                self.assertEqual(response.status_code, 200)
                rows = response.data['results']
                self.assertEqual([str(row['id']) for row in rows], [str(self.credential.id)])
                self.assertEqual(rows[0]['applications_amount'], 1)
                self.assertNotIn('applications', rows[0])
                self.assertNotIn('subscription_accounts', rows[0])
                self.assertNotIn('last_fetched', rows[0])
                self.assertFalse(any('accounts_credentialclientstatus' in query['sql'] for query in queries))
        response = view(self.request('get', path, data={'mode': 'subscription', 'limit': 10}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['results'], [])

    def test_policy_detail_only_exposes_rotations(self) -> None:
        subscription = ApplicationCredential.objects.create(
            name='Legacy subscription', mode=ApplicationCredential.Mode.subscription,
        )
        view = ApplicationCredentialViewSet.as_view({'get': 'retrieve'})
        response = view(self.request('get', '/'), pk=self.credential.id)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertNotIn('last_fetched', response.data)
        for field, account in [('account', self.primary), ('alternate_account', self.backup)]:
            self.assertEqual(str(response.data[field]['id']), str(account.id))
            self.assertEqual(str(response.data[field]['asset']['id']), str(account.asset_id))
            self.assertNotIn('secret', response.data[field])
        response = view(self.request('get', '/'), pk=subscription.id)
        self.assertEqual(response.status_code, 404)

    @override_settings(XPACK_LICENSE_IS_VALID=False)
    def test_community_edition_cannot_manage_rotation_policies(self):
        path = '/api/v1/accounts/application-credentials/'
        list_view = ApplicationCredentialViewSet.as_view({'get': 'list', 'post': 'create'})
        start_view = ApplicationCredentialViewSet.as_view({'post': 'start_cycle'})
        with transaction.atomic():
            response = list_view(self.request('get', path))
        self.assertEqual(response.status_code, 403)
        with transaction.atomic():
            response = list_view(self.request('post', path))
        self.assertEqual(response.status_code, 403)
        with transaction.atomic():
            response = start_view(
                self.request('post', f'{path}{self.credential.id}/start-cycle/'), pk=self.credential.id,
            )
        self.assertEqual(response.status_code, 403)
        self.credential.refresh_from_db()
        self.assertEqual(self.credential.status, ApplicationCredential.Status.idle)

    @override_settings(XPACK_LICENSE_IS_VALID=False)
    def test_community_wizard_allows_config_updates_but_requires_a_license_for_rotation(self):
        self.assertFalse(self.wizard()['services'][0]['allow_account_switch'])
        for options in ({'agent_setup': 'rotation'}, {'allow_account_switch': True}):
            with self.subTest(options=options), self.assertRaises(PermissionDenied) as exc:
                self.wizard(**options)
            self.assertEqual(exc.exception.get_codes(), 'license_required')
