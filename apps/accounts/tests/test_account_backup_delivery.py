from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from celery.exceptions import SoftTimeLimitExceeded
from django.test import TestCase

from accounts.automations.backup_account import handlers
from accounts.const import AccountBackupType
from accounts.models import Account, BackupAccountAutomation
from assets.const import Category
from assets.models import Asset, Platform
from common.const import Status
from orgs.models import Organization
from orgs.utils import set_current_org, set_to_root_org
from terminal.models import ReplayStorage


class AccountBackupDeliveryTests(TestCase):
    def setUp(self) -> None:
        set_current_org(Organization.default())
        self.addCleanup(set_to_root_org)
        platform = Platform.objects.create(name='BackupLinux', category=Category.HOST, type='linux')
        asset = Asset.objects.create(name='host', address='192.0.2.1', platform=platform)
        Account.objects.create(asset=asset, name='user', username='user', secret='test-secret')
        self.plan = BackupAccountAutomation.objects.create(
            name='backup', types=['linux'], backup_type=AccountBackupType.object_storage,
        )
        self.plan.obj_recipients_part_one.add(ReplayStorage.objects.create(name='first', type='sftp', meta={}))
        self.second = ReplayStorage.objects.create(name='second', type='sftp', meta={})
        self.directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(handlers, 'PATH', self.directory))
        self.storage = self.enterContext(patch('common.tasks.jms_storage.get_object_storage')).return_value

    def tearDown(self) -> None:
        self.assertEqual(list(Path(self.directory).iterdir()), [])

    def test_rejected_upload_fails_execution_and_cleans_files(self) -> None:
        self.storage.upload.return_value = False, PermissionError('Permission denied')
        self.plan.execute()
        execution = self.plan.latest_execution
        self.assertEqual(execution.status, Status.failed)
        self.assertIn('first', execution.summary['error'])
        self.assertIn('Permission denied', execution.summary['error'])
        self.storage.close.assert_called_once()

    def test_continues_after_exception_and_collects_failures_from_both_parts(self) -> None:
        self.plan.obj_recipients_part_one.add(self.second)
        self.plan.obj_recipients_part_two.add(ReplayStorage.objects.create(name='third', type='sftp', meta={}))
        self.plan.zip_encrypt_password = 'test-password'
        self.plan.save()
        self.storage.upload.side_effect = [TimeoutError('timeout'), (True, None), (False, 'read only')]
        self.plan.execute()
        execution = self.plan.latest_execution
        self.assertEqual(self.storage.upload.call_count, 3)
        self.assertEqual(execution.status, Status.failed)
        self.assertIn('timeout', execution.summary['error'])
        self.assertIn('third', execution.summary['error'])
        self.assertIn('read only', execution.summary['error'])

    def test_all_targets_succeed(self) -> None:
        self.plan.obj_recipients_part_one.add(self.second)
        self.storage.upload.return_value = True, None
        self.plan.execute()
        self.assertEqual(self.storage.upload.call_count, 2)
        self.assertEqual(self.plan.latest_execution.status, Status.success)

    def test_task_timeout_stops_remaining_uploads_and_cleans_files(self) -> None:
        self.plan.obj_recipients_part_two.add(self.second)
        self.storage.upload.return_value = False, SoftTimeLimitExceeded()
        self.plan.execute()
        self.storage.upload.assert_called_once()
        self.assertEqual(self.plan.latest_execution.status, Status.error)

    def test_second_part_compression_failure_preserves_first_error_and_cleans_files(self) -> None:
        self.plan.obj_recipients_part_two.add(self.second)
        self.storage.upload.return_value = False, 'read only'
        zip_files = handlers.zip_files

        def compress(path: str, files: list[str]) -> None:
            if not self.storage.upload.called:
                zip_files(path, files)
                return
            Path(path).touch()
            raise OSError('disk full')

        with patch.object(handlers, 'zip_files', compress):
            self.plan.execute()
        self.storage.upload.assert_called_once()
        execution = self.plan.latest_execution
        self.assertEqual(execution.status, Status.error)
        self.assertIn('read only', execution.summary['error'])
        self.assertIn('disk full', execution.summary['error'])
