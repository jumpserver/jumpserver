import json
import os
import tempfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, PropertyMock, patch

from django.test import SimpleTestCase, override_settings

from ops.ansible.runner import UNSAFE_PLAYBOOK_PATTERNS, PlaybookRunner
from ops.models.revision import project_revision_dir
from ops.revisions import publish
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

        inventory = MagicMock(exclude_hosts={})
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
