from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from rest_framework.test import APITestCase

from accounts.models import Account
from accounts.utils import AccountSecretTaskStatus, account_secret_task_status
from assets.models import Asset, Platform
from orgs.models import Organization
from orgs.utils import tmp_to_org
from rbac.builtin import BuiltinRole
from users.models import User


@override_settings(
    CHANGE_SECRET_AFTER_SESSION_END=False,
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
)
class AccountSecretTaskStatusSettingsTests(SimpleTestCase):
    def setUp(self):
        self.manager = AccountSecretTaskStatus(prefix='test:session-secret:')
        self.addCleanup(cache.clear)

    def test_enable_after_manager_was_created(self):
        with override_settings(CHANGE_SECRET_AFTER_SESSION_END=True):
            self.manager.set_status('account', 'queued')
            self.assertEqual(self.manager.get_status('account'), 'queued')

    def test_disable_stops_an_existing_manager_from_enqueuing(self):
        with override_settings(CHANGE_SECRET_AFTER_SESSION_END=True):
            manager = AccountSecretTaskStatus(prefix='test:session-secret:disable:')
        manager.set_status('account', 'queued')
        self.assertEqual(manager.get('account'), {})


@override_settings(XPACK_LICENSE_IS_VALID=True, CHANGE_SECRET_AFTER_SESSION_END=True)
class ChangeSecretStatusAPITests(APITestCase):
    def test_delete_only_clears_the_selected_account_status(self) -> None:
        org = Organization.default()
        self.enterContext(tmp_to_org(org))
        user = User.objects.create(username='status-admin')
        org.add_member(user, role=BuiltinRole.org_admin)
        self.client.force_authenticate(user)
        platform = Platform.objects.create(name='Status Linux', category='host', type='linux')
        asset = Asset.objects.create(name='status-host', address='192.0.2.1', platform=platform, is_active=False)
        target, other = [
            Account.objects.create(name=name, username=name, asset=asset, is_active=False, secret_reset=False)
            for name in ('target', 'other')
        ]
        manager = account_secret_task_status
        self.enterContext(patch.object(manager, 'prefix', f'test:change-secret:{asset.pk}:'))
        for account in (target, other):
            manager.set_status(str(account.pk), 'processing', timeout=120)
            self.addCleanup(manager.clear, str(account.pk))

        url = f'/api/v1/accounts/change-secret-status/{target.pk}/'
        self.assertEqual(self.client.delete(url).status_code, 204)
        self.assertTrue(Asset.objects.filter(pk=asset.pk).exists())
        self.assertTrue(Account.objects.filter(pk=target.pk, asset=asset).exists())
        self.assertTrue(Account.objects.filter(pk=other.pk, asset=asset).exists())
        self.assertIsNone(manager.get_status(str(target.pk)))
        self.assertEqual(manager.get_status(str(other.pk)), 'processing')
        self.assertEqual(self.client.get(url).status_code, 404)
