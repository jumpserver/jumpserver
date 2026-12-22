from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from accounts.tasks.automation import execute_automation_record_task


class ChangeSecretRetryTests(SimpleTestCase):
    def retry(self, *snapshots: dict) -> list[dict]:
        records = [
            SimpleNamespace(
                id=f'record-{i}', account_id=f'account-{i}', asset_id=f'asset-{i}', execution_id=i,
                execution=SimpleNamespace(org_id='org', snapshot=snapshot), new_secret=f'candidate-{i}',
            )
            for i, snapshot in enumerate(snapshots)
        ]
        with (
            patch('accounts.models.ChangeSecretRecord.objects.filter') as query,
            patch('accounts.tasks.automation.tmp_to_root_org'),
            patch('accounts.tasks.automation.tmp_to_org'),
            patch('accounts.tasks.automation.quickstart_automation_by_snapshot') as start,
        ):
            query.return_value.order_by.return_value = records
            execute_automation_record_task.run([record.id for record in records], 'change_secret')
        return [call.args[2] for call in start.call_args_list]

    def test_retry_keeps_method_params_separate_for_each_execution(self) -> None:
        first = {
            'change_secret_local_windows': {'password_expiration': 'keep'},
            'change_secret_ad_windows': {'password_expiration': 'policy', 'groups': 'Ops'},
            'change_secret_mysql': {'account_host': 'localhost', 'all_hosts': False},
        }
        second = {
            'change_secret_mysql': {'all_hosts': True},
            'change_secret_by_ldap': {'use_current_password': True},
        }
        retries = self.retry({'params': first}, {'params': second})
        self.assertEqual([retry['params'] for retry in retries], [first, second])

    def test_missing_or_invalid_params_use_platform_defaults(self) -> None:
        retries = self.retry({}, {'params': None}, {'params': ['invalid']})
        self.assertEqual([retry['params'] for retry in retries], [{}, {}, {}])
