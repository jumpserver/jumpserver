import uuid
from types import SimpleNamespace
from unittest.mock import patch

from django.utils import timezone
from orgs.models import Organization
from orgs.utils import tmp_to_root_org
from rest_framework.test import APITestCase
from terminal.api.session.command import CommandViewSet
from terminal.models import Command, CommandStorage, Session
from users.models import User


class CommandStorageQueryTests(APITestCase):
    url = '/api/v1/terminal/commands/'

    def setUp(self) -> None:
        with tmp_to_root_org():
            self.admin = User.objects.create_superuser(
                username='cmd-storage-admin',
                password='password',
                name='Command Storage Admin',
                email='cmd-storage-admin@example.com',
            )
            self.plain_user = User.objects.create(
                username='cmd-storage-plain',
                name='Command Storage Plain User',
                email='cmd-storage-plain@example.com',
            )
            CommandStorage.objects.all().delete()
            self.default_storage = CommandStorage.objects.create(
                name='cmd-storage-default',
                type='server',
                is_default=True,
            )
            self.null_storage = CommandStorage.objects.create(
                name='cmd-storage-null',
                type='null',
                is_default=False,
            )
            self.session = Session.objects.create(
                user='tester',
                asset='test-asset',
                account='test-account',
                org_id=Organization.DEFAULT_ID,
                remote_addr='10.0.0.10',
            )
            self.command = Command.objects.create(
                user='tester',
                asset='test-asset',
                account='test-account',
                input='whoami',
                output='tester',
                session=str(self.session.id),
                timestamp=int(timezone.now().timestamp()),
                org_id=Organization.DEFAULT_ID,
            )

        self.client.force_authenticate(self.admin)

    def test_list_with_invalid_command_storage_id_returns_400(self) -> None:
        for query in (
            'command_storage_id=not-a-uuid',
            f'command_storage_id=not-a-uuid&command_storage_id={self.default_storage.id}',
            f'command_storage_id={self.default_storage.id}&command_storage_id={self.null_storage.id}',
        ):
            with self.subTest(query=query):
                response = self.client.get(
                    f'{self.url}?{query}',
                    HTTP_ACCEPT='application/json',
                )
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn('command_storage_id', response.data)

    def test_list_with_duplicate_identical_command_storage_id_returns_200(self) -> None:
        response = self.client.get(
            f'{self.url}?command_storage_id={self.default_storage.id}'
            f'&command_storage_id={self.default_storage.id}',
            HTTP_ACCEPT='application/json',
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['input'], 'whoami')

    def test_list_with_session_id_and_invalid_command_storage_id_returns_400(self) -> None:
        response = self.client.get(
            f'{self.url}?session_id={self.session.id}&command_storage_id=not-a-uuid',
            HTTP_ACCEPT='application/json',
        )

        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn('command_storage_id', response.data)

    def test_list_with_empty_or_whitespace_command_storage_id_uses_default_storage(self) -> None:
        for query in ('command_storage_id=', 'command_storage_id=%20%20'):
            with self.subTest(query=query):
                response = self.client.get(
                    f'{self.url}?{query}',
                    HTTP_ACCEPT='application/json',
                )
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(len(response.data), 1)
                self.assertEqual(response.data[0]['input'], 'whoami')

    def test_list_with_session_id_and_empty_or_whitespace_command_storage_id_merges_storages(self) -> None:
        extra_command = Command.objects.create(
            user='tester',
            asset='test-asset',
            account='test-account',
            input='id',
            output='uid=0',
            session=str(self.session.id),
            timestamp=self.command.timestamp + 1,
            org_id=Organization.DEFAULT_ID,
        )

        def fake_get_queryset(storage_obj):
            if storage_obj.id == self.null_storage.id:
                return Command.objects.filter(pk=extra_command.pk)
            return Command.objects.filter(pk=self.command.pk)

        with patch.object(CommandStorage, 'get_command_queryset', autospec=True, side_effect=fake_get_queryset):
            for query in (
                f'session_id={self.session.id}&command_storage_id=',
                f'session_id={self.session.id}&command_storage_id=%20%20',
            ):
                with self.subTest(query=query):
                    response = self.client.get(
                        f'{self.url}?{query}',
                        HTTP_ACCEPT='application/json',
                    )
                    self.assertEqual(response.status_code, 200, response.content)
                    self.assertEqual({item['input'] for item in response.data}, {'whoami', 'id'})

    def test_list_selects_requested_storage_instead_of_default(self) -> None:
        # Querying the null storage must return empty even though default_storage has a command.
        for storage_id in (str(self.null_storage.id), self.null_storage.id.hex):
            with self.subTest(storage_id=storage_id):
                response = self.client.get(
                    f'{self.url}?command_storage_id={storage_id}',
                    HTTP_ACCEPT='application/json',
                )
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(response.data, [])

        # Conversely, when null_storage is default, passing the non-default server storage must return the command.
        self.null_storage.is_default = True
        self.null_storage.save(update_fields=['is_default'])
        self.default_storage.is_default = False
        self.default_storage.save(update_fields=['is_default'])

        for storage_id in (str(self.default_storage.id), self.default_storage.id.hex):
            with self.subTest(non_default_server_id=storage_id):
                response = self.client.get(
                    f'{self.url}?command_storage_id={storage_id}',
                    HTTP_ACCEPT='application/json',
                )
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(len(response.data), 1)
                self.assertEqual(response.data[0]['input'], 'whoami')

    def test_list_with_session_id_and_valid_command_storage_id_uses_selected_storage(self) -> None:
        with patch.object(CommandViewSet, 'merge_all_storage_list', side_effect=AssertionError('should not merge')):
            response = self.client.get(
                f'{self.url}?session_id={self.session.id}&command_storage_id={self.null_storage.id}',
                HTTP_ACCEPT='application/json',
            )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.data, [])

    def test_list_with_nonexistent_valid_command_storage_id_returns_404(self) -> None:
        for query in (
            f'command_storage_id={uuid.uuid4()}',
            f'session_id={self.session.id}&command_storage_id={uuid.uuid4()}',
        ):
            with self.subTest(query=query):
                response = self.client.get(
                    f'{self.url}?{query}',
                    HTTP_ACCEPT='application/json',
                )
                self.assertEqual(response.status_code, 404, response.content)
                self.assertEqual(response.data.get('code'), 'object_does_not_exist')

    def test_list_with_invalid_storage_backend_returns_storage_invalid_once(self) -> None:
        with patch.object(CommandStorage, 'is_valid', return_value=False) as mock_is_valid:
            response = self.client.get(
                f'{self.url}?command_storage_id={self.default_storage.id}',
                HTTP_ACCEPT='application/json',
            )

        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.data.get('code'), 'storage_invalid')
        self.assertEqual(mock_is_valid.call_count, 1)

    def test_retrieve_handles_command_storage_id_validation(self) -> None:
        ok_resp = self.client.get(
            f'{self.url}{self.command.id}/?command_storage_id={self.default_storage.id}',
            HTTP_ACCEPT='application/json',
        )
        self.assertEqual(ok_resp.status_code, 200, ok_resp.content)
        self.assertEqual(ok_resp.data['input'], 'whoami')

        bad_resp = self.client.get(
            f'{self.url}{self.command.id}/?command_storage_id=not-a-uuid',
            HTTP_ACCEPT='application/json',
        )
        self.assertEqual(bad_resp.status_code, 400, bad_resp.content)
        self.assertIn('command_storage_id', bad_resp.data)

        missing_resp = self.client.get(
            f'{self.url}{self.command.id}/?command_storage_id={uuid.uuid4()}',
            HTTP_ACCEPT='application/json',
        )
        self.assertEqual(missing_resp.status_code, 404, missing_resp.content)
        self.assertEqual(missing_resp.data.get('code'), 'object_does_not_exist')

    def test_unprivileged_user_gets_403_before_query_validation(self) -> None:
        self.client.force_authenticate(self.plain_user)
        response = self.client.get(
            f'{self.url}?command_storage_id=not-a-uuid',
            HTTP_ACCEPT='application/json',
        )

        self.assertEqual(response.status_code, 403, response.content)

    def test_create_ignores_command_storage_id_query_param(self) -> None:
        payload = [{
            'user': 'tester',
            'asset': 'test-asset',
            'account': 'test-account',
            'input': 'pwd',
            'output': '/root',
            'session': str(self.session.id),
            'timestamp': self.command.timestamp + 2,
        }]
        mock_store = SimpleNamespace(bulk_save=lambda data: True)
        with patch.object(CommandViewSet, 'command_store', mock_store):
            response = self.client.post(
                f'{self.url}?command_storage_id=other-component',
                payload,
                format='json',
                HTTP_ACCEPT='application/json',
            )

        self.assertEqual(response.status_code, 201, response.content)

    def test_tree_metrics_with_invalid_command_storage_id_returns_400(self) -> None:
        response = self.client.post(
            '/api/v1/terminal/command-storages/tree-metrics/?command_storage_id=not-a-uuid',
            {'node_ids': [str(self.default_storage.id)]},
            format='json',
            HTTP_ACCEPT='application/json',
        )

        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn('command_storage_id', response.data)
