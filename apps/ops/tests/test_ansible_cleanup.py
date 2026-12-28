import errno
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import call, patch

from django.test import SimpleTestCase, override_settings

from ops.ansible.runners.native import AnsibleNativeRunner


@override_settings(DEBUG_DEV=False)
class AnsibleCleanupTestCase(SimpleTestCase):
    def setUp(self) -> None:
        self.workspace = Path(self.enterContext(TemporaryDirectory())) / 'job'
        self.workspace.mkdir()
        with patch.object(AnsibleNativeRunner, 'setup_env'):
            self.runner = AnsibleNativeRunner(private_data_dir=str(self.workspace))
        self.sleep = self.enterContext(patch('ops.ansible.cleaner.time')).sleep

    def test_normal_cleanup_needs_no_delay(self) -> None:
        (self.workspace / 'artifacts').mkdir()
        self.runner.clean_post_run()
        self.assertFalse(self.workspace.exists())
        self.sleep.assert_not_called()

    def test_transient_errors_retry_cleanup_only(self) -> None:
        attempts = [OSError(errno.ENOTEMPTY, 'not empty'), OSError(errno.EBUSY, 'busy'), None]
        with (
            patch('ops.ansible.runners.native.ansible_runner.run') as run,
            patch('ops.ansible.cleaner.shutil.rmtree', side_effect=attempts) as remove,
        ):
            self.runner.run()
        run.assert_called_once()
        self.assertEqual(remove.call_args_list, [call(str(self.workspace))] * 3)
        self.assertEqual(self.sleep.call_args_list, [call(0.1), call(0.3)])

    def test_successful_retry_preserves_runner_error(self) -> None:
        error = TimeoutError('runner timed out')
        attempts = [OSError(errno.ENOTEMPTY, 'not empty'), None]
        with (
            patch('ops.ansible.runners.native.ansible_runner.run', side_effect=error) as run,
            patch('ops.ansible.cleaner.shutil.rmtree', side_effect=attempts) as remove,
            self.assertRaises(TimeoutError) as raised,
        ):
            self.runner.run()
        self.assertIs(raised.exception, error)
        run.assert_called_once()
        self.assertEqual(remove.call_count, 2)
        self.sleep.assert_called_once_with(0.1)

    def test_persistent_error_is_raised_after_two_retries(self) -> None:
        error = OSError(errno.ENOTEMPTY, 'not empty')
        with patch('ops.ansible.cleaner.shutil.rmtree', side_effect=error) as remove:
            with self.assertRaises(OSError) as raised:
                self.runner.clean_post_run()
        self.assertIs(raised.exception, error)
        self.assertEqual(remove.call_count, 3)
        self.assertEqual(self.sleep.call_args_list, [call(0.1), call(0.3)])

    def test_permission_error_is_raised_immediately(self) -> None:
        error = PermissionError(errno.EACCES, 'denied')
        with patch('ops.ansible.cleaner.shutil.rmtree', side_effect=error) as remove:
            with self.assertRaises(PermissionError):
                self.runner.clean_post_run()
        remove.assert_called_once()
        self.sleep.assert_not_called()

    def test_workspace_already_removed_during_retry(self) -> None:
        self.sleep.side_effect = lambda _: self.workspace.rmdir()
        with patch('ops.ansible.cleaner.shutil.rmtree', side_effect=OSError(errno.EBUSY, 'busy')) as remove:
            self.runner.clean_post_run()
        remove.assert_called_once()
        self.sleep.assert_called_once_with(0.1)

    def test_debug_and_shared_workspaces_are_skipped(self) -> None:
        with override_settings(DEBUG_DEV=True):
            self.runner.clean_post_run()
        self.assertTrue(self.workspace.exists())
        self.runner.clean_workspace = False
        self.runner.clean_post_run()
        self.assertTrue(self.workspace.exists())
        self.sleep.assert_not_called()
