import importlib
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.apps import apps as django_apps
from django.http import QueryDict
from django.test import override_settings

from ops.const import JobStatus, Types
from ops.models import JobExecution, Project, ResourceRevision, Script, Variable
from ops.models.revision import project_revision_dir
from ops.serializers import VariableFormDataSerializer
from ops.revisions import (
    RevisionError, content_hash, draft_content, execution_job, has_unpublished_changes, publish, revert_draft,
)
from ops.tests.test_workspace_scope import ADHOC_PERMS, JOB_PERMS, WorkspaceScopeTestCase

PROJECT_PERMS = ('ops.view_project', 'ops.add_project', 'ops.change_project')
EXECUTIONS = '/api/v1/ops/job-executions/'


def write(root: str, name: str, text: str) -> None:
    path = Path(root) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


class RevisionTestCase(WorkspaceScopeTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.data_dir = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(override_settings(DATA_DIR=self.data_dir, SECURITY_COMMAND_EXECUTION=True))
        self.enterContext(patch('ops.api.job.run_ops_job_execution'))
        self.script = Script.objects.create(
            name='disk', module='shell', args='df -h', creator=self.alice, workspace=self.team,
        )
        publish(self.script, self.alice)

    def run_api(self, job, **data):
        return self.client.post(EXECUTIONS, {'job': str(job.id), **data}, format='json')

    def start(self, job, **data) -> JobExecution:
        response = self.run_api(job, **data)
        self.assertEqual(response.status_code, 201, response.data)
        return JobExecution.objects.get(id=response.data['task_id'])


class PublishTests(RevisionTestCase):
    def test_publishing_the_same_content_creates_no_revision(self) -> None:
        revision, created = publish(self.script, self.alice, 'again')
        self.assertFalse(created)
        self.assertEqual(revision.version, 1)
        self.assertFalse(has_unpublished_changes(self.script))

        self.script.args = 'df -i'
        self.script.save()
        self.assertTrue(has_unpublished_changes(self.script))
        Variable.objects.create(name='Path', var_name='path', script=self.script, creator=self.alice)
        revision, created = publish(self.script, self.bob, 'inodes')
        self.assertTrue(created)
        self.assertEqual((revision.version, revision.changelog, revision.creator), (2, 'inodes', self.bob))
        self.assertEqual(revision.content['args'], 'df -i')
        self.assertEqual(revision.content['parameters'][0]['var_name'], 'path')
        self.script.refresh_from_db()
        self.assertEqual(self.script.latest_revision, revision)

    def test_secret_defaults_are_not_versioned(self) -> None:
        var = Variable.objects.create(name='Token', var_name='token', type='secret', script=self.script,
                                      creator=self.alice)
        publish(self.script, self.alice)
        Variable.objects.filter(id=var.id).update(secret_default='s3cret')
        self.assertFalse(has_unpublished_changes(self.script))
        self.assertNotIn('s3cret', str(self.script.latest_revision.content))

    def test_revert_draft_restores_the_revision(self) -> None:
        Variable.objects.create(name='Path', var_name='path', script=self.script, creator=self.alice)
        self.script.args = 'rm -rf /tmp/x'
        self.script.save()
        revert_draft(self.script, self.script.latest_revision, self.alice)
        self.script.refresh_from_db()
        self.assertEqual(self.script.args, 'df -h')
        self.assertFalse(Variable.objects.filter(script=self.script).exists())
        self.assertFalse(has_unpublished_changes(self.script))


class RevisionAPITests(RevisionTestCase):
    def test_publish_list_diff_and_revert(self) -> None:
        url = f'/api/v1/ops/scripts/{self.script.id}/'
        self.use(self.erin, self.team, ADHOC_PERMS)
        self.assertEqual(self.client.post(f'{url}publish/', {}, format='json').status_code, 403)
        response = self.client.get(f'{url}revisions/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([r['version'] for r in response.data], [1])

        self.use(self.bob, self.team, ADHOC_PERMS)
        response = self.client.patch(url, {'args': 'df -i'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['has_unpublished_changes'])
        self.assertEqual(response.data['latest_revision']['version'], 1)

        response = self.client.get(f'{url}diff/')
        self.assertEqual((response.data['from'], response.data['to']), ('1', 'draft'))
        self.assertEqual([f['field'] for f in response.data['fields']], ['args'])
        # Each line stays on its own, even without a final newline.
        self.assertEqual(response.data['fields'][0]['diff'].splitlines()[3:], [
            '-df -h', '\\ No newline at end of file', '+df -i', '\\ No newline at end of file',
        ])

        response = self.client.post(f'{url}publish/', {'changelog': 'inodes'}, format='json')
        self.assertEqual((response.status_code, response.data['version']), (201, 2))
        self.assertEqual(self.client.post(f'{url}publish/', {}, format='json').status_code, 200)
        response = self.client.get(f'{url}revisions/1/')
        self.assertEqual(response.data['content']['args'], 'df -h')
        response = self.client.get(f'{url}diff/?from=1&to=2')
        self.assertEqual(response.data['fields'][0]['to'], 'df -i')

        response = self.client.post(f'{url}revert-draft/', {'version': 1}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(Script.objects.get(id=self.script.id).args, 'df -h')

    def test_created_resources_start_published(self) -> None:
        self.use(self.bob, self.team, ADHOC_PERMS + JOB_PERMS)
        response = self.client.post('/api/v1/ops/scripts/', {'name': 'up', 'args': 'uptime'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Script.objects.get(id=response.data['id']).latest_revision.version, 1)
        data = {'name': 'up', 'type': Types.adhoc, 'module': 'shell', 'args': 'uptime',
                'assets': [str(self.web.id)], 'runas': 'ops', 'runas_policy': 'skip', 'is_periodic': False}
        response = self.client.post('/api/v1/ops/job-templates/', data, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['has_unpublished_changes'], False)


class RunRevisionTests(RevisionTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.job = self.make_job(self.bob, self.team, script=self.script, args='', name='disk')

    def preview_run(self) -> dict:
        self.use(self.dave, self.team, JOB_PERMS)
        self.enterContext(patch('ops.run_preview.preview_target_hosts', return_value={
            'hosts': [{'asset_id': str(self.web.pk), 'account': 'ops', 'name': 'web', 'address': 'web'}],
            'required_error': '', 'runnable': 1,
        }))
        response = self.client.post(f'/api/v1/ops/job-templates/{self.job.pk}/preview-run/', {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['versions']['template'], 1)
        return {'revision': response.data['versions']['template'], 'preview_hash': response.data['preview_hash']}

    def test_run_keeps_previewed_template_after_new_publication(self) -> None:
        choice = self.preview_run()
        self.job.script = None
        self.job.args = 'uptime'
        self.job.save()
        revision, _ = publish(self.job, self.bob)
        self.assertEqual(revision.version, 2)

        execution = self.start(self.job, **choice)
        self.assertEqual(execution.template_revision.version, 1)
        self.assertEqual(execution.current_job.args, 'df -h')

    def test_changed_script_invalidates_preview_before_parameter_validation(self) -> None:
        choice = self.preview_run()
        Variable.objects.create(name='Path', var_name='path', required=True, script=self.script, creator=self.alice)
        publish(self.script, self.alice)

        response = self.run_api(self.job, **choice)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data['code'], 'run_preview_changed')
        self.assertFalse(self.job.executions.exists())

    def test_template_runs_the_published_script_until_it_is_published_again(self) -> None:
        self.script.args = 'df -i'
        self.script.save()
        self.use(self.dave, self.team, JOB_PERMS)
        execution = self.start(self.job)
        self.assertEqual(execution.template_revision.version, 1)
        self.assertEqual(execution.script_revision.version, 1)
        self.assertEqual((execution.current_job.args, execution.material), ('df -h', 'shell:df -h'))
        self.assertFalse(execution.is_draft_run)

        publish(self.script, self.alice)
        execution = self.start(self.job)
        self.assertEqual((execution.script_revision.version, execution.current_job.args), (2, 'df -i'))

        # A pinned script revision keeps running until the template changes the pin.
        self.job.script_revision = 1
        self.job.save()
        publish(self.job, self.alice)
        execution = self.start(self.job)
        self.assertEqual((execution.template_revision.version, execution.current_job.args), (2, 'df -h'))

    def test_draft_runs_need_the_edit_role_and_are_flagged(self) -> None:
        self.script.args = 'df -i'
        self.script.save()
        self.use(self.dave, self.team, JOB_PERMS)
        response = self.run_api(self.job, draft=True)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('draft', response.data)

        self.use(self.bob, self.team, JOB_PERMS)
        execution = self.start(self.job, draft=True)
        self.assertTrue(execution.is_draft_run)
        self.assertIsNone(execution.template_revision)
        job = execution_job(execution)
        assert job is not None
        self.assertEqual(job.args, 'df -i')

    def test_queued_draft_and_retry_keep_original_inputs(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS)
        Variable.objects.create(name='Path', var_name='path', default_value='/tmp', script=self.script,
                                creator=self.alice)
        execution = self.start(self.job, draft=True)
        self.script.args = 'date'
        self.script.save()
        Variable.objects.filter(script=self.script).delete()
        self.job.assets.set([self.db])
        self.job.script = None
        self.job.args = 'uptime'
        self.job.save()
        response = self.client.post(f'{EXECUTIONS}{execution.id}/retry/', {'scope': 'all'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertNotIn('draft_snapshot', response.data)
        for pk in [execution.id, response.data['id']]:
            run = JobExecution.objects.get(pk=pk)
            self.assertEqual(run.current_job.args, 'df -h')
            self.assertEqual(run.material, 'shell:df -h')
            self.assertEqual(run.target_plan.asset_ids, [self.web.id])
            self.assertEqual(run.parameters, {'jms_path': '/tmp'})

    def test_legacy_draft_without_snapshot_cannot_retry_a_changed_script(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS)
        source = self.start(self.job, draft=True)
        source.draft_snapshot = None
        source.save(update_fields=['draft_snapshot'])
        self.script.args = 'date'
        self.script.save()
        with self.assertRaises(RevisionError):
            execution_job(JobExecution.objects.get(pk=source.pk))
        response = self.client.post(f'{EXECUTIONS}{source.id}/retry/', {'scope': 'all'}, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('revision', response.data)
        response = self.client.post(f'{EXECUTIONS}{source.id}/retry/', {'scope': 'all', 'revision': 'latest'},
                                    format='json')
        self.assertEqual(response.status_code, 201, response.data)

    def test_missing_source_revision_cannot_run_inline_args(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS)
        self.job.args = 'date'
        self.job.save()
        publish(self.job, self.bob)
        source = self.start(self.job)
        self.script.delete()
        response = self.client.post(f'{EXECUTIONS}{source.id}/retry/', {'scope': 'all'}, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('revision', response.data)
        self.assertFalse(JobExecution.objects.filter(retry_of=source).exists())

    def test_task_detail_survives_deleted_job(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS)
        execution = self.start(self.job)
        self.job.delete()
        response = self.client.get(f'/api/v1/ops/job-execution/task-detail/{execution.id}/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNone(response.data['job_id'])

    def test_runs_use_the_published_targets_and_parameters(self) -> None:
        Variable.objects.create(name='N', var_name='n', default_value='1', job_template=self.job,
                                creator=self.bob)
        self.job.assets.clear()
        self.use(self.dave, self.team, JOB_PERMS)
        execution = self.start(self.job)
        self.assertEqual(execution.parameters, {})
        assets, _nodes = execution.current_job.get_targets()
        self.assertEqual(list(assets), [self.web])
        with self.assertRaises(RuntimeError):
            execution.current_job.save()

    def test_latest_retry_asks_for_its_own_secret_parameters(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS)
        source = self.start(self.job)
        JobExecution.objects.filter(pk=source.pk).update(status=JobStatus.success)
        Variable.objects.create(name='Token', var_name='token', required=True, type='secret',
                                job_template=self.job, creator=self.bob)
        publish(self.job, self.bob)
        url = f'{EXECUTIONS}{source.pk}/'
        self.assertEqual(self.client.get(url).data['rerun']['secrets'], [])
        latest = self.client.get(url, {'rerun_revision': 'latest'})
        self.assertEqual(latest.data['rerun']['secrets'], [
            {'name': 'Token', 'var_name': 'token', 'required': True},
        ])
        response = self.client.post(url + 'retry/', {
            'scope': 'all', 'revision': 'latest', 'secrets': {'token': 'retry-value'},
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertNotIn('retry-value', str(response.content))

    def test_options_come_from_the_published_revision(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS)
        self.job.run_options = {'check': True, 'limit': ['web*']}
        self.job.save()
        publish(self.job, self.bob)
        self.job.run_options = {}
        self.job.save()
        response = self.client.get(f'/api/v1/ops/job-templates/{self.job.pk}/revisions/latest/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['content']['run_options'], {'check': True, 'limit': ['web*']})
        execution = self.start(self.job, revision=response.data['version'], run_options={'forks': 2})
        self.assertEqual(execution.run_options, {'check': True, 'limit': ['web*'], 'forks': 2})

    def test_retry_reuses_the_source_revisions_unless_asked_for_the_latest(self) -> None:
        self.use(self.dave, self.team, JOB_PERMS)
        source = self.start(self.job)
        JobExecution.objects.filter(id=source.id).update(status=JobStatus.failed)
        self.script.args = 'df -i'
        self.script.save()
        publish(self.script, self.alice)

        response = self.client.post(f'{EXECUTIONS}{source.id}/retry/', {'scope': 'all'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        retry = JobExecution.objects.get(id=response.data['id'])
        self.assertEqual((retry.script_revision.version, retry.current_job.args), (1, 'df -h'))

        response = self.client.post(f'{EXECUTIONS}{source.id}/retry/', {'scope': 'all', 'revision': 'latest'},
                                    format='json')
        retry = JobExecution.objects.get(id=response.data['id'])
        self.assertEqual((retry.script_revision.version, retry.current_job.args), (2, 'df -i'))

    def test_job_cannot_change_the_input_contract_of_a_script(self) -> None:
        Variable.objects.create(name='Path', var_name='path', required=True, script=self.script, creator=self.alice)
        publish(self.script, self.alice)
        self.use(self.bob, self.team, JOB_PERMS)
        url = f'/api/v1/ops/job-templates/{self.job.id}/'
        value = {'name': 'Mount', 'var_name': 'path', 'type': 'text', 'required': True}
        for change in ({'type': 'number'}, {'required': False}, {'rules': {'min_length': 1}}):
            response = self.client.patch(url, {'variable': [{**value, **change}]}, format='json')
            self.assertEqual(response.status_code, 400, response.data)
            self.assertIn('variable', response.data)
        response = self.client.patch(url, {'variable': [{**value, 'default_value': '/var'}]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)

    def test_templates_inherit_the_script_parameters_of_the_resolved_revision(self) -> None:
        Variable.objects.create(name='Path', var_name='path', default_value='/', script=self.script,
                                creator=self.alice)
        Variable.objects.create(name='Depth', var_name='depth', default_value='1', script=self.script,
                                creator=self.alice)
        publish(self.script, self.alice)
        self.use(self.dave, self.team, JOB_PERMS)
        execution = self.start(self.job)
        self.assertEqual(execution.parameters, {'jms_path': '/', 'jms_depth': '1'})
        # Executions name the resource of each revision, for links in the UI.
        data = self.client.get(f'{EXECUTIONS}{execution.id}/').data
        self.assertEqual(data['script_revision']['resource_id'], self.script.id)
        self.assertEqual(data['template_revision']['resource_id'], self.job.id)

        # The template's own definition of the same name replaces the inherited one.
        Variable.objects.create(name='Mount', var_name='path', default_value='/var', job_template=self.job,
                                creator=self.bob)
        Variable.objects.create(name='Unit', var_name='unit', default_value='G', job_template=self.job,
                                creator=self.bob)
        publish(self.job, self.alice)
        execution = self.start(self.job)
        self.assertEqual(execution.parameters, {'jms_path': '/var', 'jms_depth': '1', 'jms_unit': 'G'})

        request = SimpleNamespace(query_params=QueryDict(f'job={self.job.id}'))
        fields = VariableFormDataSerializer(context={'request': request}).fields
        self.assertEqual(list(fields), ['path', 'depth', 'unit'])
        self.assertEqual(fields['path'].label, 'Mount')
        # GET lists the same definitions for the run dialog, and `draft=1` the drafts.
        response = self.client.get(f'/api/v1/ops/variables/form-data/?job={self.job.id}')
        self.assertEqual([item['var_name'] for item in response.data['parameters']], ['path', 'depth', 'unit'])
        self.assertEqual(response.data['parameters'][0]['label'], 'Mount')

        # Pinned to revision 1, the script had no parameters.
        self.job.script_revision = 1
        self.job.save()
        publish(self.job, self.alice)
        execution = self.start(self.job)
        self.assertEqual(execution.parameters, {'jms_path': '/var', 'jms_unit': 'G'})
        # The run dialog asks for the parameters of the version it runs.
        url = f'/api/v1/ops/variables/form-data/?job={self.job.id}'
        names = [item['var_name'] for item in self.client.get(f'{url}&revision=2').data['parameters']]
        self.assertEqual(names, ['path', 'depth', 'unit'])
        names = [item['var_name'] for item in self.client.get(f'{url}&revision=3').data['parameters']]
        self.assertEqual(names, ['path', 'unit'])
        self.assertEqual(self.client.get(f'{url}&revision=9').status_code, 400)

    def test_inherited_secret_parameters_use_the_script_default(self) -> None:
        Variable.objects.create(name='Token', var_name='token', type='secret', script=self.script,
                                secret_default='s3cret-token', creator=self.alice)
        publish(self.script, self.alice)
        self.use(self.dave, self.team, JOB_PERMS)
        execution = self.start(self.job)
        self.assertEqual(execution.parameters, {'jms_token': '******'})
        self.assertNotIn('s3cret-token', str(execution.parameters))
        self.assertTrue(execution.secret_parameters)

        self.use(self.bob, self.team, JOB_PERMS)
        draft = self.start(self.job, draft=True)
        self.assertTrue(draft.secret_parameters)
        self.assertNotIn('s3cret-token', str(draft.draft_snapshot))

    def test_draft_runs_inherit_the_script_draft_parameters(self) -> None:
        Variable.objects.create(name='Path', var_name='path', default_value='/tmp', script=self.script,
                                creator=self.alice)
        self.use(self.bob, self.team, JOB_PERMS)
        execution = self.start(self.job, draft=True)
        self.assertEqual(execution.parameters, {'jms_path': '/tmp'})

    def test_scheduled_runs_skip_unpublished_templates(self) -> None:
        from ops.job_execution import run_scheduled_job
        self.job.latest_revision = None
        type(self.job).objects.filter(id=self.job.id).update(latest_revision=None, is_periodic=True)
        with patch('ops.job_execution._run_ops_job_execution') as run:
            run_scheduled_job(self.job.id)
        run.assert_not_called()
        self.assertFalse(JobExecution.objects.filter(job_template=self.job).exists())


class ProjectRevisionTests(RevisionTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.project = Project.objects.create(name='deploy', creator=self.alice, workspace=self.team)
        write(self.project.work_dir, 'main.yml', '- hosts: all\n  tasks: []\n')
        write(self.project.work_dir, 'roles/a/tasks/main.yml', 'one\n')
        publish(self.project, self.alice)

    def test_draft_form_uses_parameters_of_pinned_project(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS)
        var = Variable.objects.create(name='Region', var_name='region', required=True,
                                      project=self.project, creator=self.bob)
        publish(self.project, self.bob)
        job = self.make_job(self.bob, self.team, type=Types.playbook, args='', project=self.project,
                            project_revision=2)
        var.delete()
        url = f'/api/v1/ops/variables/form-data/?job={job.id}&draft=1'
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([v['var_name'] for v in response.data['parameters']], ['region'])
        execution = self.start(job, draft=True, parameters={'region': 'west'})
        self.assertEqual(execution.parameters, {'jms_region': 'west'})

    def test_draft_refuses_changed_files_and_honors_pinned_projects(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS)
        job = self.make_job(self.bob, self.team, type=Types.playbook, args='', project=self.project)
        execution = self.start(job, draft=True)
        write(self.project.work_dir, 'main.yml', '- hosts: localhost\n')
        with self.assertRaises(RevisionError):
            execution.before_start()

        job.project_revision = 1
        job.save()
        pinned = self.start(job, draft=True)
        self.assertEqual(pinned.current_job.project.work_dir, project_revision_dir(self.project.id, 1))

    def test_runs_use_the_snapshot_and_diff_lists_changed_files(self) -> None:
        snapshot = project_revision_dir(self.project.id, 1)
        self.assertEqual(Path(snapshot, 'roles/a/tasks/main.yml').read_text(), 'one\n')
        write(self.project.work_dir, 'roles/a/tasks/main.yml', 'two\n')
        write(self.project.work_dir, 'extra.yml', 'x\n')
        self.assertTrue(has_unpublished_changes(self.project))

        job = self.make_job(self.bob, self.team, type=Types.playbook, args='', project=self.project, name='p')
        self.use(self.dave, self.team, JOB_PERMS)
        execution = self.start(job)
        self.assertEqual(execution.project_revision.version, 1)
        self.assertEqual(execution.current_job.project.work_dir, snapshot)

        self.use(self.bob, self.team, PROJECT_PERMS)
        response = self.client.get(f'/api/v1/ops/projects/{self.project.id}/diff/')
        self.assertEqual(response.status_code, 200, response.data)
        files = {f['path']: f for f in response.data['files']}
        self.assertEqual({p: f['status'] for p, f in files.items()},
                         {'extra.yml': 'added', 'roles/a/tasks/main.yml': 'modified'})
        self.assertIn('+two', files['roles/a/tasks/main.yml']['diff'])

        revision, created = publish(self.project, self.bob)
        self.assertTrue(created)
        # Unchanged files are shared with the previous snapshot.
        self.assertEqual(os.stat(Path(snapshot, 'main.yml')).st_ino,
                         os.stat(Path(revision.snapshot_dir, 'main.yml')).st_ino)

        response = self.client.post(f'/api/v1/ops/projects/{self.project.id}/revert-draft/', {'version': 1},
                                    format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(os.path.exists(os.path.join(self.project.work_dir, 'extra.yml')))
        self.assertEqual(Path(self.project.work_dir, 'roles/a/tasks/main.yml').read_text(), 'one\n')

    def test_symlinks_cannot_be_published(self) -> None:
        os.symlink('/etc/passwd', os.path.join(self.project.work_dir, 'passwd'))
        response_error = None
        try:
            publish(self.project, self.alice)
        except Exception as e:
            response_error = e
        self.assertIsNotNone(response_error)
        self.assertEqual(self.project.latest_revision.version, 1)

    def test_deleting_the_project_removes_its_revisions(self) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            self.project.delete()
        self.assertFalse(ResourceRevision.objects.filter(resource_id=self.project.id).exists())
        self.assertFalse(os.path.exists(project_revision_dir(self.project.id, 1)))


class RevisionMigrationTests(RevisionTestCase):
    def test_backfill_keeps_team_execution_history_after_template_deletion(self) -> None:
        migration = importlib.import_module('ops.migrations.0015_migrate_resources')
        job = self.make_job(self.bob, self.team)
        execution = job.create_execution(self.bob)
        JobExecution.objects.filter(pk=execution.pk).update(workspace_id=None)
        orphan = JobExecution.objects.create(job_template=None, creator=self.bob, org_id=self.org.id)
        migration.backfill_workspace(django_apps, SimpleNamespace(connection=SimpleNamespace(alias='default')))
        job.delete()
        execution.refresh_from_db()
        orphan.refresh_from_db()
        self.assertEqual(execution.workspace_id, self.team.pk)
        self.assertIsNone(orphan.workspace_id)

    def test_existing_resources_get_revision_one_matching_their_draft(self) -> None:
        migration = importlib.import_module('ops.migrations.0015_migrate_resources')
        project = Project.objects.create(name='old', creator=self.alice, workspace=self.team)
        write(project.work_dir, 'main.yml', 'old\n')
        job = self.make_job(self.bob, self.team, name='old')
        quick = self.make_job(self.bob, self.team, name='quick', instant=True)
        Variable.objects.create(name='N', var_name='n', default_value='1', job_template=job, creator=self.bob)
        ResourceRevision.objects.all().delete()

        migration.publish_existing(django_apps, SimpleNamespace(connection=SimpleNamespace(alias='default')))

        for resource in (self.script, project, job):
            resource.refresh_from_db()
            self.assertEqual(resource.latest_revision.version, 1)
            self.assertFalse(has_unpublished_changes(resource), resource)
        self.assertEqual(job.latest_revision.content['parameters'][0]['var_name'], 'n')
        self.assertEqual(content_hash(draft_content(job)[0]), job.latest_revision.content_hash)
        self.assertTrue(os.path.isfile(os.path.join(project_revision_dir(project.id, 1), 'main.yml')))
        quick.refresh_from_db()
        self.assertIsNone(quick.latest_revision)
