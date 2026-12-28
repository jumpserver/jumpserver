import json
import os
import tempfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, PropertyMock, patch

from django.test import SimpleTestCase, override_settings

from ops.ansible.runner import UNSAFE_PLAYBOOK_PATTERNS, AdHocRunner, PlaybookRunner
from ops.models.revision import project_revision_dir
from ops.revisions import publish, resolve_run_revisions, revision_job
from ops.models import JobTemplate, JobExecution, Project
from ops.playbook_entry import (
    PlaybookEntryError, check_entry_name, list_entries, project_layout, resolve_entry,
)
from .test_workspace_scope import JOB_PERMS, WorkspaceScopeTestCase

PLAY = '- hosts: all\n  tasks: []\n'


def write(root: Path, name: str, content: str = PLAY) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


class EntryNameTests(SimpleTestCase):
    def test_entries_are_top_level_yaml_files(self) -> None:
        self.assertEqual(check_entry_name(' site.yml '), 'site.yml')
        self.assertEqual(check_entry_name('Deploy-v2.yaml'), 'Deploy-v2.yaml')
        self.assertEqual(check_entry_name(''), '')
        for entry in [
            '../site.yml', '/etc/site.yml', 'roles/site.yml', 'playbooks\\site.yml', '.hidden.yml',
            'site.txt', 'site', 'si\x00te.yml', 'x' * 130 + '.yml', None, 1,
        ]:
            with self.subTest(entry=entry), self.assertRaises(PlaybookEntryError):
                check_entry_name(entry)


class ProjectEntryTests(SimpleTestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_resolve_uses_the_named_file_or_the_legacy_main(self) -> None:
        with self.assertRaises(PlaybookEntryError):
            resolve_entry(str(self.root), '')
        write(self.root, 'main.yml', '## write your playbook here')
        write(self.root, 'site.yml')
        self.assertEqual(resolve_entry(str(self.root), ''), 'main.yml')
        self.assertEqual(resolve_entry(str(self.root), 'site.yml'), 'site.yml')
        with self.assertRaises(PlaybookEntryError):
            resolve_entry(str(self.root), 'missing.yml')

    def test_links_never_resolve(self) -> None:
        outside = write(self.root.parent / f'{self.root.name}-outside', 'evil.yml')
        self.addCleanup(lambda: outside.unlink())
        os.symlink(outside, self.root / 'evil.yml')
        os.symlink(self.root / 'evil.yml', self.root / 'main.yml')
        for entry in ['evil.yml', '']:
            with self.subTest(entry=entry), self.assertRaises(PlaybookEntryError):
                resolve_entry(str(self.root), entry)
        self.assertEqual(list_entries(str(self.root)), [])

    def test_lists_top_level_playbooks_only(self) -> None:
        write(self.root, 'main.yml', '## write your playbook here')
        write(self.root, 'site.yml', PLAY + '- hosts: web\n  roles: [hello]\n')
        write(self.root, 'all.yaml', '- import_playbook: site.yml\n')
        write(self.root, 'vars.yml', 'http_port: 80\n')
        write(self.root, 'broken.yml', '- hosts: [\n')
        write(self.root, 'tasks.yml', '- name: x\n  debug: msg=x\n')
        write(self.root, 'roles/hello/tasks/main.yml', '- debug: msg=hello\n')
        write(self.root, 'playbooks/other.yml')
        self.assertEqual(list_entries(str(self.root)), [
            {'name': 'all.yaml', 'plays': 1, 'is_default': False},
            {'name': 'main.yml', 'plays': 0, 'is_default': True},
            {'name': 'site.yml', 'plays': 2, 'is_default': False},
        ])

    def test_layout_reports_standard_directories_and_what_runs_drop(self) -> None:
        for name in ['site.yml', 'roles/hello/tasks/main.yml', 'group_vars/all.yml', 'host_vars/web.yml',
                     'templates/a.j2', 'library/custom.py', 'roles/hello/library/x.py', 'ansible.cfg']:
            write(self.root, name)
        os.symlink('/etc/passwd', self.root / 'files')
        layout = project_layout(str(self.root), UNSAFE_PLAYBOOK_PATTERNS)
        self.assertEqual(layout['directories'], ['roles', 'group_vars', 'host_vars', 'templates'])
        self.assertEqual(layout['excluded'], ['ansible.cfg', 'files', 'library', 'roles/hello/library'])


class DangerousKeywordTests(SimpleTestCase):
    def test_scan_covers_roles_and_every_yaml_file(self) -> None:
        with TemporaryDirectory() as data_dir, override_settings(DATA_DIR=data_dir):
            playbook = Project(name='deploy')
            root = Path(playbook.work_dir)
            write(root, 'site.yml')
            write(root, 'roles/hello/tasks/main.yml', '- shell: id\n  delegate_to: localhost\n')
            (root / 'binary.yml').write_bytes(b'\xff\xfe\x00')
            self.assertEqual(playbook.check_dangerous_keywords(), [
                {'file': 'roles/hello/tasks/main.yml', 'line': 1, 'keyword': 'delegate_to:localhost'},
            ])


class EntryStagingTests(SimpleTestCase):
    def test_runner_stages_the_project_and_runs_the_entry(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'source'
            write(source, 'site.yml')
            write(source, 'roles/hello/tasks/main.yml', '- debug: msg=hello\n')
            write(source, 'group_vars/all.yml', 'greeting: hi\n')
            write(source, 'library/custom.py')
            runner = PlaybookRunner('', str(source), str(root / 'job'), entry='site.yml')
            runner.copy_playbook()
            project = root / 'job' / 'project'
            self.assertEqual(runner.playbook, 'site.yml')
            self.assertTrue((project / 'roles/hello/tasks/main.yml').is_file())
            self.assertTrue((project / 'group_vars/all.yml').is_file())
            self.assertFalse((project / 'library').exists())

            missing = PlaybookRunner('', str(source), str(root / 'job2'), entry='other.yml')
            with self.assertRaises(FileNotFoundError):
                missing.copy_playbook()


@override_settings(SECURITY_COMMAND_EXECUTION=True)
class EntryAPITests(WorkspaceScopeTestCase):
    url = '/api/v1/ops/job-templates/'

    def setUp(self) -> None:
        super().setUp()
        self.data_dir = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(override_settings(DATA_DIR=self.data_dir))
        self.enterContext(patch('ops.api.job.run_ops_job_execution'))
        self.playbook = Project.objects.create(name='deploy', creator=self.alice, workspace=self.team)
        root = Path(self.playbook.work_dir)
        write(root, 'main.yml', '## write your playbook here')
        write(root, 'site.yml')
        write(root, 'ping.yml')
        write(root, 'roles/hello/tasks/main.yml', '- debug: msg=hello\n')
        publish(self.playbook, self.alice)

    def job_data(self, **kwargs) -> dict:
        data = {
            'name': 'deploy', 'type': 'playbook', 'playbook': str(self.playbook.id), 'args': '',
            'assets': [str(self.web.id)], 'runas': 'ops', 'runas_policy': 'skip', 'is_periodic': False,
        }
        data.update(kwargs)
        return data

    def test_layout_lists_the_entries(self) -> None:
        self.use(self.erin, self.team, ('ops.view_project',))
        response = self.client.get(f'/api/v1/ops/projects/{self.playbook.id}/layout/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['default'], 'main.yml')
        self.assertEqual([item['name'] for item in response.data['entries']], ['main.yml', 'ping.yml', 'site.yml'])
        self.assertEqual(response.data['directories'], ['roles'])

        self.use(self.carol, self.team, ('ops.view_project',))
        response = self.client.get(f'/api/v1/ops/projects/{self.playbook.id}/layout/')
        self.assertEqual(response.status_code, 404)

    def test_entry_selection_and_validation_use_the_pinned_project(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS + ('ops.view_project',))
        path = Path(self.playbook.work_dir)
        (path / 'site.yml').unlink()
        write(path, 'new.yml')
        publish(self.playbook, self.alice)
        url = f'/api/v1/ops/projects/{self.playbook.id}/layout/?revision='
        for version, expected in [('1', 'site.yml'), ('latest', 'new.yml')]:
            response = self.client.get(url + version)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual({e['name'] for e in response.data['entries']}, {'main.yml', 'ping.yml', expected})
        data = self.job_data(playbook_entry='new.yml', project_revision=1)
        self.assertEqual(self.client.post(self.url, data, format='json').status_code, 400)
        data['playbook_entry'] = 'site.yml'
        response = self.client.post(self.url, data, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        response = self.client.patch(f"{self.url}{response.data['id']}/", {'project_revision': 2}, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('playbook_entry', response.data)

    def test_jobs_store_a_validated_entry(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS)
        response = self.client.post(self.url, self.job_data(playbook_entry='site.yml'), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        job = JobTemplate.objects.get(id=response.data['id'])
        self.assertEqual(job.playbook_entry, 'site.yml')

        for entry in ['missing.yml', '../site.yml', 'roles/hello/tasks/main.yml', '/etc/passwd']:
            with self.subTest(entry=entry):
                response = self.client.post(
                    self.url, self.job_data(name=f'bad {entry}', playbook_entry=entry), format='json',
                )
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn('playbook_entry', response.data)

        response = self.client.post(self.url, {
            **self.job_data(name='uptime', type='adhoc', module='shell', args='uptime'),
            'playbook': None, 'playbook_entry': 'site.yml',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(JobTemplate.objects.get(id=response.data['id']).playbook_entry, '')

    def test_executions_run_and_record_the_entry(self) -> None:
        job = self.make_job(self.bob, self.team, name='deploy', type='playbook', args='',
                            project=self.playbook, playbook_entry='site.yml')
        execution = job.create_execution(creator=self.bob)

        def write_inventory(path):
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text(json.dumps({'all': {'hosts': {'web': {}}}}))

        inventory = MagicMock(exclude_hosts={}, target_plan=None)
        inventory.write_to_file.side_effect = write_inventory
        with patch.object(JobExecution, 'inventory', new_callable=PropertyMock, return_value=inventory):
            runner = execution.get_runner()
        assert isinstance(runner, PlaybookRunner)
        self.assertEqual(runner.entry, 'site.yml')
        # Published runs use the file snapshot of the project revision.
        self.assertEqual(runner.playbook, project_revision_dir(self.playbook.id, 1))
        execution.refresh_from_db()
        self.assertEqual(execution.playbook_entry, 'site.yml')

        # Draft changes do not reach published runs until the project is published.
        os.unlink(os.path.join(self.playbook.work_dir, 'site.yml'))
        execution = job.create_execution(creator=self.bob)
        with patch.object(JobExecution, 'inventory', new_callable=PropertyMock, return_value=inventory):
            runner = execution.get_runner()
        assert isinstance(runner, PlaybookRunner)
        self.assertEqual(runner.entry, 'site.yml')
        publish(self.playbook, self.alice)
        execution = job.create_execution(creator=self.bob)
        with patch.object(JobExecution, 'inventory', new_callable=PropertyMock, return_value=inventory), \
                self.assertRaises(PlaybookEntryError):
            execution.get_runner()


class ScriptProjectTests(WorkspaceScopeTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(override_settings(DATA_DIR=self.enterContext(TemporaryDirectory())))
        self.use(self.bob, self.team, JOB_PERMS + ('ops.view_project', 'ops.add_project', 'ops.change_project'))
        self.project = Project.objects.create(kind='script', name='tools', workspace=self.team, creator=self.bob)
        self.root = Path(self.project.work_dir)
        write(self.root, 'main.sh', 'echo first')
        write(self.root, 'tools/check.py', 'print(1)')
        publish(self.project, self.bob)

    def test_defaults_and_overrides_are_versioned(self) -> None:
        job = self.make_job(self.bob, self.team, type='adhoc', args='', project=self.project, module=None)
        first = job.create_execution(self.bob)
        self.assertEqual((first.current_job.module, first.current_job.args), ('shell', 'echo first'))
        self.project.default_entry = 'tools/check.py'
        self.project.save()
        publish(self.project, self.bob)
        current = job.create_execution(self.bob).current_job
        self.assertEqual((current.module, current.args), ('python', 'print(1)'))
        job.project_revision = 1
        job.save()
        publish(job, self.bob)
        self.assertEqual(job.create_execution(self.bob).current_job.args, 'echo first')
        job.playbook_entry = 'tools/check.py'
        job.module = 'shell'
        job.save()
        publish(job, self.bob)
        pinned = job.create_execution(self.bob).current_job
        self.assertEqual((pinned.module, pinned.args), ('shell', 'print(1)'))

    def test_default_only_changes_after_publication_and_can_be_reverted(self) -> None:
        from ops.revisions import revert_draft
        project = Project.objects.create(kind='playbook', name='play', workspace=self.team, creator=self.bob)
        write(Path(project.work_dir), 'main.yml')
        write(Path(project.work_dir), 'deploy.yml')
        first, _ = publish(project, self.bob)
        job = self.make_job(self.bob, self.team, type='playbook', project=project)
        project.default_entry = 'deploy.yml'
        project.save()
        self.assertEqual(job.create_execution(self.bob).current_job.project.resolve_entry(), 'main.yml')
        publish(project, self.bob)
        self.assertEqual(job.create_execution(self.bob).current_job.project.resolve_entry(), 'deploy.yml')
        revert_draft(project, first, self.bob)
        self.assertEqual(project.resolve_entry(), 'main.yml')

    def test_no_entry_substitution_or_symlink_traversal(self) -> None:
        from ops.playbook_entry import project_entries, read_script
        (self.root / 'main.sh').unlink()
        write(self.root, 'other.sh', 'echo second')
        (self.root / 'alias').symlink_to(self.root / 'tools', target_is_directory=True)
        default, entries = project_entries(str(self.root), 'script')
        self.assertEqual(default, '')
        self.assertEqual([entry['name'] for entry in entries], ['other.sh', 'tools/check.py'])
        with self.assertRaises(PlaybookEntryError):
            read_script(str(self.root), 'alias/check.py')
        with self.assertRaises(PlaybookEntryError):
            self.project.resolve_entry()

    def test_script_runner_uses_published_file_and_records_the_resolved_entry(self) -> None:
        job = self.make_job(self.bob, self.team, project=self.project, module=None,
                            args='', playbook_entry='tools/check.py')
        execution = job.create_execution(self.bob)
        write(self.root, 'tools/check.py', 'print(2)')

        def write_inventory(path: str) -> None:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text(json.dumps({'all': {'hosts': {'web': {}}}}))

        inventory = MagicMock(exclude_hosts={}, target_plan=None)
        inventory.write_to_file.side_effect = write_inventory
        with patch.object(JobExecution, 'inventory', new_callable=PropertyMock, return_value=inventory):
            runner = execution.get_runner()
        assert isinstance(runner, AdHocRunner)
        self.assertEqual(runner.job_module, 'python')
        self.assertEqual(runner.module_args, 'print(1) executable=python')
        execution.refresh_from_db()
        self.assertEqual(execution.playbook_entry, 'tools/check.py')

    def test_script_api_and_validation(self) -> None:
        response = self.client.get(f'/api/v1/ops/projects/{self.project.id}/layout/?revision=1')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['default'], 'main.sh')
        self.assertEqual(response.data['entries'][1]['module'], 'python')
        data = dict(name='check', type='adhoc', project=str(self.project.id), playbook_entry='tools/check.py',
                    assets=[str(self.web.id)], runas='ops', runas_policy='skip', is_periodic=False, module=None)
        url = '/api/v1/ops/job-templates/'
        for entry in ('../main.sh', 'missing.py', '/tmp/script.sh', 'other.yml'):
            response = self.client.post(url, {**data, 'playbook_entry': entry}, format='json')
            self.assertEqual(response.status_code, 400, response.data)
            self.assertIn('playbook_entry', response.data)
        response = self.client.post(url, data, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        job = JobTemplate.objects.get(pk=response.data['id'])
        self.assertEqual(revision_job(job, resolve_run_revisions(job)).module, 'python')

    def test_builtin_script_project(self) -> None:
        response = self.client.post('/api/v1/ops/projects/', {
            'name': 'new', 'kind': 'script', 'default_entry': 'check.py', 'initial_content': 'print(2)',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        project = Project.objects.get(pk=response.data['id'])
        self.assertEqual(Path(project.work_dir, 'check.py').read_text(), 'print(2)')
        self.assertEqual(project.latest_revision.content['default_entry'], 'check.py')

    def test_single_file_grows_into_a_project_without_changing_the_job(self) -> None:
        response = self.client.post('/api/v1/ops/projects/', {
            'name': 'one-file', 'kind': 'script', 'initial_content': 'echo original',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        project = Project.objects.get(pk=response.data['id'])
        files = f'/api/v1/ops/project/{project.pk}/file/'
        layout = f'/api/v1/ops/projects/{project.pk}/layout/'
        self.assertEqual(self.client.get(layout).data['default'], 'main.sh')
        self.assertEqual(self.client.get(files, {'key': 'main.sh'}).data['content'], 'echo original')
        response = self.client.post('/api/v1/ops/job-templates/', {
            'name': 'check', 'type': 'adhoc', 'project': str(project.pk), 'module': None,
            'assets': [str(self.web.pk)], 'runas': 'ops', 'runas_policy': 'skip', 'is_periodic': False,
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        job = JobTemplate.objects.get(pk=response.data['id'])
        self.assertEqual(revision_job(job, resolve_run_revisions(job)).args, 'echo original')
        result = self.client.patch(files, {'key': 'main.sh', 'content': 'echo edited'}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        result = self.client.post(files, {'name': 'check.py', 'content': 'print(2)'}, format='json')
        self.assertIn(result.status_code, (200, 201), result.data)
        entries = self.client.get(layout).data
        self.assertEqual(entries['default'], 'main.sh')
        self.assertCountEqual([entry['name'] for entry in entries['entries']], ['main.sh', 'check.py'])
        self.assertEqual(revision_job(job, resolve_run_revisions(job)).args, 'echo original')
        result = self.client.post(f'/api/v1/ops/projects/{project.pk}/publish/', {}, format='json')
        self.assertEqual(result.status_code, 201, result.data)
        job.refresh_from_db()
        self.assertEqual(revision_job(job, resolve_run_revisions(job)).args, 'echo edited')
