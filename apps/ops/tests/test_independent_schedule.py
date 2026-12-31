from datetime import UTC, datetime, time

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from ops.job_schedule import schedule_hash
from ops.models import JobTemplate, Script
from ops.revisions import publish, resolve_run_revisions
from ops.tests.test_workspace_scope import JOB_PERMS, WorkspaceScopeTestCase


@override_settings(SECURITY_COMMAND_EXECUTION=True)
class IndependentScheduleTests(WorkspaceScopeTestCase):
    jobs = '/api/v1/ops/job-templates/'

    def setUp(self) -> None:
        super().setUp()
        self.use(self.bob, self.team, JOB_PERMS)

    def scheduled_row(self) -> dict:
        row, = self.client.get(self.jobs, {'scheduled': 'true'}).data
        return row

    def test_plan_edit_never_applies_an_old_draft(self) -> None:
        job = self.make_job(self.bob, self.team, owner=self.bob, is_periodic=True, interval=1)
        url = f'{self.jobs}{job.pk}/'
        original = job.latest_revision_id
        JobTemplate.objects.filter(pk=job.pk).update(
            args='pending', draft_schedule={'is_periodic': True, 'crontab': '0 7 * * *', 'interval': None},
        )
        token = self.client.get(url).data['edit_hash']
        response = self.client.patch(url, {
            'edit_hash': token, 'is_periodic': True, 'interval': None, 'crontab': '0 5 * * *',
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        job.refresh_from_db()
        self.assertIsNone(job.draft_schedule)
        self.assertEqual(job.latest_revision_id, original)
        self.assertEqual(resolve_run_revisions(job)['template_revision'].content['args'], 'uptime')
        self.assertEqual(job.args, 'pending')
        task = job.schedule
        assert task and task.crontab
        self.assertTrue(task.enabled)
        self.assertEqual(task.crontab.hour, '5')
        stale = self.client.patch(url, {'edit_hash': token, 'interval': 3}, format='json')
        self.assertEqual(stale.status_code, 409, stale.data)

    def test_editing_metadata_preserves_old_draft_and_active_code(self) -> None:
        job = self.make_job(self.bob, self.team, owner=self.bob, is_periodic=True, interval=1)
        JobTemplate.objects.filter(pk=job.pk).update(args='pending')
        url = f'{self.jobs}{job.pk}/'
        response = self.client.patch(url, {'comment': 'morning', 'name': 'new name'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['has_unpublished_changes'])
        job.refresh_from_db()
        self.assertEqual(job.args, 'pending')
        assert job.latest_revision
        self.assertEqual(job.latest_revision.content['args'], 'uptime')
        self.assertEqual(job.latest_revision.content['comment'], 'morning')
        self.assertEqual(job.latest_revision.code_version, 1)
        self.assertEqual(self.client.get(url + 'revisions/').data[0]['changed_fields'], ['comment', 'name'])

    def test_settings_cannot_activate_a_legacy_draft_without_confirmation(self) -> None:
        job = self.make_job(self.bob, self.team, owner=self.bob, is_periodic=True, interval=1)
        JobTemplate.objects.filter(pk=job.pk).update(args='pending')
        url = f'{self.jobs}{job.pk}/'
        changes = {'timeout': 30, 'edit_hash': self.client.get(url).data['edit_hash']}
        response = self.client.patch(url, changes, format='json')
        self.assertEqual(response.status_code, 409, response.data)
        job.refresh_from_db()
        self.assertEqual(resolve_run_revisions(job)['template_revision'].content['args'], 'uptime')
        changes['publish_after_save'] = True
        response = self.client.patch(url, changes, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        job.refresh_from_db()
        self.assertEqual(resolve_run_revisions(job)['template_revision'].content['args'], 'pending')
        self.assertEqual(job.interval, 1)

    def test_history_does_not_invent_code_versions_for_old_snapshots(self) -> None:
        job = self.make_job(self.bob, self.team)
        assert job.latest_revision
        job.latest_revision.content.pop('code_version')
        job.latest_revision.save(update_fields=['content'])
        url = f'{self.jobs}{job.pk}/'
        self.assertIsNone(self.client.get(url + 'revisions/').data[0]['code_version'])
        self.assertFalse(self.client.get(url).data['has_unpublished_changes'])

    def test_cron_keeps_its_timezone_across_pause_preview_resume_and_edit(self) -> None:
        with timezone.override('Asia/Shanghai'):
            job = self.make_job(self.bob, self.team, owner=self.bob, is_periodic=True, interval=None,
                                crontab='17 3 * * *')
        url = f'{self.jobs}{job.pk}/'
        self.enterContext(timezone.override('UTC'))
        original = self.client.get(url, HTTP_X_TZ='UTC').data
        self.assertEqual(original['schedule_timezone'], 'Asia/Shanghai')
        paused = self.client.post(url + 'pause-schedule/', {'schedule_hash': original['schedule_hash']}, format='json')
        self.assertEqual(paused.status_code, 204, paused.data)
        row = self.scheduled_row()
        self.assertEqual(row['schedule_timezone'], 'Asia/Shanghai')
        self.assertIsNone(row['next_run'])

        preview = self.client.post(self.jobs + 'preview-schedule/', {
            'job': str(job.pk), 'crontab': job.crontab,
        }, format='json', HTTP_X_TZ='UTC')
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(preview.data['timezone'], 'Asia/Shanghai')
        self.assertEqual(datetime.fromisoformat(preview.data['next_run']).astimezone(UTC).time(), time(19, 17))
        resumed = self.client.post(url + 'resume-schedule/', {'schedule_hash': row['schedule_hash']},
                                   format='json', HTTP_X_TZ='UTC')
        self.assertEqual(resumed.status_code, 204, resumed.data)
        task = job.schedule
        assert task and task.enabled and task.crontab
        self.assertEqual(str(task.crontab.timezone), 'Asia/Shanghai')
        row, = self.client.get(self.jobs, {'scheduled': 'true'}).json()
        self.assertEqual(row['schedule_hash'], original['schedule_hash'])
        self.assertEqual(datetime.fromisoformat(row['next_run']).astimezone(UTC).time(), time(19, 17))

        edited = self.client.patch(url, {'crontab': '27 3 * * *', 'schedule_timezone': 'UTC'}, format='json')
        self.assertEqual(edited.status_code, 200, edited.data)
        task.refresh_from_db()
        assert task.crontab
        self.assertEqual((task.crontab.minute, str(task.crontab.timezone)), ('27', 'Asia/Shanghai'))

    def test_schedule_list_loads_beat_timezones_in_one_query(self) -> None:
        with timezone.override('UTC'):
            self.make_job(self.bob, self.team, name='utc', is_periodic=True, interval=None, crontab='17 3 * * *')
        with timezone.override('Asia/Shanghai'):
            self.make_job(self.bob, self.team, name='local', is_periodic=True, interval=None, crontab='17 3 * * *')
            self.make_job(self.bob, self.team, name='hourly', is_periodic=True, interval=1)
            with CaptureQueriesContext(connection) as queries:
                rows = self.client.get(self.jobs, {'scheduled': 'true'}).json()
        self.assertEqual(sum('django_celery_beat_' in query['sql'] for query in queries), 1)
        self.assertEqual({row['name']: row['schedule_timezone'] for row in rows}, {
            'utc': 'UTC', 'local': 'Asia/Shanghai', 'hourly': None,
        })
        times = {row['name']: datetime.fromisoformat(row['next_run']).astimezone(UTC).time() for row in rows}
        self.assertEqual((times['utc'], times['local']), (time(3, 17), time(19, 17)))

    def test_pause_and_resume_require_the_confirmed_schedule(self) -> None:
        job = self.make_job(self.bob, self.team, owner=self.bob, is_periodic=True, interval=1)
        url = f'{self.jobs}{job.pk}/'
        for action, enabled, hour in (('pause', True, 1), ('resume', False, 5)):
            with self.subTest(action=action):
                before = self.scheduled_row()['schedule_hash']
                response = self.client.patch(url, {
                    'is_periodic': True, 'crontab': f'0 {hour} * * *', 'interval': None,
                }, format='json')
                self.assertEqual(response.status_code, 200, response.data)
                endpoint = f'{url}{action}-schedule/'
                stale = self.client.post(endpoint, {'schedule_hash': before}, format='json')
                self.assertEqual(stale.status_code, 409, stale.data)
                self.assertEqual(stale.json()['code'], 'schedule_conflict')
                job.refresh_from_db()
                self.assertEqual(job.is_periodic, enabled)
                self.assertEqual(bool(job.schedule_paused_reason), not enabled)
                self.assertEqual(job.crontab, f'0 {hour} * * *')
                current = self.scheduled_row()['schedule_hash']
                saved = self.client.post(endpoint, {'schedule_hash': current}, format='json')
                self.assertEqual(saved.status_code, 204, saved.data)
        task = job.schedule
        assert task and task.crontab
        self.assertTrue(task.enabled)
        self.assertEqual(task.crontab.hour, '5')

    def test_only_workspace_owner_can_switch_to_system_and_it_requires_reconfirmation(self) -> None:
        job = self.make_job(self.bob, self.team, owner=self.bob, interval=2, schedule_paused_reason='Paused')
        url = f'{self.jobs}{job.pk}/'
        before = self.scheduled_row()['schedule_hash']
        change = {'run_as': 'system', 'is_periodic': True, 'interval': 2}
        self.assertEqual(self.client.patch(url, change, format='json').status_code, 400)
        self.use(self.dave, self.team, JOB_PERMS)
        self.assertEqual(self.client.patch(url, change, format='json').status_code, 403)
        self.use(self.alice, self.team, JOB_PERMS)
        response = self.client.patch(url, change, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        stale = self.client.post(url + 'resume-schedule/', {'schedule_hash': before}, format='json')
        self.assertEqual(stale.status_code, 409, stale.data)
        job.refresh_from_db()
        self.assertEqual(job.run_as, 'system')
        self.assertFalse(job.is_periodic)

    def test_enabling_pins_the_script_and_later_releases_do_not_change_the_plan(self) -> None:
        script = Script.objects.create(
            name='disk', module='shell', args='df -h', creator=self.bob, workspace=self.team,
        )
        original, _ = publish(script, self.bob)
        job = self.make_job(self.bob, self.team, owner=self.bob, script=script)
        response = self.client.patch(f'{self.jobs}{job.pk}/', {'is_periodic': True, 'interval': 1}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        before = self.scheduled_row()['schedule_hash']
        script.args = 'df -i'
        script.save()
        publish(script, self.bob)
        job = JobTemplate.objects.select_related('latest_revision', 'script').get(pk=job.pk)
        self.assertEqual(resolve_run_revisions(job)['script_revision'], original)
        with self.assertNumQueries(0):
            self.assertEqual(schedule_hash(job), before)

    def test_old_floating_schedule_tracks_the_active_script_even_with_a_different_draft(self) -> None:
        script = Script.objects.create(
            name='disk', module='shell', args='df -h', creator=self.bob, workspace=self.team,
        )
        publish(script, self.bob)
        job = self.make_job(self.bob, self.team, owner=self.bob, script=script)
        JobTemplate.objects.filter(pk=job.pk).update(
            script=None, args='pending', schedule_paused_reason='Paused', interval=1,
        )
        before = self.scheduled_row()
        self.assertEqual(before['code_source']['name'], script.name)
        script.args = 'df -i'
        script.save()
        self.assertEqual(self.scheduled_row()['schedule_hash'], before['schedule_hash'])
        publish(script, self.bob)
        response = self.client.post(f'{self.jobs}{job.pk}/resume-schedule/', {
            'schedule_hash': before['schedule_hash'],
        }, format='json')
        self.assertEqual(response.status_code, 409, response.data)
        job.refresh_from_db()
        self.assertFalse(job.is_periodic)
