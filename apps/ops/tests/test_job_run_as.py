from unittest.mock import patch
from uuid import uuid4

from django.test import override_settings

from ops.const import JobRunAs, JobTrigger, Types
from ops.job_execution import run_scheduled_job
from ops.models import JobTemplate, JobExecution, Variable
from ops.revisions import content_hash
from ops.tests.test_workspace_scope import JOB_PERMS, WorkspaceScopeTestCase
from users.models import User
from workspaces.models import Workspace, WorkspaceMember


class JobRunAsTestCase(WorkspaceScopeTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch('ops.mixin.create_or_update_celery_periodic_tasks'))
        self.enterContext(patch('ops.mixin.disable_celery_periodic_task'))
        self.disable_task = self.enterContext(patch('ops.job_schedule.disable_celery_periodic_task'))
        self.paused_msg = self.enterContext(patch('ops.workspace_notifications.JobSchedulePausedMsg'))

    def make_scheduled_job(self, creator: User, workspace: Workspace | None, **kwargs) -> JobTemplate:
        kwargs.setdefault('owner', creator)
        return self.make_job(creator, workspace, is_periodic=True, interval=1, **kwargs)

    def refresh(self, job: JobTemplate) -> JobTemplate:
        return JobTemplate.objects.get(id=job.id)


@override_settings(SECURITY_COMMAND_EXECUTION=True)
class JobRunIdentityAPITests(JobRunAsTestCase):
    url = '/api/v1/ops/job-templates/'

    def job_data(self, **kwargs) -> dict:
        data = {
            'name': 'nightly', 'type': 'adhoc', 'module': 'shell', 'args': 'uptime', 'is_periodic': False,
            'assets': [str(self.web.id)], 'runas': 'ops', 'runas_policy': 'skip',
        }
        data.update(kwargs)
        return data

    def test_editing_a_scheduled_job_only_updates_its_draft(self) -> None:
        job = self.make_job(self.bob, self.team, owner=self.bob, is_periodic=True, interval=None, crontab='0 6 * * *')
        self.use(self.bob, self.team, JOB_PERMS)
        detail = f'{self.url}{job.id}/'
        response = self.client.patch(detail, {'args': 'date'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['has_unpublished_changes'])
        self.assertEqual(response.data['latest_revision']['version'], 1)
        job = self.refresh(job)
        self.assertTrue(job.is_periodic)
        self.assertEqual(job.crontab, '0 6 * * *')
        self.assertEqual(job.owner, self.bob)
        self.assertFalse(JobExecution.objects.filter(job_template=job).exists())

    def test_pause_and_resume_preserve_schedule_and_require_edit(self) -> None:
        job = self.make_job(self.bob, self.team, owner=self.bob, is_periodic=True, interval=3)
        url = f'{self.url}{job.pk}/'
        self.use(self.dave, self.team, JOB_PERMS)
        self.assertEqual(self.client.post(url + 'pause-schedule/').status_code, 403)
        self.use(self.bob, self.team, JOB_PERMS)
        original = self.client.get(url).data['edit_hash']
        self.assertEqual(self.client.post(url + 'pause-schedule/').status_code, 204)
        self.assertEqual(self.client.get(url).data['edit_hash'], original)
        self.assertFalse(self.client.get(url).data['has_unpublished_changes'])
        job.refresh_from_db()
        self.assertTrue(job.schedule_paused_reason)
        self.assertFalse(job.is_periodic)
        response = self.client.post(url + 'resume-schedule/')
        self.assertEqual(response.status_code, 204, response.data)
        job.refresh_from_db()
        self.assertTrue(job.is_periodic)
        self.assertEqual(job.interval, 3)
        self.assertFalse(job.schedule_paused_reason)

    def test_stale_editor_cannot_save_run_publish_or_revert_another_draft(self) -> None:
        job = self.make_scheduled_job(self.bob, self.team)
        url = f'{self.url}{job.pk}/'
        self.use(self.bob, self.team, JOB_PERMS)
        original = self.client.get(url).data['edit_hash']
        self.assertTrue(original)
        self.use(self.alice, self.team, JOB_PERMS)
        saved = self.client.patch(url, {'edit_hash': original, 'interval': 5}, format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        current = saved.data['edit_hash']
        self.assertNotEqual(original, current)
        self.use(self.bob, self.team, JOB_PERMS)
        for method, path, data in (
            ('put', '', self.job_data()),
            ('patch', '', {'args': 'date', 'publish_after_save': True}),
            ('patch', '', {'args': 'date', 'run_after_save': True}),
            ('post', 'publish/', {'changelog': 'stale'}),
            ('post', 'revert-draft/', {'version': 1}),
        ):
            with self.subTest(method=method, path=path, data=data):
                response = getattr(self.client, method)(url + path, dict(data, edit_hash=original), format='json')
                self.assertEqual(response.status_code, 409, response.data)
                self.assertEqual(response.json(), {'code': 'job_draft_conflict'})
        job.refresh_from_db()
        self.assertEqual(job.interval, 1)
        self.assertEqual(job.draft_schedule['interval'], 5)
        self.assertEqual(job.latest_revision.version, 1)
        self.assertFalse(job.executions.exists())
        self.assertEqual(self.client.get(url).data['edit_hash'], current)
        response = self.client.post(url + 'publish/', {'edit_hash': current}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.refresh(job).interval, 5)
        stale = self.client.patch(url, {'edit_hash': current, 'comment': 'stale'}, format='json')
        self.assertEqual(stale.status_code, 409)

    def test_edit_hash_covers_metadata_and_secret_rotation_without_publishing(self) -> None:
        job = self.make_job(self.bob, self.team)
        self.use(self.bob, self.team, JOB_PERMS)
        url = f'{self.url}{job.pk}/'
        original = self.client.get(url).data['edit_hash']
        response = self.client.patch(url, {'edit_hash': original, 'comment': 'new'}, format='json')
        self.assertFalse(response.data['has_unpublished_changes'])
        self.assertNotEqual(original, response.data['edit_hash'])
        self.assertNotIn('edit_hash', self.client.get(self.url).data[0])
        var = Variable.objects.create(job_template=job, type='secret', var_name='key', name='key', secret_default='old')
        before = self.client.get(url).data['edit_hash']
        var.secret_default = 'rotated'
        var.save()
        latest = self.client.get(url)
        self.assertNotIn('rotated', str(latest.data))
        self.assertNotEqual(before, latest.data['edit_hash'])
        self.assertEqual(self.client.patch(url, {'edit_hash': before, 'variable': []}, format='json').status_code, 409)

    def test_resume_rechecks_owner_before_enabling_schedule(self) -> None:
        job = self.make_job(self.bob, self.team, owner=self.dave, schedule_paused_reason='Paused', interval=1)
        self.use(self.bob, self.team, JOB_PERMS)
        self.dave.is_active = False
        self.dave.save()
        response = self.client.post(f'{self.url}{job.pk}/resume-schedule/')
        self.assertEqual(response.status_code, 400, response.data)
        job.refresh_from_db()
        self.assertFalse(job.is_periodic)
        self.assertEqual(job.schedule_paused_reason, 'Paused')

    def test_paused_schedule_stays_in_collection_and_survives_draft_edit(self) -> None:
        job = self.make_job(self.bob, self.team, schedule_paused_reason='Paused', interval=6)
        self.use(self.bob, self.team, JOB_PERMS)
        response = self.client.get(self.url, {'scheduled': 'true'})
        self.assertEqual([row['id'] for row in response.data], [str(job.pk)])
        response = self.client.patch(f'{self.url}{job.id}/', {
            'args': 'date', 'publish_after_save': True,
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        job.refresh_from_db()
        self.assertEqual(job.interval, 6)
        self.assertFalse(job.is_periodic)
        self.assertEqual(job.latest_revision.content['args'], 'date')

    def test_run_confirmation_pins_version_and_detects_target_changes(self) -> None:
        job = self.make_job(self.bob, self.team)
        self.use(self.bob, self.team, JOB_PERMS)
        url = f'{self.url}{job.pk}/preview-run/'
        with patch('ops.run_preview.preview_target_hosts') as preview:
            host = {'asset_id': str(self.web.pk), 'account': 'ops', 'name': 'web', 'address': 'web'}
            preview.return_value = {
                'hosts': [host],
                'required_error': '', 'runnable': 1,
            }
            result = self.client.post(url, {}, format='json')
            self.assertEqual(result.status_code, 200, result.data)
            self.assertEqual(result.data['versions']['template'], 1)
            self.assertEqual(result.data['accounts'], {'ops': 1})
            body = {'job': str(job.pk), 'revision': 1, 'preview_hash': result.data['preview_hash']}
            host['account'] = 'other'
            endpoint = '/api/v1/ops/job-executions/'
            response = self.client.post(endpoint, body, format='json')
            self.assertEqual(response.status_code, 400, response.data)
            self.assertFalse(job.executions.exists())
            host['account'] = 'ops'
            response = self.client.post(endpoint, body, format='json')
            self.assertEqual(response.status_code, 201, response.data)

    def test_team_jobs_default_to_the_creator_as_owner(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS)
        response = self.client.post(self.url, self.job_data(), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        job = JobTemplate.objects.get(id=response.data['id'])
        self.assertEqual((job.run_as, job.owner), (JobRunAs.owner, self.bob))

    def test_only_workspace_owners_choose_system(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS)
        response = self.client.post(self.url, self.job_data(run_as='system'), format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('run_as', response.data)

        self.use(self.alice, self.team, JOB_PERMS)
        response = self.client.post(self.url, self.job_data(run_as='system'), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        job = JobTemplate.objects.get(id=response.data['id'])
        self.assertEqual(job.run_as, JobRunAs.system)

        # A maintainer may still edit a System job without changing its identity.
        self.use(self.bob, self.team, JOB_PERMS)
        response = self.client.patch(f'{self.url}{job.id}/', {'args': 'id'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)

    def test_handing_a_job_to_another_member(self) -> None:
        job = self.make_job(self.bob, self.team, owner=self.bob)
        detail = f'{self.url}{job.id}/'

        self.use(self.bob, self.team, JOB_PERMS)
        response = self.client.patch(detail, {'owner': str(self.dave.id)}, format='json')
        self.assertEqual(response.status_code, 400, response.data)

        self.use(self.alice, self.team, JOB_PERMS)
        response = self.client.patch(detail, {'owner': str(self.erin.id)}, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        response = self.client.patch(detail, {'owner': str(self.dave.id)}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.refresh(job).owner, self.dave)

    def test_personal_jobs_always_run_as_their_user(self) -> None:
        self.use(self.carol, perms=JOB_PERMS)
        response = self.client.post(self.url, self.job_data(run_as='system'), format='json')
        self.assertEqual(response.status_code, 400, response.data)

        response = self.client.post(self.url, self.job_data(owner=str(self.alice.id)), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(JobTemplate.objects.get(id=response.data['id']).owner, self.carol)

    def test_resume_requires_values_for_published_parameters(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS)
        job = self.make_scheduled_job(self.bob, self.team)
        url = f'{self.url}{job.pk}/'
        self.assertEqual(self.client.post(url + 'pause-schedule/').status_code, 204)
        response = self.client.patch(url, {
            'variable': [{'name': 'Region', 'var_name': 'region', 'type': 'text', 'required': True}],
            'publish_after_save': True,
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        response = self.client.post(url + 'resume-schedule/')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('Region', str(response.data))
        self.assertFalse(self.refresh(job).is_periodic)

    def test_publishing_a_new_interval_does_not_resume_a_paused_job(self) -> None:
        job = self.make_job(self.bob, self.team, owner=self.bob, schedule_paused_reason='Paused', interval=6)
        self.use(self.bob, self.team, JOB_PERMS)
        url = f'{self.url}{job.pk}/'
        response = self.client.patch(url, {
            'is_periodic': True, 'interval': 1, 'publish_after_save': True,
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data['is_periodic'])
        self.assertEqual(response.data['schedule_paused_reason'], 'Paused')
        self.assertFalse(response.data['has_unpublished_changes'])
        self.assertEqual(self.client.post(url + 'resume-schedule/').status_code, 204)
        job.refresh_from_db()
        self.assertTrue(job.is_periodic)
        self.assertEqual(job.interval, 1)


@override_settings(SECURITY_COMMAND_EXECUTION=True)
class ScheduledRunTests(JobRunAsTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.start_execution = self.enterContext(patch('ops.job_execution._run_ops_job_execution'))

    def last_execution(self, job: JobTemplate) -> JobExecution:
        return JobExecution.objects.filter(job_template=job).latest('date_created')

    def test_missing_published_revision_pauses_the_schedule_once(self) -> None:
        job = self.make_scheduled_job(self.bob, self.team)
        JobTemplate.objects.filter(pk=job.pk).update(latest_revision=None)
        run_scheduled_job(job.pk)
        run_scheduled_job(job.pk)
        job.refresh_from_db()
        self.assertFalse(job.is_periodic)
        self.assertTrue(job.schedule_paused_reason)
        self.assertNotIn('ErrorDetail', job.schedule_paused_reason)
        self.disable_task.assert_called_once()
        self.start_execution.assert_not_called()

    def test_scheduled_redelivery_does_not_create_a_second_run(self) -> None:
        job = self.make_scheduled_job(self.bob, self.team)
        with patch('ops.job_execution.current_task') as task, patch('ops.models.job.current_task', task):
            task.request.id = str(uuid4())
            run_scheduled_job(job.id)
            run_scheduled_job(job.id)
            self.assertEqual(job.executions.count(), 1)
            task.request.id = str(uuid4())
            run_scheduled_job(job.id)
            self.assertEqual(job.executions.count(), 2)
        self.assertEqual(self.start_execution.call_count, 2)

    def test_owner_mode_runs_as_the_owner(self) -> None:
        job = self.make_scheduled_job(self.bob, self.team, owner=self.dave)
        run_scheduled_job(job.id)
        execution = self.last_execution(job)
        self.assertEqual((execution.creator, execution.trigger), (self.dave, JobTrigger.scheduled))
        self.start_execution.assert_called_once()

    def test_system_mode_runs_without_a_user(self) -> None:
        job = self.make_scheduled_job(self.alice, self.team, run_as=JobRunAs.system)
        run_scheduled_job(job.id)
        execution = self.last_execution(job)
        self.assertIsNone(execution.creator)
        self.assertIn('System', execution.creator_display or '')
        self.assertEqual(execution.gather_static_variables()['jms_username'], '')
        self.start_execution.assert_called_once()

    def test_only_an_owner_can_publish_a_change_to_system_execution(self) -> None:
        job = self.make_scheduled_job(self.bob, self.team)
        url = f'/api/v1/ops/job-templates/{job.pk}/'
        self.use(self.alice, self.team, JOB_PERMS)
        response = self.client.patch(url, {'run_as': 'system', 'args': 'date'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['draft_schedule']['run_as'], 'system')

        self.use(self.bob, self.team, JOB_PERMS)
        response = self.client.post(url + 'publish/')
        self.assertIn(response.status_code, (400, 403), response.data)
        run_scheduled_job(job.pk)
        first = self.last_execution(job)
        self.assertEqual((first.creator, first.current_job.args), (self.bob, 'uptime'))

        self.use(self.alice, self.team, JOB_PERMS)
        response = self.client.post(url + 'publish/')
        self.assertEqual(response.status_code, 201, response.data)
        run_scheduled_job(job.pk)
        second = job.executions.exclude(pk=first.pk).get()
        self.assertEqual((second.creator, second.current_job.args), (None, 'date'))

    def test_legacy_jobs_run_as_their_creator(self) -> None:
        job = self.make_scheduled_job(self.carol, None, owner=None)
        run_scheduled_job(job.id)
        self.assertEqual(self.last_execution(job).creator, self.carol)

    def test_disabling_a_schedule_ignores_queued_messages(self) -> None:
        job = self.make_scheduled_job(self.bob, self.team)
        job.is_periodic = False
        job.save()
        run_scheduled_job(job.id)
        self.start_execution.assert_not_called()
        self.assertFalse(job.executions.exists())

    def test_deleting_assigned_owner_never_falls_back_to_creator(self) -> None:
        job = self.make_scheduled_job(self.bob, self.team, owner=self.dave)
        self.dave.delete()
        self.assertFalse(self.refresh(job).is_periodic)
        run_scheduled_job(job.id)
        self.start_execution.assert_not_called()
        self.assertFalse(job.executions.exists())

    def test_removing_the_owner_pauses_the_schedule(self) -> None:
        job = self.make_scheduled_job(self.dave, self.team)
        with self.captureOnCommitCallbacks(execute=True):
            WorkspaceMember.objects.filter(workspace=self.team, user=self.dave).delete()
        job = self.refresh(job)
        self.assertFalse(job.is_periodic)
        self.assertIn('ws-dave', job.schedule_paused_reason)
        self.disable_task.assert_called_once_with(job.get_register_task()[0])
        recipients = {call.args[0] for call in self.paused_msg.call_args_list}
        self.assertEqual(recipients, {self.alice, self.dave})

        run_scheduled_job(job.id)
        self.assertFalse(JobExecution.objects.filter(job_template=job).exists())

    def test_demoting_the_owner_to_viewer_pauses_the_schedule(self) -> None:
        job = self.make_scheduled_job(self.dave, self.team)
        member = WorkspaceMember.objects.get(workspace=self.team, user=self.dave)
        member.role = 'viewer'
        member.save()
        self.assertFalse(self.refresh(job).is_periodic)

    def test_disabled_owner_is_caught_at_run_time(self) -> None:
        job = self.make_scheduled_job(self.dave, self.team)
        User.objects.filter(id=self.dave.id).update(is_active=False)
        run_scheduled_job(job.id)
        self.assertFalse(JobExecution.objects.filter(job_template=job).exists())
        self.assertFalse(self.refresh(job).is_periodic)
        self.start_execution.assert_not_called()

    def test_disabling_the_owner_pauses_the_schedule(self) -> None:
        job = self.make_scheduled_job(self.carol, Workspace.objects.get_or_create_personal(self.carol))
        self.carol.is_active = False
        self.carol.save()
        self.assertFalse(self.refresh(job).is_periodic)

    def test_disabling_the_workspace_pauses_all_schedules(self) -> None:
        owner_job = self.make_scheduled_job(self.dave, self.team)
        system_job = self.make_scheduled_job(self.alice, self.team, run_as=JobRunAs.system, name='system')
        self.team.is_active = False
        self.team.save()
        self.assertFalse(self.refresh(owner_job).is_periodic)
        self.assertFalse(self.refresh(system_job).is_periodic)

    def test_system_jobs_survive_member_changes(self) -> None:
        job = self.make_scheduled_job(self.dave, self.team, run_as=JobRunAs.system)
        WorkspaceMember.objects.filter(workspace=self.team, user=self.dave).delete()
        self.assertTrue(self.refresh(job).is_periodic)
        run_scheduled_job(job.id)
        self.assertIsNone(self.last_execution(job).creator)

    def test_job_type_is_unchanged(self) -> None:
        job = self.make_scheduled_job(self.dave, self.team)
        self.assertEqual(job.type, Types.adhoc)


class JobSchedulePausedMsgTests(WorkspaceScopeTestCase):
    @override_settings(SITE_URL='https://jms.example.com')
    def test_message_links_to_the_job_in_its_workspace(self) -> None:
        from ops.workspace_notifications import JobSchedulePausedMsg

        job = self.make_job(self.alice, self.team)
        html = JobSchedulePausedMsg(self.bob, job, 'no owner').get_html_msg()['message']

        self.assertIn(
            f'https://jms.example.com/ui/#/jobs/job/{job.id}?workspace={self.team.id}&amp;oid={self.org.id}', html,
        )


@override_settings(SECURITY_COMMAND_EXECUTION=True)
class JobScheduleUpdateTests(WorkspaceScopeTestCase):
    def test_only_publish_updates_beat_and_resets_the_cursor(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS)
        jobs = '/api/v1/ops/job-templates/'
        response = self.client.post(jobs, {
            'name': 'hourly', 'type': 'adhoc', 'module': 'shell', 'args': 'uptime',
            'assets': [str(self.web.pk)], 'runas': 'ops', 'is_periodic': True, 'interval': 1,
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['latest_revision']['version'], 1)
        job = JobTemplate.objects.get(pk=response.data['id'])
        url = f'{jobs}{job.pk}/'
        task = job.schedule
        assert task is not None and task.enabled
        baseline = task.last_run_at
        self.assertIsNotNone(baseline)
        response = self.client.patch(url, {'comment': 'updated'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        task.refresh_from_db()
        self.assertEqual(task.last_run_at, baseline)

        for change in ({'interval': 2}, {'crontab': '15 6 * * *'}, {'interval': 3}):
            with self.subTest(change=change):
                cursor = (task.interval, task.crontab, task.last_run_at)
                response = self.client.patch(url, change, format='json')
                self.assertEqual(response.status_code, 200, response.data)
                draft = response.data['draft_schedule']
                self.assertTrue(draft['is_periodic'])
                self.assertEqual(draft['interval'], change.get('interval'))
                self.assertEqual(draft['crontab'], change.get('crontab', ''))
                self.assertTrue(response.data['has_unpublished_changes'])
                row, = self.client.get(jobs, {'scheduled': 'true'}).data
                self.assertEqual((row['interval'], row['crontab']), (job.interval, job.crontab))
                task.refresh_from_db()
                self.assertEqual((task.interval, task.crontab, task.last_run_at), cursor)

                response = self.client.post(url + 'publish/', {}, format='json')
                self.assertEqual(response.status_code, 201, response.data)
                job.refresh_from_db()
                assert job.latest_revision is not None
                self.assertEqual(job.latest_revision.content['schedule']['interval'], draft['interval'])
                self.assertEqual(job.latest_revision.content['schedule']['crontab'], draft['crontab'])
                self.assertIsNone(self.client.get(url).data['draft_schedule'])
                self.assertTrue(job.is_periodic)
                self.assertEqual(job.interval, change.get('interval'))
                self.assertEqual(job.crontab, change.get('crontab', ''))
                task.refresh_from_db()
                self.assertTrue(task.enabled)
                if job.crontab:
                    self.assertIsNone(task.interval)
                    assert task.crontab is not None
                    self.assertEqual((task.crontab.minute, task.crontab.hour), ('15', '6'))
                else:
                    self.assertIsNone(task.crontab)
                    assert task.interval is not None
                    self.assertEqual(task.interval.every, job.interval * 3600)

    def test_enabling_disabling_and_restoring_a_schedule_are_draft_changes(self) -> None:
        job = self.make_job(self.bob, self.team)
        self.use(self.bob, self.team, JOB_PERMS)
        url = f'/api/v1/ops/job-templates/{job.pk}/'
        response = self.client.patch(url, {'is_periodic': True, 'interval': 1}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data['is_periodic'])
        self.assertIsNone(job.schedule)
        self.assertEqual([field['field'] for field in self.client.get(url + 'diff/').data['fields']], ['schedule'])

        response = self.client.patch(url, {'interval': 6}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['draft_schedule']['interval'], 6)
        response = self.client.patch(url, {'args': 'date', 'publish_after_save': True}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['is_periodic'])
        self.assertEqual(response.data['interval'], 6)
        self.assertFalse(response.data['has_unpublished_changes'])
        task = job.schedule
        assert task is not None and task.enabled

        response = self.client.patch(url, {'is_periodic': False}, format='json')
        self.assertTrue(response.data['is_periodic'])
        self.assertFalse(response.data['draft_schedule']['is_periodic'])
        task.refresh_from_db()
        self.assertTrue(task.enabled)
        self.assertEqual(self.client.post(url + 'publish/').status_code, 201)
        task.refresh_from_db()
        self.assertFalse(task.enabled)

        self.assertEqual(self.client.post(url + 'revert-draft/', {'version': 2}, format='json').status_code, 200)
        data = self.client.get(url).data
        self.assertEqual(data['draft_schedule']['interval'], 6)
        self.assertFalse(data['is_periodic'])
        self.assertEqual(self.client.post(url + 'revert-draft/').status_code, 200)
        self.assertFalse(self.client.get(url).data['has_unpublished_changes'])
        task.refresh_from_db()
        self.assertFalse(task.enabled)

    def test_failed_publish_keeps_the_live_plan_and_draft(self) -> None:
        job = self.make_job(self.bob, self.team, is_periodic=True, interval=6)
        self.use(self.bob, self.team, JOB_PERMS)
        url = f'/api/v1/ops/job-templates/{job.pk}/'
        response = self.client.patch(url, {'interval': 2}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        task = job.schedule
        assert task is not None
        before = (task.interval, task.last_run_at)
        with patch('ops.job_schedule.get_schedule_block_reason', return_value='Workspace disabled'):
            self.assertEqual(self.client.post(url + 'publish/').status_code, 400)
        task.refresh_from_db()
        self.assertEqual((task.interval, task.last_run_at), before)
        data = self.client.get(url).data
        self.assertEqual(data['latest_revision']['version'], 1)
        self.assertEqual(data['interval'], 6)
        self.assertEqual(data['draft_schedule']['interval'], 2)

    def test_old_revision_without_schedule_matches_the_live_plan(self) -> None:
        job = self.make_job(self.bob, self.team, is_periodic=True, interval=6)
        self.use(self.bob, self.team, JOB_PERMS)
        url = f'/api/v1/ops/job-templates/{job.pk}/'
        revision = job.latest_revision
        assert revision is not None
        revision.content.pop('schedule')
        revision.content_hash = content_hash(revision.content)
        revision.save(update_fields=['content', 'content_hash'])

        self.assertFalse(self.client.get(url).data['has_unpublished_changes'])
        self.assertEqual(self.client.get(url + 'diff/').data['fields'], [])
        self.assertEqual(self.client.post(url + 'publish/').status_code, 200)
        response = self.client.patch(url, {'interval': 2}, format='json')
        self.assertTrue(response.data['has_unpublished_changes'])
        self.assertEqual(self.client.post(url + 'revert-draft/').status_code, 200)
        data = self.client.get(url).data
        self.assertEqual(data['interval'], 6)
        self.assertIsNone(data['draft_schedule'])
