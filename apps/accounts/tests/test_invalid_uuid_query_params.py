import time
import uuid

from django.db import transaction
from django.test import TestCase
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from accounts.api.account.account import (
    AccountHistoriesSecretAPI,
    AccountSecretsViewSet,
    AccountViewSet,
)
from accounts.api.account.application_audit import ApplicationAuditViewSet
from accounts.api.account.application_event_log import ApplicationEventLogViewSet
from accounts.api.account.credential import CredentialClientInstanceViewSet
from accounts.credential_client.audit import record
from accounts.filters import (
    AccountFilterSet,
    AccountRiskFilterSet,
    AutomationExecutionFilterSet,
    ConnectivityRecordFilterSet,
)
from accounts.models import (
    Account,
    ApplicationAudit,
    CredentialClientInstance,
    IntegrationApplication,
)
from accounts.tests.base import CredentialTestCase
from assets.models import Asset, Platform
from authentication.const import ConfirmType
from common.utils import UUID_PATTERN, is_uuid, parse_uuid
from orgs.models import Organization
from orgs.utils import tmp_to_org
from rbac.builtin import BuiltinRole
from users.models import User


INVALID_UUIDS = (
    'not-a-uuid',
    'zzzzzzzz-zzzz-zzzz-zzzz-zzzzzzzzzzzz',
    '12345678-1234-1234-1234-123456789012-extra',
)


class AccountInvalidUUIDQueryParamsTests(TestCase):
    def setUp(self) -> None:
        self.org = Organization.default()
        self.enterContext(tmp_to_org(self.org))
        self.user = User.objects.create(username='accounts-invalid-uuid-admin')
        self.org.add_member(self.user, role=BuiltinRole.org_admin)
        self.unprivileged_user = User.objects.create(username='accounts-invalid-uuid-plain')
        self.platform = Platform.objects.create(name='Invalid UUID Linux', category='host', type='linux')
        self.asset = Asset.objects.create(name='uuid-host', address='192.0.2.91', platform=self.platform)
        self.account = Account.objects.create(name='root', username='root', asset=self.asset)
        self.factory = APIRequestFactory()

    def test_is_uuid_rejects_non_hex_and_trailing_characters(self) -> None:
        self.assertTrue(is_uuid(str(self.asset.id)))
        self.assertTrue(is_uuid(str(self.asset.id).upper()))
        self.assertFalse(is_uuid(''))
        self.assertFalse(is_uuid(None))
        self.assertFalse(is_uuid('   '))
        self.assertFalse(is_uuid([]))
        self.assertFalse(is_uuid(()))
        self.assertFalse(is_uuid(['']))
        self.assertIsNone(UUID_PATTERN.fullmatch('zzzzzzzz-zzzz-zzzz-zzzz-zzzzzzzzzzzz'))
        for bad_id in (*INVALID_UUIDS, '12345678-1234-1234-1234-123456789012\n'):
            with self.subTest(value=bad_id):
                self.assertFalse(is_uuid(bad_id))

    def test_parse_uuid_returns_uuid_or_none(self) -> None:
        self.assertEqual(parse_uuid(self.asset.id), self.asset.id)
        self.assertEqual(parse_uuid(str(self.asset.id)), self.asset.id)
        self.assertEqual(parse_uuid(str(self.asset.id).upper()), self.asset.id)
        self.assertIsNone(parse_uuid(''))
        self.assertIsNone(parse_uuid(None))
        self.assertIsNone(parse_uuid('   '))
        self.assertIsNone(parse_uuid([]))
        for bad_id in (*INVALID_UUIDS, '12345678-1234-1234-1234-123456789012\n'):
            with self.subTest(value=bad_id):
                self.assertIsNone(parse_uuid(bad_id))

    def test_account_list_invalid_asset_param_returns_404(self) -> None:
        view = AccountViewSet.as_view({'get': 'list'})
        for param in ('asset', 'asset_id'):
            for bad_id in INVALID_UUIDS:
                with self.subTest(param=param, value=bad_id):
                    request = self.factory.get('/api/v1/accounts/accounts/', {param: bad_id})
                    force_authenticate(request, user=self.user)
                    with transaction.atomic():
                        response = view(request)
                    self.assertEqual(response.status_code, 404)

    def test_account_list_empty_uuid_params_return_unfiltered_accounts(self) -> None:
        view = AccountViewSet.as_view({'get': 'list'})
        for param in (
            'asset',
            'asset_id',
            'node_id',
            'id',
            'integrationapplication',
            'integrationapplications',
        ):
            with self.subTest(param=param):
                request = self.factory.get('/api/v1/accounts/accounts/', {param: ''})
                force_authenticate(request, user=self.user)
                response = view(request)
                self.assertEqual(response.status_code, 200)
                self.assertEqual([row['id'] for row in response.data], [str(self.account.id)])

        # Whitespace-only UUIDFilter values are stripped to empty and ignored.
        request = self.factory.get('/api/v1/accounts/accounts/', {'integrationapplication': '   '})
        force_authenticate(request, user=self.user)
        response = view(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row['id'] for row in response.data], [str(self.account.id)])

    def test_account_list_integrationapplication_uuid_filter_and_node_id(self) -> None:
        view = AccountViewSet.as_view({'get': 'list'})
        for bad_id in INVALID_UUIDS:
            with self.subTest(param='integrationapplication', value=bad_id):
                request = self.factory.get('/api/v1/accounts/accounts/', {'integrationapplication': bad_id})
                force_authenticate(request, user=self.user)
                with transaction.atomic():
                    response = view(request)
                self.assertEqual(response.status_code, 400)
                self.assertIn('integrationapplication', response.data)
            with self.subTest(param='integrationapplications', value=bad_id):
                request = self.factory.get('/api/v1/accounts/accounts/', {'integrationapplications': bad_id})
                force_authenticate(request, user=self.user)
                response = view(request)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data, [])
            with self.subTest(param='node_id', value=bad_id):
                request = self.factory.get('/api/v1/accounts/accounts/', {'node_id': bad_id})
                force_authenticate(request, user=self.user)
                response = view(request)
                self.assertEqual(response.status_code, 200)
                self.assertEqual([row['id'] for row in response.data], [str(self.account.id)])

        # Valid nonexistent integrationapplication UUID must return empty Account queryset without eager-loading errors.
        request = self.factory.get('/api/v1/accounts/accounts/', {'integrationapplication': str(uuid.uuid4())})
        force_authenticate(request, user=self.user)
        response = view(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])

        # Valid existing integrationapplication UUID must filter authorized accounts cleanly.
        other_account = Account.objects.create(name='other', username='other', asset=self.asset)
        app = IntegrationApplication.objects.create(
            name='uuid-filter-app',
            accounts={'type': 'ids', 'ids': [str(self.account.id)]},
        )
        request = self.factory.get('/api/v1/accounts/accounts/', {'integrationapplication': str(app.id)})
        force_authenticate(request, user=self.user)
        response = view(request)
        self.assertEqual(response.status_code, 200)
        returned_ids = [row['id'] for row in response.data]
        self.assertEqual(returned_ids, [str(self.account.id)])
        self.assertNotIn(str(other_account.id), returned_ids)

    def test_account_filtersets_uuid_mixin_and_uuid_filters_handle_invalid_and_empty_params(self) -> None:
        base_qs = Account.objects.filter(pk=self.account.pk)

        # UUIDFilterMixin (AccountFilterSet.asset_id): empty is unfiltered, invalid returns none, valid matches.
        empty_fs = AccountFilterSet(data={'asset_id': ''}, queryset=base_qs)
        self.assertTrue(empty_fs.is_valid())
        self.assertEqual(list(empty_fs.qs.values_list('pk', flat=True)), [self.account.pk])

        for bad_id in INVALID_UUIDS:
            with self.subTest(filterset='AccountFilterSet', asset_id=bad_id):
                invalid_fs = AccountFilterSet(data={'asset_id': bad_id}, queryset=base_qs)
                self.assertTrue(invalid_fs.is_valid())
                self.assertEqual(list(invalid_fs.qs), [])

        valid_fs = AccountFilterSet(data={'asset_id': str(self.asset.id)}, queryset=base_qs)
        self.assertTrue(valid_fs.is_valid())
        self.assertEqual(list(valid_fs.qs.values_list('pk', flat=True)), [self.account.pk])

        # Combined valid asset + invalid asset_id hits UUIDFilterMixin in AccountViewSet without 500.
        view = AccountViewSet.as_view({'get': 'list'})
        request = self.factory.get(
            '/api/v1/accounts/accounts/',
            {'asset': str(self.asset.id), 'asset_id': 'not-a-uuid'},
        )
        force_authenticate(request, user=self.user)
        response = view(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])

        # Standard drf_filters.UUIDFilter fields across accounts filtersets reject invalid UUIDs and ignore empty values.
        for filterset_cls, param in (
            (AccountRiskFilterSet, 'asset_id'),
            (AutomationExecutionFilterSet, 'automation_id'),
            (ConnectivityRecordFilterSet, 'execution_id'),
            (ConnectivityRecordFilterSet, 'automation_id'),
        ):
            with self.subTest(filterset=filterset_cls.__name__, param=param, case='empty'):
                fs_empty = filterset_cls(data={param: ''})
                self.assertTrue(fs_empty.is_valid(), fs_empty.errors)
            for bad_id in INVALID_UUIDS:
                with self.subTest(filterset=filterset_cls.__name__, param=param, value=bad_id):
                    fs_bad = filterset_cls(data={param: bad_id})
                    self.assertFalse(fs_bad.is_valid())
                    self.assertIn(param, fs_bad.errors)

    def _attach_mfa_confirm_session(self, request, user) -> None:
        request.session = {
            'CONFIRM_USER_ID': str(user.pk),
            'CONFIRM_LEVEL': ConfirmType.values.index(ConfirmType.MFA) + 1,
            'CONFIRM_TYPE': ConfirmType.MFA,
            'CONFIRM_TIME': int(time.time()),
        }

    def test_account_secrets_enforces_rbac_and_mfa_before_asset_lookup(self) -> None:
        view = AccountSecretsViewSet.as_view({'get': 'list'})
        unpriv_req = self.factory.get('/api/v1/accounts/account-secrets/', {'asset': 'not-a-uuid'})
        force_authenticate(unpriv_req, user=self.unprivileged_user)
        with transaction.atomic():
            unpriv_resp = view(unpriv_req)
        self.assertEqual(unpriv_resp.status_code, 403)

        unconfirmed_req = self.factory.get('/api/v1/accounts/account-secrets/', {'asset': 'not-a-uuid'})
        force_authenticate(unconfirmed_req, user=self.user)
        with transaction.atomic():
            unconfirmed_resp = view(unconfirmed_req)
        self.assertEqual(unconfirmed_resp.status_code, 412)

    def test_account_histories_secret_enforces_rbac_and_mfa_before_lookup(self) -> None:
        view = AccountHistoriesSecretAPI.as_view()
        unpriv_req = self.factory.get('/api/v1/accounts/account-secrets/not-a-uuid/histories/')
        force_authenticate(unpriv_req, user=self.unprivileged_user)
        with transaction.atomic():
            unpriv_resp = view(unpriv_req, pk='not-a-uuid')
        self.assertEqual(unpriv_resp.status_code, 403)

        unconfirmed_req = self.factory.get('/api/v1/accounts/account-secrets/not-a-uuid/histories/')
        force_authenticate(unconfirmed_req, user=self.user)
        with transaction.atomic():
            unconfirmed_resp = view(unconfirmed_req, pk='not-a-uuid')
        self.assertEqual(unconfirmed_resp.status_code, 412)

    def test_account_histories_secret_invalid_pk_returns_404(self) -> None:
        view = AccountHistoriesSecretAPI.as_view()
        for bad_id in INVALID_UUIDS:
            with self.subTest(pk=bad_id):
                request = self.factory.get(f'/api/v1/accounts/account-secrets/{bad_id}/histories/')
                force_authenticate(request, user=self.user)
                self._attach_mfa_confirm_session(request, self.user)
                with transaction.atomic():
                    response = view(request, pk=bad_id)
                self.assertEqual(response.status_code, 404)

        client = APIClient()
        client.force_authenticate(user=self.user)
        with transaction.atomic():
            resp = client.get('/api/v1/accounts/account-secrets/not-a-uuid/histories/')
        self.assertEqual(resp.status_code, 404)

    def test_account_list_valid_asset_param_returns_accounts(self) -> None:
        view = AccountViewSet.as_view({'get': 'list'})
        request = self.factory.get('/api/v1/accounts/accounts/', {'asset': str(self.asset.id)})
        force_authenticate(request, user=self.user)
        response = view(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['id'], str(self.account.id))

    def test_su_from_accounts_invalid_params_return_404(self) -> None:
        view = AccountViewSet.as_view({'get': 'su_from_accounts'})
        for param in ('account', 'asset'):
            for bad_id in INVALID_UUIDS:
                with self.subTest(param=param, value=bad_id):
                    request = self.factory.get('/api/v1/accounts/accounts/su-from-accounts/', {param: bad_id})
                    force_authenticate(request, user=self.user)
                    with transaction.atomic():
                        response = view(request)
                    self.assertEqual(response.status_code, 404)

    def test_su_from_accounts_empty_params_return_empty_list(self) -> None:
        view = AccountViewSet.as_view({'get': 'su_from_accounts'})
        request = self.factory.get(
            '/api/v1/accounts/accounts/su-from-accounts/',
            {'account': '', 'asset': ''},
        )
        force_authenticate(request, user=self.user)
        response = view(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])

    def test_su_from_accounts_valid_asset_returns_200(self) -> None:
        view = AccountViewSet.as_view({'get': 'su_from_accounts'})
        request = self.factory.get('/api/v1/accounts/accounts/su-from-accounts/', {'asset': str(self.asset.id)})
        force_authenticate(request, user=self.user)
        response = view(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)


class ApplicationAuditAndClientInvalidUUIDQueryParamsTests(CredentialTestCase):
    def test_application_audit_invalid_application_param_returns_400(self) -> None:
        ApplicationAudit.objects.create(event='credential_fetched')
        view = ApplicationAuditViewSet.as_view({'get': 'list'})
        for bad_id in INVALID_UUIDS:
            with self.subTest(application=bad_id):
                request = self.request('get', '/api/v1/accounts/application-audits/', {'application': bad_id})
                with transaction.atomic():
                    response = view(request)
                self.assertEqual(response.status_code, 400)
                self.assertIn('application', response.data)

    def test_application_audit_empty_application_param_returns_unfiltered_audits(self) -> None:
        audit = ApplicationAudit.objects.create(event='empty_param_audit')
        view = ApplicationAuditViewSet.as_view({'get': 'list'})
        request = self.request('get', '/api/v1/accounts/application-audits/', {'application': ''})
        response = view(request)
        self.assertEqual(response.status_code, 200)
        self.assertIn(str(audit.id), [row['id'] for row in response.data])

    def test_application_audit_valid_application_param_returns_matching_audits(self) -> None:
        record('credential_fetched', application=self.application)
        ApplicationAudit.objects.create(event='unrelated_event')
        view = ApplicationAuditViewSet.as_view({'get': 'list'})
        request = self.request(
            'get',
            '/api/v1/accounts/application-audits/',
            {'application': str(self.application.id)},
        )
        response = view(request)
        self.assertEqual(response.status_code, 200)
        events = [row['event'] for row in response.data]
        self.assertIn('credential_fetched', events)
        self.assertNotIn('unrelated_event', events)

    def test_credential_client_instance_invalid_credential_param_returns_400(self) -> None:
        CredentialClientInstance.objects.create(
            application=self.application,
            instance_id=f'inst-{uuid.uuid4().hex[:8]}',
        )
        view = CredentialClientInstanceViewSet.as_view({'get': 'list'})
        for bad_id in INVALID_UUIDS:
            with self.subTest(credential=bad_id):
                request = self.request('get', '/api/v1/accounts/credential-client-instances/', {'credential': bad_id})
                with transaction.atomic():
                    response = view(request)
                self.assertEqual(response.status_code, 400)
                self.assertIn('credential', response.data)

    def test_credential_client_instance_empty_params_return_unfiltered_instances(self) -> None:
        instance = CredentialClientInstance.objects.create(
            application=self.application,
            instance_id=f'inst-{uuid.uuid4().hex[:8]}',
        )
        view = CredentialClientInstanceViewSet.as_view({'get': 'list'})
        for params in ({'credential': ''}, {'application': ''}):
            with self.subTest(params=params):
                request = self.request('get', '/api/v1/accounts/credential-client-instances/', params)
                response = view(request)
                self.assertEqual(response.status_code, 200)
                self.assertIn(str(instance.id), [row['id'] for row in response.data])

    def test_application_audit_and_client_enforce_rbac_before_invalid_param_validation(self) -> None:
        plain_user = User.objects.create(username=f'plain-audit-{uuid.uuid4().hex[:6]}')
        cases = (
            (ApplicationAuditViewSet, '/api/v1/accounts/application-audits/', {'application': 'not-a-uuid'}),
            (ApplicationEventLogViewSet, '/api/v1/accounts/application-event-logs/', {'application': 'not-a-uuid'}),
            (CredentialClientInstanceViewSet, '/api/v1/accounts/credential-client-instances/', {'credential': 'not-a-uuid'}),
        )
        for viewset_cls, path, params in cases:
            with self.subTest(viewset=viewset_cls.__name__):
                view = viewset_cls.as_view({'get': 'list'})
                request = self.request('get', path, params, user=plain_user)
                with transaction.atomic():
                    response = view(request)
                self.assertEqual(response.status_code, 403)

    def test_application_event_log_options_and_empty_application_do_not_raise_500(self) -> None:
        view = ApplicationEventLogViewSet.as_view({'get': 'list'})
        for query in ('?application=not-a-uuid', '?application='):
            with self.subTest(method='OPTIONS', query=query):
                request = self.request('options', f'/api/v1/accounts/application-event-logs/{query}')
                response = view(request)
                self.assertEqual(response.status_code, 200)

        get_empty = self.request('get', '/api/v1/accounts/application-event-logs/', {'application': ''})
        response = view(get_empty)
        self.assertEqual(response.status_code, 200)

        for bad_id in INVALID_UUIDS:
            with self.subTest(method='GET', application=bad_id):
                get_bad = self.request('get', '/api/v1/accounts/application-event-logs/', {'application': bad_id})
                with transaction.atomic():
                    bad_response = view(get_bad)
                self.assertEqual(bad_response.status_code, 400)
                self.assertIn('application', bad_response.data)

    def test_credential_client_instance_valid_credential_param_returns_matching_instances(self) -> None:
        instance = CredentialClientInstance.objects.create(
            application=self.application,
            instance_id=f'inst-{uuid.uuid4().hex[:8]}',
        )
        view = CredentialClientInstanceViewSet.as_view({'get': 'list'})
        request = self.request(
            'get',
            '/api/v1/accounts/credential-client-instances/',
            {'credential': str(self.credential.id)},
        )
        response = view(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row['id'] for row in response.data], [str(instance.id)])
