from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from io import StringIO
from unittest.mock import patch

from django.test import override_settings

from assets.models import PlatformAutomation
from ops.const import Types
from ops.parameters import SECRET_MASK
from ops.revisions import publish
from ops.models import Script, JobTemplate, JobExecution, Project
from workspaces.const import WorkspaceRole, WorkspaceType
from workspaces.models import Workspace, WorkspaceAssetGrant, WorkspaceMember
from workspaces.tests.test_asset import WorkspaceAssetTestCase
from users.models import User

ADHOC_PERMS = ('ops.view_script', 'ops.add_script', 'ops.change_script', 'ops.delete_script')
JOB_PERMS = (
    'ops.view_jobtemplate', 'ops.add_jobtemplate', 'ops.change_jobtemplate', 'ops.delete_jobtemplate',
    'ops.view_jobexecution', 'ops.add_jobexecution',
)


class WorkspaceScopeTestCase(WorkspaceAssetTestCase):
    """alice: team owner, bob: team maintainer (from the asset tests), carol: not a member."""

    def setUp(self) -> None:
        super().setUp()
        self.dave = self.create_user('ws-dave')
        WorkspaceMember.objects.create(workspace=self.team, user=self.dave, role=WorkspaceRole.operator)
        self.erin = self.create_user('ws-erin')
        WorkspaceMember.objects.create(workspace=self.team, user=self.erin, role=WorkspaceRole.viewer)
        self.enterContext(redirect_stdout(StringIO()))

    def use(self, user: User, workspace: Workspace | None = None, perms: tuple[str, ...] = ()) -> None:
        self.login(user, *perms)
        headers = {'HTTP_X_JMS_ORG': str(self.org.id)}
        if workspace is not None:
            headers['HTTP_X_JMS_WORKSPACE'] = str(workspace.id)
        self.client.credentials(**headers)

    def make_job(self, creator: User, workspace: Workspace | None, **kwargs) -> JobTemplate:
        data = {
            'name': 'uptime', 'type': Types.adhoc, 'module': 'shell', 'args': 'uptime',
            'runas': 'ops', 'runas_policy': 'skip', 'creator': creator, 'workspace': workspace,
        }
        data.update(kwargs)
        job = JobTemplate.objects.create(**data)
        job.assets.set([self.web])
        if job.is_revisioned:
            publish(job, creator)
        return job


class AdHocScopeTests(WorkspaceScopeTestCase):
    url = '/api/v1/ops/scripts/'

    def test_templates_are_created_in_the_request_workspace(self) -> None:
        self.use(self.alice, self.team, ADHOC_PERMS)
        response = self.client.post(self.url, {'name': 'check', 'args': 'df -h'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['workspace_id'], str(self.team.id))
        self.assertEqual(Script.objects.get(id=response.data['id']).workspace, self.team)

        # Without a workspace header the personal workspace is used.
        self.use(self.alice, perms=ADHOC_PERMS)
        response = self.client.post(self.url, {'name': 'check', 'args': 'df -h'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        personal = Workspace.objects.get(user=self.alice)
        self.assertEqual(Script.objects.get(id=response.data['id']).workspace, personal)

    def test_names_are_unique_within_a_workspace(self) -> None:
        Script.objects.create(name='check', args='df', creator=self.bob, workspace=self.team)
        self.use(self.alice, self.team, ADHOC_PERMS)
        response = self.client.post(self.url, {'name': 'check', 'args': 'df -h'}, format='json')
        self.assertEqual(response.status_code, 400, response.data)

    def test_members_see_team_templates_by_role(self) -> None:
        adhoc = Script.objects.create(name='check', args='df', creator=self.alice, workspace=self.team)
        detail = f'{self.url}{adhoc.id}/'

        self.use(self.erin, self.team, ADHOC_PERMS)
        self.assertEqual([a['id'] for a in self.client.get(self.url).data], [str(adhoc.id)])
        self.assertEqual(self.client.patch(detail, {'args': 'rm'}, format='json').status_code, 403)
        self.assertEqual(self.client.post(self.url, {'name': 'x', 'args': 'id'}, format='json').status_code, 403)

        self.use(self.bob, self.team, ADHOC_PERMS)
        response = self.client.patch(detail, {'args': 'df -h'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        adhoc.refresh_from_db()
        self.assertEqual(adhoc.creator, self.alice)

        self.use(self.carol, self.team, ADHOC_PERMS)
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_personal_workspace_shows_own_unmigrated_templates(self) -> None:
        team = Script.objects.create(name='team', args='id', creator=self.alice, workspace=self.team)
        mine = Script.objects.create(name='mine', args='id', creator=self.alice)
        # Templates of other users without a workspace stay theirs; sharing goes through the market.
        public = Script.objects.create(name='public', args='id', creator=self.carol)

        self.use(self.alice, perms=ADHOC_PERMS)
        ids = {a['id'] for a in self.client.get(self.url).data}
        self.assertEqual(ids, {str(mine.id)})
        self.assertNotIn(str(team.id), ids)
        response = self.client.get(f'{self.url}{public.id}/')
        self.assertEqual(response.status_code, 404)


class PlaybookScopeTests(WorkspaceScopeTestCase):
    url = '/api/v1/ops/projects/'

    def test_playbooks_are_scoped_by_workspace(self) -> None:
        team = Project.objects.create(name='deploy', creator=self.alice, workspace=self.team)
        Project.objects.create(name='mine', creator=self.alice)
        self.use(self.dave, self.team, ('ops.view_project', 'ops.change_project'))
        self.assertEqual([p['id'] for p in self.client.get(self.url).data], [str(team.id)])
        file_url = f'/api/v1/ops/project/{team.id}/file/'
        self.assertEqual(self.client.post(file_url, {'name': 'x.yml'}, format='json').status_code, 404)


@override_settings(SECURITY_COMMAND_EXECUTION=True)
class JobScopeTests(WorkspaceScopeTestCase):
    url = '/api/v1/ops/job-templates/'
    executions_url = '/api/v1/ops/job-executions/'

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch('ops.api.job.run_ops_job_execution'))
        WorkspaceAssetGrant.objects.create(workspace=self.team, asset=self.web, accounts=['ops'])

    def job_data(self, **kwargs) -> dict:
        data = {
            'name': 'uptime', 'type': 'adhoc', 'module': 'shell', 'args': 'uptime',
            'assets': [str(self.web.id)], 'runas': 'ops', 'runas_policy': 'skip', 'is_periodic': False,
        }
        data.update(kwargs)
        return data

    def test_name_suggestions_are_scoped_to_the_workspace_after_renaming(self) -> None:
        self.make_job(self.bob, self.team, name='team')
        self.make_job(self.bob, None, name='personal')
        for model in (Script, Project):
            model.objects.create(name='team', creator=self.bob, workspace=self.team)
            model.objects.create(name='personal', creator=self.bob)

        self.use(self.bob, self.team, JOB_PERMS + ADHOC_PERMS + ('ops.view_project',))
        for path in ('job-templates', 'scripts', 'projects'):
            with self.subTest(path=path):
                response = self.client.get(f'/api/v1/ops/{path}/', {'name_options': 'name'})
                self.assertEqual(response.data, {'results': [{'name': 'team'}]})

    def test_joined_scope_is_list_only_and_respects_membership(self) -> None:
        team = self.make_job(self.alice, self.team, name='team')
        mine = self.make_job(self.bob, Workspace.objects.get_or_create_personal(self.bob), name='mine')
        other = self.make_job(self.carol, Workspace.objects.get_or_create_personal(self.carol), name='private')
        self.make_job(self.bob, None, name='legacy')
        for job in (team, mine, other):
            job.create_execution(job.creator)
        self.use(self.bob, perms=JOB_PERMS)
        query = {'workspace_scope': 'joined'}
        rows = self.client.get(self.url, query).data
        self.assertEqual({row['name'] for row in rows}, {'team', 'mine', 'legacy'})
        self.assertEqual(self.client.get(self.url, {**query, 'limit': 1}).data['count'], 3)
        runs = self.client.get(self.executions_url, query).data
        self.assertEqual({str(row['workspace_id']) for row in runs}, {str(self.team.pk), str(mine.workspace_id)})
        url = f'{self.url}{team.id}/?workspace_scope=joined'
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.patch(url, {'name': 'no'}, format='json').status_code, 404)
        self.use(self.carol, perms=JOB_PERMS)
        self.assertEqual([r['name'] for r in self.client.get(self.url, query).data], ['private'])
        self.assertEqual(len(self.client.get(self.executions_url, query).data), 1)

    def test_favorites_are_private_and_follow_team_access(self) -> None:
        team = self.make_job(self.alice, self.team)
        url = f'{self.url}{team.pk}/favorite/'
        self.use(self.erin, self.team, ('ops.view_jobtemplate',))
        for _ in range(2):
            result = self.client.post(url, {'favorite': True}, format='json')
            self.assertEqual(result.status_code, 200, result.data)
        query = {'workspace_scope': 'joined', 'favorites': '1'}
        self.assertTrue(self.client.get(self.url, query).data[0]['is_favorite'])
        page = self.client.get(self.url, {**query, 'limit': 1}).data
        self.assertTrue(page['results'][0]['is_favorite'])
        self.use(self.bob, self.team, JOB_PERMS)
        self.assertEqual(self.client.get(self.url, query).data, [])
        self.use(self.erin, self.team, JOB_PERMS)
        self.client.post(url, {'favorite': False}, format='json')
        self.assertEqual(self.client.get(self.url, query).data, [])
        self.client.post(url, {'favorite': True}, format='json')
        WorkspaceMember.objects.filter(workspace=self.team, user=self.erin).delete()
        self.use(self.erin, perms=JOB_PERMS)
        self.assertEqual(self.client.get(self.url, query).data, [])
        self.assertEqual(self.client.post(url, {'favorite': True}, format='json').status_code, 404)

    def test_recent_jobs_use_my_last_execution_before_pagination(self) -> None:
        first = self.make_job(self.alice, self.team, name='A')
        second = self.make_job(self.alice, self.team, name='Z')
        self.make_job(self.alice, self.team, name='never').create_execution(self.alice)
        own = first.create_execution(self.bob)
        JobExecution.objects.filter(pk=own.pk).update(status='failed')
        second.create_execution(self.bob)
        second.create_execution(self.bob)
        first.create_execution(self.alice)
        first.create_execution(self.alice, run_options={'check': True})
        self.use(self.bob, perms=JOB_PERMS)
        rows = self.client.get(self.url, {'workspace_scope': 'joined', 'recent': '1'}).data
        self.assertEqual([row['name'] for row in rows], ['Z', 'A'])
        self.assertTrue(all(row['last_used'] for row in rows))
        self.assertEqual(rows[1]['last_status']['value'], 'failed')
        page = self.client.get(self.url, {
            'workspace_scope': 'joined', 'recent': '1', 'limit': 1, 'offset': 1,
        }).data
        row = page['results'][0]
        self.assertEqual(row['name'], 'A')
        self.assertEqual(row['last_used'], rows[1]['last_used'])
        self.assertEqual(row['last_status']['value'], 'failed')
        self.assertEqual(row['last_normal_status'], row['last_status'])
        self.assertIsNone(row['last_check_status'])

    def test_schedule_list_uses_beat_cursor_and_keeps_paused_jobs(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS)
        job = self.make_job(self.bob, self.team, name='active', is_periodic=True, interval=12)
        cron = self.make_job(self.bob, self.team, name='daily', is_periodic=True, interval=None, crontab='30 8 * * *')
        self.make_job(self.bob, self.team, name='paused', schedule_paused_reason='Paused')
        self.make_job(self.bob, self.team, name='manual')
        task = job.schedule
        assert task is not None and task.last_run_at is not None
        expected = task.last_run_at + timedelta(hours=12)
        daily_task = cron.schedule
        assert daily_task is not None and daily_task.crontab is not None
        for query in ({'scheduled': 'true'}, {'scheduled': 'true', 'workspace_scope': 'joined', 'limit': 10}):
            data = self.client.get(self.url, query).json()
            rows = data if isinstance(data, list) else data['results']
            times = {row['name']: row['next_run'] for row in rows}
            self.assertEqual(set(times), {'active', 'daily', 'paused'})
            self.assertIsNone(times['paused'])
            daily = datetime.fromisoformat(times['daily']).astimezone(daily_task.crontab.timezone)
            self.assertEqual((daily.hour, daily.minute, daily.second), (8, 30, 0))
            self.assertAlmostEqual((datetime.fromisoformat(times['active']) - expected).total_seconds(), 0, delta=1)

    def test_schedule_preview_uses_beat_cursor_only_for_unchanged_interval(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS)
        job = self.make_job(self.bob, self.team, is_periodic=True, interval=12)
        task = job.schedule
        assert task is not None
        now = datetime(2026, 1, 3, 10, tzinfo=UTC)
        task.last_run_at = now - timedelta(hours=3)
        task.save()
        url = self.url + 'preview-schedule/'
        with patch('ops.api.job.timezone.localtime', return_value=now):
            for hours, remaining in [(12, 9), (24, 24)]:
                response = self.client.post(url, {'job': str(job.id), 'interval': hours}, format='json')
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(datetime.fromisoformat(response.data['next_run']), now + timedelta(hours=remaining))
        task.refresh_from_db()
        self.assertEqual(task.last_run_at, now - timedelta(hours=3))
        self.use(self.bob, perms=JOB_PERMS)
        self.assertEqual(self.client.post(url, {'job': str(job.id), 'interval': 12}, format='json').status_code, 404)

    def test_preview_validates_schedule_and_uses_request_timezone(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS)
        url = self.url + 'preview-schedule/'
        for data in [{}, {'interval': 0}, {'crontab': '* * * * *'}, {'crontab': 'bad'}]:
            self.assertEqual(self.client.post(url, data, format='json').status_code, 400)
        response = self.client.post(url, {'crontab': '30 8 * * *'}, format='json', HTTP_X_TZ='Asia/Shanghai')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['timezone'], 'Asia/Shanghai')
        due = datetime.fromisoformat(response.data['next_run']).astimezone(UTC)
        self.assertEqual((due.hour, due.minute), (0, 30))
        self.assertFalse(JobTemplate.objects.exists())
        self.use(self.erin, self.team, JOB_PERMS)
        self.assertEqual(self.client.post(url, {'interval': 1}, format='json').status_code, 403)

    def test_schedules_filter_all_joined_workspaces(self) -> None:
        mine = self.make_job(self.bob, Workspace.objects.get_or_create_personal(self.bob), name='mine')
        team = self.make_job(self.alice, self.team, name='team')
        self.make_job(self.alice, self.team, name='manual')
        JobTemplate.objects.filter(pk__in=[team.pk, mine.pk]).update(is_periodic=True)
        self.use(self.bob, self.team, JOB_PERMS)
        query = {'workspace_scope': 'joined', 'is_periodic': 'true'}
        rows = self.client.get(self.url, query).data
        self.assertEqual({row['name'] for row in rows}, {'mine', 'team'})
        self.assertEqual([row['name'] for row in self.client.get(self.url, {'is_periodic': 'true'}).data], ['team'])

    def test_job_list_filters_execution_source_before_pagination(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS)
        script = Script.objects.create(name='check', module='shell', args='id', creator=self.bob, workspace=self.team)
        self.make_job(self.bob, self.team, name='command')
        self.make_job(self.bob, self.team, name='reference', script=script)
        self.make_job(self.bob, self.team, name='project', type=Types.playbook)
        self.make_job(self.bob, self.team, name='quick', instant=True)
        self.make_job(self.bob, Workspace.objects.get_or_create_personal(self.bob), name='personal')
        self.assertEqual(len(self.client.get(self.url).data), 3)
        for source, name in [('inline', 'command'), ('script', 'reference'), ('playbook', 'project')]:
            response = self.client.get(self.url, {'execution_source': source, 'limit': 1})
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['count'], 1)
            self.assertEqual(response.data['results'][0]['name'], name)
        references = self.client.get(self.url, {'execution_source': 'project'}).data
        self.assertCountEqual([row['name'] for row in references], ['reference', 'project'])
        self.assertEqual(len(self.client.get(self.url, {'type': 'adhoc'}).data), 2)
        self.assertEqual(self.client.get(self.url, {'execution_source': 'unknown'}).status_code, 400)

    def test_filter_tracks_execution_source_changes_on_a_single_job(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS)
        script = Script.objects.create(name='check', module='shell', args='id', creator=self.bob, workspace=self.team)
        project = Project.objects.create(name='deploy', creator=self.bob, workspace=self.team)
        data = self.job_data(type='playbook', args='', project=str(project.pk), script=None, chdir='')
        response = self.client.post(self.url, data, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        url = f"{self.url}{response.data['id']}/"
        for source, payload in [
            ('script', {'type': 'adhoc', 'script': str(script.pk), 'project': None, 'project_revision': None,
                        'playbook_entry': '', 'args': ''}),
            ('inline', {'type': 'adhoc', 'script': None, 'script_revision': None, 'args': 'uptime'}),
        ]:
            response = self.client.patch(url, payload, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            result = self.client.get(self.url, {'execution_source': source}).data
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0]['id'], response.data['id'])
            self.assertIsNone(result[0]['project'])
            self.assertEqual(bool(result[0]['script']), source == 'script')

    def test_jobs_are_shared_in_the_team_workspace(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS)
        response = self.client.post(self.url, self.job_data(), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        job = JobTemplate.objects.get(id=response.data['id'])
        self.assertEqual((job.workspace, job.creator), (self.team, self.bob))

        # An operator sees and runs the job, but cannot change it.
        self.use(self.dave, self.team, JOB_PERMS)
        self.assertEqual([j['id'] for j in self.client.get(self.url).data], [str(job.id)])
        response = self.client.post(self.executions_url, {'job': str(job.id)}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.client.patch(f'{self.url}{job.id}/', {'args': 'id'}, format='json').status_code, 403)
        self.assertEqual(self.client.post(self.url, self.job_data(name='x'), format='json').status_code, 403)

        # The owner edits the job without becoming its creator.
        self.use(self.alice, self.team, JOB_PERMS)
        response = self.client.patch(f'{self.url}{job.id}/', {'args': 'id'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        job.refresh_from_db()
        self.assertEqual((job.args, job.creator), ('id', self.bob))

        # Viewers cannot run.
        self.use(self.erin, self.team, JOB_PERMS)
        response = self.client.post(self.executions_url, {'job': str(job.id)}, format='json')
        self.assertEqual(response.status_code, 403, response.data)
        response = self.client.delete(f'{self.url}?id={job.id}')
        self.assertEqual(response.status_code, 403)
        self.assertTrue(JobTemplate.objects.filter(id=job.id).exists())

    def test_personal_jobs_stay_private(self) -> None:
        personal = Workspace.objects.get_or_create_personal(self.alice)
        mine = self.make_job(self.alice, personal)
        legacy = self.make_job(self.alice, None, name='legacy')
        team = self.make_job(self.alice, self.team, name='team')
        self.make_job(self.bob, None, name='other')

        self.use(self.alice, perms=JOB_PERMS)
        ids = {j['id'] for j in self.client.get(self.url).data}
        self.assertEqual(ids, {str(mine.id), str(legacy.id)})
        self.assertNotIn(str(team.id), ids)

        self.use(self.bob, perms=JOB_PERMS)
        response = self.client.post(self.executions_url, {'job': str(mine.id)}, format='json')
        self.assertEqual(response.status_code, 400, response.data)

    def test_quick_runs_need_edit_role_unless_operators_are_allowed(self) -> None:
        data = self.job_data(name='', instant=True)
        self.use(self.dave, self.team, JOB_PERMS)
        self.assertEqual(self.client.post(self.url, data, format='json').status_code, 403)

        self.team.settings = {'ops': {'allow_operator_quick_run': True}}
        self.team.save()
        response = self.client.post(self.url, data, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        execution = JobExecution.objects.get(id=response.data['task_id'])
        self.assertEqual((execution.job_template.workspace, execution.creator), (self.team, self.dave))

    def test_quick_commands_only_store_declared_parameters(self) -> None:
        self.use(self.alice, self.team, JOB_PERMS)
        data = self.job_data(instant=True, args='pwd', parameters={'previous': 'leftover'})
        response = self.client.post(self.url, data, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        execution = JobExecution.objects.get(id=response.data['task_id'])
        self.assertEqual(execution.parameters, {})

        data['variable'] = [{'name': 'Token', 'var_name': 'token', 'type': 'secret', 'required': True}]
        data['parameters']['token'] = 'current'
        response = self.client.post(self.url, data, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        execution = JobExecution.objects.get(id=response.data['task_id'])
        self.assertEqual(execution.parameters, {'jms_token': SECRET_MASK})
        self.assertEqual(execution.secret_parameters, {'jms_token': 'current'})

    def test_quick_command_reruns_drop_undeclared_values(self) -> None:
        self.use(self.alice, self.team, JOB_PERMS)
        job = self.make_job(self.alice, self.team, instant=True)
        response = self.client.post(self.executions_url, {
            'job': str(job.id), 'parameters': {'previous': 'leftover'},
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        execution = JobExecution.objects.get(id=response.data['task_id'])
        self.assertEqual(execution.parameters, {})

        # Simulate a historical record created before quick inputs were filtered.
        execution.parameters = {'jms_previous': 'leftover'}
        execution.status = 'failed'
        execution.save()
        response = self.client.post(f'{self.executions_url}{execution.id}/retry/', {'scope': 'all'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(JobExecution.objects.get(id=response.data['id']).parameters, {})

    def test_legacy_quick_commands_and_saved_jobs_keep_extra_parameters(self) -> None:
        self.use(self.alice, self.team, JOB_PERMS)
        for url, instant in [('/api/v1/ops/jobs/', True), (self.url, False)]:
            with self.subTest(url=url):
                data = self.job_data(instant=instant, run_after_save=True, parameters={'path': 'demo'})
                response = self.client.post(url, data, format='json')
                self.assertEqual(response.status_code, 201, response.data)
                execution = JobExecution.objects.get(id=response.data['task_id'])
                self.assertEqual(execution.parameters, {'jms_path': 'demo'})

    def test_team_jobs_only_use_team_playbooks(self) -> None:
        personal = Project.objects.create(name='mine', creator=self.alice)
        team = Project.objects.create(name='deploy', creator=self.alice, workspace=self.team)
        self.use(self.alice, self.team, JOB_PERMS)
        data = self.job_data(type='playbook', args='', playbook=str(personal.id))
        response = self.client.post(self.url, data, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('playbook', response.data)

        data['playbook'] = str(team.id)
        response = self.client.post(self.url, data, format='json')
        self.assertEqual(response.status_code, 201, response.data)

    def test_execution_search_matches_job_name_and_command_in_joined_workspaces(self) -> None:
        run = self.make_job(self.alice, self.team, name='Nightly audit', args='hostname').create_execution()
        self.make_job(self.alice, self.team, name='Disk usage', args='df -h').create_execution()
        private = Workspace.objects.get_or_create_personal(self.carol)
        self.make_job(self.carol, private, name='Private audit', args='hostname').create_execution()

        self.use(self.bob, perms=JOB_PERMS)
        for term in ('audit', 'hostname'):
            with self.subTest(search=term):
                rows = self.client.get(self.executions_url, {'workspace_scope': 'joined', 'search': term}).data
                self.assertEqual([row['id'] for row in rows], [str(run.id)])

    def test_executions_are_visible_in_the_workspace(self) -> None:
        job = self.make_job(self.bob, self.team)
        execution = job.create_execution(creator=self.bob)
        personal_job = self.make_job(self.dave, Workspace.objects.get_or_create_personal(self.dave), name='own')
        own = personal_job.create_execution(creator=self.dave)

        self.use(self.dave, self.team, JOB_PERMS)
        self.assertEqual([e['id'] for e in self.client.get(self.executions_url).data], [str(execution.id)])
        detail = self.client.get(f'/api/v1/ops/job-execution/task-detail/{execution.id}/')
        self.assertEqual(detail.status_code, 200, detail.data)

        self.use(self.dave, perms=JOB_PERMS)
        self.assertEqual([e['id'] for e in self.client.get(self.executions_url).data], [str(own.id)])

        self.use(self.carol, perms=JOB_PERMS)
        detail = self.client.get(f'/api/v1/ops/job-execution/task-detail/{execution.id}/')
        self.assertEqual(detail.status_code, 404)

    def test_queued_stop_prevents_start_and_late_callbacks_do_not_change_the_result(self) -> None:
        from ops.ansible.callback import DefaultCallback
        from ops.job_execution import run_existing_execution

        job = self.make_job(self.bob, self.team)
        execution = job.create_execution(creator=self.bob)
        self.use(self.bob, self.team, JOB_PERMS)
        url = f'{self.executions_url}stop/'
        with patch('ops.api.job.AsyncResult') as task, self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url, {'task_id': str(execution.id)}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        task.return_value.revoke.assert_called_once_with()
        execution.refresh_from_db()
        finished = execution.date_finished
        self.assertIsNotNone(finished)
        with patch.object(JobExecution, 'before_start') as before:
            run_existing_execution(execution.id)
            before.assert_not_called()
        for status in ('canceled', 'success'):
            callback = DefaultCallback()
            callback.status = status
            execution.set_result(callback)
        execution.refresh_from_db()
        self.assertTrue(execution.is_finished)
        self.assertEqual(execution.status, 'failed')
        self.assertIsNone(execution.date_start)
        self.assertTrue(execution.summary['cancelled'])
        self.assertEqual(execution.date_finished, finished)
        self.assertEqual(execution.summary['error'], 'Job stop by "user cancel"')

    def test_stopping_a_finished_run_is_a_noop(self) -> None:
        from ops.ansible.callback import DefaultCallback

        job = self.make_job(self.bob, self.team)
        execution = job.create_execution(creator=self.bob)
        callback = DefaultCallback()
        callback.status = 'success'
        execution.set_result(callback)
        self.use(self.bob, self.team, JOB_PERMS)
        with patch.object(JobExecution, 'stop') as stop:
            response = self.client.post(
                f'{self.executions_url}stop/', {'task_id': str(execution.id)}, format='json',
            )
            self.assertEqual(response.status_code, 200, response.data)
            stop.assert_not_called()
        execution.refresh_from_db()
        self.assertTrue(execution.is_success)

    def test_stopping_during_preparation_skips_the_runner_and_removes_inventory(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import Mock

        job = self.make_job(self.bob, self.team)
        execution = job.create_execution(creator=self.bob)
        runner = Mock()

        def prepare() -> Mock:
            inventory = Path(execution.inventory_path)
            inventory.parent.mkdir(parents=True)
            inventory.write_text('{}')
            execution.stop()
            execution.summary = {'excludes': {}}
            execution._save_progress()
            return runner

        with TemporaryDirectory() as root, override_settings(ANSIBLE_DIR=root), \
                patch.object(execution, 'before_start'), patch.object(execution, 'get_runner', side_effect=prepare), \
                patch('assets.automations.base.manager.SSHTunnelManager'), patch('ops.models.job.TaskLogCallback'):
            execution.start()
            runner.run.assert_not_called()
            self.assertFalse(Path(execution.inventory_path).exists())
        execution.refresh_from_db()
        self.assertTrue(execution.summary['cancelled'])
        self.assertTrue(execution.is_finished)

    def test_manual_delivery_can_only_claim_an_execution_once(self) -> None:
        from ops.job_execution import run_existing_execution

        job = self.make_job(self.bob, self.team)
        execution = job.create_execution(creator=self.bob)
        with patch.object(JobExecution, 'before_start', side_effect=RuntimeError('setup failed')) as before:
            with patch.object(JobExecution, 'set_error'):
                stale = JobExecution.objects.get(pk=execution.pk)
                run_existing_execution(execution.id)
                stale.start()
                run_existing_execution(execution.id)
            before.assert_called_once()

    def test_stopping_others_executions_needs_the_stop_role(self) -> None:
        job = self.make_job(self.bob, self.team)
        execution = job.create_execution(creator=self.bob)
        JobExecution.objects.filter(id=execution.id).update(task_id=execution.id)
        url = f'{self.executions_url}stop/'

        with patch('ops.api.job.app') as celery_app, patch.object(JobExecution, 'stop') as stop:
            celery_app.control.inspect.return_value.registered.return_value = {}
            self.use(self.dave, self.team, JOB_PERMS)
            response = self.client.post(url, {'task_id': str(execution.id)}, format='json')
            self.assertEqual(response.status_code, 400, response.data)
            stop.assert_not_called()

            self.use(self.alice, self.team, JOB_PERMS)
            response = self.client.post(url, {'task_id': str(execution.id)}, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            stop.assert_called_once()


class WorkspacePoolHelpersTests(WorkspaceScopeTestCase):
    def setUp(self) -> None:
        super().setUp()
        PlatformAutomation.objects.update_or_create(platform=self.platform, defaults={'ansible_enabled': True})
        self.platform.refresh_from_db()
        WorkspaceAssetGrant.objects.create(workspace=self.team, asset=self.web, accounts=['ops'])
        WorkspaceAssetGrant.objects.create(workspace=self.team, asset=self.db, accounts=['@ALL'], actions=3)

    def test_pool_assets_list_granted_assets_and_accounts(self) -> None:
        self.use(self.dave, self.team)
        response = self.client.get('/api/v1/workspaces/pool-assets/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            {a['name']: a['accounts'] for a in response.data},
            {'pool-web': ['ops'], 'pool-db': ['@ALL']},
        )
        response = self.client.get('/api/v1/workspaces/pool-assets/?action=upload')
        self.assertEqual([a['name'] for a in response.data], ['pool-db'])

    def test_username_hints_use_the_pool(self) -> None:
        self.use(self.dave, self.team)
        data = {'assets': [str(self.web.id), str(self.db.id), str(self.secret.id)]}
        response = self.client.post('/api/v1/ops/username-hints/', data, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual({h['username']: h['total'] for h in response.data}, {'ops': 2, 'root': 1})

    def test_classified_hosts_use_the_pool(self) -> None:
        self.use(self.dave, self.team)
        data = {'assets': [str(self.web.id), str(self.secret.id)], 'runas': 'ops', 'runas_policy': 'skip'}
        with patch('ops.api.job.os.makedirs'):
            response = self.client.post('/api/v1/ops/classified-hosts/', data, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([h['name'] for h in response.data['runnable']], ['pool-web'])
        self.assertEqual([h['name'] for h in response.data['error']], ['pool-secret'])


class WorkspaceLifecycleTests(WorkspaceScopeTestCase):
    def test_deleting_a_team_workspace_removes_its_jobs_and_schedules(self) -> None:
        job = self.make_job(self.alice, self.team)
        JobTemplate.objects.filter(id=job.id).update(is_periodic=True)
        with patch('ops.celery.utils.delete_celery_periodic_task') as delete_task:
            self.team.delete()
        delete_task.assert_called_once_with(job.get_register_task()[0])
        self.assertFalse(JobTemplate.objects.filter(id=job.id).exists())

    def test_owner_updates_workspace_settings(self) -> None:
        self.team.settings = {'unknown': 1}
        self.team.save()
        self.use(self.alice)
        response = self.client.patch(
            f'/api/v1/workspaces/my-workspaces/{self.team.id}/',
            {'settings': {'ops': {'allow_operator_quick_run': True}}}, format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['settings'], {'ops': {'allow_operator_quick_run': True}})
        self.team.refresh_from_db()
        self.assertEqual(self.team.settings, {'unknown': 1, 'ops': {'allow_operator_quick_run': True}})

    def test_capabilities_report_quick_run(self) -> None:
        url = '/api/v1/workspaces/my-workspaces/'
        self.use(self.dave)
        team = next(w for w in self.client.get(url).json() if w['id'] == str(self.team.id))
        self.assertEqual(team['capabilities'], {'ops': {'quick_run': False}})
        personal = next(w for w in self.client.get(url).json() if w['type']['value'] == 'personal')
        self.assertEqual(personal['capabilities'], {'ops': {'quick_run': True}})

        self.team.settings = {'ops': {'allow_operator_quick_run': True}}
        self.team.save()
        team = next(w for w in self.client.get(url).json() if w['id'] == str(self.team.id))
        self.assertEqual(team['capabilities'], {'ops': {'quick_run': True}})

    def test_team_workspace_type_constant(self) -> None:
        self.assertEqual(self.team.type, WorkspaceType.team)


class ProjectCatalogTests(WorkspaceScopeTestCase):
    url = '/api/v1/ops/projects/catalog/'

    def test_mixed_page_permissions_and_lookup(self) -> None:
        script = Script.objects.create(name='alpha', creator=self.bob, workspace=self.team, args='private')
        project = Project.objects.create(name='beta', kind='script', creator=self.bob, workspace=self.team)
        Project.objects.create(name='deploy', creator=self.bob, workspace=self.team)
        Script.objects.create(name='mine', creator=self.alice)
        self.use(self.bob, self.team)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        for perm, expected in [('ops.view_script', ['alpha']), ('ops.view_project', ['beta', 'deploy'])]:
            self.use(self.bob, self.team, (perm,))
            result = self.client.get(self.url, {'order': 'name'})
            self.assertEqual(result.status_code, 200, result.data)
            self.assertEqual([row['name'] for row in result.data['results']], expected)
        self.use(self.bob, self.team, ('ops.view_script', 'ops.view_project'))
        metadata = self.client.options(self.url)
        self.assertEqual(metadata.status_code, 200)
        self.assertIn('kind', metadata.data['actions']['GET'])
        result = self.client.get(self.url, {'kind': 'script', 'limit': 1, 'offset': 1, 'order': 'name'})
        self.assertEqual(result.data['count'], 2)
        self.assertEqual(result.data['results'][0]['id'], str(project.pk))
        row = self.client.get(self.url, {'id': 'script:' + str(script.pk)}).data['results'][0]
        self.assertEqual(row['kind']['value'], 'script')
        self.assertEqual(row['model'], 'script')
        self.assertEqual(row['source_type']['value'], 'builtin')
        self.assertNotIn('args', row)
        self.assertEqual(self.client.get(self.url, {'search': 'bet'}).data['count'], 1)
        self.assertEqual(self.client.get(self.url, {'name__icontains': 'ph'}).data['count'], 1)
        self.assertEqual(self.client.get(self.url, {'kind__exact': 'playbook'}).data['count'], 1)
        self.assertEqual(self.client.get(self.url, {'creator': str(self.alice.pk)}).data['count'], 0)
        self.assertEqual(self.client.get(self.url, {'order': 'source_type'}).data['count'], 3)
        self.assertEqual(self.client.get(self.url, {'id': 'script:bad-id'}).status_code, 400)
        self.assertEqual(self.client.get(self.url, {'id': str(project.pk)}).data['count'], 1)
