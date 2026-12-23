import importlib
import os
import tempfile

from django.apps import apps as django_apps
from django.test import override_settings

from ops.const import LibraryResourceType, Scope
from ops.revisions import publish
from ops.models import Script, JobTemplate, LibraryItem, Project, Variable
from ops.tests.test_workspace_scope import WorkspaceScopeTestCase
from workspaces.models import Workspace

LIBRARY_ADMIN_PERMS = ('ops.add_libraryitem', 'ops.change_libraryitem', 'ops.delete_libraryitem')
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


class LibraryAPITests(LibraryTestCase):
    def test_admins_publish_snapshots_of_readable_templates(self) -> None:
        adhoc = Script.objects.create(name='check', module='shell', args='df -h', creator=self.alice,
                                     workspace=self.team)
        Variable.objects.create(name='Path', var_name='path', default_value='/', script=adhoc, creator=self.alice)
        publish(adhoc, self.alice)
        # The market gets the published revision, not the draft.
        Script.objects.filter(id=adhoc.id).update(args='df -i')
        data = {'resource_type': 'adhoc', 'resource_id': str(adhoc.id), 'comment': 'Disk usage'}

        self.use(self.alice, self.team)
        self.assertEqual(self.client.post(self.url, data, format='json').status_code, 403)

        self.use(self.alice, self.team, LIBRARY_ADMIN_PERMS)
        response = self.client.post(self.url, data, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        item = LibraryItem.objects.get(id=response.data['id'])
        self.assertEqual(item.content['args'], 'df -h')
        self.assertEqual(item.content['variables'][0]['var_name'], 'path')
        self.assertEqual(item.content['revision'], 1)

        # Later edits do not change the snapshot.
        Script.objects.filter(id=adhoc.id).update(args='rm -rf /tmp/x')
        item.refresh_from_db()
        self.assertEqual(item.content['args'], 'df -h')

        # Templates the publisher cannot read cannot be published.
        hidden = Script.objects.create(name='hidden', args='id', creator=self.carol)
        publish(hidden, self.carol)
        self.use(self.alice, self.team, LIBRARY_ADMIN_PERMS)
        response = self.client.post(self.url, {'resource_type': 'adhoc', 'resource_id': str(hidden.id)},
                                    format='json')
        self.assertEqual(response.status_code, 403)

    def test_members_copy_templates_into_their_workspace(self) -> None:
        item = LibraryItem.objects.create(
            name='check', resource_type=LibraryResourceType.adhoc,
            content={'module': 'shell', 'args': 'uptime', 'variables': [{'name': 'N', 'var_name': 'n'}]},
        )
        copy_url = f'{self.url}{item.id}/copy/'

        self.use(self.erin, self.team)
        self.assertEqual([i['id'] for i in self.client.get(self.url).data], [str(item.id)])
        self.assertEqual(self.client.post(copy_url, {}, format='json').status_code, 403)

        self.use(self.bob, self.team)
        response = self.client.post(copy_url, {}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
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
        response = self.client.post(self.url, {'resource_type': 'playbook', 'resource_id': str(playbook.id)},
                                    format='json')
        self.assertEqual(response.status_code, 201, response.data)
        item = LibraryItem.objects.get(id=response.data['id'])
        self.assertTrue(os.path.isfile(os.path.join(item.work_dir, 'main.yml')))

        self.use(self.carol)
        response = self.client.post(f'{self.url}{item.id}/copy/', {}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        copied = Project.objects.get(id=response.data['id'])
        self.assertEqual(copied.workspace, Workspace.objects.get(user=self.carol))
        self.assertTrue(os.path.isfile(os.path.join(copied.work_dir, 'main.yml')))
        self.assertEqual(list(copied.latest_revision.content['files']), ['main.yml'])

    def test_renaming_to_an_existing_name_is_rejected(self) -> None:
        LibraryItem.objects.create(name='a', resource_type=LibraryResourceType.adhoc)
        item = LibraryItem.objects.create(name='b', resource_type=LibraryResourceType.adhoc)
        self.use(self.alice, self.team, LIBRARY_ADMIN_PERMS)
        response = self.client.patch(f'{self.url}{item.id}/', {'name': 'a'}, format='json')
        self.assertEqual(response.status_code, 400, response.data)

    def test_only_admins_remove_items(self) -> None:
        item = LibraryItem.objects.create(name='x', resource_type=LibraryResourceType.adhoc)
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
