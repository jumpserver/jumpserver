from unittest.mock import patch

from django.db import transaction
from django.test import override_settings

from ops.ansible.callback import DefaultCallback
from ops.job_execution import run_existing_execution, run_scheduled_job
from ops.models import JobExecution, JobTemplate
from ops.revisions import publish, revert_draft
from ops.tests.test_job_run_as import JobRunAsTestCase
from ops.tests.test_workspace_scope import JOB_PERMS
from workspaces.models import WorkspaceMember


def notify(event: str, *channels: str) -> dict:
    return {'event': event, 'action': 'notify', 'recipients': ['owner', 'executor'],
            'channels': list(channels) or ['site_msg']}


@override_settings(SECURITY_COMMAND_EXECUTION=True, EMAIL_HOST='smtp.example.invalid')
class JobExecutionHookTests(JobRunAsTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.send = self.enterContext(patch('notifications.notifications.publish_task.delay'))
        self.enqueue = self.enterContext(patch('ops.api.job.run_ops_job_execution.apply_async'))
        self.enterContext(patch('assets.automations.base.manager.SSHTunnelManager'))
        self.enterContext(patch('ops.models.job.TaskLogCallback'))
        self.runner = self.enterContext(patch.object(JobExecution, 'get_runner')).return_value
        self.callback = DefaultCallback()
        self.callback.status = 'successful'
        self.runner.run.return_value = self.callback

    def submit(self, job: JobTemplate, **data: object) -> JobExecution:
        self.use(self.bob, self.team, JOB_PERMS)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post('/api/v1/ops/job-executions/', {
                'job': str(job.pk), **data,
            }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return JobExecution.objects.get(pk=response.data['task_id'])

    def deliveries(self) -> list[tuple]:
        return [(users, set(payload)) for (users, payload), _ in self.send.call_args_list]

    def test_api_rules_are_validated_even_on_patch(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS)
        url = '/api/v1/ops/job-templates/'
        rule = notify('accepted', 'email')
        response = self.client.post(url, {
            'name': 'deploy', 'type': 'adhoc', 'module': 'shell', 'args': 'uptime',
            'assets': [str(self.web.pk)], 'runas': 'ops', 'runas_policy': 'skip',
            'is_periodic': False, 'hooks': [rule],
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['hooks'], [rule])
        detail = f"{url}{response.data['id']}/"
        for invalid in ({'event': 'started'}, {**rule, 'action': 'run_job'}, {**rule, 'event': 'unknown'},
                        {**rule, 'channels': []}, {**rule, 'recipients': ['external@example.invalid']},
                        {**rule, 'url': 'https://example.invalid'}):
            response = self.client.patch(detail, {'hooks': [invalid]}, format='json')
            self.assertEqual(response.status_code, 400, response.data)
            self.assertIn('hooks', response.data)
        response = self.client.patch(detail, {'hooks': []}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['hooks'], [])
        self.send.assert_not_called()

    def test_edit_preserves_hooks_unless_explicitly_cleared(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS)
        rule = notify('finished')
        job = self.make_job(self.bob, self.team, hooks=[rule])
        url = f'/api/v1/ops/job-templates/{job.pk}/'
        data = {
            'name': job.name, 'type': 'adhoc', 'module': 'shell', 'args': 'uptime',
            'assets': [str(self.web.pk)], 'runas': 'ops', 'runas_policy': 'skip',
            'is_periodic': True, 'interval': 24,
        }
        for changes, expected in [({}, [rule]), ({'hooks': []}, [])]:
            response = self.client.put(url, {**data, **changes}, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            job.refresh_from_db()
            self.assertEqual(job.hooks, expected)

    def test_accepted_started_and_result_use_distinct_boundaries(self) -> None:
        job = self.make_job(self.bob, self.team, args='sensitive command', hooks=[
            notify('accepted', 'email'), notify('started'), notify('success', 'email'), notify('finished'),
        ])
        execution = self.submit(job)
        self.assertEqual(self.deliveries(), [([self.bob.pk], {'email'})])
        self.enqueue.assert_called_once()
        stale = JobExecution.objects.get(pk=execution.pk)
        self.callback.summary['failures'] = {'host': 'private output'}
        with self.captureOnCommitCallbacks(execute=True):
            run_existing_execution(execution.pk)
            stale.start()
            execution.set_error('late failure')
            self.assertEqual(self.send.call_count, 1)
        # TestCase holds an outer transaction, so both worker events publish on commit.
        self.runner.run.assert_called_once()
        self.assertEqual(self.deliveries()[1:], [
            ([self.bob.pk], {'site_msg'}), ([self.bob.pk], {'site_msg', 'email'}),
        ])
        self.assertNotIn('sensitive command', str(self.send.call_args_list))
        self.assertNotIn('private output', str(self.send.call_args_list))

    def test_schedule_notifies_same_owner_and_executor_once(self) -> None:
        job = self.make_scheduled_job(self.bob, self.team, hooks=[notify('accepted'), notify('timeout')])
        self.callback.status = 'timeout'
        with self.captureOnCommitCallbacks(execute=True):
            run_scheduled_job(job.pk)
        self.assertEqual(self.deliveries(), [([self.bob.pk], {'site_msg'})] * 2)

    def test_original_revision_draft_and_revert(self) -> None:
        job = self.make_job(self.alice, self.team, hooks=[notify('accepted', 'email')])
        first = job.latest_revision
        job.hooks = [notify('accepted')]
        job.save()
        self.submit(job)
        self.submit(job, draft=True)
        self.assertCountEqual(self.deliveries(), [
            ([self.bob.pk], {'email'}), ([self.alice.pk], {'email'}),
            ([self.bob.pk], {'site_msg'}), ([self.alice.pk], {'site_msg'}),
        ])
        publish(job, self.alice)
        revert_draft(job, first, self.alice)
        job.refresh_from_db()
        self.assertEqual(job.hooks, [notify('accepted', 'site_msg')])

    def test_retry_uses_original_rules_unless_latest_is_requested(self) -> None:
        job = self.make_job(self.bob, self.team, hooks=[notify('accepted')])
        source = job.create_execution()
        source.set_error('failed')
        job.hooks = [notify('accepted', 'email')]
        job.save()
        publish(job, self.bob)
        self.use(self.bob, self.team, JOB_PERMS)
        for revision in ('source', 'latest'):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(f'/api/v1/ops/job-executions/{source.pk}/retry/', {
                    'scope': 'all', 'revision': revision,
                }, format='json')
            self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.deliveries(), [([self.bob.pk], {'site_msg'}), ([self.bob.pk], {'email'})])

    def test_success_notification_distinguishes_excluded_hosts(self) -> None:
        job = self.make_job(self.bob, self.team, hooks=[notify('success')])
        execution = job.create_execution()
        self.callback.summary['excludes'] = {'db': 'unavailable'}
        with self.captureOnCommitCallbacks(execute=True):
            execution.set_result(self.callback)
        self.assertEqual(self.deliveries(), [([self.bob.pk], {'site_msg'})])
        self.assertIn('Partial success', str(self.send.call_args))
        self.assertNotIn('unavailable', str(self.send.call_args))

    def test_removed_member_does_not_receive_results(self) -> None:
        job = self.make_job(self.alice, self.team, hooks=[notify('finished')])
        execution = job.create_execution(creator=self.bob)
        WorkspaceMember.objects.filter(workspace=self.team, user=self.bob).delete()
        with self.captureOnCommitCallbacks(execute=True):
            execution.set_result(self.callback)
        self.assertEqual(self.deliveries(), [([self.alice.pk], {'site_msg'})])

    @override_settings(EMAIL_HOST='')
    def test_disabled_email_does_not_fall_back_to_an_unrequested_channel(self) -> None:
        job = self.make_job(self.bob, self.team, hooks=[notify('accepted', 'email')])
        self.submit(job)
        self.send.assert_not_called()

    def test_preparation_failure_and_queued_cancel_are_distinct(self) -> None:
        rules = [notify('started'), notify('failed'), notify('cancelled', 'email')]
        job = self.make_job(self.bob, self.team, hooks=rules)
        with patch.object(JobExecution, 'before_start', side_effect=ValueError('denied')), \
                self.captureOnCommitCallbacks(execute=True):
            run_existing_execution(job.create_execution().pk)
            queued = job.create_execution()
            queued.stop()
            queued.set_result(self.callback)
        self.runner.run.assert_not_called()
        self.assertEqual(self.deliveries(), [([self.bob.pk], {'site_msg'}), ([self.bob.pk], {'email'})])

    def test_rollback_and_default_send_nothing(self) -> None:
        job = self.make_job(self.bob, self.team)
        self.assertNotIn('hooks', job.latest_revision.content)
        with self.captureOnCommitCallbacks(execute=True):
            job.create_execution().set_result(self.callback)
            job.hooks = [notify('finished')]
            job.save()
            publish(job, self.bob)
            with transaction.atomic():
                job.create_execution().set_result(self.callback)
                transaction.set_rollback(True)
        self.send.assert_not_called()

    def test_malformed_snapshot_does_not_block_execution(self) -> None:
        job = self.make_job(self.bob, self.team)
        execution = job.create_execution()
        revision = execution.template_revision
        assert revision is not None
        revision.content['hooks'] = 1
        execution.start()
        execution.refresh_from_db()
        self.assertTrue(execution.is_success)
        self.send.assert_not_called()

    def test_delivery_errors_do_not_change_the_result(self) -> None:
        job = self.make_job(self.bob, self.team, hooks=[notify('success')])
        execution = job.create_execution()
        self.send.side_effect = RuntimeError('unavailable')
        with self.captureOnCommitCallbacks(execute=True):
            execution.set_result(self.callback)
        self.send.assert_called_once()
        execution.refresh_from_db()
        self.assertTrue(execution.is_success)
