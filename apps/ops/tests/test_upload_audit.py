import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from django.test import TestCase, override_settings

from audits.models import FTPLog
from ops.const import Types
from ops.models import JobExecution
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

    def test_upload_runner_enables_auditing_only_when_configured(self):
        inventory_path = self.root / 'inventory.json'
        inventory_path.write_text('{"all": {"hosts": {}}}')
        self.execution.inventory = Mock(exclude_hosts=[])
        self.execution.inventory_path = str(inventory_path)
        self.execution.private_dir = str(self.root)
        self.execution.extra_vars = {}
        self.execution.current_job = SimpleNamespace(id=uuid.uuid4(), type=Types.upload_file, args='{"dst_path":"qa"}')

        for enabled in (False, True):
            with self.subTest(enabled=enabled), override_settings(BATCH_UPLOAD_AUDIT_ENABLED=enabled):
                runner = JobExecution.get_runner(self.execution)
                self.assertEqual(runner.record_results is not None, enabled)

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

    @override_settings(SERVER_REPLAY_STORAGE={'TYPE': 's3'})
    def test_external_upload_is_scheduled_after_commit_for_each_log(self):
        (self.root / 'file').write_bytes(b'content')
        with patch('audits.tasks.upload_ftp_file_to_external_storage.delay') as send:
            with self.captureOnCommitCallbacks(execute=True):
                success, failure = self.record('file')
                send.assert_not_called()
            self.assertEqual(send.call_args_list, [call(str(success.pk), 'file'), call(str(failure.pk), 'file')])
