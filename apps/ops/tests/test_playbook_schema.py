import stat
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import IO
from unittest.mock import patch
from urllib.parse import urlencode

from django.test import SimpleTestCase
from django.urls import path, resolve
from drf_spectacular.generators import SchemaGenerator
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory

from ops.api.playbook import PlaybookFileViewSet, PlaybookViewSet
from ops.models import Playbook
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
    def setUp(self) -> None:
        data_dir = self.enterContext(TemporaryDirectory())
        self.enterContext(self.settings(DATA_DIR=data_dir))
        self.playbook = Playbook(name='example')
        self.directory = Path(self.playbook.work_dir)
        self.directory.mkdir(parents=True)
        self.factory = APIRequestFactory()
        self.api = PlaybookFileViewSet.as_view(
            FILE_ACTIONS.copy(),
            authentication_classes=[], permission_classes=[], throttle_classes=[],
        )

    def call(self, method: str, data: dict) -> Response:
        if method in ('get', 'delete'):
            request = getattr(self.factory, method)('/?' + urlencode(data))
        else:
            request = getattr(self.factory, method)('/', data, format='json')
        with patch('ops.api.playbook.get_object_or_404', return_value=self.playbook):
            return self.api(request, pk=self.playbook.pk)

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
        response = self.call('delete', {'key': 'missing.yml'})
        self.assertEqual(response.status_code, 400)
        self.assertIn('key', response.data)

    def test_created_id_can_be_used_to_read_update_and_delete(self) -> None:
        for parent in ('root', 'roles', '.roles'):
            with self.subTest(parent=parent):
                if parent != 'root':
                    directory = self.call('post', {'name': parent, 'is_directory': True})
                    self.assertEqual(directory.data['id'], parent)
                created = self.call('post', {'key': parent, 'name': 'tasks.yml', 'content': 'tasks: []\n'})
                self.assertEqual(created.status_code, 200)
                key = created.data['id']
                self.assertEqual(key, 'tasks.yml' if parent == 'root' else f'{parent}/tasks.yml')
                self.assertEqual(created.data['pId'], parent)
                tree = {node['id']: node for node in self.call('get', {}).data}
                self.assertEqual(tree[key]['pId'], parent)
                self.assertEqual(self.call('get', {'key': key}).data, {'content': 'tasks: []\n'})
                self.assertEqual(self.call('patch', {'key': key, 'content': 'updated'}).status_code, 200)
                self.assertEqual((self.directory / key).read_text(), 'updated')
                deleted = self.call('delete', {'key': key})
                self.assertEqual(deleted.status_code, 200)
                self.assertEqual(deleted.data, {'msg': 'ok'})
                self.assertFalse((self.directory / key).exists())

    def test_entry_files_allow_edits_but_not_rename_or_delete(self) -> None:
        for name in ('main.yml', 'main.yaml', 'main'):
            with self.subTest(name=name):
                path = self.directory / name
                path.write_text('initial')
                self.assertEqual(self.playbook.entry, str(path))
                self.assertEqual(self.call('patch', {'key': name, 'content': 'updated'}).status_code, 200)
                for key in (name, f'root/{name}'):
                    self.assertEqual(self.call('patch', {'key': key, 'new_name': 'other.yml'}).status_code, 400)
                    self.assertEqual(self.call('delete', {'key': key}).status_code, 400)
                self.assertEqual(path.read_text(), 'updated')
                path.unlink()

    def test_file_operations_stay_within_the_playbook(self) -> None:
        sibling = self.directory.parent / 'other.yml'
        sibling.write_text('unchanged')
        self.assertEqual(self.call('post', {'key': '..', 'name': 'new.yml'}).status_code, 400)
        self.assertFalse((self.directory.parent / 'new.yml').exists())
        for key in ('root', '../other.yml', str(sibling)):
            with self.subTest(key=key):
                self.assertEqual(self.call('get', {'key': key}).status_code, 400)
                self.assertEqual(self.call('patch', {'key': key, 'content': 'updated'}).status_code, 400)
                self.assertEqual(self.call('delete', {'key': key}).status_code, 400)
        self.assertEqual(sibling.read_text(), 'unchanged')
        self.assertTrue(self.directory.is_dir())

    def test_tree_omits_links_and_preserves_their_targets(self) -> None:
        roles = self.directory / 'roles'
        roles.mkdir()
        target = roles / 'tasks.yml'
        target.write_text('original')
        (self.directory / 'alias').symlink_to(roles, target_is_directory=True)
        (roles / 'link.yml').symlink_to(target)
        (self.directory / 'broken.yml').symlink_to('missing.yml')
        tree = self.call('get', {})
        self.assertEqual(tree.status_code, 200)
        self.assertEqual([node['id'] for node in tree.data], ['root', 'roles', 'roles/tasks.yml'])
        self.assertEqual(self.call('post', {'key': 'alias', 'name': 'new.yml'}).status_code, 400)
        self.assertFalse((roles / 'new.yml').exists())
        for key in ('alias/tasks.yml', 'roles/link.yml'):
            self.assertEqual(self.call('get', {'key': key}).status_code, 400)
            self.assertEqual(self.call('patch', {'key': key, 'content': 'updated'}).status_code, 400)
            self.assertEqual(self.call('delete', {'key': key}).status_code, 400)
        self.assertEqual(target.read_text(), 'original')
        self.assertTrue((roles / 'link.yml').is_symlink())

    def test_save_preserves_file_permissions(self) -> None:
        path = self.directory / 'tasks.yml'
        path.write_text('original')
        for mode in (0o600, 0o640, 0o644, 0o755):
            with self.subTest(mode=oct(mode)):
                path.chmod(mode)
                response = self.call('patch', {'key': path.name, 'content': oct(mode)})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(path.read_text(), oct(mode))
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)

    def test_failed_save_preserves_original_and_removes_temporary_file(self) -> None:
        path = self.directory / 'tasks.yml'
        path.write_text('original')
        with patch('common.utils.yml.os.replace', side_effect=OSError('replace failed')):
            with self.assertRaises(OSError):
                self.call('patch', {'key': path.name, 'content': 'updated'})
        self.assertEqual(path.read_text(), 'original')
        self.assertEqual(list(self.directory.iterdir()), [path])

    def test_duplicate_creation_keeps_both_files(self) -> None:
        for content in ('first', 'second'):
            response = self.call('post', {'name': 'tasks.yml', 'content': content})
            self.assertEqual(response.status_code, 200)
            self.assertEqual((self.directory / response.data['id']).read_text(), content)
        self.assertEqual((self.directory / 'tasks.yml').read_text(), 'first')

    def test_concurrent_creation_does_not_overwrite_the_other_file(self) -> None:
        def create_first(path: str, mode: str) -> IO[str]:
            Path(path).write_text('first')
            return open(path, mode)

        with patch('ops.api.playbook.open', create=True, side_effect=create_first):
            response = self.call('post', {'name': 'tasks.yml', 'content': 'second'})
        self.assertEqual(response.status_code, 400)
        self.assertEqual((self.directory / 'tasks.yml').read_text(), 'first')
