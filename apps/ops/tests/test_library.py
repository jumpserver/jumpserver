import importlib
import os
import tempfile
from unittest.mock import patch

from django.apps import apps as django_apps
from django.test import override_settings
from rest_framework.exceptions import ValidationError

from ops.const import LibraryResourceType, ProjectSourceType, Scope, Types
from ops.revisions import publish
from ops.models import Script, JobTemplate, LibraryItem, Project, Variable
from ops.tests.test_workspace_scope import WorkspaceScopeTestCase
from workspaces.models import Workspace

LIBRARY_ADMIN_PERMS = ('ops.add_libraryitem', 'ops.change_libraryitem', 'ops.delete_libraryitem')
COPY_PERMS = ('ops.add_script', 'ops.add_project', 'ops.add_jobtemplate')
library_types = importlib.import_module('ops.migrations.0035_library_resource_types')
workspace_data = importlib.import_module('ops.migrations.0019_workspace_data')


class LibraryTestCase(WorkspaceScopeTestCase):
    url = '/api/v1/ops/library-items/'

    def setUp(self) -> None:
        super().setUp()
        self.data_dir = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(override_settings(DATA_DIR=self.data_dir))

    def make_playbook(self, workspace: Workspace | None, **kwargs) -> Project:
        playbook = Project.objects.create(name='deploy', creator=self.alice, workspace=workspace, **kwargs)
        os.makedirs(playbook.work_dir)
        with open(os.path.join(playbook.work_dir, 'main.yml'), 'w') as f:
            f.write('- hosts: all\n')
        return playbook

    def publish_item(self, resource, **data):
        self.use(self.alice, self.team, LIBRARY_ADMIN_PERMS)
        resource_type = {Script: 'script', Project: 'project', JobTemplate: 'job_template'}[type(resource)]
        response = self.client.post(
            self.url, {'resource_type': resource_type, 'resource_id': str(resource.id), **data}, format='json',
        )
        self.assertEqual(response.status_code, 201, response.data)
        return LibraryItem.objects.get(id=response.data['id'])

    def copy(self, item: LibraryItem, user, workspace=None, perms=COPY_PERMS, **data):
        self.use(user, workspace, perms)
        return self.client.post(f'{self.url}{item.id}/copy/', data, format='json')


class LibraryAPITests(LibraryTestCase):
    def test_admins_publish_snapshots_of_readable_templates(self) -> None:
        adhoc = Script.objects.create(name='check', module='shell', args='df -h', creator=self.alice,
                                     workspace=self.team)
        Variable.objects.create(name='Path', var_name='path', default_value='/', script=adhoc, creator=self.alice)
        publish(adhoc, self.alice)
        # The market gets the published revision, not the draft.
        Script.objects.filter(id=adhoc.id).update(args='df -i')
        data = {'resource_type': 'script', 'resource_id': str(adhoc.id), 'comment': 'Disk usage'}

        self.use(self.alice, self.team)
        self.assertEqual(self.client.post(self.url, data, format='json').status_code, 403)

        self.use(self.alice, self.team, LIBRARY_ADMIN_PERMS)
        response = self.client.post(self.url, data, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        item = LibraryItem.objects.get(id=response.data['id'])
        self.assertEqual(item.resource_type, LibraryResourceType.script)
        self.assertEqual(item.content['args'], 'df -h')
        self.assertEqual(item.content['parameters'][0]['var_name'], 'path')
        self.assertEqual(item.source_revision, 1)

        # Later edits do not change the snapshot.
        Script.objects.filter(id=adhoc.id).update(args='rm -rf /tmp/x')
        item.refresh_from_db()
        self.assertEqual(item.content['args'], 'df -h')

        # Templates the publisher cannot read cannot be published.
        hidden = Script.objects.create(name='hidden', args='id', creator=self.carol)
        publish(hidden, self.carol)
        self.use(self.alice, self.team, LIBRARY_ADMIN_PERMS)
        response = self.client.post(self.url, {'resource_type': 'script', 'resource_id': str(hidden.id)},
                                    format='json')
        self.assertEqual(response.status_code, 403)

    def test_members_copy_templates_into_their_workspace(self) -> None:
        item = LibraryItem.objects.create(
            name='check', resource_type=LibraryResourceType.script,
            content={'module': 'shell', 'args': 'uptime', 'parameters': [{'name': 'N', 'var_name': 'n'}]},
        )
        copy_url = f'{self.url}{item.id}/copy/'

        self.use(self.erin, self.team, COPY_PERMS)
        self.assertEqual([i['id'] for i in self.client.get(self.url).data], [str(item.id)])
        self.assertEqual(self.client.post(copy_url, {}, format='json').status_code, 403)

        # Copying needs the permission to create that kind of resource.
        self.use(self.bob, self.team, ('ops.add_project',))
        self.assertEqual(self.client.post(copy_url, {}, format='json').status_code, 403)

        self.use(self.bob, self.team, COPY_PERMS)
        response = self.client.post(copy_url, {}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual((response.data['resource_type'], response.data['dependencies']), ('script', []))
        adhoc = Script.objects.get(id=response.data['id'])
        self.assertEqual((adhoc.workspace, adhoc.creator, adhoc.args), (self.team, self.bob, 'uptime'))
        self.assertEqual(adhoc.latest_revision.content['parameters'][0]['var_name'], 'n')
        self.assertEqual(list(Variable.objects.filter(script=adhoc).values_list('var_name', flat=True)), ['n'])
        self.assertEqual(LibraryItem.objects.get(id=item.id).copies, 1)

        self.assertEqual(self.client.post(copy_url, {}, format='json').status_code, 400)
        response = self.client.post(copy_url, {'name': 'check 2'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)

    def test_playbook_files_are_copied(self) -> None:
        playbook = self.make_playbook(self.team)
        publish(playbook, self.alice)
        os.unlink(os.path.join(playbook.work_dir, 'main.yml'))
        self.use(self.alice, self.team, LIBRARY_ADMIN_PERMS)
        # The names used before R6 are still accepted.
        response = self.client.post(self.url, {'resource_type': 'playbook', 'resource_id': str(playbook.id)},
                                    format='json')
        self.assertEqual(response.status_code, 201, response.data)
        item = LibraryItem.objects.get(id=response.data['id'])
        self.assertEqual((item.resource_type, item.content['files']), ('project', ['main.yml']))
        self.assertTrue(os.path.isfile(os.path.join(item.work_dir, 'main.yml')))

        self.use(self.carol, perms=COPY_PERMS)
        response = self.client.post(f'{self.url}{item.id}/copy/', {}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        copied = Project.objects.get(id=response.data['id'])
        self.assertEqual(copied.workspace, Workspace.objects.get(user=self.carol))
        self.assertTrue(os.path.isfile(os.path.join(copied.work_dir, 'main.yml')))
        self.assertEqual(list(copied.latest_revision.content['files']), ['main.yml'])

    def test_renaming_to_an_existing_name_is_rejected(self) -> None:
        LibraryItem.objects.create(name='a', resource_type=LibraryResourceType.script)
        item = LibraryItem.objects.create(name='b', resource_type=LibraryResourceType.script)
        self.use(self.alice, self.team, LIBRARY_ADMIN_PERMS)
        response = self.client.patch(f'{self.url}{item.id}/', {'name': 'a'}, format='json')
        self.assertEqual(response.status_code, 400, response.data)

    def test_only_admins_remove_items(self) -> None:
        item = LibraryItem.objects.create(name='x', resource_type=LibraryResourceType.script)
        self.use(self.alice, self.team)
        self.assertEqual(self.client.delete(f'{self.url}{item.id}/').status_code, 403)
        self.use(self.alice, self.team, LIBRARY_ADMIN_PERMS)
        self.assertEqual(self.client.delete(f'{self.url}{item.id}/').status_code, 204)




class MigrationApps:
    """The current apps as ops.0019 saw them: Workspace was still an ops model, and the
    resources still had their old names."""

    @staticmethod
    def get_model(app_label: str, model_name: str):
        if (app_label, model_name) == ('ops', 'Workspace'):
            app_label = 'workspaces'
        # ops.0026 renamed the resources.
        model_name = {'AdHoc': 'Script', 'Playbook': 'Project', 'Job': 'JobTemplate'}.get(model_name, model_name)
        model = django_apps.get_model(app_label, model_name)
        if model_name == 'Variable':
            return LegacyVariable
        return model


class LegacyVariableManager:
    # ops.0027 renamed the parent foreign keys of Variable.
    renames = {'adhoc': 'script', 'playbook': 'project', 'job': 'job_template'}

    def filter(self, **kwargs):
        return Variable.objects.filter(**{self.renames.get(k, k): v for k, v in kwargs.items()})


class LegacyVariable:
    objects = LegacyVariableManager()


class WorkspaceDataMigrationTests(LibraryTestCase):
    def test_legacy_rows_move_to_personal_workspaces(self) -> None:
        adhoc = Script.objects.create(name='mine', args='id', creator=self.carol, scope=Scope.private)
        playbook = Project.objects.create(name='mine', creator=self.carol, scope=Scope.private)
        job = self.make_job(self.carol, None)
        orphan = Script.objects.create(name='orphan', args='id', creator=None, scope=Scope.private)
        team = Script.objects.create(name='team', args='id', creator=self.carol, workspace=self.team)
        version = job.version

        workspace_data.forwards(MigrationApps(), None)

        personal = Workspace.objects.get(user=self.carol, type='personal')
        for obj in (adhoc, playbook, job):
            obj.refresh_from_db()
            self.assertEqual(obj.workspace, personal)
        self.assertEqual(JobTemplate.objects.get(id=job.id).version, version)
        orphan.refresh_from_db()
        team.refresh_from_db()
        self.assertIsNone(orphan.workspace)
        self.assertEqual(team.workspace, self.team)

    def test_public_templates_are_published_once(self) -> None:
        Script.objects.create(name='check', args='df', creator=self.alice, scope=Scope.public)
        Script.objects.create(name='check', args='du', creator=self.carol, scope=Scope.public)
        self.make_playbook(None, scope=Scope.public)
        Project.objects.create(name='no files', creator=self.alice, scope=Scope.public)

        workspace_data.forwards(MigrationApps(), None)
        workspace_data.forwards(MigrationApps(), None)

        names = set(LibraryItem.objects.filter(resource_type='adhoc').values_list('name', flat=True))
        self.assertEqual(names, {'check', 'check (ws-carol)'})
        playbook_item = LibraryItem.objects.get(resource_type='playbook')
        self.assertEqual(playbook_item.name, 'deploy')
        self.assertTrue(os.path.isfile(os.path.join(playbook_item.work_dir, 'main.yml')))


class LibraryRevisionTests(LibraryTestCase):
    def test_any_published_revision_can_be_published(self) -> None:
        script = Script.objects.create(name='check', args='df -h', creator=self.alice, workspace=self.team)
        publish(script, self.alice)
        Script.objects.filter(id=script.id).update(args='df -i')
        script.refresh_from_db()
        publish(script, self.alice)

        item = self.publish_item(script, revision=1, name='check v1')
        self.assertEqual((item.content['args'], item.source_revision), ('df -h', 1))
        item = self.publish_item(script)
        self.assertEqual((item.content['args'], item.source_revision), ('df -i', 2))

        response = self.client.post(
            self.url, {'resource_type': 'script', 'resource_id': str(script.id), 'revision': 9, 'name': 'x'},
            format='json',
        )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('revision', response.data)

    def test_git_projects_are_published_as_file_snapshots(self) -> None:
        project = self.make_playbook(self.team, source_type=ProjectSourceType.git, git_url='https://h/a.git',
                                     git_ref='main', git_commit='a' * 40)
        publish(project, self.alice)
        item = self.publish_item(project)
        self.assertEqual(item.content['git'], {'url': 'https://h/a.git', 'ref_type': 'branch', 'ref': 'main',
                                               'commit': 'a' * 40})
        response = self.copy(item, self.bob, self.team, name='deploy copy')
        self.assertEqual(response.status_code, 201, response.data)
        copied = Project.objects.get(id=response.data['id'])
        self.assertEqual((copied.source_type, copied.git_url), (ProjectSourceType.builtin, ''))
        self.assertEqual(copied.latest_revision.version, 1)


class LibraryJobTemplateTests(LibraryTestCase):
    def make_template(self, **kwargs) -> JobTemplate:
        data = {'name': 'uptime', 'run_options': {'forks': 3}, 'timeout': 30, **kwargs}
        job = self.make_job(self.alice, self.team, **data)
        Variable.objects.create(name='N', var_name='n', default_value='1', job_template=job, creator=self.alice)
        publish(job, self.alice)
        return job

    def test_inline_templates_copy_without_targets_or_bindings(self) -> None:
        job = self.make_template(target_groups=[{'name': 'web', 'assets': [str(self.web.id)]}],
                                 target_group='web')
        item = self.publish_item(job, comment='Uptime')
        self.assertEqual(item.resource_type, LibraryResourceType.job_template)
        self.assertEqual((item.content['type'], item.content['args'], item.content['run_options']),
                         (Types.adhoc, 'uptime', {'forks': 3}))
        self.assertEqual(item.content['requires']['groups'], ['web'])
        self.assertEqual(item.content['requires']['target_group'], 'web')
        self.assertNotIn(str(self.web.id), str(item.content))

        response = self.copy(item, self.carol, perms=('ops.add_jobtemplate',))
        self.assertEqual(response.status_code, 201, response.data)
        copied = JobTemplate.objects.get(id=response.data['id'])
        self.assertEqual(copied.workspace, Workspace.objects.get(user=self.carol))
        self.assertEqual(copied.org_id, str(self.org.id))
        self.assertEqual((copied.args, copied.timeout, copied.run_options, copied.target_group),
                         ('uptime', 30, {'forks': 3}, ''))
        self.assertEqual((copied.assets.count(), copied.target_groups, copied.owner), (0, [], self.carol))
        self.assertFalse(copied.is_periodic)
        self.assertEqual(copied.latest_revision.content['parameters'][0]['var_name'], 'n')

    def test_templates_bring_their_script_along(self) -> None:
        script = Script.objects.create(name='disk', args='df -h', creator=self.alice, workspace=self.team)
        Variable.objects.create(name='P', var_name='path', script=script, creator=self.alice)
        publish(script, self.alice)
        job = self.make_template(script=script, script_revision=1)
        item = self.publish_item(job)
        self.assertEqual(item.content['script'], {
            'name': 'disk', 'revision': 1, 'pinned': True, 'module': 'shell', 'args': 'df -h',
            'parameters': [{'name': 'P', 'var_name': 'path', 'type': 'text', 'required': False,
                            'default_value': None, 'tips': '', 'group': '', 'extra_args': {}}],
        })

        # A script of that name already exists in the team workspace.
        response = self.copy(item, self.bob, self.team, perms=('ops.add_jobtemplate',))
        self.assertEqual(response.status_code, 403)
        response = self.copy(item, self.bob, self.team, name='uptime copy')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['dependencies'][0]['name'], 'disk (2)')
        copied = JobTemplate.objects.get(id=response.data['id'])
        self.assertEqual(copied.script.name, 'disk (2)')
        self.assertEqual((copied.script.args, copied.script_revision), ('df -h', 1))
        self.assertEqual(copied.script.latest_revision.version, 1)
        self.assertEqual(copied.latest_revision.content['script'], str(copied.script_id))

        # A copy failing after its script was created leaves nothing behind.
        with patch('ops.library.create_variables', side_effect=[None, ValidationError('boom')]):
            response = self.copy(item, self.bob, self.team, name='uptime copy 2')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(Script.objects.filter(workspace=self.team, name='disk (3)').exists())
        self.assertFalse(JobTemplate.objects.filter(workspace=self.team, name='uptime copy 2').exists())

    def test_playbook_templates_bring_their_project_files(self) -> None:
        project = self.make_playbook(self.team)
        with open(os.path.join(project.work_dir, 'site.yml'), 'w') as f:
            f.write('- hosts: web\n')
        publish(project, self.alice)
        job = self.make_template(type=Types.playbook, project=project, playbook_entry='site.yml', args='')
        # Later project changes do not reach the item: it uses the revision runs use.
        with open(os.path.join(project.work_dir, 'site.yml'), 'w') as f:
            f.write('- hosts: db\n')
        item = self.publish_item(job)
        self.assertEqual(item.content['project']['files'], ['main.yml', 'site.yml'])
        self.assertEqual((item.content['project']['revision'], item.content['playbook_entry']), (1, 'site.yml'))

        self.use(self.erin, self.team)
        response = self.client.get(f'{self.url}{item.id}/file/', {'path': 'site.yml'})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual((response.data['content'], response.data['binary']), ('- hosts: web\n', False))
        for path in ('../x', 'missing.yml', ''):
            self.assertEqual(self.client.get(f'{self.url}{item.id}/file/', {'path': path}).status_code, 400)

        response = self.copy(item, self.carol)
        self.assertEqual(response.status_code, 201, response.data)
        copied = JobTemplate.objects.get(id=response.data['id'])
        self.assertEqual((copied.playbook_entry, copied.project_revision), ('site.yml', None))
        with open(os.path.join(copied.project.work_dir, 'site.yml')) as f:
            self.assertEqual(f.read(), '- hosts: web\n')

    def test_file_transfers_cannot_be_published(self) -> None:
        job = self.make_job(self.alice, self.team, type=Types.upload_file)
        self.use(self.alice, self.team, LIBRARY_ADMIN_PERMS)
        response = self.client.post(
            self.url, {'resource_type': 'job_template', 'resource_id': str(job.id)}, format='json',
        )
        self.assertEqual(response.status_code, 400, response.data)


class LibraryMigrationTests(LibraryTestCase):
    def test_items_take_the_new_names_and_back(self) -> None:
        script = LibraryItem.objects.create(
            name='s', resource_type='adhoc',
            content={'module': 'shell', 'args': 'id', 'revision': 2, 'variables': [{'name': 'N', 'var_name': 'n'}]},
        )
        project = LibraryItem.objects.create(name='p', resource_type='playbook', content={'variables': []})
        os.makedirs(os.path.join(project.work_dir, 'roles'))
        for name in ('main.yml', 'roles/x.yml'):
            with open(os.path.join(project.work_dir, name), 'w') as f:
                f.write('-')

        library_types.forwards(django_apps, None)
        script.refresh_from_db()
        project.refresh_from_db()
        self.assertEqual((script.resource_type, script.source_revision), ('script', 2))
        self.assertEqual(script.content, {'module': 'shell', 'args': 'id',
                                          'parameters': [{'name': 'N', 'var_name': 'n'}]})
        self.assertEqual(project.content, {'parameters': [], 'files': ['main.yml', 'roles/x.yml']})

        library_types.backwards(django_apps, None)
        script.refresh_from_db()
        self.assertEqual(script.resource_type, 'adhoc')
        self.assertEqual(script.content['revision'], 2)
        self.assertEqual(script.content['variables'], [{'name': 'N', 'var_name': 'n'}])
