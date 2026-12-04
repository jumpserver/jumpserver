import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from django.db import IntegrityError
from django.test import TestCase, override_settings

from audits.models import FTPLog
from ops.ansible.runner import UploadFileRunner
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
        outcomes = {('first', filename): True, ('second', filename): False}
        self.issues = record_upload_results(self.execution, self.targets, self.root, [filename], '/tmp/out', outcomes)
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
                path = self.media / log.filepath
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b'partial')
                raise RuntimeError('storage full')
            return save_file(log, file)

        with patch.object(FTPLog, 'save_file_to_storage', fail_first), \
                self.assertLogs('ops.upload_audit', level='ERROR'):
            success, failure = self.record('file')
        self.assertTrue(success.is_success)
        self.assertFalse(failure.is_success)
        self.assertFalse(success.has_file)
        self.assertFalse((self.media / success.filepath).exists())
        self.assertEqual(self.issues, {'errors': 1})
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

    @override_settings(FTP_FILE_MAX_STORE=0)
    def test_database_error_and_invalid_ip_do_not_stop_other_rows(self):
        create = FTPLog.objects.create

        def fail_first(**kwargs):
            if kwargs['account'] == 'alice':
                raise IntegrityError('audit insert failed')
            return create(**kwargs)

        self.execution.parameters = {'upload_remote_addr': 'x' * 200}
        with patch.object(FTPLog.objects, 'create', side_effect=fail_first), self.assertLogs('ops.upload_audit'):
            log, = self.record('file')
        self.assertIsNone(log.remote_addr)
        self.assertFalse(log.is_success)
        self.assertEqual(self.issues, {'errors': 1})

    def test_missing_item_is_unconfirmed_and_aggregate_recovers_named_results(self):
        with override_settings(SHARE_DIR=str(self.root)):
            runner = UploadFileRunner('', str(self.root), self.execution.id, 'out', callback=Mock())
        runner.event_handler({'event': 'runner_item_on_ok', 'event_data': {'host': 'first', 'res': {}}})
        runner.event_handler({'event': 'runner_on_failed', 'event_data': {'host': 'second', 'res': {
            'results': [{'item': 'a'}, {'item': 'b', 'failed': True}],
        }}})
        with self.assertLogs('ops.upload_audit'), override_settings(FTP_FILE_MAX_STORE=0):
            issues = record_upload_results(self.execution, self.targets, self.root, ['a', 'b'], '/tmp', runner.outcomes)
        self.assertEqual(issues, {'unconfirmed': 2})
        self.assertEqual(list(FTPLog.objects.filter(session=self.execution.id).order_by('filename')
                              .values_list('account', 'is_success')), [('bob', True), ('bob', False)])

    def test_audit_callback_failure_preserves_runner_status_and_exception(self):
        from ops.ansible.callback import DefaultCallback
        inventory = self.root / 'inventory.json'
        inventory.write_text('{"all":{"hosts":{}}}')
        for error in (None, ValueError('original transfer error')):
            key = str(uuid.uuid4())
            source = self.root / 'job_upload_file' / key
            source.mkdir(parents=True)
            cb = DefaultCallback()

            def transfer(**kwargs):
                if error:
                    raise error
                cb.status = 'successful'

            with override_settings(SHARE_DIR=str(self.root)), \
                    patch('ops.ansible.runner.interface.run', side_effect=transfer), \
                    patch('ops.ansible.runner.stage_inventory_for_docker'), \
                    patch('ops.ansible.runner.prepare_isolated_ansible_runtime', return_value={}), \
                    self.assertLogs(level='ERROR'):
                runner = UploadFileRunner(str(inventory), str(self.root / key), key, 'out', callback=cb,
                                          record_results=Mock(side_effect=RuntimeError('audit failed')))
                if error:
                    with self.assertRaisesRegex(ValueError, 'original transfer error'):
                        runner.run()
                else:
                    self.assertEqual(runner.run().status, 'successful')
                self.assertEqual(cb.summary['upload_audit'], {'errors': 1})
                self.assertFalse(source.exists())

    @override_settings(SERVER_REPLAY_STORAGE={'TYPE': 's3'})
    def test_cannot_publish_or_download_archive_if_database_flag_update_fails(self):
        from audits.api import FTPLogViewSet

        (self.root / 'file').write_bytes(b'payload')
        save = FTPLog.save

        def fail_flag_update(log, *args, **kwargs):
            if log.account == 'alice' and log.has_file:
                raise IntegrityError('audit update failed')
            return save(log, *args, **kwargs)

        with patch.object(FTPLog, 'save', fail_flag_update), self.assertLogs('ops.upload_audit'), \
                patch('audits.tasks.upload_ftp_file_to_external_storage.delay') as publish, \
                self.captureOnCommitCallbacks(execute=True):
            success, failure = self.record('file')
        publish.assert_called_once_with(str(failure.pk), 'file')
        self.assertTrue(success.is_success)
        self.assertFalse(success.has_file)
        self.assertFalse((self.media / success.filepath).exists())
        view = FTPLogViewSet()
        with patch.object(view, 'get_object', return_value=success), patch('audits.api.FTPFileStorageHandler') as storage:
            self.assertEqual(view.download(None).status_code, 404)
            storage.assert_not_called()
