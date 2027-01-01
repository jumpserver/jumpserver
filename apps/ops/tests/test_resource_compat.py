"""The old job center paths keep working after the R1 rename (design 11.2)."""
from types import SimpleNamespace
from typing import Any

from django.http import QueryDict
from django.test import SimpleTestCase
from django.urls import path, resolve
from drf_spectacular.generators import SchemaGenerator

from ops import api
from ops.models import JobTemplate, Project, Script, Variable
from ops.serializers.variable import VariableFormDataSerializer
from ops.tests.test_workspace_scope import WorkspaceScopeTestCase

LIST: dict[str, Any] = {'get': 'list', 'post': 'create'}


class CompatRouteTests(SimpleTestCase):
    def test_old_paths_resolve_to_the_renamed_viewsets(self) -> None:
        pk = '00000000-0000-0000-0000-000000000001'
        routes = {
            '/api/v1/ops/adhocs/': (api.AdHocCompatViewSet, api.ScriptViewSet),
            '/api/v1/ops/playbooks/': (api.PlaybookCompatViewSet, api.ProjectViewSet),
            f'/api/v1/ops/playbook/{pk}/file/': (api.PlaybookFileCompatViewSet, api.ProjectFileViewSet),
            '/api/v1/ops/jobs/': (api.JobCompatViewSet, api.JobTemplateViewSet),
        }
        for url, (compat, current) in routes.items():
            with self.subTest(url=url):
                cls = resolve(url).func.cls
                self.assertIs(cls, compat)
                self.assertTrue(issubclass(cls, current))
        self.assertIs(resolve('/api/v1/ops/scripts/').func.cls, api.ScriptViewSet)
        self.assertIs(resolve('/api/v1/ops/projects/').func.cls, api.ProjectViewSet)
        self.assertIs(resolve(f'/api/v1/ops/project/{pk}/file/').func.cls, api.ProjectFileViewSet)
        self.assertIs(resolve('/api/v1/ops/job-templates/').func.cls, api.JobTemplateViewSet)

    def test_old_paths_are_hidden_from_the_schema(self) -> None:
        patterns = [
            path('api/v1/ops/scripts/', api.ScriptViewSet.as_view(LIST.copy())),
            path('api/v1/ops/adhocs/', api.AdHocCompatViewSet.as_view(LIST.copy())),
            path('api/v1/ops/job-templates/', api.JobTemplateViewSet.as_view(LIST.copy())),
            path('api/v1/ops/jobs/', api.JobCompatViewSet.as_view(LIST.copy())),
        ]
        paths = SchemaGenerator(patterns=patterns).get_schema(public=True)['paths']
        self.assertEqual(set(paths), {'/api/v1/ops/scripts/', '/api/v1/ops/job-templates/'})


class CompatEndpointTests(WorkspaceScopeTestCase):
    def test_adhocs_alias_lists_and_creates_scripts(self) -> None:
        mine = Script.objects.create(name='mine', args='id', creator=self.alice, workspace=self.team)
        Script.objects.create(name='other', args='id', creator=self.bob, workspace=self.team)
        self.use(self.alice, self.team, ('ops.view_script', 'ops.add_script'))

        old = self.client.get('/api/v1/ops/adhocs/?only_mine=true')
        new = self.client.get('/api/v1/ops/scripts/?only_mine=true')
        self.assertEqual(old.status_code, 200)
        self.assertEqual([s['id'] for s in old.data], [str(mine.id)])
        self.assertEqual(old.data, new.data)

        response = self.client.post('/api/v1/ops/adhocs/', {'name': 'df', 'args': 'df -h'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(Script.objects.filter(id=response.data['id'], workspace=self.team).exists())

    def test_playbooks_and_jobs_aliases_answer_like_the_new_paths(self) -> None:
        Project.objects.create(name='deploy', creator=self.alice, workspace=self.team)
        self.make_job(self.alice, self.team)
        self.use(self.alice, self.team, ('ops.view_project', 'ops.view_jobtemplate'))
        for old, new in (('playbooks', 'projects'), ('jobs', 'job-templates')):
            with self.subTest(old=old):
                old_response = self.client.get(f'/api/v1/ops/{old}/')
                self.assertEqual(old_response.status_code, 200)
                self.assertEqual(len(old_response.data), 1)
                self.assertEqual(old_response.data, self.client.get(f'/api/v1/ops/{new}/').data)
        self.assertEqual(JobTemplate.objects.count(), 1)

    def test_old_permissions_are_gone(self) -> None:
        self.use(self.alice, self.team, ('ops.view_script',))
        self.assertEqual(self.client.get('/api/v1/ops/playbooks/').status_code, 403)
        self.assertEqual(self.client.get('/api/v1/ops/jobs/').status_code, 403)

    def test_form_data_accepts_old_and_new_params(self) -> None:
        script = Script.objects.create(name='check', args='df {{ path }}', creator=self.alice)
        Variable.objects.create(name='Path', var_name='path', default_value='/', script=script, creator=self.alice)

        def fields(query: str) -> list[str]:
            request = SimpleNamespace(query_params=QueryDict(query))
            return list(VariableFormDataSerializer(context={'request': request}).fields)

        self.assertEqual(fields(f'script={script.id}'), ['path'])
        self.assertEqual(fields(f'adhoc={script.id}'), ['path'])
