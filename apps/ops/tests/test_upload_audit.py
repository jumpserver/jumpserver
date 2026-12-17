import tempfile
import uuid
from pathlib import Path
from unittest.mock import DEFAULT, Mock, call, patch

from django.db import IntegrityError
from django.test import TestCase, override_settings

from audits.models import FTPLog
from ops.models import JobExecution
from ops.upload_audit import record_upload_results
from orgs.models import Organization
from orgs.utils import tmp_to_org


class UploadAuditTests(TestCase):
    def setUp(self) -> None:
        self.enterContext(tmp_to_org(Organization.DEFAULT_ID))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.media = self.root / 'media'
        self.enterContext(override_settings(MEDIA_ROOT=self.media, FTP_FILE_MAX_STORE=1, SERVER_REPLAY_STORAGE={}))
        self.execution = Mock(spec=JobExecution, id=uuid.uuid4(), org_id=Organization.DEFAULT_ID,
                              creator='Uploader', parameters={'upload_remote_addr': '192.0.2.1'})
        self.targets = {'first': ('Asset A', 'a.test', 'alice'), 'second': ('Asset B', 'b.test', 'bob')}

    def record(self, filename):
        record_upload_results(self.execution, self.targets, self.root, [filename], '/tmp/out', {('first', filename)})
        return list(FTPLog.objects.filter(session=self.execution.id).order_by('asset'))

    def test_each_target_archives_the_exact_source_under_its_log_id(self):
        filename = '原件.bin'
        data = bytes(range(256))
        (self.root / filename).write_bytes(data)
        success, failure = self.record(filename)
        self.assertEqual((success.is_success, failure.is_success), (True, False))
        self.assertEqual((success.account, failure.account), ('alice', 'bob'))
        self.assertEqual(success.filename, '/tmp/out/' + filename)
        self.assertTrue(success.has_file and failure.has_file)
        for log in (success, failure):
            path = self.media / 'FTP_FILES' / log.date_start.strftime('%Y-%m-%d') / str(log.pk)
            self.assertEqual(path.read_bytes(), data)

    def test_disabled_and_at_limit_keep_records_only(self):
        for size, limit in [(0, 0), (1024 * 1024, 1)]:
            with self.subTest(size=size), override_settings(FTP_FILE_MAX_STORE=limit):
                self.execution.id = uuid.uuid4()
                (self.root / 'file').write_bytes(bytes(size))
                logs = self.record('file')
                self.assertEqual(len(logs), 2)
                self.assertFalse(any(log.has_file for log in logs))
                self.assertFalse(self.media.exists())

    def test_one_archive_failure_preserves_both_transfer_outcomes(self):
        (self.root / 'file').write_bytes(b'content')
        save_file = FTPLog.save_file_to_storage

        def fail_first(log, file):
            if log.account == 'alice':
                return None, OSError('storage full')
            return save_file(log, file)

        with patch.object(FTPLog, 'save_file_to_storage', fail_first), \
                self.assertLogs('ops.upload_audit', level='ERROR'):
            success, failure = self.record('file')
        self.assertTrue(success.is_success)
        self.assertFalse(failure.is_success)
        self.assertFalse(success.has_file)
        self.assertTrue(failure.has_file)
        self.assertEqual((self.media / failure.filepath).read_bytes(), b'content')

    @override_settings(FTP_FILE_MAX_STORE=0)
    def test_database_error_is_reported_after_other_uploads_are_recorded(self) -> None:
        writes = [IntegrityError('audit write failed'), DEFAULT, DEFAULT, DEFAULT]
        with patch.object(FTPLog.objects, 'create', wraps=FTPLog.objects.create, side_effect=writes), \
                self.assertLogs('ops.upload_audit', level='ERROR') as logs, \
                self.assertRaisesRegex(RuntimeError, 'Failed upload audit records: 1'):
            record_upload_results(self.execution, self.targets, self.root, ['one', 'two'], '/tmp', {('first', 'two')})
        records = FTPLog.objects.filter(session=self.execution.id).values_list('filename', 'account', 'is_success')
        self.assertCountEqual(records, [
            ('/tmp/one', 'bob', False), ('/tmp/two', 'alice', True), ('/tmp/two', 'bob', False),
        ])
        self.assertIn(str(self.execution.id), logs.output[0])
        self.assertIn('first', logs.output[0])
        self.assertIn('one', logs.output[0])

    @override_settings(SERVER_REPLAY_STORAGE={'TYPE': 's3'})
    def test_external_upload_is_scheduled_after_commit_for_each_log(self):
        (self.root / 'file').write_bytes(b'content')
        with patch('audits.tasks.upload_ftp_file_to_external_storage.delay') as send:
            with self.captureOnCommitCallbacks(execute=True):
                success, failure = self.record('file')
                send.assert_not_called()
            self.assertEqual(send.call_args_list, [call(str(success.pk), 'file'), call(str(failure.pk), 'file')])
