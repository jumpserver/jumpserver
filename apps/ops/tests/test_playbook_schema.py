from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase
from django.urls import path, resolve
from drf_spectacular.generators import SchemaGenerator
from rest_framework.test import APIRequestFactory

from ops.api.playbook import PlaybookFileViewSet, PlaybookViewSet
from ops.serializers.playbook import PlaybookFileUpdateSerializer
from rbac.permissions import RBACPermission


FILE_ACTIONS = {'get': 'retrieve', 'post': 'create', 'patch': 'partial_update', 'delete': 'destroy'}


class PlaybookSchemaTests(SimpleTestCase):
    def setUp(self):
        patterns = [
            path('api/v1/ops/playbooks/', PlaybookViewSet.as_view({'get': 'list', 'post': 'create'})),
            path('api/v1/ops/playbook/<uuid:pk>/file/', PlaybookFileViewSet.as_view(FILE_ACTIONS.copy())),
        ]
        self.schema = SchemaGenerator(patterns=patterns).get_schema(public=True)
        self.files = self.schema['paths']['/api/v1/ops/playbook/{id}/file/']

    def resolve(self, schema):
        return self.schema['components']['schemas'][schema['$ref'].rsplit('/', 1)[-1]]

    def request_fields(self, method):
        schema = self.files[method]['requestBody']['content']['application/json']['schema']
        return {k: v for k, v in self.resolve(schema)['properties'].items() if not v.get('readOnly')}

    def test_file_bodies_are_generated_from_method_serializers(self):
        self.assertEqual(set(self.request_fields('post')), {'key', 'name', 'is_directory', 'content'})
        self.assertEqual(set(self.request_fields('patch')), {'key', 'new_name', 'is_directory', 'content'})
        self.assertEqual(self.request_fields('post')['content']['type'], 'string')
        self.assertEqual(self.files['patch']['operationId'], 'ops_playbook_file_partial_update')

    def test_actions_preserve_route_operation_ids_and_permissions(self):
        callback = resolve('/api/v1/ops/playbook/00000000-0000-0000-0000-000000000001/file/').func
        self.assertIs(callback.cls, PlaybookFileViewSet)
        for method, action in FILE_ACTIONS.items():
            self.assertEqual(callback.actions[method], action)
            self.assertEqual(self.files[method]['operationId'], f'ops_playbook_file_{action}')
            view = PlaybookFileViewSet()
            view.action = action
            request = SimpleNamespace(method=method.upper())
            permission = RBACPermission().get_require_perms(request, view)
            expected = 'ops.view_playbook' if method == 'get' else 'ops.change_playbook'
            self.assertEqual(permission, expected)

    def test_file_requests_and_responses_have_separate_schemas(self) -> None:
        post = self.files['post']
        body = self.resolve(post['requestBody']['content']['application/json']['schema'])
        self.assertEqual(set(body['properties']), {'key', 'name', 'is_directory', 'content'})
        self.assertNotIn('required', body)
        node = self.resolve(post['responses']['200']['content']['application/json']['schema'])
        self.assertEqual(set(node['properties']), {'name', 'id', 'title', 'isParent', 'pId', 'open', 'iconSkin'})
        self.assertNotIn('iconSkin', node.get('required', []))
        delete = self.files['delete']['responses']
        self.assertNotIn('204', delete)
        result = self.resolve(delete['200']['content']['application/json']['schema'])
        self.assertEqual(set(result['properties']), {'msg'})
        self.assertNotIn('content', self.files['patch']['responses']['200'])

    def test_patch_documents_valid_examples_and_field_errors(self) -> None:
        patch = self.files['patch']
        examples = patch['requestBody']['content']['application/json']['examples']
        self.assertEqual(len(examples), 2)
        for example in examples.values():
            serializer = PlaybookFileUpdateSerializer(data=example['value'])
            self.assertTrue(serializer.is_valid(), serializer.errors)
        error = patch['responses']['400']['content']['application/json']['schema']
        self.assertEqual(error['additionalProperties'], {'type': 'array', 'items': {'type': 'string'}})

    def test_query_parameters_use_backends_without_schema_decorators(self):
        get = {p['name']: p for p in self.files['get']['parameters']}
        self.assertTrue({'key', 'expand'} <= get.keys())
        delete = {p['name']: p for p in self.files['delete']['parameters']}
        self.assertTrue(delete['key']['required'])
        self.assertNotIn('expand', delete)
        playbooks = self.schema['paths']['/api/v1/ops/playbooks/']
        list_parameters = {p['name']: p for p in playbooks['get']['parameters']}
        self.assertEqual(list_parameters['only_mine']['schema']['type'], 'boolean')
        create_parameters = {p['name']: p for p in playbooks['post']['parameters']}
        self.assertEqual(set(create_parameters), {'clone_from'})
        self.assertEqual(create_parameters['clone_from']['schema']['format'], 'uuid')


class PlaybookFileInputTests(SimpleTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.factory = APIRequestFactory()
        self.api = PlaybookFileViewSet.as_view(
            FILE_ACTIONS.copy(),
            authentication_classes=[], permission_classes=[], throttle_classes=[],
        )
        self.playbook = SimpleNamespace(work_dir=str(self.directory))

    def call(self, method, data):
        request = getattr(self.factory, method)('/', data, format='json')
        with patch.object(PlaybookFileViewSet, 'get_playbook', return_value=self.playbook):
            return self.api(request, pk='00000000-0000-0000-0000-000000000001')

    def test_create_and_edit_preserve_yaml_whitespace_and_response(self):
        content = '\n  - name: example\n    value: yes\n\n'
        response = self.call('post', {'name': 'tasks.yml', 'content': content})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {
            'name': 'tasks.yml', 'title': 'tasks.yml', 'id': 'tasks.yml',
            'isParent': False, 'pId': 'root', 'open': True, 'iconSkin': 'file',
        })
        self.assertEqual((self.directory / 'tasks.yml').read_text(), content)
        response = self.call('patch', {'key': 'tasks.yml', 'content': content + '  '})
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.data)
        self.assertEqual((self.directory / 'tasks.yml').read_text(), content + '  ')

    def test_default_file_creation_and_directory_rename(self):
        response = self.call('post', {})
        self.assertEqual(response.data['name'], 'new_file.yml')
        self.assertEqual((self.directory / 'new_file.yml').read_text(), '')
        response = self.call('post', {'name': 'tasks', 'is_directory': True})
        self.assertTrue(response.data['isParent'])
        self.assertNotIn('iconSkin', response.data)
        response = self.call('patch', {'key': 'tasks', 'new_name': 'roles', 'is_directory': True})
        self.assertEqual(response.status_code, 200)
        self.assertTrue((self.directory / 'roles').is_dir())

    def test_invalid_input_does_not_write_files(self) -> None:
        response = self.call('post', {'name': 'invalid.yml', 'content': ['not', 'text']})
        self.assertEqual(response.status_code, 400)
        self.assertFalse((self.directory / 'invalid.yml').exists())

    def test_invalid_patch_returns_field_errors_and_leaves_files_unchanged(self) -> None:
        original = {'main.yml': 'main', 'tasks.yml': 'tasks'}
        for name, text in original.items():
            (self.directory / name).write_text(text)
        cases = [
            ({'new_name': 'x.yml'}, 'key'),
            ({'key': '', 'new_name': 'x.yml'}, 'key'),
            ({'key': 'missing.yml', 'new_name': 'x.yml'}, 'key'),
            ({'key': 'missing.yml', 'new_name': ''}, 'new_name'),
            ({'key': 'missing.yml', 'content': 'new'}, 'key'),
            ({'key': 'main.yml', 'new_name': 'main.yml'}, 'new_name'),
            ({'key': 'tasks.yml', 'new_name': 'main.yml'}, 'new_name'),
            ({'key': 'tasks.yml', 'new_name': ''}, 'new_name'),
            ({'key': 'tasks.yml', 'new_name': '   '}, 'new_name'),
            ({'key': 'tasks.yml', 'new_name': 'folder/file.yml'}, 'new_name'),
            ({'key': 'tasks.yml', 'content': '', 'is_directory': True}, 'key'),
            ({'key': 'tasks.yml', 'new_name': 'x.yml', 'content': ''}, 'new_name'),
            ({'key': 'tasks.yml'}, 'new_name'),
        ]
        for data, field in cases:
            with self.subTest(data=data):
                response = self.call('patch', data)
                self.assertEqual(response.status_code, 400)
                self.assertIsInstance(response.data[field], list)
                self.assertTrue(response.data[field])
                self.assertEqual({p.name: p.read_text() for p in self.directory.iterdir()}, original)

    def test_explicit_empty_content_only_clears_a_file(self) -> None:
        (self.directory / 'tasks').mkdir()
        path = self.directory / 'tasks/main.yml'
        path.write_text('tasks: []')
        response = self.call('patch', {'key': 'tasks', 'content': ''})
        self.assertEqual(response.status_code, 400)
        self.assertIn('key', response.data)
        self.assertEqual(path.read_text(), 'tasks: []')
        response = self.call('patch', {'key': 'tasks/main.yml', 'content': ''})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(path.read_text(), '')

    def test_delete_missing_file_returns_key_error(self) -> None:
        request = self.factory.delete('/?key=missing.yml')
        with patch.object(PlaybookFileViewSet, 'get_playbook', return_value=self.playbook):
            response = self.api(request, pk='00000000-0000-0000-0000-000000000001')
        self.assertEqual(response.status_code, 400)
        self.assertIn('key', response.data)

    def test_read_and_delete_keep_the_existing_file_behavior(self):
        (self.directory / 'tasks.yml').write_text('tasks: []\n')
        with patch('ops.api.playbook.get_object_or_404', return_value=self.playbook):
            response = self.call('get', {'key': 'tasks.yml'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {'content': 'tasks: []\n'})
        request = self.factory.delete('/?key=tasks.yml')
        with patch.object(PlaybookFileViewSet, 'get_playbook', return_value=self.playbook):
            response = self.api(request, pk='00000000-0000-0000-0000-000000000001')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {'msg': 'ok'})
        self.assertFalse((self.directory / 'tasks.yml').exists())
