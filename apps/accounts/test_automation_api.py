from unittest.mock import patch

from django.test import override_settings
from rest_framework.test import APITestCase

from accounts.models import Account, AccountRisk, RiskChoice
from accounts.utils import account_secret_task_status
from assets.models import Asset, Platform
from orgs.models import Organization
from orgs.utils import tmp_to_org
from rbac.builtin import BuiltinRole
from users.models import User


@override_settings(XPACK_LICENSE_IS_VALID=True)
class AccountAutomationAPITests(APITestCase):
    def setUp(self):
        Organization.expire_orgs_mapping()
        self.addCleanup(Organization.expire_orgs_mapping)
        org = Organization.default()
        self.enterContext(tmp_to_org(org))
        user = User.objects.create(username='automation-admin')
        org.add_member(user, role=BuiltinRole.org_admin)
        self.client.force_authenticate(user)
        self.client.credentials(HTTP_X_JMS_ORG=str(org.pk))
        platform = Platform.objects.create(name='Test Linux', category='host', type='linux')
        self.asset = Asset.objects.create(name='host', address='192.0.2.1', platform=platform, is_active=False)

    def test_delete_only_clears_the_selected_account_status(self):
        manager = account_secret_task_status
        self.enterContext(patch.object(manager, 'enabled', True))
        self.enterContext(patch.object(manager, 'prefix', f'test:change-secret:{self.asset.pk}:'))
        target, other = [
            Account.objects.create(name=name, username=name, asset=self.asset, is_active=False, secret_reset=False)
            for name in ('target', 'other')
        ]
        for account in (target, other):
            manager.set_status(str(account.pk), 'processing', timeout=120)
            self.addCleanup(manager.clear, str(account.pk))

        url = '/api/v1/accounts/change-secret-status/'
        detail_url = f'{url}{target.pk}/'
        self.assertEqual(self.client.delete(detail_url).status_code, 204)
        self.assertTrue(Asset.objects.filter(pk=self.asset.pk).exists())
        self.assertTrue(Account.objects.filter(pk=target.pk, asset=self.asset).exists())
        self.assertTrue(Account.objects.filter(pk=other.pk, asset=self.asset).exists())
        self.assertIsNone(manager.get_status(str(target.pk)))
        self.assertEqual(manager.get_status(str(other.pk)), 'processing')
        self.assertEqual(self.client.get(detail_url).status_code, 404)

        response = self.client.delete(url, {'account_ids': [str(other.pk)]}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(manager.get_status(str(other.pk)))
        self.assertTrue(Account.objects.filter(pk=other.pk, asset=self.asset).exists())

    def test_risk_pagination_counts_assets_and_preserves_totals(self):
        url = '/api/v1/accounts/account-risks/assets/'
        other = Asset.objects.create(name='other', address='192.0.2.2', platform=self.asset.platform)
        for asset, username in [(self.asset, 'one'), (self.asset, 'two'), (other, 'three')]:
            AccountRisk.objects.create(asset=asset, username=username, risk=RiskChoice.long_time_no_login)

        totals = {}
        for offset in (0, 1, 2):
            response = self.client.get(url, {'limit': 1, 'offset': offset})
            self.assertEqual(response.status_code, 200)
            page = response.json()
            self.assertEqual(page['count'], 2)
            self.assertEqual(len(page['results']), 1 if offset < 2 else 0)
            for row in page['results']:
                totals[row['id']] = row['risk_total']
                self.assertEqual(row['risk_summary']['long_time_no_login_count'], row['risk_total'])
        self.assertEqual(totals, {str(self.asset.pk): 2, str(other.pk): 1})
