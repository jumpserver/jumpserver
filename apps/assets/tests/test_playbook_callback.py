from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

from django.test import SimpleTestCase, override_settings
from pexpect.exceptions import TIMEOUT

from assets.automations.base.manager import BasePlaybookManager, PlaybookCallback
from ops.ansible.callback import TaskLogCallback
from ops.ansible.utils import get_ansible_task_log_path


class PlaybookCallbackTestCase(SimpleTestCase):
    task_types = (
        'change_secret', 'push_account', 'verify_account', 'remove_account',
        'gather_accounts', 'ping', 'gather_facts', 'verify_gateway_account', 'ping_gateway',
    )

    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(ANSIBLE_LOG_DIR=str(self.root)))
        self.task_id = uuid4()
        self.log = Path(get_ansible_task_log_path(self.task_id))

    def test_batch_heading_needs_no_runner_cleanup(self) -> None:
        # Gateway preparation can stop the batch before runner.run() is called.
        cb = PlaybookCallback('change_secret', self.task_id)
        self.addCleanup(cb.close)
        cb.write_ansible_output('### Ansible 1/1\n')
        self.assertEqual(self.log.read_text(), '### Ansible 1/1\n')
        self.assertIsNone(cb._log_thread)

    def test_results_do_not_wait_for_log_io(self) -> None:
        for task_type in self.task_types:
            with self.subTest(task_type=task_type):
                self._check_async_results(task_type)

    def test_credential_probe_logs_only_formatted_diagnostics(self) -> None:
        event = {
            'event': 'runner_on_ok',
            'stdout': 'raw probe output',
            'event_data': {
                'host': 'a', 'task': 'Verify',
                'res': {
                    'auth_status': 'unknown', 'reason_code': 'SSH_TIMEOUT',
                    'invocation': {'module_args': {'password': 'private value'}},
                },
            },
        }
        for cb in (TaskLogCallback(uuid4()), PlaybookCallback('verify_account', uuid4())):
            with self.subTest(callback=type(cb).__name__):
                try:
                    cb.event_handler(event)
                finally:
                    cb.close()
                output = Path(get_ansible_task_log_path(cb.task_id)).read_text()
                self.assertIn('verification error: [a]', output)
                self.assertIn('SSH_TIMEOUT', output)
                self.assertNotIn('raw probe output', output)
                self.assertNotIn('private value', output)

    def _check_async_results(self, task_type: str) -> None:
        task_id = uuid4()
        log = Path(get_ansible_task_log_path(task_id))
        cb = PlaybookCallback(task_type, task_id)
        started, release = Event(), Event()

        def slow_log_path(task_id: str | UUID) -> str:
            started.set()
            release.wait(5)
            return get_ansible_task_log_path(task_id)

        cb.write_ansible_output('heading')
        with patch('ops.ansible.callback.get_ansible_task_log_path', side_effect=slow_log_path):
            try:
                cb.event_handler({
                    'event': 'runner_on_ok', 'stdout': 'ok\n',
                    'event_data': {'host': 'a', 'task': 'Verify', 'res': {'auth_status': 'accepted'}},
                })
                self.assertTrue(started.wait(2))
                cb.event_handler({
                    'event': 'runner_on_failed', 'stdout': 'failed',
                    'event_data': {'host': 'b', 'task': 'Verify', 'res': {'msg': 'rejected'}},
                })
                cb.event_handler({'event': 'playbook_on_stats', 'stdout': 'PLAY RECAP'})
                self.assertTrue(cb.finished)
                self.assertEqual(cb.summary['ok'], ['a'])
                self.assertIn('b', cb.summary['failures'])
                self.assertEqual(log.read_text(), 'heading\n')
            finally:
                release.set()
                cb.close()
        cb.close()
        self.assertEqual(log.read_text(), 'heading\nok\nfailed\nPLAY RECAP\n')
        writer = cb._log_thread
        assert writer is not None
        self.assertFalse(writer.is_alive())

    def test_change_secret_timeout_rebuilds_summary_after_log_close(self) -> None:
        cb = PlaybookCallback('change_secret', self.task_id)
        try:
            cb.event_handler({
                'event': 'runner_on_ok', 'stdout': 'verified',
                'event_data': {'host': 'a', 'task': 'Verify', 'res': {'auth_status': 'accepted'}},
            })
        finally:
            # PlaybookRunner closes the callback before the manager handles the timeout.
            cb.close()
        self.assertFalse(cb.finished)
        manager = object.__new__(BasePlaybookManager)
        runner = SimpleNamespace(cb=cb)
        error = TIMEOUT("after: <class 'pexpect.exceptions.TIMEOUT'>\nexitstatus: 0\nflag_eof: False")
        with (
            patch('assets.automations.base.manager.safe_atomic_db_connection'),
            patch.object(manager, 'on_runner_success') as on_success,
        ):
            self.assertTrue(manager.on_runner_failed(runner, error))
        on_success.assert_called_once_with(runner, cb)
        self.assertEqual(cb.summary['ok'], ['a'])
        self.assertEqual(self.log.read_text(), 'verified\n')

    def test_change_secret_writes_pid_on_first_success_or_change(self) -> None:
        cb = PlaybookCallback('change_secret')
        self.addCleanup(cb.close)
        other = self.root / 'other'
        cb.status_handler({'status': 'running', 'private_data_dir': str(self.root)})
        with patch('ops.ansible.callback.open', wraps=open, create=True) as file_open:
            for pid in (41, 41, 42, 42):
                cb.event_handler({'event': 'verbose', 'pid': pid})
                self.assertEqual((self.root / 'local.pid').read_text(), str(pid))
            self.assertEqual(file_open.call_count, 2)
            cb.status_handler({'status': 'running', 'private_data_dir': str(other)})
            with self.assertRaises(FileNotFoundError):
                cb.write_pid(42)
            other.mkdir()
            cb.write_pid(42)
            self.assertEqual((other / 'local.pid').read_text(), '42')

    def test_same_pid_and_directory_skip_file_access_even_after_deletion(self) -> None:
        for cb in (TaskLogCallback(), PlaybookCallback('change_secret')):
            with self.subTest(callback=type(cb).__name__):
                self.addCleanup(cb.close)
                cb.status_handler({'status': 'running', 'private_data_dir': str(self.root)})
                pid_file = self.root / 'local.pid'
                event = {'event': 'verbose', 'pid': 42}
                cb.event_handler(event)
                self.assertEqual(pid_file.read_text(), '42')
                pid_file.unlink()
                with (
                    patch('ops.ansible.callback.time') as clock,
                    patch('ops.ansible.callback.os.path.exists') as exists,
                    patch('ops.ansible.callback.open', create=True) as file_open,
                ):
                    clock.monotonic.return_value = float('inf')
                    for _ in range(100):
                        cb.event_handler(event)
                    clock.monotonic.assert_not_called()
                    exists.assert_not_called()
                    file_open.assert_not_called()
                self.assertFalse(pid_file.exists())
                cb.event_handler({'event': 'verbose', 'pid': 43})
                self.assertEqual(pid_file.read_text(), '43')

    def test_failed_pid_write_is_retried_on_the_next_event(self) -> None:
        cb = TaskLogCallback()
        self.addCleanup(cb.close)
        cb.status_handler({'status': 'running', 'private_data_dir': str(self.root)})
        cb.write_pid(41)
        with patch('ops.ansible.callback.open', side_effect=OSError, create=True):
            with self.assertRaises(OSError):
                cb.write_pid(42)
        cb.write_pid(42)
        self.assertEqual((self.root / 'local.pid').read_text(), '42')

    def test_automations_deduplicate_pid_even_without_log_output(self) -> None:
        for task_type in self.task_types:
            with self.subTest(task_type=task_type):
                cb = PlaybookCallback(task_type)
                self.addCleanup(cb.close)
                cb.status_handler({'status': 'running', 'private_data_dir': str(self.root)})
                with patch('ops.ansible.callback.open', wraps=open, create=True) as file_open:
                    for _ in range(2):
                        cb.event_handler({'event': 'verbose', 'pid': 41})
                    file_open.assert_called_once()
                self.assertEqual((self.root / 'local.pid').read_text(), '41')
                self.assertIsNone(cb._log_thread)

    def test_cancel_without_pid_file_keeps_last_output_and_stops_writer(self) -> None:
        cb = PlaybookCallback('push_account', self.task_id)
        manager = object.__new__(BasePlaybookManager)
        cancel = manager.get_runner_kwargs({}, SimpleNamespace(cb=cb))['cancel_callback']
        task = SimpleNamespace(request=SimpleNamespace(id=str(self.task_id)))
        worker = SimpleNamespace(revoked={task.request.id})
        try:
            cb.status_handler({'status': 'running', 'private_data_dir': str(self.root)})
            cb.event_handler({'event': 'verbose', 'pid': 41, 'stdout': 'last message'})
            (self.root / 'local.pid').unlink()
            with (
                patch('assets.automations.base.manager.current_task', task),
                patch('assets.automations.base.manager.celery_worker_state', worker),
            ):
                self.assertTrue(cancel())
            cb.status_handler({'status': 'canceled'})
        finally:
            cb.close()
        self.assertEqual(cb.status, 'canceled')
        self.assertEqual(self.log.read_text(), 'last message\n')
        writer = cb._log_thread
        assert writer is not None
        self.assertFalse(writer.is_alive())
