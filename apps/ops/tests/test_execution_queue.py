from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from celery.app.task import Context
from django.test import override_settings
from django.utils import timezone

from ops.celery import app
from ops.job_execution import run_scheduled_job
from ops.models import CeleryTaskExecution, JobExecution, JobTemplate
from ops.signal_handlers import close_revoked_queued_job, task_sent_handler
from ops.tests.test_job_run_as import JobRunAsTestCase
from ops.tests.test_workspace_scope import JOB_PERMS
from orgs.utils import tmp_to_org


@override_settings(SECURITY_COMMAND_EXECUTION=True)
class ExecutionQueueTests(JobRunAsTestCase):
    url = '/api/v1/ops/job-executions/'

    def test_counts_scope_preview_and_filters(self) -> None:
        job = self.make_job(self.alice, self.team)
        waiting = [job.create_execution() for _ in range(4)]
        running = job.create_execution()
        now = timezone.now()
        JobExecution.objects.filter(pk=running.pk).update(date_start=now, date_created=now - timedelta(seconds=9))
        self.make_job(self.erin, None, name='personal').create_execution()
        self.make_job(self.carol, None, name='private').create_execution()
        self.use(self.erin, self.team, JOB_PERMS)
        data = self.client.get(self.url + 'queue/').data
        self.assertEqual(data['queued']['count'], 4)
        self.assertEqual([r['id'] for r in data['queued']['items']], [str(e.pk) for e in waiting[:3]])
        self.assertFalse(data['queued']['items'][0]['can_stop'])
        self.assertNotIn('parameters', data['queued']['items'][0])
        self.assertEqual(data['running']['items'][0]['queue_time'], 9)
        self.assertEqual(self.client.get(self.url + 'queue/', {'workspace_scope': 'joined'}).data['queued']['count'], 5)
        self.assertEqual(len(self.client.get(self.url, {'phase': 'queued'}).data), 4)
        self.assertEqual(len(self.client.get(self.url, {'status': 'running'}).data), 5)
        self.assertEqual(len(self.client.get(self.url, {'workspace_scope': 'joined', 'status': 'running'}).data), 6)
        self.use(self.bob, self.team, JOB_PERMS)
        results = self.client.get(self.url, {'phase': 'running', 'limit': 1}).data['results']
        self.assertEqual(results[0]['id'], str(running.pk))
        self.assertTrue(results[0]['can_stop'])
        self.assertEqual(results[0]['queue_time'], 9)
        response = self.client.post(self.url + 'stop/', {'task_id': str(running.pk), 'queued_only': True})
        self.assertEqual(response.status_code, 409)
        running.refresh_from_db()
        self.assertFalse(running.is_finished)

    def test_latest_job_status_distinguishes_waiting_and_cancelled(self) -> None:
        job = self.make_job(self.alice, self.team)
        item = job.create_execution(run_options={'check': True})
        self.use(self.alice, self.team, JOB_PERMS)
        url = '/api/v1/ops/job-templates/?limit=1'
        row = self.client.get(url).data['results'][0]
        self.assertEqual(row['last_status']['value'], 'queued')
        self.assertEqual(row['last_check_status'], row['last_status'])
        self.assertIsNone(row['last_normal_status'])
        item.stop()
        row = self.client.get(url).data['results'][0]
        self.assertEqual(row['last_status']['value'], 'cancelled')
        self.assertEqual(row['last_check_status'], row['last_status'])

    def test_latest_status_per_mode_uses_effective_run_options(self) -> None:
        self.use(self.alice, self.team, JOB_PERMS)
        job = self.make_job(self.alice, self.team, run_options={'check': True})
        url = '/api/v1/ops/job-templates/'
        row = self.client.get(url).data[0]
        self.assertIsNone(row['last_normal_status'])
        self.assertIsNone(row['last_check_status'])

        with tmp_to_org(self.org):
            normal = job.create_execution(run_options={'check': False})
            JobExecution.objects.filter(pk=normal.pk).update(status='failed', date_finished=timezone.now())
            check = job.create_execution()
            JobExecution.objects.filter(pk=check.pk).update(status='success', date_finished=timezone.now())
        row = self.client.get(url).data[0]
        self.assertEqual(row['last_normal_status']['value'], 'failed')
        self.assertEqual(row['last_check_status']['value'], 'success')
        self.assertEqual(row['last_status'], row['last_check_status'])

        with tmp_to_org(self.org):
            job.create_execution(run_options={'check': False})
        row = self.client.get(url).data[0]
        self.assertEqual(row['last_normal_status']['value'], 'queued')
        self.assertEqual(row['last_check_status']['value'], 'success')
        self.assertEqual(row['last_status'], row['last_normal_status'])

    def test_completed_filters_and_durations(self) -> None:
        job = self.make_job(self.alice, self.team)
        self.use(self.alice, self.team, JOB_PERMS)
        for status in ['success', 'timeout', 'failed']:
            item = job.create_execution()
            JobExecution.objects.filter(pk=item.pk).update(status=status, date_finished=timezone.now())
        item = job.create_execution()
        item.stop()
        item.refresh_from_db()
        self.assertEqual(item.queue_time, (item.date_finished - item.date_created).total_seconds())
        for phase, count in [('success', 1), ('failed', 2), ('cancelled', 1), ('queued', 0)]:
            self.assertEqual(len(self.client.get(self.url, {'phase': phase}).data), count)

    def test_success_with_exclusions_has_its_own_history_filter_and_last_status(self) -> None:
        self.use(self.alice, self.team, JOB_PERMS)
        job = self.make_job(self.alice, self.team)
        item = job.create_execution()
        JobExecution.objects.filter(pk=item.pk).update(
            status='success', date_finished=timezone.now(), summary={'excludes': {'db': 'unavailable'}},
        )
        self.assertEqual(self.client.get(self.url, {'phase': 'success'}).data, [])
        self.assertEqual(self.client.get(self.url, {'phase': 'partial'}).data[0]['id'], str(item.pk))
        row = self.client.get('/api/v1/ops/job-templates/').data[0]
        self.assertEqual(row['last_status']['value'], 'partial')
        self.assertEqual(row['last_normal_status'], row['last_status'])
        self.assertIsNone(row['last_check_status'])

    def test_queue_wait_does_not_consume_the_run_timeout(self) -> None:
        job = self.make_job(self.alice, self.team)
        now = timezone.now()
        for wait, run, expired in [(4, None, False), (25, None, True), (4, 1, False), (5, 4, True)]:
            item = job.create_execution()
            JobExecution.objects.filter(pk=item.pk).update(
                date_created=now - timedelta(hours=wait), date_start=now - timedelta(hours=run) if run else None,
            )
            JobExecution.clean_unexpected_execution()
            item.refresh_from_db()
            self.assertEqual(item.is_finished, expired)

    def publish(self, job: JobTemplate) -> JobExecution:
        task_id = str(uuid4())
        task_sent_handler(headers={'task': 'ops.tasks.run_ops_job', 'id': task_id}, body=([str(job.pk)], {}, None))
        queued = JobExecution.objects.get(pk=task_id)
        self.assertIsNone(queued.date_start)
        self.assertEqual(queued.task_id, queued.pk)
        return queued

    def test_worker_revoke_finishes_waiting_run_without_stopping_an_active_one(self) -> None:
        job = self.make_scheduled_job(self.alice, self.team)
        queued = self.publish(job)
        active = self.publish(job)
        JobExecution.objects.filter(pk=active.pk).update(date_start=timezone.now())
        for item in (queued, active):
            close_revoked_queued_job(sender=app.tasks['ops.tasks.run_ops_job'], request=Context(id=str(item.pk)))
            item.refresh_from_db()
        self.assertTrue(queued.summary['cancelled'])
        self.assertFalse(active.is_finished)

    def test_scheduled_delivery_reuses_visible_run_and_checks_current_schedule(self) -> None:
        job = self.make_scheduled_job(self.alice, self.team)
        with patch('ops.job_execution.current_task') as task, patch('ops.job_execution._run_ops_job_execution') as run:
            queued = self.publish(job)
            task.request.id = str(queued.pk)
            run_scheduled_job(job.pk)
            run.assert_called_once_with(queued)
            queued.stop()
            self.assertEqual(CeleryTaskExecution.objects.get(pk=queued.pk).state, 'REVOKED')
            run_scheduled_job(job.pk)
            self.assertEqual(job.executions.count(), 1)
            for action in ('cancel', 'change_owner', 'pause'):
                queued = self.publish(job)
                task.request.id = str(queued.pk)
                if action == 'cancel':
                    queued.stop()
                elif action == 'pause':
                    JobTemplate.objects.filter(pk=job.pk).update(is_periodic=False)
                else:
                    JobTemplate.objects.filter(pk=job.pk).update(owner=self.bob)
                run_scheduled_job(job.pk)
                queued.refresh_from_db()
                self.assertTrue(queued.summary['cancelled'])
                self.assertEqual(run.call_count, 1)
