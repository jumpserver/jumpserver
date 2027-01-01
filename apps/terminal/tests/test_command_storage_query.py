import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

from common.plugins.es import ESClientV6, ESClientV7, ESClientV8, NotFoundError7, NotFoundError8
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

    def test_manual_command_count_requires_access_and_a_finished_session(self) -> None:
        url = f'/api/v1/terminal/sessions/{self.session.pk}/recalculate-command-amount/'
        with patch('terminal.api.session.session.count_session_commands') as count:
            self.assertEqual(self.client.post(url).status_code, 409)
            self.client.force_authenticate(self.plain_user)
            self.assertEqual(self.client.post(url).status_code, 403)
            count.assert_not_called()

    def test_manual_command_count_uses_only_stored_records_for_the_session(self) -> None:
        url = f'/api/v1/terminal/sessions/{self.session.pk}/recalculate-command-amount/'
        ended = timezone.now()
        Session.objects.filter(pk=self.session.pk).update(is_finished=True, date_end=ended, cmd_amount=0)
        with tmp_to_root_org():
            Command.objects.create(session=str(self.session.pk), org_id=Organization.SYSTEM_ID, timestamp=1)
            Command.objects.create(session=str(uuid.uuid4()), org_id=self.session.org_id, timestamp=1)
        with (
            patch('terminal.api.session.session.create_or_update_operate_log') as audit,
            patch.object(Session, 'save', side_effect=AssertionError),
        ):
            response = self.client.post(url, {'command_amount': 99})
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.data, {'previous_command_amount': 0, 'command_amount': 1, 'has_command': True})
            self.assertEqual(self.client.post(url).data['command_amount'], 1)
            audit.assert_called_once()
        self.session.refresh_from_db()
        self.assertEqual(self.session.date_end, ended)
        self.assertTrue(self.session.has_command)
        self.command.delete()
        self.assertEqual(self.client.post(url).data['code'], 'command_amount_lower')
        self.session.refresh_from_db()
        self.assertEqual(self.session.cmd_amount, 1)

    def test_manual_command_count_preserves_late_component_report(self) -> None:
        url = f'/api/v1/terminal/sessions/{self.session.pk}/recalculate-command-amount/'
        Session.objects.filter(pk=self.session.pk).update(is_finished=True, cmd_amount=1)

        def report_during_count(sid: str, org_id: str) -> int:
            Session.objects.filter(pk=sid, org_id=org_id).update(cmd_amount=5)
            return 3

        with patch('terminal.api.session.session.count_session_commands', side_effect=report_during_count):
            self.assertEqual(self.client.post(url).data['code'], 'command_amount_changed')
        self.session.refresh_from_db()
        self.assertEqual(self.session.cmd_amount, 5)

    def test_manual_command_count_combines_db_and_complete_es_results_only(self) -> None:
        url = f'/api/v1/terminal/sessions/{self.session.pk}/recalculate-command-amount/'
        Session.objects.filter(pk=self.session.pk).update(is_finished=True, cmd_amount=0)
        CommandStorage.objects.bulk_create([
            CommandStorage(type='es', name=name, meta={'INDEX': name}) for name in ('first', 'second')
        ])
        with patch('common.plugins.es.ESClient') as client:
            es = client.return_value.es
            es.ping.return_value = False
            es.info.return_value = {'cluster_uuid': 'same-cluster'}
            es.count.return_value = {'count': 2, '_shards': {'total': 2, 'successful': 1, 'failed': 1}}
            self.assertEqual(self.client.post(url).status_code, 503)
            self.session.refresh_from_db()
            self.assertEqual(self.session.cmd_amount, 0)
            es.count.return_value = {'count': 2, '_shards': {'total': 2, 'successful': 2, 'failed': 0}}
            response = self.client.post(url)
            self.assertEqual(response.data['command_amount'], 3)
            self.assertEqual(es.count.call_count, 2)
            self.assertEqual(es.count.call_args.kwargs['index'], ['first', 'second'])
            self.assertIn(str(self.session.pk), str(es.count.call_args.kwargs['body']))
            self.assertIn(self.session.org_id, str(es.count.call_args.kwargs['body']))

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

    def list_daily_es_commands(
        self, client_class: type[ESClientV7 | ESClientV8], session_types: list[dict], error: Exception,
        today_exists: bool,
    ) -> tuple[int, list[str]]:
        """List risk level 5 commands of the session stored in older daily indices."""
        storage = CommandStorage(name=str(uuid.uuid4()), type='es', meta={'INDEX': 'daily', 'INDEX_BY_DATE': True})
        CommandStorage.objects.bulk_create([storage])
        target = {
            'user': 'tester', 'asset': 'test-asset', 'account': 'test-account', 'output': '', 'risk_level': 5,
            'session': str(self.session.id), 'timestamp': self.command.timestamp, 'org_id': self.command.org_id,
        }
        days = {}
        for day, field_type in enumerate(session_types, start=1):
            days[f'daily-2026-01-0{day}'] = (
                {'session': field_type, 'org_id': field_type, 'risk_level': {'type': 'long'}},
                [
                    {**target, 'input': f'day-{day}'},
                    {**target, 'input': f'other-org-{day}', 'org_id': str(uuid.uuid4())},
                    {**target, 'input': f'other-session-{day}', 'session': str(uuid.uuid4())},
                ],
            )

        today = 'daily-2026-01-03'
        if today_exists:
            # A new index has no commands yet, so risk_level is not mapped.
            days[today] = ({'session': {'type': 'keyword'}, 'org_id': {'type': 'keyword'}}, [])

        def get_mapping(index: str) -> dict:
            names = list(days) if index == 'daily-alias' else [index]
            if not days.keys() >= set(names):
                raise error
            return {name: client_class.get_mapping(days[name][0]) for name in names}

        def matches(clause: dict, props: dict, source: dict) -> bool:
            if 'bool' in clause:
                return any(matches(item, props, source) for item in clause['bool']['should'])
            if 'term' not in clause:
                return True
            (path, value), = clause['term'].items()
            field = path.removesuffix('.keyword')
            # A full UUID never equals a token of an analyzed text field.
            is_text = props[field]['type'] == 'text'
            return is_text == path.endswith('.keyword') and str(source[field]) == str(value)

        def find(index: str, body: dict) -> list[dict]:
            self.assertEqual(index, 'daily-alias')
            filters = body['query']['bool']['filter']
            return [
                {'_id': source['input'], '_source': dict(source)}
                for props, sources in days.values() for source in sources
                if all(matches(clause, props, source) for clause in filters)
            ]

        client = client_class.__new__(client_class)
        client.es = Mock()
        client.es.indices.get_mapping.side_effect = get_mapping
        client.es.count.side_effect = lambda index, body: {'count': len(find(index, body))}
        client.es.search.side_effect = lambda index, body, **kwargs: {'hits': {'hits': find(index, body)}}
        with patch('common.plugins.es.ESClient', return_value=client), \
                patch('common.plugins.es.local_now_date_display', return_value='2026-01-03'):
            response = self.client.get(self.url, {
                'command_storage_id': str(storage.id), 'session_id': str(self.session.id), 'risk_level': 5, 'limit': 10,
            })
        self.assertEqual(response.status_code, 200, response.content)
        client.es.indices.create.assert_not_called()
        return response.data['count'], [item['input'] for item in response.data['results']]

    def test_list_reads_older_daily_es_indices(self) -> None:
        keyword = {'type': 'keyword'}
        text = {'type': 'text', 'fields': {'keyword': {'type': 'keyword'}}}
        error7 = NotFoundError7(404, 'index_not_found_exception')
        error8 = NotFoundError8('', Mock(status=404), {})
        for client_class, error in ((ESClientV6, error7), (ESClientV7, error7), (ESClientV8, error8)):
            for session_types in ([keyword, keyword], [text, keyword], [keyword, text]):
                for today_exists in (False, True):
                    types = [item['type'] for item in session_types]
                    with self.subTest(client=client_class.__name__, types=types, today_exists=today_exists):
                        count, inputs = self.list_daily_es_commands(client_class, session_types, error, today_exists)
                        self.assertEqual(count, 2)
                        self.assertEqual(inputs, ['day-1', 'day-2'])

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
