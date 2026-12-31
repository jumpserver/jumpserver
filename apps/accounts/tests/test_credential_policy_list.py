from typing import Any

from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.views import APIView

from accounts.models import (
    Account, ApplicationCredential, CredentialApplicationBinding, IntegrationApplication,
)
from accounts.serializers.account.credential import (
    ApplicationCredentialListSerializer, ApplicationCredentialSerializer,
)
from accounts.tests.base import CredentialTestCase
from assets.models import Asset


class CredentialPolicyListTests(CredentialTestCase):
    """Exercise legacy subscription data without exposing it through the rotation API."""

    def setUp(self):
        super().setUp()
        self.credential.mode = ApplicationCredential.Mode.subscription
        self.credential.account = None
        self.credential.alternate_account = None
        self.credential.active_account = None
        self.credential.save()
        self.credential.subscription_accounts.set([self.primary, self.backup])

    def list_policies(self, **params: str) -> dict[str, dict[str, Any]]:
        queryset = ApplicationCredential.objects.filter(mode=ApplicationCredential.Mode.subscription)
        queryset = ApplicationCredentialListSerializer.setup_eager_loading(queryset)
        policies = ApplicationCredentialListSerializer.attach_relation_counts(queryset)
        request = APIView().initialize_request(self.request('get', '/', data=params))
        serializer = ApplicationCredentialListSerializer(policies, many=True, context={'request': request})
        return {str(row['id']): row for row in serializer.data}

    def test_list_counts_accounts_and_distinct_assets_without_client_activity(self) -> None:
        asset = Asset.objects.create(
            name='second-database', address='127.0.0.2', platform=self.platform,
        )
        account = Account.objects.create(name='third-account', username='third-account', asset=asset)
        self.credential.subscription_accounts.add(account)
        application = IntegrationApplication.objects.create(name='second-application')
        CredentialApplicationBinding.objects.create(
            credential=self.credential, application=application,
        )

        with CaptureQueriesContext(connection) as queries:
            row = self.list_policies()[str(self.credential.id)]

        self.assertEqual(row['subscription_accounts_amount'], 3)
        self.assertEqual(row['subscription_assets_amount'], 2)
        self.assertEqual(row['applications_amount'], 2)
        self.assertNotIn('subscription_accounts', row)
        self.assertEqual(len(row['subscription_accounts_preview']), 3)
        self.assertEqual(
            {str(account['id']) for account in row['subscription_accounts_preview']},
            {str(self.primary.id), str(self.backup.id), str(account.id)},
        )
        self.assertNotIn('applications', row)
        self.assertNotIn('last_fetched', row)
        self.assertFalse(any('accounts_credentialclientstatus' in query['sql'] for query in queries))

    def test_large_subscription_has_a_bounded_list_payload(self) -> None:
        accounts = Account.objects.bulk_create([
            Account(name=f'large-account-{index}', username=f'large-account-{index}', asset=self.asset)
            for index in range(120)
        ])
        self.credential.subscription_accounts.add(*accounts)

        row = self.list_policies(fields_size='small')[str(self.credential.id)]

        self.assertEqual(row['subscription_accounts_amount'], 122)
        self.assertEqual(row['subscription_assets_amount'], 1)
        self.assertNotIn('subscription_accounts', row)
        self.assertEqual(len(row['subscription_accounts_preview']), 3)
        self.assertTrue(all('secret' not in account for account in row['subscription_accounts_preview']))
        self.assertNotIn('last_fetched', row)

    def test_detail_keeps_the_account_asset_mapping_without_last_fetched(self) -> None:
        queryset = ApplicationCredentialSerializer.setup_eager_loading(ApplicationCredential.objects.all())
        data = ApplicationCredentialSerializer(queryset.get(pk=self.credential.id)).data

        self.assertNotIn('last_fetched', data)
        self.assertEqual(
            {str(account['id']) for account in data['subscription_accounts']},
            {str(self.primary.id), str(self.backup.id)},
        )
        self.assertTrue(all(
            str(account['asset']['id']) == str(self.asset.id)
            for account in data['subscription_accounts']
        ))

    def test_preview_limit_is_per_policy(self) -> None:
        accounts = Account.objects.bulk_create([
            Account(name=f'preview-{index}', username=f'preview-{index}', asset=self.asset)
            for index in range(6)
        ])
        self.credential.subscription_accounts.add(*accounts[:2])
        policy = ApplicationCredential.objects.create(name='Second subscription', mode='subscription')
        policy.subscription_accounts.set(accounts[2:])
        rows = self.list_policies()
        for item in [self.credential, policy]:
            preview = rows[str(item.id)]['subscription_accounts_preview']
            self.assertEqual(len(preview), 3)
            self.assertTrue(
                {str(account['id']) for account in preview}.issubset(
                    {str(account.id) for account in item.subscription_accounts.all()},
                ),
            )
