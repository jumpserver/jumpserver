import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase, override_settings

from audits.models import FTPLog
from ops.upload_audit import record_upload_results
from orgs.models import Organization
from orgs.utils import tmp_to_org


class UploadAuditTests(TestCase):
    def setUp(self):
        self.enterContext(tmp_to_org(Organization.DEFAULT_ID))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.media = self.root / 'media'
        self.enterContext(override_settings(MEDIA_ROOT=self.media, FTP_FILE_MAX_STORE=1, SERVER_REPLAY_STORAGE={}))
        self.execution = SimpleNamespace(id=uuid.uuid4(), org_id=Organization.DEFAULT_ID,
                                         creator='Uploader', parameters={'upload_remote_addr': '192.0.2.1'})
        self.targets = {'first': ('Asset A', 'a.test', 'alice'), 'second': ('Asset B', 'b.test', 'bob')}

    def record(self, filename):
        record_upload_results(self.execution, self.targets, self.root, [filename], '/tmp/out', {('first', filename)})
        return list(FTPLog.objects.filter(session=self.execution.id).order_by('asset'))

    def test_partial_failure_shares_the_exact_source(self):
        filename = '原件.bin'
        data = bytes(range(256))
        (self.root / filename).write_bytes(data)
        success, failure = self.record(filename)
        self.assertEqual((success.is_success, failure.is_success), (True, False))
        self.assertEqual((success.account, failure.account), ('alice', 'bob'))
        self.assertEqual(success.filename, '/tmp/out/' + filename)
        self.assertTrue(success.has_file and failure.has_file)
        self.assertEqual(success.filepath, failure.filepath)
        self.assertEqual([p for p in self.media.rglob('*') if p.is_file()], [self.media / success.filepath])
        self.assertEqual((self.media / failure.filepath).read_bytes(), data)

    def test_disabled_and_at_limit_keep_records_only(self):
        for size, limit in [(0, 0), (1024 * 1024, 1)]:
            with self.subTest(size=size), override_settings(FTP_FILE_MAX_STORE=limit):
                self.execution.id = uuid.uuid4()
                (self.root / 'file').write_bytes(bytes(size))
                logs = self.record('file')
                self.assertEqual(len(logs), 2)
                self.assertFalse(any(log.has_file or log.archive_id for log in logs))
                self.assertFalse(self.media.exists())

    def test_storage_failure_keeps_the_transfer_outcome(self):
        (self.root / 'file').write_bytes(b'content')
        with patch.object(FTPLog, 'save_file_to_storage', return_value=(None, OSError('storage full'))), \
                self.assertLogs('ops.upload_audit', level='ERROR'):
            success, failure = self.record('file')
        self.assertTrue(success.is_success)
        self.assertFalse(failure.is_success)
        self.assertFalse(any(row.archive_id or row.has_file for row in (success, failure)))

    @override_settings(SERVER_REPLAY_STORAGE={'TYPE': 's3'})
    def test_external_upload_is_scheduled_once_after_logs_are_saved(self):
        (self.root / 'file').write_bytes(b'content')
        with patch('audits.tasks.upload_ftp_file_to_external_storage.delay') as send:
            with self.captureOnCommitCallbacks(execute=True):
                success, failure = self.record('file')
                send.assert_not_called()
            send.assert_called_once_with(str(success.pk), 'file')
        self.assertEqual(success.filepath, failure.filepath)
