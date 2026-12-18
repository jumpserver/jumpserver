from types import SimpleNamespace
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

import openpyxl
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from accounts.automations.backup_account.handlers import (
    AccountBackupHandler,
    AssetAccountHandler,
)
from accounts.models import Account
from accounts.serializers import AccountSecretSerializer
from assets.const import Category
from assets.models import Asset, DirectoryService, Platform
from orgs.models import Organization
from orgs.utils import set_current_org, set_to_root_org


class AccountBackupQueryTests(TestCase):
    def setUp(self) -> None:
        Organization.expire_orgs_mapping()
        self.org = Organization.default()
        set_current_org(self.org)
        self.host_platform = Platform.objects.create(
            name='BackupQueryLinux',
            category=Category.HOST,
            type='linux',
        )
        self.ds_platform = Platform.objects.create(
            name='BackupQueryLDAP',
            category=Category.DS,
            type='ldap',
            ds_enabled=True,
        )

    def tearDown(self) -> None:
        Organization.expire_orgs_mapping()
        set_to_root_org()

    def _handler(self) -> AccountBackupHandler:
        execution = SimpleNamespace(snapshot={'types': ['linux', 'ldap']})
        manager = SimpleNamespace(summary={})
        return AccountBackupHandler(manager, execution)

    def _export_query_count(self) -> int:
        accounts = self._handler().get_accounts()
        with CaptureQueriesContext(connection) as queries:
            list(AssetAccountHandler.iter_sheet_rows(accounts, 'complete'))
        return len(queries)

    def _create_host_accounts(self, asset_start: int, asset_count: int) -> None:
        for asset_index in range(asset_start, asset_start + asset_count):
            asset = Asset.objects.create(
                name=f'backup-query-host-{asset_index}',
                address=f'192.0.2.{asset_index + 10}',
                platform=self.host_platform,
            )
            for account_index in range(2):
                Account.objects.create(
                    asset=asset,
                    name=f'backup-query-account-{asset_index}-{account_index}',
                    username=f'user-{asset_index}-{account_index}',
                    secret='host-secret',
                )

    def test_export_query_count_does_not_grow_with_account_count(self) -> None:
        self._create_host_accounts(0, 1)
        small_count = self._export_query_count()

        self._create_host_accounts(1, 7)
        large_count = self._export_query_count()

        self.assertGreaterEqual(small_count, 1)
        self.assertLessEqual(large_count, small_count + 1)

    def test_export_creates_workbook_with_expected_account_rows(self) -> None:
        directory_account = Account.objects.create(
            asset=DirectoryService.objects.create(
                name='backup-export-ds',
                address='192.0.2.200',
                platform=self.ds_platform,
                domain_name='example.test',
            ),
            name='backup-export-ds-account',
            username='backup-export-ds-user',
            secret='ds-secret',
        )
        host_account = Account.objects.create(
            asset=Asset.objects.create(
                name='backup-export-host',
                address='192.0.2.201',
                platform=self.host_platform,
            ),
            name='backup-export-host-account',
            username='backup-export-host-user',
            secret='host-secret',
            su_from=directory_account,
        )
        handler = self._handler()

        with TemporaryDirectory() as export_dir, patch(
            'accounts.automations.backup_account.handlers.PATH',
            export_dir,
        ):
            files = handler.create_excel()
            self.assertEqual(len(files), 1)
            self.assertEqual(handler.manager.summary['total_accounts'], 2)
            workbook = openpyxl.load_workbook(files[0], read_only=True, data_only=True)
            values = []
            data_rows = 0
            for worksheet in workbook.worksheets:
                rows = list(worksheet.iter_rows(values_only=True))
                values.extend(str(value) for row in rows for value in row if value is not None)
                data_rows += sum(1 for row in rows[1:] if any(value is not None for value in row))
            workbook.close()

        self.assertEqual(data_rows, 2)
        for expected in (
            directory_account.username,
            host_account.username,
            'backup-export-ds',
            'backup-export-host',
        ):
            self.assertIn(expected, values)

    def test_serializer_eager_loading_covers_directory_service_and_su_from_accounts(self) -> None:
        def create_directory_account(index: int) -> Account:
            return Account.objects.create(
                asset=DirectoryService.objects.create(
                    name=f'backup-query-ds-{index}',
                    address=f'192.0.2.{index + 100}',
                    platform=self.ds_platform,
                    domain_name=f'example{index}.test',
                ),
                name=f'backup-query-ds-account-{index}',
                username=f'ds-user-{index}',
                secret='ds-secret',
            )

        def create_su_from_account(
            index: int,
            su_from: Account,
        ) -> Account:
            asset = Asset.objects.create(
                name=f'backup-query-su-from-{index}',
                address=f'192.0.2.{index + 150}',
                platform=self.host_platform,
            )
            return Account.objects.create(
                asset=asset,
                name=f'backup-query-su-from-account-{index}',
                username=f'su-from-user-{index}',
                secret='host-secret',
                su_from=su_from,
            )

        def serialize(accounts: list[Account]) -> tuple[int, Any]:
            queryset = Account.objects.filter(id__in=[account.id for account in accounts])
            with CaptureQueriesContext(connection) as queries:
                queryset = AccountSecretSerializer.setup_eager_loading(queryset)
                queryset = AccountSecretSerializer.setup_eager_labels(queryset)
                data = AccountSecretSerializer(
                    queryset, many=True
                ).data
            return len(queries), data

        directory_account = create_directory_account(0)
        accounts = [directory_account, create_su_from_account(0, directory_account)]
        small_count, _ = serialize(accounts)
        for index in range(1, 5):
            directory_account = create_directory_account(index)
            accounts.extend([
                directory_account,
                create_su_from_account(index, directory_account),
            ])
        large_count, data = serialize(accounts)

        data_by_id = {str(item['id']): item for item in data}
        self.assertEqual(
            {
                data_by_id[str(account.id)]['ds']['id']
                for account in accounts
                if account.is_ds_account()
            },
            {account.asset.ds.id for account in accounts if account.is_ds_account()},
        )
        for account in accounts:
            if account.su_from is None:
                continue
            self.assertEqual(
                data_by_id[str(account.id)]['su_from']['username'],
                account.su_from.full_username,
            )
        self.assertLessEqual(large_count, small_count)
