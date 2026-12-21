from datetime import datetime, timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from accounts.models import Account, GatheredAccount
from assets.models import Asset, Platform
from orgs.models import Organization
from orgs.utils import tmp_to_org


class GatheredAccountSyncTests(TestCase):
    def setUp(self) -> None:
        org = Organization.objects.create(name='Gather account sync test org')
        self.addCleanup(Organization.expire_orgs_mapping)
        self.enterContext(tmp_to_org(org))
        self.asset = Asset.objects.create(
            name='gather-sync-host',
            address='192.0.2.10',
            platform_id=Platform.default(),
        )
        self.base_time = timezone.now().replace(microsecond=0)

    def _create_account(
        self,
        username: str,
        date_last_login: datetime | None = None,
        login_by: str | None = None,
    ) -> Account:
        return Account.objects.create(
            asset=self.asset,
            username=username,
            name=username,
            date_last_login=date_last_login,
            login_by=login_by,
        )

    def _create_gathered(
        self,
        username: str,
        date_last_login: datetime | None = None,
        address_last_login: str = '',
    ) -> GatheredAccount:
        return GatheredAccount.objects.create(
            asset=self.asset,
            username=username,
            date_last_login=date_last_login,
            address_last_login=address_last_login,
        )

    def test_sync_accounts_updates_later_account_when_first_has_no_last_login(self) -> None:
        old_time = self.base_time - timedelta(hours=1)
        new_time = self.base_time

        acc_no_login = self._create_account('alice', date_last_login=old_time, login_by='jms')
        acc_newer = self._create_account('bob', date_last_login=old_time, login_by='jms')

        ga_no_login = self._create_gathered('alice', date_last_login=None, address_last_login='')
        ga_newer = self._create_gathered('bob', date_last_login=new_time, address_last_login='10.0.0.2')

        GatheredAccount.sync_accounts([ga_no_login, ga_newer])

        acc_no_login.refresh_from_db()
        acc_newer.refresh_from_db()

        self.assertEqual(acc_no_login.date_last_login, old_time)
        self.assertEqual(acc_no_login.login_by, 'jms')
        self.assertEqual(acc_newer.date_last_login, new_time)
        self.assertEqual(acc_newer.login_by, 'unknown(10.0.0.2)')

    def test_sync_accounts_persists_earlier_update_when_later_has_no_last_login(self) -> None:
        old_time = self.base_time - timedelta(hours=1)
        new_time = self.base_time

        acc_newer = self._create_account('alice', date_last_login=old_time, login_by='jms')
        acc_no_login = self._create_account('bob', date_last_login=old_time, login_by='jms')

        ga_newer = self._create_gathered('alice', date_last_login=new_time, address_last_login='10.0.0.1')
        ga_no_login = self._create_gathered('bob', date_last_login=None, address_last_login='')

        GatheredAccount.sync_accounts([ga_newer, ga_no_login])

        acc_newer.refresh_from_db()
        acc_no_login.refresh_from_db()

        self.assertEqual(acc_newer.date_last_login, new_time)
        self.assertEqual(acc_newer.login_by, 'unknown(10.0.0.1)')
        self.assertEqual(acc_no_login.date_last_login, old_time)
        self.assertEqual(acc_no_login.login_by, 'jms')

    def test_update_exists_accounts_handles_mixed_batch_threshold_and_nulls(self) -> None:
        old_time = self.base_time - timedelta(hours=1)
        within_threshold = old_time + timedelta(minutes=3)
        newer_time = self.base_time

        acc_none_ga = self._create_account('user-none-ga', date_last_login=old_time, login_by='jms')
        acc_within = self._create_account('user-within', date_last_login=old_time, login_by='jms')
        acc_null_existing = self._create_account('user-null-existing', date_last_login=None, login_by=None)
        acc_stale_existing = self._create_account('user-stale-existing', date_last_login=old_time, login_by='jms')

        ga_none = self._create_gathered('user-none-ga', date_last_login=None, address_last_login='')
        ga_within = self._create_gathered('user-within', date_last_login=within_threshold, address_last_login='10.0.0.3')
        ga_null_existing = self._create_gathered(
            'user-null-existing', date_last_login=newer_time, address_last_login='10.0.0.4'
        )
        ga_stale_existing = self._create_gathered(
            'user-stale-existing', date_last_login=newer_time, address_last_login='10.0.0.5'
        )

        GatheredAccount.update_exists_accounts([
            (ga_none, [acc_none_ga]),
            (ga_within, [acc_within]),
            (ga_null_existing, [acc_null_existing]),
            (ga_stale_existing, [acc_stale_existing]),
        ])

        acc_none_ga.refresh_from_db()
        acc_within.refresh_from_db()
        acc_null_existing.refresh_from_db()
        acc_stale_existing.refresh_from_db()

        self.assertEqual(acc_none_ga.date_last_login, old_time)
        self.assertEqual(acc_none_ga.login_by, 'jms')
        self.assertEqual(acc_within.date_last_login, old_time)
        self.assertEqual(acc_within.login_by, 'jms')
        self.assertEqual(acc_null_existing.date_last_login, newer_time)
        self.assertEqual(acc_null_existing.login_by, 'unknown(10.0.0.4)')
        self.assertEqual(acc_stale_existing.date_last_login, newer_time)
        self.assertEqual(acc_stale_existing.login_by, 'unknown(10.0.0.5)')

    def test_update_exists_accounts_skips_bulk_update_when_no_updates_queued(self) -> None:
        old_time = self.base_time - timedelta(hours=1)
        acc = self._create_account('alice', date_last_login=old_time, login_by='jms')
        ga = self._create_gathered('alice', date_last_login=None, address_last_login='')

        with patch.object(Account.objects, 'bulk_update') as mock_bulk_update:
            GatheredAccount.update_exists_accounts([(ga, [acc])])

        mock_bulk_update.assert_not_called()
