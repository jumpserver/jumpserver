from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import uuid4

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from ops.const import Types
from ops.models import JobExecution
from ops.tests.test_workspace_scope import JOB_PERMS, WorkspaceScopeTestCase


@override_settings(
    ANSIBLE_DOCKER_ENABLED=False,
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
)
class JobCancellationTests(SimpleTestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.pid_file = self.root / 'local.pid'
        self.enterContext(patch.object(JobExecution, 'private_dir', str(self.root)))
        self.enterContext(patch.object(JobExecution, 'effective_run_options', {}))
        self.enterContext(patch.object(JobExecution, 'stop_requested', return_value=False))
        self.enterContext(patch('assets.automations.base.manager.SSHTunnelManager'))
        self.notifications = self.enterContext(patch('ops.signal_handlers.job_execution_stop_pub_sub', new=Mock()))
        self.set_error = self.enterContext(patch.object(JobExecution, 'set_error'))
        for name in ('save', 'set_celery_id', 'before_start', 'set_result'):
            self.enterContext(patch.object(JobExecution, name))

    def start_job(self, execution: JobExecution, callback: Callable[[], bool] | None = None) -> Mock:
        runner = Mock()
        with patch.object(execution, 'get_runner', return_value=runner):
            if callback is None:
                execution.start()
            else:
                execution.start(cancel_callback=callback)
        runner.run.assert_called_once()
        return runner.run

    def test_stop_without_pid_reaches_only_the_requested_execution(self) -> None:
        for job_type in (Types.playbook, Types.adhoc):
            with self.subTest(job_type=job_type):
                job = JobExecution(job_type=job_type)
                other = JobExecution(job_type=job_type, task_id=job.task_id)
                cancel = self.start_job(job).call_args.kwargs['cancel_callback']
                other_cancel = self.start_job(other).call_args.kwargs['cancel_callback']
                self.assertFalse(cancel())
                self.pid_file.write_text('123')
                self.pid_file.unlink()
                # The API and the worker have separate instances of the same execution.
                JobExecution(id=job.id, date_start=job.date_start).stop()
                self.assertTrue(cancel())
                self.assertFalse(other_cancel())
                self.notifications.publish.assert_not_called()

    def test_stop_still_broadcasts_the_legacy_pid(self) -> None:
        job = JobExecution()
        cancel = self.start_job(job).call_args.kwargs['cancel_callback']
        self.pid_file.write_text('123')
        job.stop()
        self.notifications.publish.assert_called_once_with(123)
        self.assertTrue(cancel())
        self.set_error.assert_called_once()

    def test_empty_pid_does_not_prevent_cancellation(self) -> None:
        job = JobExecution()
        cancel = self.start_job(job).call_args.kwargs['cancel_callback']
        self.pid_file.touch()
        job.stop()
        self.assertTrue(cancel())
        self.notifications.publish.assert_not_called()

    def test_upload_and_caller_cancellation_remain_live(self) -> None:
        job = JobExecution(job_type=Types.upload_file)
        caller = Mock(return_value=False)
        with patch.object(job, 'is_upload_cancelled', return_value=False) as upload:
            cancel = self.start_job(job, caller).call_args.kwargs['cancel_callback']
            self.assertFalse(cancel())
            upload.return_value = True
            self.assertTrue(cancel())
            upload.return_value = False
            caller.return_value = True
            self.assertTrue(cancel())
            caller.return_value = False
            job.stop()
            self.assertTrue(cancel())

    def test_cache_outage_keeps_pid_and_existing_callback_working(self) -> None:
        job = JobExecution()
        caller = Mock(return_value=False)
        cancel = self.start_job(job, caller).call_args.kwargs['cancel_callback']
        self.pid_file.write_text('123')
        with (
            patch.object(cache, 'get', side_effect=ConnectionError),
            patch.object(cache, 'set', side_effect=ConnectionError),
            self.assertLogs(level='WARNING'),
        ):
            self.assertFalse(cancel())
            caller.return_value = True
            self.assertTrue(cancel())
            job.stop()
        self.notifications.publish.assert_called_once_with(123)

    @override_settings(ANSIBLE_DOCKER_ENABLED=True)
    def test_ssh_keeps_its_own_stop_and_upload_callbacks(self) -> None:
        with patch.object(cache, 'get') as read, patch.object(cache, 'set') as write:
            job = JobExecution(job_type=Types.playbook)
            cancel = self.start_job(job).call_args.kwargs['cancel_callback']
            self.assertFalse(cancel())
            with patch.object(job, 'stop_requested', return_value=True):
                self.assertTrue(cancel())
            remote_id = uuid4()
            (self.root / 'remote.json').write_text(f'{{"backend":"ssh","job_id":"{remote_id}"}}')
            job.stop()
            self.assertTrue((self.root / f'cancel-{remote_id}').exists())
            self.notifications.publish.assert_called_once_with({'backend': 'ssh', 'job_id': str(remote_id)})
            upload = JobExecution(job_type=Types.upload_file)
            with patch.object(upload, 'is_upload_cancelled', return_value=True):
                self.assertTrue(self.start_job(upload).call_args.kwargs['cancel_callback']())
            read.assert_not_called()
            write.assert_not_called()


@override_settings(SECURITY_COMMAND_EXECUTION=True)
class JobStopTests(WorkspaceScopeTestCase):
    def test_only_queued_jobs_are_revoked_even_if_workers_are_unreachable(self) -> None:
        job = self.make_job(self.bob, self.team)
        running = job.create_execution()
        JobExecution.objects.filter(pk=running.pk).update(date_start=timezone.now())
        queued = job.create_execution()
        self.use(self.bob, self.team, JOB_PERMS)
        url = '/api/v1/ops/job-executions/stop/'
        with (
            patch('ops.api.job.app') as app,
            patch('ops.api.job.AsyncResult') as task,
            patch.object(JobExecution, 'stop') as stop,
        ):
            # The database claim is authoritative, even without a complete worker snapshot.
            response = self.client.post(url, {'task_id': str(running.pk)}, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            stop.assert_called_once_with()
            task.assert_not_called()
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(url, {'task_id': str(queued.pk)}, format='json')
                self.assertEqual(response.status_code, 200, response.data)
                task.assert_not_called()
            task.assert_called_once_with(str(queued.pk), app=app)
            task.return_value.revoke.assert_called_once_with()
            app.control.inspect.assert_not_called()
